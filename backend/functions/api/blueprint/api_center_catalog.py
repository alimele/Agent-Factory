"""
Dynamic tool catalog backed by Azure API Center.
"""
from __future__ import annotations

import json
import os
import time
import logging
from dataclasses import dataclass
from typing import Any, Optional

from azure.core.exceptions import HttpResponseError, ResourceNotFoundError
from azure.identity import DefaultAzureCredential
from azure.mgmt.apicenter import ApiCenterMgmtClient

from api.blueprint import tool_connection_admin, tool_connection_requests

logger = logging.getLogger(__name__)

_SUBSCRIPTION_ID = os.environ["AZURE_SUBSCRIPTION_ID"]
_RESOURCE_GROUP = os.environ["RESOURCE_GROUP"]
_SERVICE_NAME = os.environ["APICENTER_SERVICE_NAME"]
_WORKSPACE_NAME = os.environ.get("APICENTER_WORKSPACE_NAME", "default")

_CATALOG_CACHE_TTL_SECONDS = int(os.environ.get("APICENTER_CATALOG_CACHE_TTL", "120"))
_SPEC_CACHE_TTL_SECONDS = int(os.environ.get("APICENTER_SPEC_CACHE_TTL", "600"))

# See the module docstring CAVEAT — confirm against a real registered asset.
_MCP_KINDS = {"mcp", "mcpserver", "mcp_server", "modelcontextprotocol"}

# foundryauthmode values that resolve to a Foundry project connection id
# (set once by an admin on the API Center asset as `foundryconnectionid`),
# as opposed to "none" (no auth) or "custom" (this app's own env-var
# header). Split in two because they're validated differently:
#  - ADMIN_SHARED_AUTH_MODES: one connection, shared by every user of the
#    tool — `foundryconnectionid` is required at import/approval time.
#  - USER_DELEGATED_AUTH_MODES: each user gets their own connection,
#    created on demand via tool_connections.py; `foundryconnectionid`
#    being unset here is normal, not a misconfiguration.
ADMIN_SHARED_AUTH_MODES = {"apikey", "oauth2-shared", "managed-identity", "agent-identity"}
USER_DELEGATED_AUTH_MODES = {"oauth2-user-delegated"}
CONNECTION_AUTH_MODES = ADMIN_SHARED_AUTH_MODES | USER_DELEGATED_AUTH_MODES
_KNOWN_AUTH_MODES = CONNECTION_AUTH_MODES | {"none", "custom"}

_RISK_LEVELS = {"low", "medium", "high", "critical"}
_ACCESS_MODES = {"read_only", "read_write"}


def normalize_auth_mode(value: Any) -> str:
    """Default for a missing value is "none" (no auth), never "anonymous"
    (the old registry's spelling). An unrecognized non-empty value is
    logged and also treated as "none" — fail-safe, since guessing a
    stronger auth mode than what's actually configured could silently
    send real requests with no credentials attached under the wrong
    assumption that something else was handling auth."""
    v = (value or "").strip().lower()
    if not v:
        return "none"
    if v not in _KNOWN_AUTH_MODES:
        logger.warning("Unknown foundryauthmode '%s' — treating as 'none'", value)
        return "none"
    return v


def normalize_risk(value: Any) -> str:
    """The loader seeds every bulk-imported server's `risk` as
    "unclassified" pending admin review; anything outside the real
    low/medium/high/critical scale (including "unclassified" itself) is
    treated as "high" — fail-safe, since a server nobody has reviewed yet
    must never be silently treated as low-risk."""
    v = (value or "").strip().lower()
    return v if v in _RISK_LEVELS else "high"


def normalize_access_mode(value: Any) -> str:
    """"unclassified" (the loader's seed value) or anything else outside
    read_only/read_write is treated as read_write — fail-safe, since
    assuming a tool is read-only when it hasn't actually been classified
    could let a write-capable tool slip past read-only-agent-type checks."""
    v = (value or "").strip().lower()
    return v if v in _ACCESS_MODES else "read_write"


_client: Optional[ApiCenterMgmtClient] = None


