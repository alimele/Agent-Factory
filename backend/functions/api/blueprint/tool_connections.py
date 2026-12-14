"""
NOT CURRENTLY WIRED UP — no route in function_app.py calls into this
module anymore, and nothing imports it. Keeping the file rather than
deleting it since it may be useful if a genuinely per-user "bring your own
credential" auth mode is ever added to the 7 in foundryauthmode, but as
confirmed from Microsoft's docs (see tool_connection_admin.py's module
docstring), NONE of the current 7 — including oauth2-user-delegated —
actually need this: every one of them resolves to a single admin-created
Foundry connection, and Foundry itself handles any true per-user consent
(the oauth2-user-delegated case) automatically at agent-run-time. If you
reintroduce a route that calls this, re-verify that assumption still
holds for whatever you're adding it for.

Per-user Foundry project connections for tools that need user-supplied
connection details (e.g. a customer's own Postgres database), as opposed
to tools with one fixed, shared deployment.

Two different things, easy to conflate:
  - The MCP server's own hosting endpoint (API Center's deployment/
    runtime_uri) is an admin-registered, one-time concern — the same
    server URL for every customer using that tool type.
  - The CREDENTIALS a specific user's agent needs to reach *their* data
    through that server (host/db/user/password) are per-user and belong
    in a project connection — never in API Center custom properties or
    our own Table Storage.

This module handles the second half: reading a tool's declared
`connectionschema` (get_connection_schema — an admin-declared JSON array of
field definitions, different per connector, nothing hardcoded), validating
user input against it, and creating a connection scoped to (tool,
requester) carrying those values as connection credentials — optionally
renamed per field via `connectionheadermap` (get_header_map) so they reach
the target server as the right headers.

oauth2-user-delegated is the auth mode that's expected to need this; the
admin-shared modes (apikey, oauth2-shared, managed-identity,
agent-identity) typically won't declare a connectionschema at all, since
there's nothing for an individual user to supply. But this module itself
makes no auth-mode decision — it only reads what's declared.
"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from api.blueprint import api_center_catalog, connection_manager as cm, mcp_client

logger = logging.getLogger(__name__)

def _auth_mode(tool_id: str) -> str:
    return api_center_catalog.auth_mode_for(tool_id)


class SchemaValidationError(Exception):
    """Raised when a tool's declared schema (or header map) is malformed,
    or submitted values don't satisfy it."""


def get_connection_schema(tool_id: str) -> list[dict]:
    """
    The entire per-tool connection form — a JSON array of
    {"key", "label", "type", "required"?, "default"?} field objects (see
    ConnectionField in frontend/src/api.ts) declared once by an admin as
    this tool's `connectionschema` custom property. Nothing about a
    specific tool's fields is hardcoded here: a Postgres connector might
    declare host/port/user/password, a token-based one a single field —
    this only reads and validates the shape an admin already chose.

    Returns [] when undeclared — "this tool takes no per-user connection
    values (yet)", not an error. In practice the admin-shared auth modes
    (apikey/oauth2-shared/managed-identity/agent-identity) will usually
    have nothing declared here, since there's nothing for an individual
    user to supply — but that falls out of what the admin actually
    declared, not a hardcoded auth-mode check in this function.
    """
    api = api_center_catalog.get_api_asset(tool_id)
    raw = api_center_catalog._custom_props(api).get("connectionschema")
    if not raw:
        return []
    try:
        schema = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError) as exc:
        raise SchemaValidationError(f"Tool '{tool_id}' has an invalid connectionschema: {exc}") from exc
    if not isinstance(schema, list):
        raise SchemaValidationError(f"Tool '{tool_id}' connectionschema must be a JSON array")
    for field in schema:
        if not isinstance(field, dict) or not field.get("key"):
            raise SchemaValidationError(f"Tool '{tool_id}' connectionschema field is missing a 'key': {field}")
    return schema


