import { IPublicClientApplication } from "@azure/msal-browser";
import { apiRequest } from "./authConfig";

// Reuses the VITE_API_URL already set in frontend/.env.local (your Function
// App's base URL, no path suffix) and appends /api here, rather than
// requiring a second, differently-shaped env var.
const API_BASE = `${import.meta.env.VITE_API_URL}/api`;

async function getAccessToken(msalInstance: IPublicClientApplication): Promise<string> {
  const account = msalInstance.getActiveAccount() ?? msalInstance.getAllAccounts()[0];
  if (!account) throw new Error("No signed-in account — user must log in first.");

  try {
    const result = await msalInstance.acquireTokenSilent({ ...apiRequest, account });
    return result.accessToken;
  } catch {
    // Silent acquisition can fail (expired session, needs interaction) —
    // fall back to a popup rather than silently failing the request.
    const result = await msalInstance.acquireTokenPopup(apiRequest);
    return result.accessToken;
  }
}

async function callApi<T>(
  msalInstance: IPublicClientApplication,
  path: string,
  options: RequestInit = {}
): Promise<T> {
  const token = await getAccessToken(msalInstance);

  const res = await fetch(`${API_BASE}${path}`, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${token}`,
      ...options.headers,
    },
  });

  if (!res.ok) {
    const bodyText = await res.text();
    let message = bodyText;
    try {
      const parsed = JSON.parse(bodyText);
      if (parsed && typeof parsed.error === "string") message = parsed.error;
    } catch {
      // not JSON — fall back to the raw response text
    }
    throw new Error(message);
  }
  return res.json() as Promise<T>;
}

// ---- Types mirroring the backend's responses ----

export interface CoreBlueprintDraft {
  name: string;
  department: string;
  agentType: string;
  pattern: string;
  purpose: string;
  modelPolicy: string;
  dataClassification: string;
  humanApproval: boolean;
  externalSharing: boolean;
  requestedBy?: string;
}

export interface CatalogItem {
  id: string;
  displayName: string;
  description?: string;
  capabilities?: string[];
  accessMode?: string;
  kind?: string;
  risk?: string;
  // True when this tool needs an admin-created Foundry connection that
  // doesn't exist yet FOR THIS DEPARTMENT. Never means "you should
  // connect it" — only an admin can; see connectionRequested below for
  // what a regular user can actually do about it.
  requiresConnection?: boolean;
  // True once someone has already filed a request for an admin to connect
  // this tool for this department — lets the UI say "requested" instead
  // of showing the request button again.
  connectionRequested?: boolean;
  authMode?: string;
  transport?: string;
  provider?: string;
}

// ---- Per-operation MCP tool discovery/selection ----

export interface ToolOperation {
  name: string;
  description: string;
  inputSchema: Record<string, unknown>;
  risk?: string;
}

// "needs_connection" no longer occurs: every auth mode is an admin-created
// Foundry connection (see backend tool_connection_admin.py), never
// something the signed-in user connects themselves.
export type ToolDiscoveryStatus = "discovered" | "discovery_failed" | "not_configured";

export interface ToolOperationsResponse {
  toolId: string;
  status: ToolDiscoveryStatus;
  operations: ToolOperation[];
  error?: string;
}

// ---- Admin: connecting a tool's shared Foundry connection ----
// One-time, admin-only setup per tool — see tool_connection_admin.py.
// Never shown to a regular end user.

export interface ToolConnectionField {
  key: string;
  label: string;
  type: "string" | "number" | "secret";
  required?: boolean;
  default?: string | number;
}

export interface ToolConnectionFieldsResponse {
  toolId: string;
  department: string;
  authMode: string;
  fields: ToolConnectionField[];
  existingConnection: {
    connectionName: string; authMode: string; department: string; configuredBy: string; configuredAt: string;
  } | null;
}

export interface CreateAdminToolConnectionResponse {
  toolId: string;
  department: string;
  authMode: string;
  connectionName: string;
}

export interface AdminToolConnectionStatus {
  configured: boolean;
  connectionName: string | null;
  requested: boolean;
  requestedBy: string | null;
  requestedAt: string | null;
}

export interface AdminToolSummary {
  id: string;
  displayName: string;
  authMode: string;
  provider: string;
  department: string[];
  agentFactoryReady: boolean;
  // One entry per department this tool is approved for — only populated
  // for connection-based auth modes (none/custom need nothing).
  connections: Record<string, AdminToolConnectionStatus>;
}

export function listToolsAdmin(msal: IPublicClientApplication) {
  return callApi<{ tools: AdminToolSummary[] }>(msal, "/catalog-admin/tools", { method: "GET" });
}

/** One server + the individual operations selected on it — what the
 * backend validates and the agent actually receives. */
export interface ToolSelection {
  serverId: string;
  operations: string[];
}

export interface CatalogResponse {
  department: string;
  knowledgeSources: CatalogItem[];
  tools: CatalogItem[];
  audiences: { id: string }[];
}

export interface CompileResponse {
  blueprint: Record<string, unknown>;
  foundryPayload: Record<string, unknown>;
}

// Mirrors backend BehaviorOptions (blueprint_schema.py). Shared by
// compileBlueprint and createTestAgent so the Review page's preview and
// the actual Foundry creation call always send the same behavior shape.
export interface BehaviorPayload {
  instructions: string;
  responseStyle: "Concise" | "Balanced" | "Detailed";
  citeSources: boolean;
  askClarifyingQuestions: boolean;
  escalateUncertainty: boolean;
}

export interface CreatedAgent {
  name: string;
  id: string | null;
  version: string;
  model: string;
  status: "created";
  environment: "development";
}

export interface CreateTestAgentResponse {
  agent: CreatedAgent;
  policyEvaluation: {
    overall_status: "pass" | "fail" | "flagged";
    risk_tier: "low" | "medium" | "high" | "restricted";
    required_approvers: string[];
  };
}

export interface RunTestAgentResponse {
  agentName: string;
  agentVersion: string;
  outputText: string;
}

// ---- The calls ----

export function generateCoreBlueprint(msal: IPublicClientApplication, description: string) {
  return callApi<CoreBlueprintDraft>(msal, "/blueprint/core", {
    method: "POST",
    body: JSON.stringify({ description }),
  });
}

export function getCatalogForDepartment(msal: IPublicClientApplication, department: string) {
  return callApi<CatalogResponse>(msal, `/blueprint/catalog/${encodeURIComponent(department)}`, {
    method: "GET",
  });
}

/** Individual MCP operations for one approved tool, grouped by server on
 * the Tools tab. "not_configured" means an admin hasn't connected this
 * tool yet for this department (or hasn't declared mcpallowedtools for
 * it) — the only action available to a regular user is
 * requestToolConnection below, never a form here. */
export function getToolOperations(
  msal: IPublicClientApplication, department: string, toolId: string
) {
  return callApi<ToolOperationsResponse>(
    msal,
    `/blueprint/catalog/${encodeURIComponent(department)}/tools/${encodeURIComponent(toolId)}/operations`,
    { method: "GET" }
  );
}

/** Files a ticket asking an admin to connect this tool for this
 * department. Safe to call more than once — a still-pending request is
 * just returned unchanged, not duplicated. */
export function requestToolConnection(
  msal: IPublicClientApplication, department: string, toolId: string
) {
  return callApi<{ toolId: string; department: string; status: string }>(
    msal,
    `/blueprint/catalog/${encodeURIComponent(department)}/tools/${encodeURIComponent(toolId)}/request-connection`,
    { method: "POST" }
  );
}

// ---- Admin-only: connect a tool's shared Foundry connection ----
// Every connection is scoped to one (tool, department) pair — see
// tool_connection_admin.py's module docstring — so both calls below take
// department explicitly.

export function getToolConnectionFields(
  msal: IPublicClientApplication, toolId: string, department: string
) {
  return callApi<ToolConnectionFieldsResponse>(
    msal,
    `/catalog-admin/tools/${encodeURIComponent(toolId)}/connection-fields?department=${encodeURIComponent(department)}`,
    { method: "GET" }
  );
}

export function createAdminToolConnection(
  msal: IPublicClientApplication, toolId: string, department: string, values: Record<string, string>
) {
  return callApi<CreateAdminToolConnectionResponse>(
    msal, `/catalog-admin/tools/${encodeURIComponent(toolId)}/connection`,
    { method: "POST", body: JSON.stringify({ ...values, department }) }
  );
}

export interface ToolConnectionRequest {
  toolId: string;
  department: string;
  status: "pending" | "fulfilled";
  requestedBy: string;
  requestedAt: string;
  fulfilledAt: string | null;
}

export function listToolRequestsAdmin(msal: IPublicClientApplication, status?: "pending" | "fulfilled") {
  const query = status ? `?status=${encodeURIComponent(status)}` : "";
  return callApi<{ requests: ToolConnectionRequest[] }>(
    msal, `/catalog-admin/tool-requests${query}`, { method: "GET" }
  );
}

export function compileBlueprint(
  msal: IPublicClientApplication,
  args: {
    coreDraft: CoreBlueprintDraft;
    knowledgeSourceIds: string[];
    toolSelections: ToolSelection[];
    audienceIds: string[];
    channels?: string[];
    behavior?: BehaviorPayload;
  }
) {
  const { requestedBy, ...coreDraftFields } = args.coreDraft; // requestedBy is informational only, not part of the schema
  return callApi<CompileResponse>(msal, "/blueprint/compile", {
    method: "POST",
    body: JSON.stringify({
      coreDraft: coreDraftFields,
      knowledgeSourceIds: args.knowledgeSourceIds,
      toolSelections: args.toolSelections,
      audienceIds: args.audienceIds,
      channels: args.channels,
      behavior: args.behavior,
    }),
  });
}

export function createTestAgent(
  msal: IPublicClientApplication,
  args: {
    coreDraft: CoreBlueprintDraft;
    knowledgeSourceIds: string[];
    toolSelections: ToolSelection[];
    audienceIds: string[];
    channels?: string[];
    behavior: BehaviorPayload;
  }
) {
  const { requestedBy, ...coreDraftFields } = args.coreDraft;
  return callApi<CreateTestAgentResponse>(msal, "/blueprint/create-test-agent", {
    method: "POST",
    body: JSON.stringify({
      coreDraft: coreDraftFields,
      knowledgeSourceIds: args.knowledgeSourceIds,
      toolSelections: args.toolSelections,
      audienceIds: args.audienceIds,
      channels: args.channels,
      behavior: args.behavior,
    }),
  });
}

export function runTestAgent(
  msal: IPublicClientApplication,
  args: { agentName: string; agentVersion: string; prompt: string }
) {
  return callApi<RunTestAgentResponse>(msal, "/blueprint/test-agent", {
    method: "POST",
    body: JSON.stringify(args),
  });
}

// ---- Admin: knowledge-source catalog ----
// Separate from the department-scoped /blueprint/catalog/{department} call
// above — these hit /admin/* routes, which require ADMIN_GROUP_IDS
// membership server-side regardless of what the UI shows or hides.

export interface AdminStatus {
  isAdmin: boolean;
}

export interface AdminKnowledgeSource {
  sourceId: string;
  displayName: string;
  departments: string[];
  dataClassification: string;
  searchServiceEndpoint: string | null;
  knowledgeBaseName: string | null;
  connectionName: string | null;
  agentFactoryReady: boolean;
}

export interface RegisterKnowledgeSourceArgs {
  sourceId: string;
  displayName: string;
  departments: string[];
  dataClassification: string;
  searchServiceEndpoint: string;
  knowledgeBaseName: string;
  agentFactoryReady?: boolean;
}

export interface RegisterKnowledgeSourceResponse {
  sourceId: string;
  connectionName: string;
  mcpTarget: string;
  displayName: string;
  department: string[];
  dataClassification: string;
  searchServiceEndpoint: string;
  knowledgeBaseName: string;
  projectConnectionName: string;
  agentFactoryReady: boolean;
}

export interface AuditFinding {
  sourceId: string;
  issue: string;
  connectionName?: string;
  detail?: string;
}

export interface AuditResponse {
  findings: AuditFinding[];
  clean: boolean;
}

export function getAdminStatus(msal: IPublicClientApplication) {
  return callApi<AdminStatus>(msal, "/catalog-admin/me", { method: "GET" });
}

export function listKnowledgeSourcesAdmin(msal: IPublicClientApplication) {
  return callApi<{ knowledgeSources: AdminKnowledgeSource[] }>(msal, "/catalog-admin/knowledge-sources", {
    method: "GET",
  });
}

export function registerKnowledgeSource(
  msal: IPublicClientApplication,
  args: RegisterKnowledgeSourceArgs
) {
  return callApi<RegisterKnowledgeSourceResponse>(msal, "/catalog-admin/knowledge-sources", {
    method: "POST",
    body: JSON.stringify(args),
  });
}

export function auditKnowledgeSources(msal: IPublicClientApplication) {
  return callApi<AuditResponse>(msal, "/catalog-admin/knowledge-sources/audit", { method: "GET" });
}

// ---- Admin: agent-template catalog ----
// The pre-built, department-aligned starting points shown on the Start
// page. Same admin-gated shape as knowledge sources above.

export interface AdminAgentTemplate {
  id: string;
  displayName: string;
  department: string;
  agentType: string;
  pattern: string;
  purpose: string;
  modelPolicy: string;
  dataClassification: string;
  humanApproval: boolean;
  externalSharing: boolean;
  icon: string;
  description: string;
}

export interface RegisterAgentTemplateArgs {
  templateId: string;
  displayName: string;
  department: string;
  agentType: string;
  pattern: string;
  purpose: string;
  modelPolicy: string;
  dataClassification: string;
  humanApproval: boolean;
  externalSharing?: boolean;
  icon?: string;
  description?: string;
}

export function listAgentTemplatesAdmin(msal: IPublicClientApplication) {
  return callApi<{ templates: AdminAgentTemplate[] }>(msal, "/catalog-admin/agent-templates", { method: "GET" });
}

export function registerAgentTemplate(msal: IPublicClientApplication, args: RegisterAgentTemplateArgs) {
  return callApi<AdminAgentTemplate>(msal, "/catalog-admin/agent-templates", {
    method: "POST",
    body: JSON.stringify(args),
  });
}

export function deleteAgentTemplate(msal: IPublicClientApplication, id: string) {
  return callApi<{ deleted: string }>(msal, `/catalog-admin/agent-templates/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
}

// ---- Start page: public, department-filtered agent-template catalog ----

export interface AgentTemplate {
  id: string;
  displayName: string;
  department: string;
  agentType: string;
  pattern: string;
  purpose: string;
  modelPolicy: string;
  dataClassification: string;
  humanApproval: boolean;
  externalSharing: boolean;
  icon?: string;
  description?: string;
}

export function listTemplates(msal: IPublicClientApplication) {
  return callApi<{ templates: AgentTemplate[] }>(msal, "/templates", { method: "GET" }).then(
    (res) => res.templates
  );
}

// ---- Agent records: My Agents / Playground persistence ----
// This is what survives a reload. Saving is best-effort and additive — it
// never substitutes for the real catalog/policy revalidation that compile
// and create-test-agent already perform.

export type AgentStatus = "draft" | "compiled" | "dev_created" | "published" | "archived";

export interface AgentRecordDto {
  id: string;
  owner: string;
  status: AgentStatus;
  coreDraft: CoreBlueprintDraft;
  knowledgeSourceIds: string[];
  toolSelections: ToolSelection[];
  audienceIds: string[];
  behavior: Record<string, unknown>;
  blueprint?: Record<string, unknown>;
  foundryPayload?: Record<string, unknown>;
  policyEvaluation?: Record<string, unknown>;
  foundryAgentName?: string;
  foundryAgentVersion?: string;
  templateId?: string;
  createdAt: string;
  updatedAt: string;
}

export interface AgentRecordInput {
  id?: string;
  status: AgentStatus;
  coreDraft: CoreBlueprintDraft;
  knowledgeSourceIds: string[];
  toolSelections: ToolSelection[];
  audienceIds: string[];
  behavior?: BehaviorPayload;
  blueprint?: Record<string, unknown>;
  foundryPayload?: Record<string, unknown>;
  policyEvaluation?: Record<string, unknown>;
  foundryAgentName?: string;
  foundryAgentVersion?: string;
  templateId?: string;
}

export function listAgents(msal: IPublicClientApplication, status?: AgentStatus) {
  const qs = status ? `?status=${encodeURIComponent(status)}` : "";
  return callApi<AgentRecordDto[]>(msal, `/agents${qs}`, { method: "GET" });
}

export function getAgent(msal: IPublicClientApplication, id: string) {
  return callApi<AgentRecordDto>(msal, `/agents/${encodeURIComponent(id)}`, { method: "GET" });
}

export function saveAgent(msal: IPublicClientApplication, record: AgentRecordInput) {
  return callApi<AgentRecordDto>(msal, "/agents", { method: "POST", body: JSON.stringify(record) });
}