def _get_client() -> ApiCenterMgmtClient:
    global _client
    if _client is None:
        _client = ApiCenterMgmtClient(
            credential=DefaultAzureCredential(),
            subscription_id=_SUBSCRIPTION_ID,
        )
    return _client


@dataclass
class _CacheEntry:
    value: Any
    expires_at: float


_tool_cache: dict[str, _CacheEntry] = {}
_spec_cache: dict[str, _CacheEntry] = {}


def _cache_get(cache: dict[str, _CacheEntry], key: str):
    entry = cache.get(key)
    if entry and entry.expires_at > time.time():
        return entry.value
    return None


def _cache_set(cache: dict[str, _CacheEntry], key: str, value: Any, ttl: int):
    cache[key] = _CacheEntry(value=value, expires_at=time.time() + ttl)


def _properties(entity) -> dict:
    return entity.as_dict().get("properties", {}) or {}


def _custom_props(entity) -> dict:
    return _properties(entity).get("custom_properties", {}) or {}


def _is_mcp(api) -> bool:
    kind = (_properties(api).get("kind") or "").strip().lower()
    if kind in _MCP_KINDS:
        return True
    # Fallback: some API Center instances/CLI versions reject --type mcp on
    # `az apic api create`, so bulk-imported MCP servers land with native
    # kind="rest" even though they're real MCP servers. `mcptransport`
    # (sse/streamable) is only ever set on actual MCP entries — its mere
    # presence is treated as "this is MCP" regardless of native kind.
    return bool(_custom_props(api).get("mcptransport"))


def tools_for_department(department: str) -> dict[str, dict]:
    cached = _cache_get(_tool_cache, department)
    if cached is not None:
        return cached

    client = _get_client()
    result: dict[str, dict] = {}
    try:
        apis = client.apis.list(
            resource_group_name=_RESOURCE_GROUP,
            service_name=_SERVICE_NAME,
            workspace_name=_WORKSPACE_NAME,
        )
        for api in apis:
            props = _custom_props(api)
            depts = props.get("department") or []
            # The schema declares `department` as a list, but a value typed
            # directly (CLI/portal) without the JSON array syntax lands as a
            # plain string — `department in depts` would then silently do a
            # substring match instead of membership. Normalize to a list
            # first so both shapes compare the same way.
            if isinstance(depts, str):
                depts = [depts] if depts else []
            ready = props.get("agentfactoryready") is True
            if department in depts and ready:
                auth_mode = normalize_auth_mode(props.get("foundryauthmode"))
                result[api.name] = {
                    "display_name": _properties(api).get("title", api.name),
                    "description": (
                        props.get("tooldescription")
                        or _properties(api).get("summary")
                        or _properties(api).get("description")
                        or "No description provided."
                    ),
                    "capabilities": [
                        item.strip()
                        for item in str(props.get("toolcapabilities", "")).split(";")
                        if item.strip()
                    ],
                    "access_mode": normalize_access_mode(props.get("toolaccessmode")),
                    "department": depts,
                    "risk": normalize_risk(props.get("risk")),
                    "kind": "mcp" if _is_mcp(api) else "openapi",
                    # Every connection-based mode (including
                    # oauth2-user-delegated — see tool_connection_admin.py's
                    # module docstring) is now a single admin-created
                    # connection PER DEPARTMENT, never something the signed-in
                    # user does themselves. So this is no longer "does the
                    # current user need to connect" — it's "is this tool
                    # unusable right now, for THIS department, because
                    # nobody has configured its connection yet (or it was
                    # configured for a different auth mode since)". The
                    # Configure UI shows this as a status notice, with a
                    # "Request" action — never a Connect form.
                    "requires_connection": (
                        requires_connection := (
                            auth_mode in CONNECTION_AUTH_MODES
                            and not (
                                (info := tool_connection_admin.get_connection_info(api.name, department))
                                and info.get("authMode") == auth_mode
                            )
                        )
                    ),
                    # Only meaningful when requires_connection is true: has
                    # someone already filed a ticket for an admin to pick
                    # this up, so the UI can say "requested" instead of
                    # re-offering the Request button.
                    "connection_requested": bool(
                        requires_connection
                        and (pending_request := tool_connection_requests.get_request(api.name, department))
                        and pending_request["status"] == "pending"
                    ),
                    "auth_mode": auth_mode,
                    "transport": (props.get("mcptransport") or "streamable").strip().lower(),
                    "provider": props.get("provider") or "",
                }
    except HttpResponseError:
        logger.exception("API Center list failed for department=%s", department)
        raise

    _cache_set(_tool_cache, department, result, _CATALOG_CACHE_TTL_SECONDS)
    return result

