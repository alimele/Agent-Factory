"""
Admin-created Foundry project connections for MCP tool catalog entries.

Why this exists
----------------
Every one of this app's 7 foundryauthmode values (none, apikey, custom,
oauth2-shared, oauth2-user-delegated, managed-identity, agent-identity)
resolves to exactly ONE Foundry project connection created ONCE by an
admin — never a per-user form in this app. That includes
oauth2-user-delegated: it still needs one admin-created connection (with
authType=OAuth2 and a Managed-provider `connectorName`, no credentials at
all), but the actual per-user consent and token isolation after that
happens entirely inside Foundry at agent-run-time, automatically, the
first time each user's agent actually calls the tool — not through
anything this app builds. See Microsoft's "Toolbox authentication" and
"MCP authentication" docs for the two OAuth options (managed vs custom)
and per-user token isolation.

Where the real ARM shape comes from
------------------------------------
Confirmed from Microsoft's official REST examples for creating a
Microsoft.CognitiveServices/accounts/.../projects/.../connections/{name}
resource (the same endpoint connection_manager.py already calls
successfully for ProjectManagedIdentity connections):
  - None:                    {"authType": "None"}
  - ApiKey:                  {"authType": "ApiKey", "credentials": {"key": ...}}
  - CustomKeys:              {"authType": "CustomKeys", "credentials": {"keys": {header: value, ...}}}
  - OAuth2 (custom):         {"authType": "OAuth2", "TokenUrl", "AuthorizationUrl",
                               "RefreshUrl", "Scopes": [...], "credentials": {"ClientId", "ClientSecret"}}
  - OAuth2 (managed):        {"authType": "OAuth2", "connectorName": ..., "credentials": {}}
  - ProjectManagedIdentity:  {"authType": "ProjectManagedIdentity", "audience": ...}
  - AgenticIdentityToken:    {"authType": "AgenticIdentityToken", "audience": ...}

`connectorName` for the managed-OAuth case is NOT arbitrary — Managed OAuth
only works for tools Microsoft has a pre-registered OAuth app for (the
well-known names in Foundry's own tool catalog, e.g. "github", "vercel").
This app uses the tool's own `provider` API Center property as
`connectorName`, since every bulk-imported tool's `provider` was already
set from that same catalog. This is a best-effort mapping, not something
confirmed field-by-field against Microsoft's catalog — if a tool's
Managed OAuth connection fails to create or consent, double-check that its
`provider` value is exactly the connector name Foundry expects.

Why connections are per (tool, department)
--------------------------------------------
A tool like "Vercel" can be approved for several departments at once
(API Center's `department` is a list), and each department may need its
own account/credentials — Finance's Vercel API key is not DevSecOps's.
So the connection this module creates is keyed by (tool_id, department),
not tool_id alone: an admin connects the same tool once per department
that needs it, and get_foundry_tool(tool_id, department) resolves the
right one for whichever department the requesting agent belongs to.

Where the result is recorded
------------------------------
API Center's metadata schema is fixed (`unevaluatedProperties: false`) and
has no room for "which Foundry connection backs this tool, for this
department" — so that bookkeeping lives in Azure App Configuration
instead, under `mcp-tool-connections/<tool-id>/<department>`, the same
pattern knowledge_registry.py already uses for knowledge-source config
API Center's schema can't hold. Nothing secret is ever stored there: just
which connection name exists, which auth mode and department it was
created for, and who/when — never a credential value, which ARM
connections never return even to their own creator.

Required role
--------------
Same as connection_manager.py: the calling identity needs the **Foundry
Project Manager** role on the Foundry project. That's exactly why this
is wired to an admin-only route (api/admin/routes.py), never exposed to
every signed-in user.
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Optional

from azure.appconfiguration import AzureAppConfigurationClient, ConfigurationSetting
from azure.identity import DefaultAzureCredential

from api.blueprint.connection_manager import (
    _ARM_BASE,
    _ARM_CONNECTIONS_API_VERSION,
    ConnectionPermissionError,
    ConnectionProvisioningError,
    _headers,
    _require_project_resource_id,
    _request_with_retry,
)

logger = logging.getLogger(__name__)

_APPCONFIG_ENDPOINT = os.environ["APPCONFIG_ENDPOINT"]
_KEY_PREFIX = os.environ.get("TOOL_CONNECTION_KEY_PREFIX", "mcp-tool-connections/")

_client: Optional[AzureAppConfigurationClient] = None


class ConnectionValidationError(Exception):
    """Raised when the submitted fields don't satisfy what this auth mode needs."""


def _get_client() -> AzureAppConfigurationClient:
    global _client
    if _client is None:
        _client = AzureAppConfigurationClient(
            base_url=_APPCONFIG_ENDPOINT, credential=DefaultAzureCredential()
        )
    return _client


