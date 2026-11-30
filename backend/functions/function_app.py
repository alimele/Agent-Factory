"""
This is the Azure Functions entrypoint for the Blueprint API.
"""

import json
import logging

import azure.functions as func
from pydantic import ValidationError

from api.blueprint.blueprint_generator import generate_core_blueprint, build_core_draft_model
from api.blueprint.blueprint_compiler import compile_blueprint, CatalogValidationError
from api.blueprint.blueprint_schema import BehaviorOptions
from api.blueprint.foundry_payload import to_foundry_agent_payload
from api.blueprint.foundry_service import TestAgentRequest, create_test_agent, run_test_query
from api.blueprint import template_registry
from api.policy.engine import evaluate
from api.policy.identity import build_context, TokenError
from api.policy.models import Stage
from api.blueprint.catalog_mvp import (
    mvp_catalog_snapshot,
    knowledge_sources_for_department,
    tools_for_department,
    DEPARTMENTS,
    AUDIENCES,
)
from api.blueprint.auth import get_requester, UnauthenticatedError
from api.policy.routes import bp as policy_bp
from api.admin.routes import bp as admin_bp
from api.agents.routes import bp as agents_bp
from api.blueprint import tool_connections
from api.blueprint import connection_manager
from api.blueprint import mcp_client
from api.blueprint import tool_discovery

app = func.FunctionApp()

app.register_functions(policy_bp)
app.register_functions(admin_bp)
app.register_functions(agents_bp)

def _json_response(body: dict, status_code: int = 200) -> func.HttpResponse:
    return func.HttpResponse(json.dumps(body), status_code=status_code, mimetype="application/json")


def _error_response(message: str, status_code: int) -> func.HttpResponse:
    return _json_response({"error": message}, status_code)