# tool_connections.py needs the raw asset, not just get_foundry_tool()'s slimmed output
def get_api_asset(api_name: str):
    client = _get_client()
    try:
        return client.apis.get(
            resource_group_name=_RESOURCE_GROUP,
            service_name=_SERVICE_NAME,
            workspace_name=_WORKSPACE_NAME,
            api_name=api_name,
        )
    except ResourceNotFoundError:
        raise ValueError(f"API Center asset '{api_name}' not found")

def update_api_custom_properties(tool_id: str, updates: dict[str, Any]) -> None:
    """
    Merges `updates` into an API Center asset's custom_properties and
    writes it back with a full create_or_update (the SDK has no partial
    patch for custom_properties, so title/kind/description/summary are
    read back and re-sent unchanged). Used by the admin approve/promote
    action (api/admin/routes.py) to set toolaccessmode, risk, department
    and agentfactoryready on a bulk-imported server once a catalog admin
    has validated it — never called from any read path.
    """
    from azure.mgmt.apicenter.models import Api, ApiProperties

    client = _get_client()
    api = get_api_asset(tool_id)
    props = _properties(api)
    merged = dict(_custom_props(api))
    merged.update(updates)
    resource = Api(
        properties=ApiProperties(
            title=props.get("title", tool_id),
            kind=props.get("kind", "mcp"),
            description=props.get("description"),
            summary=props.get("summary"),
            custom_properties=merged,
        )
    )
    client.apis.create_or_update(
        resource_group_name=_RESOURCE_GROUP,
        service_name=_SERVICE_NAME,
        workspace_name=_WORKSPACE_NAME,
        api_name=tool_id,
        resource=resource,
    )
    # Both caches can now hold stale data for this tool (department
    # membership/risk/access-mode for the list cache, nothing spec-related
    # for the spec cache, but it's cheap to drop both rather than reason
    # about which keys are affected). _spec_cache keys are now
    # "<tool_id>::<department>" composites, so a single tool_id can't be
    # popped directly — clear the whole thing; this route is infrequent.
    _tool_cache.clear()
    _spec_cache.clear()


def invalidate_tool_connection_cache() -> None:
    """Call after tool_connection_admin creates/updates a connection — the
    cached get_foundry_tool() result for that tool otherwise keeps
    resolving to "no connection" (or the previous one) until its TTL
    naturally expires. Clears everything rather than one tool/department
    key, same tradeoff as update_api_custom_properties's cache clear."""
    _spec_cache.clear()


def list_all_tools() -> list[dict]:
    """
    Every API Center asset, regardless of department/agentfactoryready —
    unlike tools_for_department, this is for catalog admins who need to see
    (and connect/promote) a tool BEFORE it's ready for end users, not just
    what's already approved. Not cached: this is an admin screen, hit far
    less often than the end-user catalog, and always wants current
    connection status.
    """
    client = _get_client()
    result = []
    apis = client.apis.list(
        resource_group_name=_RESOURCE_GROUP,
        service_name=_SERVICE_NAME,
        workspace_name=_WORKSPACE_NAME,
    )
    for api in apis:
        props = _custom_props(api)
        auth_mode = normalize_auth_mode(props.get("foundryauthmode"))
        depts = props.get("department") or []
        if isinstance(depts, str):
            depts = [depts] if depts else []

        # Per-department connection + pending-request status — only
        # meaningful for connection-based modes, and only for departments
        # this tool is actually approved for (connecting it for a
        # department it doesn't serve would be pointless).
        connections: dict[str, dict] = {}
        if auth_mode in CONNECTION_AUTH_MODES:
            for dept in depts:
                info = tool_connection_admin.get_connection_info(api.name, dept)
                configured = bool(info and info.get("authMode") == auth_mode)
                pending = None
                if not configured:
                    request = tool_connection_requests.get_request(api.name, dept)
                    if request and request["status"] == "pending":
                        pending = request
                connections[dept] = {
                    "configured": configured,
                    "connectionName": info.get("connectionName") if info else None,
                    "requested": pending is not None,
                    "requestedBy": pending.get("requestedBy") if pending else None,
                    "requestedAt": pending.get("requestedAt") if pending else None,
                }

        result.append({
            "id": api.name,
            "display_name": _properties(api).get("title", api.name),
            "auth_mode": auth_mode,
            "provider": props.get("provider") or "",
            "department": depts,
            "agent_factory_ready": props.get("agentfactoryready") is True,
            "connections": connections,
        })
    return result