def get_header_map(tool_id: str) -> dict[str, str]:
    """
    Optional admin-declared mapping of connectionschema field keys to the
    raw HTTP header each one's value should be sent under — used both for
    a LIVE discovery call made with values the user just typed in
    (discover_with_values) and for naming that field's stored credential
    in the resulting Foundry connection (create_tool_connection), so a
    later agent run forwards it as the same header.

    Custom property `connectionheadermap`, JSON object e.g.
    {"token": "Authorization", "dbPassword": "x-db-password"}. A target
    header of exactly "Authorization" gets the value sent as
    `Bearer <value>`; any other header name gets the raw value.

    Returns {} (not None) when undeclared — callers treat that as "this
    connector's fields aren't wired to specific headers yet": live
    pre-registration discovery is skipped (the connection itself still
    succeeds — see create_tool_connection), and each field falls back to
    being stored under its own schema key.
    """
    api = api_center_catalog.get_api_asset(tool_id)
    raw = api_center_catalog._custom_props(api).get("connectionheadermap")
    if not raw:
        return {}
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError) as exc:
        raise SchemaValidationError(f"Tool '{tool_id}' has an invalid connectionheadermap: {exc}") from exc
    if not isinstance(parsed, dict):
        raise SchemaValidationError(f"Tool '{tool_id}' connectionheadermap must be a JSON object")
    return parsed


