"""
Per-operation MCP tool discovery for the Tools (Actions) page.

This is the module function_app.py's new
GET /blueprint/catalog/{department}/tools/{toolId}/operations route calls.
It never hardcodes an operation name or schema — every operation returned
comes from a live MCP `tools/list` call (api/blueprint/mcp_client.py)
against the server API Center already has registered for this tool
(api/blueprint/api_center_catalog.py). The only two things an admin
declares ahead of time, matching conventions already used elsewhere in
this codebase, are:

  - `mcpallowedtools` (api_center_catalog.operations_allowlist): an
    optional governance CEILING — "no agent may ever use more than these
    operations on this server" — not a hardcoded operation list the user
    is stuck with. If unset, every operation the live server reports is
    selectable.
  - `operationrisk` (api_center_catalog.operation_risk_overrides): an
    optional per-operation risk override for the policy engine, falling
    back to the server's whole-tool `risk` property when absent.

Two discovery paths — never a per-user form. Every one of this app's 7
foundryauthmode values resolves to exactly ONE Foundry project connection
created ONCE by an admin (api/blueprint/tool_connection_admin.py),
including oauth2-user-delegated: Foundry itself handles per-user consent
and token isolation automatically at agent-run-time using that one
connection, so there is nothing for an end user to submit through this
app for any current auth mode.

  - Shared, live (foundryauthmode=none or custom): this backend holds
    everything it needs itself (nothing, or its own env-var header) and
    calls `tools/list` directly. See
    api_center_catalog.get_mcp_discovery_target().
  - Admin-shared, NOT live (every connection-based mode: apikey,
    oauth2-shared, oauth2-user-delegated, managed-identity,
    agent-identity): one Foundry project connection, shared by everyone —
    but its real credential (or, for OAuth modes, the per-user tokens
    Foundry issues against it) lives inside Foundry and is never readable
    by this backend ("No secrets stored in this app or in API Center" —
    see api_center_catalog.py's module docstring), so a direct `tools/list`
    call is simply not possible here. Instead, discover_operations() falls
    back to the admin's declared `mcpallowedtools` ceiling
    (api_center_catalog.operations_allowlist) as the operation list
    itself: no live description/inputSchema (there was no live call), just
    each declared name with its risk. If an admin hasn't declared
    mcpallowedtools yet for a server like this, there is genuinely no way
    to know its operations without one, so that's reported as
    NOT_CONFIGURED with a clear reason — not silently empty.
"""
from __future__ import annotations

import logging

from api.blueprint import api_center_catalog, mcp_client

logger = logging.getLogger(__name__)


class ToolDiscoveryError(Exception):
    pass


def _risk_resolver(tool_id: str):
    """(risk_overrides, fallback_risk) for one tool — shared by every path
    that needs to attach a risk to an operation name, live or declared.
    Admin-declared overrides (operationrisk) are raw JSON and not
    necessarily one of low/medium/high/critical — normalize each value the
    same fail-safe way as the server's own whole-tool `risk` property, so a
    typo'd or unset override can never read as "unknown" (which
    policy/rules.py treats very differently from a deliberately-set risk)
    or as a falsely-reassuring low risk."""
    risk_overrides = {
        name: api_center_catalog.normalize_risk(value)
        for name, value in api_center_catalog.operation_risk_overrides(tool_id).items()
    }
    fallback_risk = api_center_catalog.tool_risk(tool_id)
    return risk_overrides, fallback_risk


def apply_governance(tool_id: str, discovered: list[dict]) -> list[dict]:
    """
    Used by both LIVE discovery paths (shared-auth below, and
    tool_connections.discover_with_values' result): clamps the live
    tools/list result to the admin's operations_allowlist ceiling (if any)
    and attaches each operation's risk.
    """
    allowlist = api_center_catalog.operations_allowlist(tool_id)
    risk_overrides, fallback_risk = _risk_resolver(tool_id)

    operations = []
    for op in discovered:
        name = op.get("name")
        if not name:
            continue
        if allowlist is not None and name not in allowlist:
            continue
        operations.append({
            "name": name,
            "description": op.get("description", ""),
            "inputSchema": op.get("inputSchema", {}),
            "risk": risk_overrides.get(name, fallback_risk),
        })
    return operations