def approved_tool_ids(department: str) -> set[str]:
    """Used by policy/catalogs.py's approved_tool_ids() — same contract."""
    return set(tools_for_department(department).keys())


def _runtime_uri(client: ApiCenterMgmtClient, api_name: str) -> str:
    """
    The deployment mechanism is shared by every API kind — this is API
    Center's own "where does this actually run" record, not something we
    invented for MCP. Picks the first active deployment with a runtime_uri.
    """
    deployments = list(
        client.deployments.list(
            resource_group_name=_RESOURCE_GROUP,
            service_name=_SERVICE_NAME,
            workspace_name=_WORKSPACE_NAME,
            api_name=api_name,
        )
    )
    for d in deployments:
        props = _properties(d)
        if props.get("state", "active") != "active":
            continue
        server = props.get("server") or {}
        uris = server.get("runtime_uri") or server.get("runtimeUri") or []
        if uris:
            return uris[0]
    raise ValueError(f"API Center asset '{api_name}' has no active deployment with a runtime_uri set")


def _get_foundry_mcp_tool(client: ApiCenterMgmtClient, api_name: str, api, department: str) -> dict:
    props = _custom_props(api)
    server_url = _runtime_uri(client, api_name)

    allowed_tools_raw = props.get("mcpallowedtools")
    allowed_tools = (
        [t.strip() for t in allowed_tools_raw.split(",") if t.strip()]
        if isinstance(allowed_tools_raw, str) and allowed_tools_raw.strip()
        else None
    )

    mcp_config: dict[str, Any] = {
        "server_label": api_name,
        "server_url": server_url,
        # Deliberately defaulting to "never": real human-in-the-loop for
        # action tools isn't wired up end-to-end yet (no approve/deny UI,
        # no resume call) — see Review.tsx/Test.tsx. Flipping this to
        # "always" today would make the agent call hang with no way for a
        # user to ever approve it. Set mcprequireapproval=always once that
        # UI exists.
        "require_approval": props.get("mcprequireapproval", "never"),
        "transport": (props.get("mcptransport") or "streamable").strip().lower(),
    }
    if allowed_tools:
        mcp_config["allowed_tools"] = allowed_tools

    # foundryauthmode, matching the schema the Foundry registry loader now
    # writes (see module docstring / load_registry_to_apic.py). API Center's
    # metadata schema is fixed and has no room for a connection identifier,
    # so which Foundry connection backs a connection-based mode is tracked
    # in Azure App Configuration instead — see tool_connection_admin.py.
    #  - "none": no auth, for a server deliberately left open.
    #  - "apikey" / "oauth2-shared" / "managed-identity" / "agent-identity":
    #    one admin-created Foundry project connection, shared by every user
    #    of the tool. No secret of any kind is stored in this app; Foundry
    #    resolves the connection's real credential at agent-runtime.
    #  - "oauth2-user-delegated": ALSO one admin-created connection (Managed
    #    OAuth, no credentials at all) — NOT a per-user connection. Foundry
    #    itself handles per-user consent and token isolation automatically
    #    at agent-run-time, using that one connection; there is nothing for
    #    this app to create per user. See tool_connection_admin.py's module
    #    docstring for the Microsoft docs this is confirmed from.
    #  - "custom": the Function App's own env-var header. The value is
    #    NEVER stored as an API Center custom property (that would be a
    #    plaintext secret sitting in catalog metadata) — only the *name* of
    #    an app setting is stored, and the real value is read from this
    #    Function App's own environment at request time. Put the target
    #    server's key in this app's settings (ideally sourced from Key
    #    Vault via an @Microsoft.KeyVault(...) app setting reference).
    auth_mode = normalize_auth_mode(props.get("foundryauthmode"))
    # Every connection-based mode is now "admin creates one connection per
    # DEPARTMENT, nothing per-user" — see docstring above — so this is no
    # longer a distinct per-user-connection signal; kept only so callers
    # (the Configure UI) can still show "needs admin setup" for an
    # unconfigured connection-based tool, same as before.
    mcp_config["requires_connection"] = auth_mode in CONNECTION_AUTH_MODES
    if auth_mode in CONNECTION_AUTH_MODES:
        connection_info = tool_connection_admin.get_connection_info(api_name, department)
        if connection_info and connection_info.get("authMode") == auth_mode:
            mcp_config["project_connection_id"] = connection_info["connectionName"]
        else:
            raise ValueError(
                f"MCP tool '{api_name}' uses auth mode '{auth_mode}' but has no admin-created "
                f"Foundry connection for department '{department}' yet (or its connection was "
                "created for a different auth mode) — use the catalog admin's \"Connect tool\" "
                "action first."
            )
    elif auth_mode == "custom":
        env_var_name = props.get("foundryfunctionkeyenvvar")
        key_value = os.environ.get(env_var_name, "") if env_var_name else ""
        if not key_value:
            raise ValueError(
                f"MCP tool '{api_name}' uses auth mode 'custom' but its key env var "
                f"'{env_var_name}' is unset on this Function App"
            )
        mcp_config["headers"] = {"x-functions-key": key_value}
    # "none": no auth — nothing further to set.

    return {"type": "mcp", "mcp": mcp_config}