# ---------------------------------------------------------------------------
# What to ask the admin for, per auth mode. Fixed and code-defined — not
# admin-declared per tool, since the field set is dictated by Foundry's own
# connection schema for each authType, not by anything tool-specific.
# ---------------------------------------------------------------------------
CONNECTION_FIELDS: dict[str, list[dict[str, Any]]] = {
    "none": [],
    "apikey": [
        {"key": "key", "label": "API key", "type": "secret", "required": True},
    ],
    "custom": [
        {"key": "headerName", "label": "Header name", "type": "string", "required": True, "default": "Authorization"},
        {"key": "headerValue", "label": "Header value", "type": "secret", "required": True},
    ],
    "oauth2-shared": [
        {"key": "clientId", "label": "Client ID", "type": "string", "required": True},
        {"key": "clientSecret", "label": "Client secret", "type": "secret", "required": False},
        {"key": "authorizationUrl", "label": "Authorization URL", "type": "string", "required": True},
        {"key": "tokenUrl", "label": "Token URL", "type": "string", "required": True},
        {"key": "refreshUrl", "label": "Refresh URL", "type": "string", "required": False},
        {"key": "scopes", "label": "Scopes (space-separated)", "type": "string", "required": False},
    ],
    # Managed OAuth: no fields at all — connectorName comes from the tool's
    # own `provider`, not from admin input. See module docstring.
    "oauth2-user-delegated": [],
    "managed-identity": [
        {"key": "audience", "label": "Audience (optional)", "type": "string", "required": False},
    ],
    "agent-identity": [
        {"key": "audience", "label": "Audience", "type": "string", "required": True},
    ],
}


def _slug(value: str) -> str:
    """Azure-safe, lowercase slug — used for both the ARM connection name
    and the App Configuration key component, so neither can contain
    anything that would let one piece of input (a department name with a
    slash, say) escape into a different key path or resource name."""
    cleaned = re.sub(r"[^A-Za-z0-9-]+", "-", value.strip()).strip("-").lower()
    return re.sub(r"-{2,}", "-", cleaned)


def connection_name_for(tool_id: str, department: str) -> str:
    """Deterministic, Azure-safe connection name derived from the tool's own
    API Center asset name and the department it's for — never hand-typed,
    so it can't drift from what it's actually for, and two departments'
    connections for the same tool can never collide."""
    tool_slug = _slug(tool_id)
    dept_slug = _slug(department)
    if not tool_slug:
        raise ValueError("tool_id must contain at least one letter or number")
    if not dept_slug:
        raise ValueError("department must contain at least one letter or number")
    return f"tool-{tool_slug}-{dept_slug}"[:64].rstrip("-")


def _require_fields(auth_mode: str, fields: dict[str, Any]) -> dict[str, Any]:
    schema = CONNECTION_FIELDS.get(auth_mode)
    if schema is None:
        raise ConnectionValidationError(f"Unknown auth mode '{auth_mode}'")
    cleaned: dict[str, Any] = {}
    for field in schema:
        value = fields.get(field["key"])
        if value in (None, ""):
            value = field.get("default")
        if field.get("required") and value in (None, ""):
            raise ConnectionValidationError(f"'{field['label']}' is required for auth mode '{auth_mode}'")
        if value not in (None, ""):
            cleaned[field["key"]] = value
    return cleaned


def build_connection_properties(
    auth_mode: str,
    target: str,
    provider: str,
    fields: dict[str, Any],
) -> dict[str, Any]:
    """
    Pure function: the real ARM `properties` body for this auth mode, given
    already-validated field values. See module docstring for where each
    shape comes from. Raises ConnectionValidationError for anything the
    chosen mode can't satisfy (e.g. oauth2-user-delegated with no provider).
    """
    cleaned = _require_fields(auth_mode, fields)
    base: dict[str, Any] = {
        "category": "RemoteTool",
        "target": target,
        "isSharedToAll": True,
        "sharedUserList": [],
        "metadata": {"ApiType": "Azure"},
    }

    if auth_mode == "none":
        return {**base, "authType": "None"}

    if auth_mode == "apikey":
        return {**base, "authType": "ApiKey", "credentials": {"key": cleaned["key"]}}

    if auth_mode == "custom":
        return {
            **base,
            "authType": "CustomKeys",
            "credentials": {"keys": {cleaned["headerName"]: cleaned["headerValue"]}},
        }

    if auth_mode == "oauth2-shared":
        credentials = {"ClientId": cleaned["clientId"]}
        if cleaned.get("clientSecret"):
            credentials["ClientSecret"] = cleaned["clientSecret"]
        properties: dict[str, Any] = {
            **base,
            "authType": "OAuth2",
            "AuthorizationUrl": cleaned["authorizationUrl"],
            "TokenUrl": cleaned["tokenUrl"],
            "Credentials": credentials,
        }
        if cleaned.get("refreshUrl"):
            properties["RefreshUrl"] = cleaned["refreshUrl"]
        if cleaned.get("scopes"):
            # OAuth 2.0 scopes are space-separated on the wire; Foundry wants
            # them as a JSON array, one scope per string.
            properties["Scopes"] = cleaned["scopes"].split()
        return properties

    if auth_mode == "oauth2-user-delegated":
        if not provider:
            raise ConnectionValidationError(
                "This tool has no 'provider' set in API Center — Managed OAuth needs a known "
                "connector name (e.g. 'github', 'vercel') and this app uses the tool's provider "
                "for that. Set provider before connecting an oauth2-user-delegated tool."
            )
        return {
            **base,
            "authType": "OAuth2",
            "connectorName": provider,
            "Credentials": {},
        }

    if auth_mode == "managed-identity":
        properties = {**base, "authType": "ProjectManagedIdentity"}
        if cleaned.get("audience"):
            properties["audience"] = cleaned["audience"]
        return properties

    if auth_mode == "agent-identity":
        return {**base, "authType": "AgenticIdentityToken", "audience": cleaned["audience"]}

    raise ConnectionValidationError(f"Unknown auth mode '{auth_mode}'")


