
"""Generic MCP client for discovering server operations.

Two wire transports are supported, dispatched on the server's own
`mcptransport` custom property (api_center_catalog.py):
  - "streamable": the modern MCP Streamable HTTP transport — a single POST
    endpoint for everything (_discover_tools_streamable_http).
  - "sse": the legacy MCP HTTP+SSE transport — a GET request opens a
    long-lived event stream that hands back a session-scoped POST endpoint
    in its first "endpoint" event; JSON-RPC responses then arrive as
    "message" events on that same stream (_discover_tools_sse).
An unrecognized or missing transport value falls back to Streamable HTTP,
matching the default most MCP servers implement today.
"""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import urljoin

import requests

logger = logging.getLogger(__name__)

_PROTOCOL_VERSION = "2025-03-26"
_TIMEOUT_SECONDS = 30
_MAX_PAGES = 20


class MCPDiscoveryError(Exception):
    pass


def _post(
    url: str,
    payload: dict[str, Any],
    session_id: str | None = None,
    auth_headers: dict[str, str] | None = None,
) -> requests.Response:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": _PROTOCOL_VERSION,
    }
    if auth_headers:
        headers.update(auth_headers)

    if session_id:
        headers["Mcp-Session-Id"] = session_id

    try:
        response = requests.post(
            url,
            json=payload,
            headers=headers,
            timeout=_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        raise MCPDiscoveryError(f"Could not reach MCP server: {exc}") from exc

    if response.status_code in (401, 403):
        raise PermissionError(
            f"MCP server requires authentication (HTTP {response.status_code})"
        )

    if not response.ok:
        raise MCPDiscoveryError(
            f"MCP server returned HTTP {response.status_code}: "
            f"{response.text[:500]}"
        )

    return response


def _extract_message(response: requests.Response) -> dict[str, Any]:
    content_type = response.headers.get("Content-Type", "").lower()

    if "application/json" in content_type:
        try:
            return response.json()
        except ValueError as exc:
            raise MCPDiscoveryError("MCP server returned invalid JSON") from exc

    if "text/event-stream" in content_type:
        for line in response.text.splitlines():
            if line.startswith("data:"):
                data = line[5:].strip()
                if data:
                    try:
                        message = json.loads(data)
                    except ValueError:
                        continue
                    if isinstance(message, dict) and (
                        "result" in message or "error" in message
                    ):
                        return message

    raise MCPDiscoveryError(
        f"Unsupported MCP response content type: {content_type or 'missing'}"
    )


def _rpc_result(message: dict[str, Any]) -> dict[str, Any]:
    if message.get("error"):
        error = message["error"]
        raise MCPDiscoveryError(
            f"MCP error {error.get('code')}: {error.get('message', 'Unknown error')}"
        )

    result = message.get("result")
    if not isinstance(result, dict):
        raise MCPDiscoveryError("MCP response did not contain a result object")

    return result


def discover_tools(
    server_url: str,
    auth_headers: dict[str, str] | None = None,
    transport: str = "streamable",
) -> list[dict[str, Any]]:
    """
    Initialize an MCP session and retrieve all tools, including paginated
    tools, over whichever wire transport the server is registered with
    (api_center_catalog.py's `mcptransport` custom property — "sse" or
    "streamable", normalized by callers before reaching here).

    auth_headers are merged into every request to this server — e.g. the
    admin's shared header (api_center_catalog.py) or the headers built from
    a user's just-submitted connection values (tool_connections.py) for an
    individually-authenticated server. Never logged, never cached, never
    persisted by this module.
    """
    if "placeholder" in server_url.lower():
        raise MCPDiscoveryError(
            f"Refusing to call MCP server URL '{server_url}': looks like an "
            "unfilled placeholder, not a real endpoint"
        )

    normalized_transport = (transport or "streamable").strip().lower()
    if normalized_transport == "sse":
        return _discover_tools_sse(server_url, auth_headers=auth_headers)
    if normalized_transport != "streamable":
        logger.warning(
            "Unknown mcptransport '%s' for %s — defaulting to Streamable HTTP",
            transport, server_url,
        )
    return _discover_tools_streamable_http(server_url, auth_headers=auth_headers)


def _discover_tools_streamable_http(
    server_url: str,
    auth_headers: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """The MCP Streamable HTTP transport: every request is a POST to the
    single `server_url` endpoint."""

    initialize_response = _post(
        server_url,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": _PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {
                    "name": "credo-agent-factory",
                    "version": "1.0.0",
                },
            },
        },
        auth_headers=auth_headers,
    )

    session_id = initialize_response.headers.get("Mcp-Session-Id")
    initialize_message = _extract_message(initialize_response)
    initialize_result = _rpc_result(initialize_message)

    negotiated_version = initialize_result.get("protocolVersion")
    if negotiated_version:
        logger.info("MCP server negotiated protocol version %s", negotiated_version)

    # Complete the MCP initialization handshake.
    notification_headers = {
        "Content-Type": "application/json",
        "MCP-Protocol-Version": negotiated_version or _PROTOCOL_VERSION,
    }
    if session_id:
        notification_headers["Mcp-Session-Id"] = session_id
    if auth_headers:
        notification_headers.update(auth_headers)

    notification = requests.post(
        server_url,
        json={
            "jsonrpc": "2.0",
            "method": "notifications/initialized",
        },
        headers=notification_headers,
        timeout=_TIMEOUT_SECONDS,
    )

    if notification.status_code not in (200, 202, 204):
        raise MCPDiscoveryError(
            f"MCP initialization notification failed: HTTP {notification.status_code}"
        )

    tools: list[dict[str, Any]] = []
    cursor = None

    for page in range(_MAX_PAGES):
        params = {}
        if cursor:
            params["cursor"] = cursor

        response = _post(
            server_url,
            {
                "jsonrpc": "2.0",
                "id": page + 2,
                "method": "tools/list",
                "params": params,
            },
            session_id=session_id,
            auth_headers=auth_headers,
        )

        result = _rpc_result(_extract_message(response))
        page_tools = result.get("tools", [])

        if not isinstance(page_tools, list):
            raise MCPDiscoveryError("MCP tools/list returned an invalid tools collection")

        for tool in page_tools:
            if not isinstance(tool, dict) or not tool.get("name"):
                continue

            tools.append({
                "name": tool["name"],
                "description": tool.get("description", ""),
                "inputSchema": tool.get("inputSchema", {}),
            })

        cursor = result.get("nextCursor")
        if not cursor:
            return tools

    raise MCPDiscoveryError(
        f"MCP server exceeded the maximum of {_MAX_PAGES} tools/list pages"
    )