def _get_foundry_openapi_tool(client: ApiCenterMgmtClient, api_name: str, api, department: str) -> dict:
    versions = list(
        client.api_versions.list(
            resource_group_name=_RESOURCE_GROUP,
            service_name=_SERVICE_NAME,
            workspace_name=_WORKSPACE_NAME,
            api_name=api_name,
        )
    )
    if not versions:
        raise ValueError(f"API '{api_name}' has no versions registered in API Center")
    version = next(
        (v for v in versions if _properties(v).get("lifecycle_stage") == "production"),
        versions[0],
    )

    definitions = list(
        client.api_definitions.list(
            resource_group_name=_RESOURCE_GROUP,
            service_name=_SERVICE_NAME,
            workspace_name=_WORKSPACE_NAME,
            api_name=api_name,
            version_name=version.name,
        )
    )
    if not definitions:
        raise ValueError(f"API '{api_name}' version '{version.name}' has no definitions")
    definition = definitions[0]

    poller = client.api_definitions.begin_export_specification(
        resource_group_name=_RESOURCE_GROUP,
        service_name=_SERVICE_NAME,
        workspace_name=_WORKSPACE_NAME,
        api_name=api_name,
        version_name=version.name,
        definition_name=definition.name,
    )
    export_result = poller.result()
    # Confirmed against the real SDK (ApiSpecExportResult): `format` is
    # "inline" or "link". We only handle "inline" — if API Center ever
    # exports a spec by link instead of inline, `value` is a URL, not the
    # spec itself, and this intentionally raises rather than silently
    # trying to JSON/YAML-parse a bare URL.
    if getattr(export_result, "format", "inline") != "inline":
        raise ValueError(
            f"API '{api_name}' exported its spec as format='{export_result.format}', "
            "not 'inline' — fetching a linked spec isn't implemented yet"
        )
    spec_value = export_result.value

    props = _custom_props(api)
    auth_mode = normalize_auth_mode(props.get("foundryauthmode"))

    # In practice this path is currently unused: every bulk-imported server
    # is kind="mcp". Same connection resolution as _get_foundry_mcp_tool —
    # see tool_connection_admin.py.
    if auth_mode == "none":
        auth = {"type": "anonymous"}
    elif auth_mode in CONNECTION_AUTH_MODES:
        connection_info = tool_connection_admin.get_connection_info(api_name, department)
        if not connection_info or connection_info.get("authMode") != auth_mode:
            raise ValueError(
                f"API Center tool '{api_name}' uses auth mode '{auth_mode}' but has no "
                f"admin-created Foundry connection for department '{department}' yet (or its "
                "connection was created for a different auth mode)"
            )
        auth = {"type": "connection", "connection_id": connection_info["connectionName"]}
    elif auth_mode == "custom":
        raise ValueError(
            f"API Center tool '{api_name}' uses auth mode 'custom', which isn't "
            "supported for OpenAPI tools (only MCP servers support the custom "
            "env-var header mode)"
        )
    else:
        auth = {"type": "anonymous"}

    return {
        "type": "openapi",
        "openapi": {
            "name": api_name,
            "description": _properties(api).get("summary") or _properties(api).get("title") or api_name,
            "spec": spec_value,
            "auth": auth,
        },
    }