def create_or_update_tool_connection(
    tool_id: str,
    department: str,
    auth_mode: str,
    target: str,
    provider: str,
    fields: dict[str, Any],
    configured_by: str,
) -> str:
    """
    Creates (or replaces — Custom OAuth doesn't support update, so this is
    always a fresh PUT) the one Foundry connection backing this tool's
    admin-shared auth FOR THIS DEPARTMENT, then records the result in App
    Configuration. Returns the connection name other code references as
    project_connection_id (api_center_catalog.get_foundry_tool).
    """
    properties = build_connection_properties(auth_mode, target, provider, fields)
    connection_name = connection_name_for(tool_id, department)
    project_resource_id = _require_project_resource_id()

    url = (
        f"{_ARM_BASE}{project_resource_id}/connections/{connection_name}"
        f"?api-version={_ARM_CONNECTIONS_API_VERSION}"
    )
    body = {
        "name": connection_name,
        "type": "Microsoft.MachineLearningServices/workspaces/connections",
        "properties": properties,
    }

    response = _request_with_retry("PUT", url, headers=_headers(), json=body)
    if not response.ok:
        raise ConnectionProvisioningError(
            f"Failed to create/update connection '{connection_name}' for tool '{tool_id}' "
            f"(department '{department}'): {response.status_code} {response.text[:500]}"
        )

    _record_connection(tool_id, department, connection_name, auth_mode, configured_by)
    logger.info(
        "Tool connection '%s' created for tool=%s department=%s auth_mode=%s",
        connection_name, tool_id, department, auth_mode,
    )
    return connection_name


def _key(tool_id: str, department: str) -> str:
    # The department component is slugged the same way the connection name
    # is, so a department value containing "/" or other key-path
    # separators can never make this resolve to, or overwrite, a
    # different tool's or department's entry.
    return f"{_KEY_PREFIX}{tool_id}/{_slug(department)}"


def _record_connection(
    tool_id: str, department: str, connection_name: str, auth_mode: str, configured_by: str
) -> None:
    client = _get_client()
    item = {
        "connectionName": connection_name,
        "authMode": auth_mode,
        "department": department,
        "configuredBy": configured_by,
        "configuredAt": datetime.now(timezone.utc).isoformat(),
    }
    client.set_configuration_setting(
        ConfigurationSetting(key=_key(tool_id, department), value=json.dumps(item))
    )


def get_connection_info(tool_id: str, department: str) -> Optional[dict[str, Any]]:
    """
    {"connectionName", "authMode", "department", "configuredBy",
    "configuredAt"} for this (tool, department) pair, or None if nothing
    has been configured yet. authMode is recorded at configure-time so a
    caller can detect drift (an admin changed foundryauthmode in API
    Center after the connection was created) rather than silently handing
    back a connection for the wrong auth mode.
    """
    client = _get_client()
    try:
        setting = client.get_configuration_setting(key=_key(tool_id, department))
    except Exception:
        return None
    if setting is None:
        return None
    try:
        return json.loads(setting.value)
    except (TypeError, ValueError):
        return None


def list_connections_for_tool(tool_id: str, departments: list[str]) -> dict[str, Optional[dict[str, Any]]]:
    """{department: connection_info_or_None} for every department a tool is
    approved for — used by the admin tool-connections list page."""
    return {department: get_connection_info(tool_id, department) for department in departments}


def delete_connection_record(tool_id: str, department: str) -> None:
    """Removes the App Configuration bookkeeping entry only — does not
    delete the underlying ARM connection. Use connection_manager-style ARM
    DELETE directly against connection_name_for(tool_id, department) if the
    connection itself should also be removed."""
    client = _get_client()
    try:
        client.delete_configuration_setting(key=_key(tool_id, department))
    except Exception as exc:
        logger.warning("Could not delete connection record for tool=%s department=%s: %s", tool_id, department, exc)