def _sse_events(response: requests.Response):
    """Yields (event, data) pairs from an open text/event-stream response,
    per the SSE wire format (blank line terminates an event; multiple
    `data:` lines are newline-joined)."""
    event = "message"
    data_lines: list[str] = []
    for raw_line in response.iter_lines(decode_unicode=True):
        if raw_line is None:
            continue
        line = raw_line.rstrip("\r")
        if line == "":
            if data_lines:
                yield event, "\n".join(data_lines)
            event, data_lines = "message", []
            continue
        if line.startswith(":"):
            continue  # comment/keep-alive
        if line.startswith("event:"):
            event = line[len("event:"):].strip()
        elif line.startswith("data:"):
            data_lines.append(line[len("data:"):].strip())
    if data_lines:
        yield event, "\n".join(data_lines)


def _discover_tools_sse(
    server_url: str,
    auth_headers: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """
    The legacy MCP HTTP+SSE transport (protocol revision 2024-11-05): a GET
    to `server_url` opens a long-lived `text/event-stream`; its first event
    is always `endpoint`, whose data is the (often relative, session-scoped)
    URL every JSON-RPC request must be POSTed to. POST responses are just an
    ack (202) — actual JSON-RPC results arrive asynchronously as `message`
    events on the still-open GET stream, matched back to a request by `id`.
    """
    get_headers = {"Accept": "text/event-stream"}
    if auth_headers:
        get_headers.update(auth_headers)

    try:
        stream = requests.get(
            server_url, headers=get_headers, stream=True, timeout=_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        raise MCPDiscoveryError(f"Could not open MCP SSE stream: {exc}") from exc

    if stream.status_code in (401, 403):
        raise PermissionError(
            f"MCP server requires authentication (HTTP {stream.status_code})"
        )
    if not stream.ok:
        raise MCPDiscoveryError(f"MCP SSE stream returned HTTP {stream.status_code}")

    events = _sse_events(stream)
    try:
        event, data = next(events)
    except StopIteration:
        raise MCPDiscoveryError("MCP SSE stream closed before sending an 'endpoint' event")
    if event != "endpoint":
        raise MCPDiscoveryError(f"Expected an 'endpoint' SSE event first, got '{event}'")
    post_url = urljoin(server_url, data.strip())

    post_headers = {"Content-Type": "application/json"}
    if auth_headers:
        post_headers.update(auth_headers)

    def _rpc(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            post_response = requests.post(
                post_url, json=payload, headers=post_headers, timeout=_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            raise MCPDiscoveryError(f"Could not reach MCP server: {exc}") from exc
        if post_response.status_code in (401, 403):
            raise PermissionError(
                f"MCP server requires authentication (HTTP {post_response.status_code})"
            )
        if post_response.status_code not in (200, 202):
            raise MCPDiscoveryError(
                f"MCP server returned HTTP {post_response.status_code} posting to its SSE endpoint"
            )
        for ev, raw in events:
            if ev != "message":
                continue
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            if isinstance(message, dict) and message.get("id") == payload.get("id"):
                return _rpc_result(message)
        raise MCPDiscoveryError("MCP SSE stream closed before returning a response")

    _rpc({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": _PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "credo-agent-factory", "version": "1.0.0"},
        },
    })

    try:
        requests.post(
            post_url,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=post_headers,
            timeout=_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        raise MCPDiscoveryError(f"Could not reach MCP server: {exc}") from exc

    tools: list[dict[str, Any]] = []
    cursor = None

    for page in range(_MAX_PAGES):
        params = {"cursor": cursor} if cursor else {}
        result = _rpc({
            "jsonrpc": "2.0",
            "id": page + 2,
            "method": "tools/list",
            "params": params,
        })
        page_tools = result.get("tools", [])

        if not isinstance(page_tools, list):
            raise MCPDiscoveryError("MCP tools/list returned an invalid tools collection")

        for tool in page_tools:
            if not isinstance(tool, dict) or not tool.get("name"):
                continue
            tools.append({
                "name": tool["name"],
                "description": tool.get("description", ""),
                "inputSchema": tool.get("inputSchema", {}),
            })

        cursor = result.get("nextCursor")
        if not cursor:
            return tools

    raise MCPDiscoveryError(
        f"MCP server exceeded the maximum of {_MAX_PAGES} tools/list pages"
    )