def _values_to_headers(values: dict[str, str], header_map: dict[str, str]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for field_key, header_name in header_map.items():
        value = values.get(field_key)
        if not value:
            continue
        headers[header_name] = f"Bearer {value}" if header_name.lower() == "authorization" else str(value)
    return headers


def _credentials_for_storage(cleaned: dict[str, str], header_map: dict[str, str]) -> dict[str, str]:
    """Every submitted field becomes one stored Foundry connection
    credential: a field the admin mapped to a header name
    (connectionheadermap) is stored under that header name, with the same
    Authorization->Bearer convention _values_to_headers uses for live
    discovery, so an agent run can forward it unchanged; any field with no
    declared mapping falls back to its own schema key."""
    result = dict(_values_to_headers(cleaned, header_map))
    for key, value in cleaned.items():
        if key not in header_map:
            result[key] = value
    return result


def discover_with_values(tool_id: str, department: str, values: dict[str, Any]) -> list[dict[str, Any]]:
    """
    Live `tools/list` discovery against an individually-authenticated MCP
    server, using the exact values the user just submitted on the dynamic
    connection form — never a value read back out of a stored Foundry
    connection (which this backend cannot do; see connection_manager.py's
    module docstring). Returns [] if the connector has no declared
    connectionheadermap (discovery isn't wired for it yet) rather than
    raising, so create_tool_connection() can still succeed and the operation
    list can be added later once an admin declares the header map.
    """
    header_map = get_header_map(tool_id)
    if not header_map:
        return []
    headers = _values_to_headers(values, header_map)
    mcp_config = api_center_catalog.get_foundry_tool(tool_id, department)["mcp"]
    server_url = mcp_config["server_url"]
    transport = mcp_config.get("transport", "streamable")
    return mcp_client.discover_tools(server_url, auth_headers=headers, transport=transport)


def validate_values(schema: list[dict], values: dict[str, Any]) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    missing = []
    for field in schema:
        key = field["key"]
        value = values.get(key)
        if value in (None, "") and field.get("required", True):
            missing.append(key)
            continue
        if value not in (None, ""):
            cleaned[key] = str(value)
    if missing:
        raise SchemaValidationError(f"Missing required field(s): {', '.join(missing)}")
    return cleaned


def connection_name_for(tool_id: str, owner_email: str) -> str:
    """Deterministic per-(tool, user) name — two users picking the same
    tool never share a connection; the same user resubmitting updates it."""
    owner_hash = hashlib.sha256(owner_email.lower().encode()).hexdigest()[:12]
    cleaned_tool = "".join(c if c.isalnum() else "-" for c in tool_id.lower()).strip("-")
    return f"tool-{cleaned_tool}-{owner_hash}"[:64].rstrip("-")


def create_tool_connection(tool_id: str, department: str, owner_email: str, values: dict[str, Any]) -> dict[str, Any]:
    """
    Returns {"connectionId": ..., "operations": [...], "discoveryStatus": ...}.

    `operations` comes from a live tools/list call made with the exact
    values just submitted (discover_with_values), run BEFORE those values
    are sent on to become the stored Foundry connection credentials below —
    this is how the Tools page can show individual operations to pick from
    immediately after the user connects, without this backend ever reading
    a secret back out of Foundry afterwards. discoveryStatus is one of
    "discovered" | "not_configured" (no connectionheadermap declared yet —
    connection still succeeds) | "failed" (server reachable issue; surfaced
    to the user, connection still succeeds so they aren't blocked on a
    discovery hiccup and can retry discovery separately).
    """
    schema = get_connection_schema(tool_id)
    if not schema:
        # Nothing declared in connectionschema for this tool. Give a more
        # specific reason where we can: admin-shared modes deliberately
        # have nothing for a user to submit; oauth2-user-delegated tools DO
        # need one, so an empty schema there means an admin simply hasn't
        # declared it yet, not that the tool doesn't need it.
        auth_mode = _auth_mode(tool_id)
        if auth_mode in api_center_catalog.ADMIN_SHARED_AUTH_MODES:
            raise SchemaValidationError(
                f"Tool '{tool_id}' uses the admin-shared auth mode '{auth_mode}' and does not "
                "take a per-user connection; contact your administrator if it needs one."
            )
        if auth_mode in api_center_catalog.USER_DELEGATED_AUTH_MODES:
            raise SchemaValidationError(
                f"Tool '{tool_id}' needs a per-user connection, but no connectionschema has "
                "been declared for it yet; ask your administrator to configure one."
            )
        raise SchemaValidationError(f"Tool '{tool_id}' takes no user-supplied connection values")
    cleaned = validate_values(schema, values)

    # The MCP server's own address — admin-registered once, shared by
    # everyone. Raises the same ValueError you saw originally if nobody's
    # registered a deployment for this tool type yet.
    server_url = api_center_catalog.get_foundry_tool(tool_id, department)["mcp"]["server_url"]

    header_map = get_header_map(tool_id)
    operations: list[dict[str, Any]] = []
    discovery_status = "not_configured"
    try:
        operations = discover_with_values(tool_id, department, cleaned)
        discovery_status = "discovered" if header_map else "not_configured"
    except (mcp_client.MCPDiscoveryError, PermissionError) as exc:
        logger.warning("Operation discovery failed for tool=%s owner=%s: %s", tool_id, owner_email, exc)
        discovery_status = "failed"

    connection_name = connection_name_for(tool_id, owner_email)
    project_resource_id = cm._require_project_resource_id()
    url = (
        f"{cm._ARM_BASE}{project_resource_id}/connections/{connection_name}"
        f"?api-version={cm._ARM_CONNECTIONS_API_VERSION}"
    )
    # Every field the user just submitted — however many the admin declared
    # in connectionschema — becomes one stored credential key, not just a
    # single hardcoded one.
    credential_keys = _credentials_for_storage(cleaned, header_map)

    body = {
        "name": connection_name,
        "type": "Microsoft.MachineLearningServices/workspaces/connections",
        "properties": {
            "authType": "CustomKeys",
            "category": "RemoteTool",
            "target": server_url,
            "isSharedToAll": False,  # scoped to this one user's agents only
            "credentials": {"keys": credential_keys},
            "metadata": {"toolId": tool_id, "owner": owner_email},
        },
    }
    response = cm._request_with_retry("PUT", url, headers=cm._headers(), json=body)
    if not response.ok:
        raise cm.ConnectionProvisioningError(
            f"Failed to create tool connection '{connection_name}': "
            f"{response.status_code} {response.text[:500]}"
        )
    logger.info("Tool connection '%s' created for %s (tool=%s)", connection_name, owner_email, tool_id)
    return {"connectionId": connection_name, "operations": operations, "discoveryStatus": discovery_status}