def auth_mode_for(tool_id: str) -> str:
    """Normalized foundryauthmode for one tool — the single thing
    tool_discovery.py needs to decide which of its three discovery paths
    applies (see that module's docstring)."""
    return normalize_auth_mode(_custom_props(get_api_asset(tool_id)).get("foundryauthmode"))


def tool_risk(tool_id: str) -> str:
    """The server's own `risk` custom property, independent of department —
    used as the fallback risk for any operation without an `operationrisk`
    override (tool_discovery.py, tool_connections.py)."""
    api = get_api_asset(tool_id)
    return normalize_risk(_custom_props(api).get("risk"))


def operations_allowlist(tool_id: str) -> Optional[list[str]]:
    """
    Admin-declared governance CEILING on which MCP operations may ever be
    selected for this server — reusing the existing `mcpallowedtools`
    custom property, now interpreted as "at most these" rather than "always
    exactly these". None means no admin-declared ceiling: every operation
    discovery.discover_operations() actually finds on the live server is
    selectable (still subject to the Agent-type / risk policy checks in
    api/policy/rules.py). An empty discovered intersection is NOT the same
    as "no tool" — callers should surface it as a configuration problem,
    not silently drop the server.
    """
    api = get_api_asset(tool_id)
    props = _custom_props(api)
    raw = props.get("mcpallowedtools")
    if not isinstance(raw, str) or not raw.strip():
        return None
    return [t.strip() for t in raw.split(",") if t.strip()]


def operation_risk_overrides(tool_id: str) -> dict[str, str]:
    """
    Optional admin-declared per-operation risk, for finer-grained policy
    than the whole-server `risk` custom property (requirement: "apply
    security policies to individual operations, not just entire
    integrations"). Custom property `operationrisk` is a JSON object
    {"operationName": "low|medium|high|critical", ...}. Never guessed —
    an operation missing from this map falls back to the server's own
    `risk` property in api/policy/catalogs.py::operation_risk_levels().
    """
    api = get_api_asset(tool_id)
    raw = _custom_props(api).get("operationrisk")
    if not raw:
        return {}
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        logger.warning("Tool '%s' has an unparsable operationrisk custom property", tool_id)
        return {}
    return parsed if isinstance(parsed, dict) else {}


class SharedAuthMisconfigured(ValueError):
    """
    Raised only for 'none'/'custom' — modes that need no admin-created
    connection at all — when this backend's OWN ability to call the tool
    directly is itself broken (custom's env var app setting missing/empty).
    Deliberately a DIFFERENT class from the plain ValueError
    get_mcp_discovery_target raises for a genuinely connection-based mode
    (apikey, oauth2-shared, oauth2-user-delegated, managed-identity,
    agent-identity), so callers (tool_discovery.discover_operations) can
    tell "fix this app's settings" apart from "an admin needs to connect
    this tool" and never conflate the two — connecting a 'custom' tool
    isn't even possible (it has no connection to create), so misreporting
    this as needing one would send an admin to a page that can't fix it.
    """