def _declared_operations(tool_id: str) -> list[dict] | None:
    """For an admin-shared, not-live-discoverable tool (see module
    docstring): the admin's mcpallowedtools ceiling IS the operation list,
    since no live call can ever happen here. Returns None if nothing has
    been declared — "unknown", not "none"."""
    allowlist = api_center_catalog.operations_allowlist(tool_id)
    if allowlist is None:
        return None
    risk_overrides, fallback_risk = _risk_resolver(tool_id)
    return [
        {"name": name, "description": "", "inputSchema": {}, "risk": risk_overrides.get(name, fallback_risk)}
        for name in allowlist
    ]


def discover_operations(tool_id: str) -> dict:
    """
    Returns:
      {"status": "discovered", "operations": [...]} — either a shared-auth
          server (none/custom) where live discovery succeeded, OR a
          connection-based server (apikey, oauth2-shared,
          oauth2-user-delegated, managed-identity, agent-identity) whose
          admin has declared mcpallowedtools — see module docstring for
          why those can never be discovered live, and why their declared
          list stands in for it.
      {"status": "not_configured", "operations": [], "error": "..."} — a
          connection-based server with no mcpallowedtools declared yet:
          there is no way to know its operations without one. (This is
          also returned if the server has no admin-created connection yet
          at all — either way, nothing can be shown until an admin acts.)
      {"status": "discovery_failed", "operations": [], "error": "..."} —
          shared-auth (none/custom) server configured but
          unreachable/misconfigured.
    """
    try:
        server_url, headers, transport = api_center_catalog.get_mcp_discovery_target(tool_id)
    except api_center_catalog.SharedAuthMisconfigured as exc:
        # 'none'/'custom' never need an admin-created connection at all —
        # this is THIS APP's own config being broken (custom's env var app
        # setting missing/empty), not something an admin "connecting the
        # tool" could ever fix (there's no connection to create). Must be
        # reported distinctly from the ValueError case below, or the Tools
        # page would wrongly offer "Request this tool", and a ticket filed
        # against it would sit forever unfulfillable.
        logger.warning("Shared-auth tool is misconfigured: tool=%s: %s", tool_id, exc)
        return {"status": "discovery_failed", "operations": [], "error": str(exc)}
    except ValueError:
        # Every connection-based mode is admin-shared now (including
        # oauth2-user-delegated — see module docstring), and genuinely not
        # live-discoverable by this backend. Fall back to whatever the
        # admin has declared as this server's operation ceiling, since
        # that's the only other source of truth available.
        declared = _declared_operations(tool_id)
        if declared is None:
            auth_mode = api_center_catalog.auth_mode_for(tool_id)
            return {
                "status": "not_configured",
                "operations": [],
                "error": (
                    f"'{auth_mode}' is a connection-based auth mode this backend cannot call "
                    "live — an administrator needs to connect this tool and declare "
                    "mcpallowedtools before its operations can be selected here."
                ),
            }
        return {"status": "discovered", "operations": declared}

    try:
        discovered = mcp_client.discover_tools(server_url, auth_headers=headers, transport=transport)
    except PermissionError as exc:
        # none/custom have no connect flow at all — a 401/403 here means
        # this app's own stored credential (the custom-mode env var) is
        # wrong or expired, not that someone needs to "connect".
        logger.warning("Shared-auth discovery was refused for tool=%s: %s", tool_id, exc)
        return {"status": "discovery_failed", "operations": [], "error": str(exc)}
    except mcp_client.MCPDiscoveryError as exc:
        logger.warning("Shared-auth discovery failed for tool=%s: %s", tool_id, exc)
        return {"status": "discovery_failed", "operations": [], "error": str(exc)}

    # apply_governance() already fills in each operation's risk (operationrisk
    # override, falling back to the server's own whole-tool risk) — nothing
    # further to do here.
    operations = apply_governance(tool_id, discovered)
    return {"status": "discovered", "operations": operations}
