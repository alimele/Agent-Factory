"""
Admin-only HTTP surface for managing the catalogs a non-technical catalog
admin owns directly:

- Knowledge sources: registering one provisions a Foundry project
  connection (see connection_manager.py).
- Agent templates: the pre-built, department-aligned starting points shown
  on the Start page (see template_registry.py). Same "admin registers it,
  the catalog updates with no code deploy" shape as knowledge sources —
  deliberately NOT a Python seed script or a hardcoded dict, so adding a
  new department's template is a form submission, not a deploy.

Both are deliberately separate from anything a regular department user can
reach — see is_admin()/ADMIN_GROUP_IDS in api/policy/identity.py.
"""
import json
import logging

import azure.functions as func
from pydantic import BaseModel, Field, ValidationError

from api.blueprint import (
    api_center_catalog,
    connection_manager,
    template_registry,
    tool_connection_admin,
    tool_connection_requests,
    tool_discovery,
)
from api.blueprint.catalog_mvp import (
    AGENT_TYPES,
    DATA_CLASSIFICATIONS,
    DEPARTMENTS,
    MODEL_POLICIES,
    PATTERNS,
)
from api.blueprint.knowledge_registry import (
    audit_connection_assignments,
    list_all_knowledge_sources,
    register_knowledge_source,
)
from api.policy.identity import TokenError, build_context, is_admin

logger = logging.getLogger(__name__)

bp = func.Blueprint()


class RegisterKnowledgeSourceRequest(BaseModel):
    sourceId: str = Field(min_length=1, max_length=100)
    displayName: str = Field(min_length=1, max_length=200)
    departments: list[str] = Field(min_length=1)
    dataClassification: str
    searchServiceEndpoint: str = Field(min_length=1)
    knowledgeBaseName: str = Field(min_length=1)
    agentFactoryReady: bool = True

    class Config:
        extra = "forbid"


class PromoteToolRequest(BaseModel):
    department: str = Field(min_length=1)

    class Config:
        extra = "forbid"


class RegisterAgentTemplateRequest(BaseModel):
    templateId: str = Field(min_length=1, max_length=100)
    displayName: str = Field(min_length=1, max_length=200)
    department: str
    agentType: str
    pattern: str
    purpose: str = Field(min_length=1, max_length=1000)
    modelPolicy: str
    dataClassification: str
    humanApproval: bool
    externalSharing: bool = False
    icon: str = Field(default="", max_length=6)
    description: str = Field(default="", max_length=200)

    class Config:
        extra = "forbid"


def _json_response(body: dict, status_code: int = 200) -> func.HttpResponse:
    return func.HttpResponse(json.dumps(body), status_code=status_code, mimetype="application/json")


def _error_response(message: str, status_code: int) -> func.HttpResponse:
    return _json_response({"error": message}, status_code)


def _require_admin(req: func.HttpRequest):
    """Returns the built EvalContext, or an HttpResponse error. Callers check
    `isinstance(result, func.HttpResponse)`."""
    try:
        context = build_context(req)
    except TokenError as exc:
        return _error_response(str(exc), 401)
    if not is_admin(context.requester_groups):
        return _error_response(
            "This operation requires catalog-admin access. Contact your platform administrator.",
            403,
        )
    return context