# ---------------------------------------------------------------------------
# Start page — agent-template catalog
# ---------------------------------------------------------------------------
@app.route(route="templates", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def list_agent_templates(req: func.HttpRequest) -> func.HttpResponse:
    """
    Public, department-filtered agent-template catalog for the Start page.
    Uses the same requester_departments gate as /blueprint/catalog/{department}
    and /blueprint/core below — a signed-in user only ever sees templates
    for departments they're approved for. A template only pre-fills the
    Stage 1 (Describe) fields; knowledge sources, tools, and audience are
    still chosen from the live catalog on Configure, exactly as if the user
    had typed the description by hand.
    """
    try:
        context = build_context(req)
    except TokenError as e:
        return _error_response(str(e), 401)

    try:
        templates = template_registry.list_templates(context.requester_departments)
    except Exception:
        logging.exception("Failed to load agent templates")
        return _error_response("Failed to load agent templates", 502)

    return _json_response({"templates": templates})


# ---------------------------------------------------------------------------
# Stage 1 — Describe page
# ---------------------------------------------------------------------------
@app.route(route="blueprint/core", methods=["POST"], auth_level=func.AuthLevel.ANONYMOUS)
def blueprint_core(req: func.HttpRequest) -> func.HttpResponse:
    try:
        requester = get_requester(req)
    except UnauthenticatedError as e:
        return _error_response(str(e), 401)

    try:
        body = req.get_json()
    except ValueError:
        return _error_response("Request body must be JSON", 400)

    description = (body or {}).get("description", "").strip()
    if not description:
        return _error_response("'description' is required", 400)

    try:
        requester_departments = build_context(req).requester_departments
    except TokenError:
        requester_departments = []

    if not requester_departments:
        return _error_response(
            "Your account isn't mapped to an approved department yet. "
            "Contact your administrator to get access before creating an agent.",
            403,
        )

    # Unconstrained on purpose: let the model classify the request honestly
    # against the full department list, then gate on the result below. A
    # pre-narrowed catalog can't ever disagree with the requester's own
    # department, which is exactly the bug this replaces.
    catalog = mvp_catalog_snapshot()

    try:
        core_draft = generate_core_blueprint(description, catalog)
    except Exception as e:
        logging.exception("Stage 1 generation failed")
        return _error_response(f"Blueprint generation failed: {e}", 502)

    if core_draft.department not in requester_departments:
        return _error_response(
            f"This request looks like it belongs to the '{core_draft.department}' department. "
            f"You're approved for: {', '.join(requester_departments)}. "
            "Rephrase your description so it matches an approved department, or contact your "
            "administrator for access.",
            403,
        )

    result = core_draft.model_dump()
    result["requestedBy"] = requester.email
    return _json_response(result)


# ---------------------------------------------------------------------------
# Stage 2 — Knowledge / Actions pages
# ---------------------------------------------------------------------------
@app.route(route="blueprint/catalog/{department}", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def blueprint_catalog(req: func.HttpRequest) -> func.HttpResponse:
    """
    Returns the knowledge sources and tools approved for the given
    department, for the Knowledge/Actions pages to render as pickable
    options. No model call — a pure catalog lookup.

    Gated to the requester's own department(s): build_context() reads their
    Entra groups via GROUP_DEPARTMENT_MAP (api/policy/identity.py), the
    same mapping the PRE_DEPLOY policy gate's check_department() already
    relies on. Browsing another department's catalog is a 403, not just a
    policy flag caught later at Submit — previously any authenticated user
    could GET any department's knowledge/tool catalog.
    """
    try:
        context = build_context(req)
    except TokenError as e:
        return _error_response(str(e), 401)

    department = req.route_params.get("department")
    if department not in DEPARTMENTS:
        return _error_response(f"Unknown department '{department}'", 404)

    if department not in context.requester_departments:
        return _error_response(
            f"You are not authorized to view the '{department}' catalog.", 403
        )

    knowledge = knowledge_sources_for_department(department)
    tools = tools_for_department(department)

    # One audience per department, named "<Department>-Team" and carrying
    # its real Entra group id (catalog_mvp.py::_build_audiences(), driven by
    # GROUP_DEPARTMENT_MAP) — only expose this department's own entry.
    own_audience_id = f"{department.replace(' ', '-')}-Team"

    # Only hand the frontend what it needs to render a picker — not the
    # internal Foundry-shape fragments (tool_resource/foundry_tool), which
    # stay server-side until compile time.
    return _json_response({
        "department": department,
        "knowledgeSources": [
            {"id": k, "displayName": v["display_name"]} for k, v in knowledge.items()
        ],
        "tools": [
            {
                "id": k,
                "displayName": v["display_name"],
                "description": v.get("description"),
                "capabilities": v.get("capabilities", []),
                "accessMode": v.get("access_mode", "read_write"),
                "risk": v.get("risk"),
                "requiresConnection": v.get("requires_connection", False),
                "kind": v.get("kind"),
                "authMode": v.get("auth_mode"),
                "transport": v.get("transport"),
                "provider": v.get("provider"),
            }
            for k, v in tools.items()
        ],
        "audiences": [{"id": k} for k in AUDIENCES.keys() if k == own_audience_id],
    })


# ---------------------------------------------------------------------------
# Stage 3 — Review page
# ---------------------------------------------------------------------------
@app.route(route="blueprint/compile", methods=["POST"], auth_level=func.AuthLevel.ANONYMOUS)
def blueprint_compile(req: func.HttpRequest) -> func.HttpResponse:
    """
    Body:
    {
      "coreDraft": { ...the Stage 1 response fields, echoed back... },
      "knowledgeSourceIds": ["..."],
      "toolIds": ["..."],
      "audienceIds": ["..."],
      "channels": ["Teams"],           # optional
      "behavior": { ... }              # optional — Behavior page's BehaviorOptions shape
    }

    No model call. Re-validates coreDraft against the catalog (don't trust
    whatever the client echoes back between pages) and validates every
    picked id, then returns both the governance blueprint and the
    Foundry-ready agent-creation payload. `behavior` is included so the
    returned foundryPayload.instructions is the *same* text
    /blueprint/create-test-agent would actually send to Foundry, not a
    simplified stand-in — see api/blueprint/instructions.py.
    """
    try:
        requester = get_requester(req)
    except UnauthenticatedError as e:
        return _error_response(str(e), 401)

    try:
        body = req.get_json()
    except ValueError:
        return _error_response("Request body must be JSON", 400)

    body = body or {}
    core_draft_raw = body.get("coreDraft")
    if not core_draft_raw:
        return _error_response("'coreDraft' is required", 400)

    catalog = mvp_catalog_snapshot()
    CoreDraftModel = build_core_draft_model(catalog)

    # Re-validate the core fields server-side — this is what stops a client
    # that tampered with department/modelPolicy/etc. between the Describe
    # and Review pages from ever reaching compile_blueprint.
    try:
        core_draft = CoreDraftModel(**core_draft_raw)
    except ValidationError as e:
        return _error_response(f"coreDraft failed validation: {e}", 400)

    try:
        requester_departments = build_context(req).requester_departments
    except TokenError:
        requester_departments = []
    if core_draft.department not in requester_departments:
        return _error_response(
            f"You are not authorized to compile a blueprint for the '{core_draft.department}' department.",
            403,
        )

    tool_selections = body.get("toolSelections", [])
    if not isinstance(tool_selections, list):
        return _error_response("'toolSelections' must be an array of {serverId, operations}", 400)

    try:
        blueprint = compile_blueprint(
            core_draft=core_draft,
            knowledge_source_ids=body.get("knowledgeSourceIds", []),
            tool_selections=tool_selections,
            audience_ids=body.get("audienceIds", []),
            requester_email=requester.email,
            channels=body.get("channels"),
        )
    except CatalogValidationError as e:
        return _error_response(str(e), 400)

    tool_connections = body.get("toolConnections") or {}
    if not isinstance(tool_connections, dict):
        return _error_response("'toolConnections' must be an object", 400)

    behavior_raw = body.get("behavior") or {}
    if not isinstance(behavior_raw, dict):
        return _error_response("'behavior' must be a JSON object", 400)
    try:
        behavior = BehaviorOptions(**behavior_raw)
    except ValidationError as e:
        return _error_response(f"'behavior' failed validation: {e}", 400)

    foundry_payload = to_foundry_agent_payload(blueprint, behavior, tool_connections)

    return _json_response({
        "blueprint": blueprint.model_dump(),
        "foundryPayload": foundry_payload,
    })

# ---------------------------------------------------------------------------
# Phase 4 — Create a real, unpublished Foundry development/test agent
# ---------------------------------------------------------------------------
def _validated_blueprint_for_foundry(body: dict, requester_email: str):
    """Rebuild the blueprint from catalog IDs; never trust a frontend payload."""
    core_draft_raw = body.get("coreDraft")
    if not isinstance(core_draft_raw, dict):
        raise ValueError("'coreDraft' is required and must be an object")

    catalog = mvp_catalog_snapshot()
    CoreDraftModel = build_core_draft_model(catalog)
    try:
        core_draft = CoreDraftModel(**core_draft_raw)
    except ValidationError as exc:
        raise ValueError(f"coreDraft failed validation: {exc}") from exc

    tool_selections = body.get("toolSelections", [])
    if not isinstance(tool_selections, list):
        raise ValueError("'toolSelections' must be an array of {serverId, operations}")

    try:
        return compile_blueprint(
            core_draft=core_draft,
            knowledge_source_ids=body.get("knowledgeSourceIds", []),
            tool_selections=tool_selections,
            audience_ids=body.get("audienceIds", []),
            requester_email=requester_email,
            channels=body.get("channels"),
        )
    except CatalogValidationError as exc:
        raise ValueError(str(exc)) from exc


@app.route(route="blueprint/create-test-agent", methods=["POST"], auth_level=func.AuthLevel.ANONYMOUS)
def blueprint_create_test_agent(req: func.HttpRequest) -> func.HttpResponse:
    """Revalidate selections and pre-deploy policy, then create an unpublished test version."""
    try:
        requester = get_requester(req)
    except UnauthenticatedError as exc:
        return _error_response(str(exc), 401)

    try:
        body = req.get_json()
    except ValueError:
        return _error_response("Request body must be JSON", 400)
    if not isinstance(body, dict):
        return _error_response("Request body must be a JSON object", 400)

    try:
        blueprint = _validated_blueprint_for_foundry(body, requester.email)
        behavior_raw = body.get("behavior") or {}
        if not isinstance(behavior_raw, dict):
            return _error_response("'behavior' must be a JSON object", 400)
        behavior = BehaviorOptions(**behavior_raw)
    except (ValueError, ValidationError) as exc:
        return _error_response(str(exc), 400)

    try:
        context = build_context(req)
    except TokenError as exc:
        return _error_response(str(exc), 401)

    try:
        policy_result = evaluate(blueprint.model_dump(), context, Stage.PRE_DEPLOY)
    except Exception as exc:
        logging.exception("Pre-deploy policy evaluation failed before Foundry creation")
        return _error_response("Pre-deploy policy evaluation failed; no Foundry agent was created", 502)
    
    tool_connections = body.get("toolConnections") or {}
    if not isinstance(tool_connections, dict):
        return _error_response("'toolConnections' must be an object", 400)

    policy_json = policy_result.model_dump(mode="json")
    if policy_result.overall_status.value == "fail":
        return _json_response({
            "error": "The pre-deploy policy gate blocked Foundry creation.",
            "policyEvaluation": policy_json,
        }, 403)

    try:
        agent = create_test_agent(blueprint, behavior, tool_connections)
    except Exception:
        logging.exception("Foundry development agent creation failed")
        return _error_response(
            "Foundry could not create the development agent. Check Function App logs, model deployment names, project permissions, and tool definitions.",
            502,
        )

    return _json_response({"agent": agent, "policyEvaluation": policy_json}, 201)


@app.route(route="blueprint/test-agent", methods=["POST"], auth_level=func.AuthLevel.ANONYMOUS)
def blueprint_test_agent(req: func.HttpRequest) -> func.HttpResponse:
    """Run a prompt only against a development agent owned by the signed-in requester."""
    try:
        requester = get_requester(req)
    except UnauthenticatedError as exc:
        return _error_response(str(exc), 401)

    try:
        body = req.get_json()
    except ValueError:
        return _error_response("Request body must be JSON", 400)
    if not isinstance(body, dict):
        return _error_response("Request body must be a JSON object", 400)
    try:
        test_request = TestAgentRequest(**body)
    except ValidationError as exc:
        return _error_response(f"Test request failed validation: {exc}", 400)

    try:
        result = run_test_query(test_request, requester.email)
    except PermissionError as exc:
        return _error_response(str(exc), 403)
    except ValueError as exc:
        return _error_response(str(exc), 400)
    except Exception:
        logging.exception("Foundry test query failed")
        return _error_response("The Foundry test query failed. Check Function App logs and the agent's connected tools.", 502)
    return _json_response(result)


@app.route(
    route="blueprint/tools",
    methods=["GET"],
    auth_level=func.AuthLevel.ANONYMOUS,
)
def discover_project_tools(req: func.HttpRequest) -> func.HttpResponse:
    """
    Project-wide diagnostic: discovers MCP operations across every
    RemoteTool connection currently on the Foundry project, regardless of
    department/catalog. Not used by the Tools page — the Configure page's
    per-tool, department-scoped discovery is
    GET /blueprint/catalog/{department}/tools/{toolId}/operations
    (tool_discovery.py), which only exposes operations for tools actually
    approved for the requester's department. Kept here for admins
    troubleshooting a connection end-to-end. Requires an authenticated
    CREDO user.
    """

    try:
        get_requester(req)
    except UnauthenticatedError as exc:
        return _error_response(str(exc), 401)

    try:
        connections = connection_manager.list_project_connections()
    except connection_manager.ConnectionPermissionError as exc:
        return _error_response(str(exc), 403)
    except connection_manager.ConnectionProvisioningError:
        logging.exception("Could not list Foundry project connections")
        return _error_response("Could not retrieve Foundry project connections", 502)

    discovered_servers = []
    errors = []

    for connection in connections:
        if (connection.get("category") or "").lower() != "remotetool":
            continue

        server = {
            "connectionId": connection.get("name"),
            "serverUrl": connection.get("target"),
            "authType": connection.get("authType"),
            "operations": [],
            "status": "pending",
        }

        server_url = connection.get("target")

        if not server_url:
            server["status"] = "missing_endpoint"
            errors.append({
                "connectionId": connection.get("name"),
                "error": "Connection has no target URL",
            })
            discovered_servers.append(server)
            continue

        try:
            operations = mcp_client.discover_tools(server_url)
            server["operations"] = operations
            server["status"] = "discovered"

        except PermissionError as exc:
            server["status"] = "authentication_required"
            errors.append({
                "connectionId": connection.get("name"),
                "error": str(exc),
            })

        except mcp_client.MCPDiscoveryError as exc:
            server["status"] = "discovery_failed"
            errors.append({
                "connectionId": connection.get("name"),
                "error": str(exc),
            })

        except Exception:
            logging.exception(
                "MCP discovery failed for connection %s",
                connection.get("name"),
            )
            server["status"] = "discovery_failed"
            errors.append({
                "connectionId": connection.get("name"),
                "error": "Unexpected MCP discovery error",
            })

        discovered_servers.append(server)

    return _json_response({
        "servers": discovered_servers,
        "serverCount": len(discovered_servers),
        "operationCount": sum(
            len(server["operations"]) for server in discovered_servers
        ),
        "errors": errors,
    })


@app.route(route="blueprint/tools/{toolId}/schema", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def tool_connection_schema(req: func.HttpRequest) -> func.HttpResponse:
    try:
        get_requester(req)
    except UnauthenticatedError as e:
        return _error_response(str(e), 401)

    tool_id = req.route_params.get("toolId")
    try:
        requester_departments = build_context(req).requester_departments
    except TokenError:
        requester_departments = []
    # Same gate as /blueprint/catalog/{department} — don't leak a schema
    # for a tool the user wouldn't even see in their own department's list.
    if not any(tool_id in tools_for_department(d) for d in requester_departments):
        return _error_response(f"You are not authorized to configure '{tool_id}'.", 403)

    try:
        schema = tool_connections.get_connection_schema(tool_id)
    except tool_connections.SchemaValidationError as e:
        return _error_response(str(e), 502)
    except ValueError as e:
        return _error_response(str(e), 404)
    return _json_response({"toolId": tool_id, "fields": schema})


@app.route(route="blueprint/tools/{toolId}/connect", methods=["POST"], auth_level=func.AuthLevel.ANONYMOUS)
def tool_connect(req: func.HttpRequest) -> func.HttpResponse:
    try:
        requester = get_requester(req)
    except UnauthenticatedError as e:
        return _error_response(str(e), 401)

    tool_id = req.route_params.get("toolId")
    try:
        requester_departments = build_context(req).requester_departments
    except TokenError:
        requester_departments = []
    if not any(tool_id in tools_for_department(d) for d in requester_departments):
        return _error_response(f"You are not authorized to configure '{tool_id}'.", 403)

    try:
        body = req.get_json()
    except ValueError:
        return _error_response("Request body must be JSON", 400)
    values = (body or {}).get("values", {})

    try:
        result = tool_connections.create_tool_connection(tool_id, requester.email, values)
    except tool_connections.SchemaValidationError as e:
        return _error_response(str(e), 400)
    except connection_manager.ConnectionPermissionError as e:
        return _error_response(str(e), 403)
    except connection_manager.ConnectionProvisioningError as e:
        logging.exception("Tool connection provisioning failed")
        return _error_response(str(e), 502)
    # result = {"connectionId", "operations", "discoveryStatus"} — operations
    # comes from a live tools/list call made with the values just submitted
    # (tool_connections.discover_with_values), so the Tools page can offer
    # individual operations to select immediately, in the same round trip
    # that establishes the connection.
    return _json_response({"toolId": tool_id, **result}, 201)


@app.route(
    route="blueprint/catalog/{department}/tools/{toolId}/operations",
    methods=["GET"],
    auth_level=func.AuthLevel.ANONYMOUS,
)
def tool_operations(req: func.HttpRequest) -> func.HttpResponse:
    """
    Individual MCP operations for one approved tool, grouped under that
    tool/server (the Tools page groups servers itself; this just answers
    "what can I pick on this one server"). Same department-authorization
    gate as /blueprint/catalog/{department} and the schema/connect routes.

    For a shared-auth server this discovers live right away. For an
    individually-authenticated server it returns status="needs_connection"
    — the frontend should open the same connect form
    (/blueprint/tools/{toolId}/schema + /connect) it already uses, whose
    POST /connect response carries the discovered operations on success.
    """
    try:
        get_requester(req)
    except UnauthenticatedError as e:
        return _error_response(str(e), 401)

    department = req.route_params.get("department")
    tool_id = req.route_params.get("toolId")
    if department not in DEPARTMENTS:
        return _error_response(f"Unknown department '{department}'", 404)

    try:
        requester_departments = build_context(req).requester_departments
    except TokenError:
        requester_departments = []
    if department not in requester_departments:
        return _error_response(f"You are not authorized to view the '{department}' catalog.", 403)

    department_tools = tools_for_department(department)
    if tool_id not in department_tools:
        return _error_response(f"'{tool_id}' is not an approved tool for '{department}'.", 404)

    result = tool_discovery.discover_operations(tool_id)
    return _json_response({"toolId": tool_id, **result})