def _shared_mcp_auth_headers(api) -> Optional[dict[str, str]]:
    """
    Headers this Function App can itself attach to a direct MCP request for
    an admin-configured ("shared authentication") server — i.e. only the
    `custom` auth mode, where the real secret lives in Key Vault via an
    `@Microsoft.KeyVault(...)` app-setting reference and only the setting's
    *name* is stored in API Center (see _get_foundry_mcp_tool's docstring).
    `none` needs no headers (returns {}). Every connection-based mode
    (apikey, oauth2-shared, oauth2-user-delegated, managed-identity,
    agent-identity) is resolved by Foundry itself via a project connection
    at agent-runtime, which this backend does not hold — callers must treat
    that case as "not discoverable from here" rather than guess.
    """
    props = _custom_props(api)
    auth_mode = normalize_auth_mode(props.get("foundryauthmode"))
    if auth_mode == "none":
        return {}
    if auth_mode == "custom":
        env_var_name = props.get("foundryfunctionkeyenvvar")
        key_value = os.environ.get(env_var_name, "") if env_var_name else ""
        if not key_value:
            raise SharedAuthMisconfigured(
                f"MCP tool uses auth mode 'custom' but its key env var "
                f"'{env_var_name}' is unset on this Function App"
            )
        return {"x-functions-key": key_value}
    return None  # apikey/oauth2-shared/oauth2-user-delegated/managed-identity/agent-identity — not resolvable here


def get_mcp_discovery_target(tool_id: str) -> tuple[str, dict[str, str], str]:
    """
    (server_url, headers, transport) this backend can use right now to call
    the live MCP server's `tools/list` for an admin ("shared
    authentication") tool — i.e. without needing a per-user connection
    first. Raises ValueError if the tool isn't an MCP server, or uses a
    connection-based auth mode this backend cannot resolve on its own;
    callers should treat that as "discovery requires the user to connect
    first" (tool_connections.py) or "discovery requires elevated admin
    access", not a bug.
    """
    client = _get_client()
    api = get_api_asset(tool_id)
    if not _is_mcp(api):
        raise ValueError(f"Tool '{tool_id}' is not an MCP server (kind='{_properties(api).get('kind')}')")
    headers = _shared_mcp_auth_headers(api)
    if headers is None:
        raise ValueError(
            f"Tool '{tool_id}' uses a connection-based auth mode, which this backend cannot "
            "use for live discovery on its own (it relies on Foundry's own project "
            "connection resolution at agent-runtime). Use per-user discovery via "
            "tool_connections.discover_with_values() instead, or register this server with "
            "foundryauthmode='custom' if an admin-shared secret is appropriate."
        )
    server_url = _runtime_uri(client, tool_id)
    transport = (_custom_props(api).get("mcptransport") or "streamable").strip().lower()
    return server_url, headers, transport


def get_foundry_tool(api_name: str, department: str) -> dict:
    """
    Returns either {"type": "openapi", "openapi": {...}} or
    {"type": "mcp", "mcp": {...}} — foundry_service.py::_build_tools()
    branches on "type" to build the matching SDK tool object.

    `department` matters because a connection-based tool's connection is
    scoped per (tool, department) — see tool_connection_admin.py's module
    docstring — so the same tool resolves to a different
    project_connection_id depending which department's agent is asking.
    """
    cache_key = f"{api_name}::{department}"
    cached = _cache_get(_spec_cache, cache_key)
    if cached is not None:
        return cached

    client = _get_client()
    try:
        api = client.apis.get(
            resource_group_name=_RESOURCE_GROUP,
            service_name=_SERVICE_NAME,
            workspace_name=_WORKSPACE_NAME,
            api_name=api_name,
        )
    except ResourceNotFoundError:
        raise ValueError(f"API Center asset '{api_name}' not found")

    if _is_mcp(api):
        foundry_tool = _get_foundry_mcp_tool(client, api_name, api, department)
    else:
        foundry_tool = _get_foundry_openapi_tool(client, api_name, api, department)

    _cache_set(_spec_cache, cache_key, foundry_tool, _SPEC_CACHE_TTL_SECONDS)
    return foundry_tool