@bp.route(route="catalog-admin/me", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def admin_me_route(req: func.HttpRequest) -> func.HttpResponse:
    """
    Tells the frontend whether the signed-in user should see admin UI at
    all. Deliberately does NOT 403 a non-admin — it's a status check, not a
    gated operation; every other route in this file still enforces
    is_admin() independently, so this endpoint being permissive teaches a
    caller nothing they couldn't already infer by being signed in.
    """
    try:
        context = build_context(req)
    except TokenError as exc:
        return _error_response(str(exc), 401)
    return _json_response({"isAdmin": is_admin(context.requester_groups)})


# ---------------------------------------------------------------------------
# Knowledge sources
# ---------------------------------------------------------------------------

@bp.route(route="catalog-admin/knowledge-sources", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def list_knowledge_sources_route(req: func.HttpRequest) -> func.HttpResponse:
    """
    The full catalog, unfiltered by department, for the admin UI's list
    view. Deliberately cheap — reads only App Configuration, no live ARM
    calls — so it's safe to load whenever the admin page opens. Connection
    health (whether each entry's connection actually matches) is a
    separate, explicit action: see audit_knowledge_sources_route.
    """
    guard = _require_admin(req)
    if isinstance(guard, func.HttpResponse):
        return guard

    sources = list_all_knowledge_sources()
    items = [
        {
            "sourceId": source_id,
            "displayName": item.get("displayName", source_id),
            "departments": item.get("department", []),
            "dataClassification": item.get("dataClassification", "Internal"),
            "searchServiceEndpoint": item.get("searchServiceEndpoint"),
            "knowledgeBaseName": item.get("knowledgeBaseName"),
            "connectionName": item.get("projectConnectionName"),
            "agentFactoryReady": item.get("agentFactoryReady", False),
        }
        for source_id, item in sorted(sources.items())
    ]
    return _json_response({"knowledgeSources": items})


@bp.route(route="catalog-admin/knowledge-sources", methods=["POST"], auth_level=func.AuthLevel.ANONYMOUS)
def register_knowledge_source_route(req: func.HttpRequest) -> func.HttpResponse:
    """
    Body: see RegisterKnowledgeSourceRequest. Creates or updates a
    knowledge-source catalog entry AND the Foundry project connection
    behind it — the connection is provisioned first, and only on success is
    the App Configuration entry written. There is no field for
    projectConnectionName: it is always derived from sourceId.
    """
    guard = _require_admin(req)
    if isinstance(guard, func.HttpResponse):
        return guard

    try:
        body = req.get_json()
    except ValueError:
        return _error_response("Request body must be JSON", 400)

    try:
        payload = RegisterKnowledgeSourceRequest(**(body or {}))
    except ValidationError as exc:
        return _error_response(f"Request failed validation: {exc}", 400)

    unknown_departments = [d for d in payload.departments if d not in DEPARTMENTS]
    if unknown_departments:
        return _error_response(f"Unknown department(s): {unknown_departments}", 400)

    try:
        result = register_knowledge_source(
            source_id=payload.sourceId,
            display_name=payload.displayName,
            departments=payload.departments,
            data_classification=payload.dataClassification,
            search_service_endpoint=payload.searchServiceEndpoint,
            knowledge_base_name=payload.knowledgeBaseName,
            agent_factory_ready=payload.agentFactoryReady,
        )
    except connection_manager.ConnectionPermissionError as exc:
        return _error_response(
            f"Could not provision the Foundry project connection: {exc}", 403
        )
    except connection_manager.ConnectionProvisioningError as exc:
        logger.exception("Connection provisioning failed for source_id=%s", payload.sourceId)
        return _error_response(f"Could not provision the Foundry project connection: {exc}", 502)
    except ValueError as exc:
        return _error_response(str(exc), 400)

    return _json_response(result, 201)


@bp.route(route="catalog-admin/knowledge-sources/audit", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def audit_knowledge_sources_route(req: func.HttpRequest) -> func.HttpResponse:
    """
    Cross-checks every registered knowledge source against the live Foundry
    connections. Makes a live ARM call per entry, so this is an explicit,
    admin-triggered action in the UI rather than something loaded
    automatically — see list_knowledge_sources_route for the cheap list.
    """
    guard = _require_admin(req)
    if isinstance(guard, func.HttpResponse):
        return guard

    try:
        findings = audit_connection_assignments()
    except connection_manager.ConnectionPermissionError as exc:
        return _error_response(f"Could not read Foundry connections: {exc}", 403)
    except connection_manager.ConnectionProvisioningError as exc:
        logger.exception("Audit failed")
        return _error_response(f"Could not read Foundry connections: {exc}", 502)

    return _json_response({"findings": findings, "clean": len(findings) == 0})


# ---------------------------------------------------------------------------
# Bulk-imported MCP tools (Foundry registry -> API Center)
# ---------------------------------------------------------------------------

# Heuristic only: MCP's `tools/list` doesn't carry a reliable read/write
# signal across arbitrary servers, so an operation name starting with one of
# these is treated as read-only; anything else (and an empty operation
# list) defaults to read_write — fail-safe, matching
# api_center_catalog.normalize_access_mode's default.
_READ_ONLY_NAME_PREFIXES = (
    "get_", "list_", "search_", "read_", "describe_", "fetch_", "query_", "lookup_",
)


def _infer_access_mode(operations: list[dict]) -> str:
    if not operations:
        return "read_write"
    if all(str(op.get("name", "")).lower().startswith(_READ_ONLY_NAME_PREFIXES) for op in operations):
        return "read_only"
    return "read_write"


def _aggregate_risk(operations: list[dict]) -> str:
    """The server's overall risk once reviewed: the highest severity among
    its discovered operations (api_center_catalog.normalize_risk already
    guarantees each one is low/medium/high/critical). No operations at all
    is treated the same as "unclassified" — high, not low."""
    order = ["low", "medium", "high", "critical"]
    if not operations:
        return "high"
    levels = [api_center_catalog.normalize_risk(op.get("risk")) for op in operations]
    return max(levels, key=order.index)


@bp.route(route="catalog-admin/tools/{toolId}/promote", methods=["POST"], auth_level=func.AuthLevel.ANONYMOUS)
def promote_tool_route(req: func.HttpRequest) -> func.HttpResponse:
    """
    Flips one of the 99 bulk-imported API Center MCP servers to
    agentfactoryready=True once a catalog admin has reviewed it. Those
    servers have no admin-curated toolaccessmode or risk — both are seeded
    placeholders by the loader (see api_center_catalog.py's module
    docstring) — so this route derives real values itself from a live
    tools/list discovery call (tool_discovery.discover_operations) rather
    than trusting the seeded ones, and only writes agentfactoryready=True
    once that discovery actually succeeds. department is required so a tool
    is never approved into "no department", which would make it invisible
    to tools_for_department's gate regardless of readiness.
    """
    guard = _require_admin(req)
    if isinstance(guard, func.HttpResponse):
        return guard

    tool_id = req.route_params.get("toolId")

    try:
        body = req.get_json()
    except ValueError:
        return _error_response("Request body must be JSON", 400)

    try:
        payload = PromoteToolRequest(**(body or {}))
    except ValidationError as exc:
        return _error_response(f"Request failed validation: {exc}", 400)

    if payload.department not in DEPARTMENTS:
        return _error_response(f"Unknown department '{payload.department}'", 400)

    try:
        discovery = tool_discovery.discover_operations(tool_id)
    except ValueError as exc:
        return _error_response(str(exc), 404)

    if discovery["status"] != "discovered":
        return _error_response(
            f"Cannot approve '{tool_id}': live operation discovery did not succeed "
            f"(status={discovery['status']}). Resolve connectivity/auth before approving.",
            409,
        )

    operations = discovery["operations"]
    access_mode = _infer_access_mode(operations)
    risk = _aggregate_risk(operations)

    try:
        api_center_catalog.update_api_custom_properties(
            tool_id,
            {
                "department": [payload.department],
                "toolaccessmode": access_mode,
                "risk": risk,
                "agentfactoryready": True,
            },
        )
    except ValueError as exc:
        return _error_response(str(exc), 404)

    return _json_response({
        "toolId": tool_id,
        "department": payload.department,
        "accessMode": access_mode,
        "risk": risk,
        "agentFactoryReady": True,
        "operationCount": len(operations),
    })


@bp.route(route="catalog-admin/tools", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def list_tools_route(req: func.HttpRequest) -> func.HttpResponse:
    """Every API Center tool, for the admin Tool connections page — see
    api_center_catalog.list_all_tools()."""
    guard = _require_admin(req)
    if isinstance(guard, func.HttpResponse):
        return guard
    tools = [
        {
            "id": t["id"],
            "displayName": t["display_name"],
            "authMode": t["auth_mode"],
            "provider": t["provider"],
            "department": t["department"],
            "agentFactoryReady": t["agent_factory_ready"],
            # {department: {configured, connectionName, requested, requestedBy, requestedAt}}
            "connections": t["connections"],
        }
        for t in api_center_catalog.list_all_tools()
    ]
    return _json_response({"tools": tools})


@bp.route(route="catalog-admin/tool-requests", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def list_tool_requests_route(req: func.HttpRequest) -> func.HttpResponse:
    """Pending (default) or all tool connection requests, newest first —
    the admin page's ticket queue. ?status=pending|fulfilled, omit for all."""
    guard = _require_admin(req)
    if isinstance(guard, func.HttpResponse):
        return guard
    status = req.params.get("status")
    requests = tool_connection_requests.list_requests(status=status)
    return _json_response({"requests": requests})


@bp.route(route="catalog-admin/tools/{toolId}/connection-fields", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def tool_connection_fields_route(req: func.HttpRequest) -> func.HttpResponse:
    """
    What the admin popup should show for this specific tool: its auth mode,
    the fixed field list for that mode (tool_connection_admin.CONNECTION_FIELDS
    — the same list for every tool sharing a mode, never admin-declared per
    tool), and whether a connection already exists for the requested
    department (?department=...; required since connections are scoped per
    (tool, department) — see tool_connection_admin.py's module docstring).
    """
    guard = _require_admin(req)
    if isinstance(guard, func.HttpResponse):
        return guard

    tool_id = req.route_params.get("toolId")
    department = req.params.get("department")
    if not department:
        return _error_response("Query parameter 'department' is required", 400)
    if department not in DEPARTMENTS:
        return _error_response(f"Unknown department '{department}'", 400)

    try:
        auth_mode = api_center_catalog.auth_mode_for(tool_id)
    except ValueError as exc:
        return _error_response(str(exc), 404)

    existing = tool_connection_admin.get_connection_info(tool_id, department)
    return _json_response({
        "toolId": tool_id,
        "department": department,
        "authMode": auth_mode,
        "fields": tool_connection_admin.CONNECTION_FIELDS.get(auth_mode, []),
        "existingConnection": existing,
    })


@bp.route(route="catalog-admin/tools/{toolId}/connection", methods=["POST"], auth_level=func.AuthLevel.ANONYMOUS)
def create_tool_connection_route(req: func.HttpRequest) -> func.HttpResponse:
    """
    Creates (or replaces) the one Foundry connection behind this tool's
    admin-shared auth, FOR ONE DEPARTMENT (body.department — a tool
    approved for several departments needs one of these per department;
    see tool_connection_admin.py's module docstring for why). Covers
    oauth2-user-delegated too (Managed OAuth): that mode takes no fields,
    but it's still an admin-created connection.

    On success, also marks any pending connection request for this
    (tool, department) as fulfilled — the ticket a non-admin filed from
    Configure is what likely brought the admin here in the first place.
    """
    guard = _require_admin(req)
    if isinstance(guard, func.HttpResponse):
        return guard

    tool_id = req.route_params.get("toolId")
    try:
        body = req.get_json()
    except ValueError:
        return _error_response("Request body must be JSON", 400)

    department = (body or {}).pop("department", None) if isinstance(body, dict) else None
    if not department:
        return _error_response("'department' is required in the request body", 400)
    if department not in DEPARTMENTS:
        return _error_response(f"Unknown department '{department}'", 400)

    try:
        auth_mode = api_center_catalog.auth_mode_for(tool_id)
        api = api_center_catalog.get_api_asset(tool_id)
    except ValueError as exc:
        return _error_response(str(exc), 404)

    props = api_center_catalog._custom_props(api)
    provider = props.get("provider") or ""
    tool_departments = props.get("department") or []
    if isinstance(tool_departments, str):
        tool_departments = [tool_departments] if tool_departments else []
    if department not in tool_departments:
        return _error_response(
            f"'{tool_id}' is not approved for department '{department}' — connecting it there "
            "would never actually be reachable by that department's agents.",
            400,
        )

    try:
        target = api_center_catalog._runtime_uri(api_center_catalog._get_client(), tool_id)
    except Exception as exc:
        return _error_response(f"Could not resolve this tool's server endpoint: {exc}", 502)

    try:
        connection_name = tool_connection_admin.create_or_update_tool_connection(
            tool_id=tool_id,
            department=department,
            auth_mode=auth_mode,
            target=target,
            provider=provider,
            fields=body or {},
            configured_by=guard.requester_id,
        )
    except tool_connection_admin.ConnectionValidationError as exc:
        return _error_response(str(exc), 400)
    except connection_manager.ConnectionPermissionError as exc:
        return _error_response(str(exc), 403)
    except connection_manager.ConnectionProvisioningError as exc:
        return _error_response(str(exc), 502)

    api_center_catalog.invalidate_tool_connection_cache()
    tool_connection_requests.mark_fulfilled(tool_id, department)

    return _json_response({
        "toolId": tool_id,
        "department": department,
        "authMode": auth_mode,
        "connectionName": connection_name,
    })


# ---------------------------------------------------------------------------
# Agent templates
# ---------------------------------------------------------------------------

@bp.route(route="catalog-admin/agent-templates", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def list_agent_templates_route(req: func.HttpRequest) -> func.HttpResponse:
    """Unfiltered (every department) list, for the admin UI's list view."""
    guard = _require_admin(req)
    if isinstance(guard, func.HttpResponse):
        return guard

    templates = template_registry.list_all_templates()
    items = [{"id": template_id, **item} for template_id, item in sorted(templates.items())]
    return _json_response({"templates": items})


@bp.route(route="catalog-admin/agent-templates", methods=["POST"], auth_level=func.AuthLevel.ANONYMOUS)
def register_agent_template_route(req: func.HttpRequest) -> func.HttpResponse:
    """
    Body: see RegisterAgentTemplateRequest. Re-running this for an existing
    templateId updates it in place (App Configuration set is an upsert) —
    the same "re-register to edit" pattern as knowledge sources.
    """
    guard = _require_admin(req)
    if isinstance(guard, func.HttpResponse):
        return guard

    try:
        body = req.get_json()
    except ValueError:
        return _error_response("Request body must be JSON", 400)

    try:
        payload = RegisterAgentTemplateRequest(**(body or {}))
    except ValidationError as exc:
        return _error_response(f"Request failed validation: {exc}", 400)

    if payload.department not in DEPARTMENTS:
        return _error_response(f"Unknown department '{payload.department}'", 400)
    if payload.agentType not in AGENT_TYPES:
        return _error_response(f"Unknown agent type '{payload.agentType}'", 400)
    if payload.pattern not in PATTERNS:
        return _error_response(f"Unknown pattern '{payload.pattern}'", 400)
    if payload.modelPolicy not in MODEL_POLICIES:
        return _error_response(f"Unknown model policy '{payload.modelPolicy}'", 400)
    if payload.dataClassification not in DATA_CLASSIFICATIONS:
        return _error_response(f"Unknown data classification '{payload.dataClassification}'", 400)

    result = template_registry.register_agent_template(
        template_id=payload.templateId,
        display_name=payload.displayName,
        department=payload.department,
        agent_type=payload.agentType,
        pattern=payload.pattern,
        purpose=payload.purpose,
        model_policy=payload.modelPolicy,
        data_classification=payload.dataClassification,
        human_approval=payload.humanApproval,
        external_sharing=payload.externalSharing,
        icon=payload.icon,
        description=payload.description,
    )
    return _json_response(result, 201)


@bp.route(route="catalog-admin/agent-templates/{id}", methods=["DELETE"], auth_level=func.AuthLevel.ANONYMOUS)
def delete_agent_template_route(req: func.HttpRequest) -> func.HttpResponse:
    guard = _require_admin(req)
    if isinstance(guard, func.HttpResponse):
        return guard

    template_id = req.route_params.get("id")
    template_registry.delete_agent_template(template_id)
    return _json_response({"deleted": template_id})
