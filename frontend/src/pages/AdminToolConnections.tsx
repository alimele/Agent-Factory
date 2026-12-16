import { useEffect, useState, FormEvent, useRef } from "react";
import { useMsal } from "@azure/msal-react";
import {
  AdminToolSummary,
  ToolConnectionField,
  ToolConnectionRequest,
  listToolsAdmin,
  listToolRequestsAdmin,
  getToolConnectionFields,
  createAdminToolConnection,
} from "../api";

// Mirrors tool_connection_admin.py's module docstring: every auth mode is
// one admin-created Foundry connection per (tool, department), never a
// per-user form — including oauth2-user-delegated, where Foundry itself
// handles per-user consent automatically afterward. Nothing here is
// hardcoded per tool: the field list for a given mode always comes from
// the backend (getToolConnectionFields), which is the single source of
// truth.
const AUTH_MODE_LABELS: Record<string, string> = {
  none: "No authentication",
  apikey: "API key (admin-shared)",
  custom: "Custom header (admin-shared)",
  "oauth2-shared": "OAuth 2.0 — custom app (admin-shared)",
  "oauth2-user-delegated": "OAuth 2.0 — Microsoft managed (per-user consent, handled by Foundry)",
  "managed-identity": "Project managed identity",
  "agent-identity": "Agent identity",
};

function needsConnection(authMode: string): boolean {
  return authMode !== "none" && authMode !== "custom";
}

function ConnectToolPanel({
  tool,
  department,
  onClose,
  onConnected,
}: {
  tool: AdminToolSummary;
  department: string;
  onClose: () => void;
  onConnected: () => void;
}) {
  const { instance } = useMsal();
  const panelRef = useRef<HTMLFormElement>(null);
  const [fields, setFields] = useState<ToolConnectionField[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [values, setValues] = useState<Record<string, string>>({});
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);

  useEffect(() => {
    panelRef.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }, []);

  useEffect(() => {
    let cancelled = false;
    setFields(null);
    getToolConnectionFields(instance, tool.id, department)
      .then((res) => {
        if (cancelled) return;
        setFields(res.fields);
        const defaults: Record<string, string> = {};
        res.fields.forEach((f) => {
          if (f.default !== undefined) defaults[f.key] = String(f.default);
        });
        setValues(defaults);
      })
      .catch((e) => !cancelled && setLoadError(e instanceof Error ? e.message : "Failed to load connection fields."));
    return () => { cancelled = true; };
  }, [instance, tool.id, department]);

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    setSubmitError(null);
    const missing = (fields ?? []).find((f) => f.required && !values[f.key]?.trim());
    if (missing) {
      setSubmitError(`"${missing.label}" is required.`);
      return;
    }
    setSubmitting(true);
    try {
      await createAdminToolConnection(instance, tool.id, department, values);
      onConnected();
    } catch (e) {
      setSubmitError(e instanceof Error ? e.message : "Connection failed.");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <form ref={panelRef} className="card formCard connectPanel" onSubmit={handleSubmit}>
      <div className="connectPanelHeader">
        <div><span className="connectKicker">CONNECTION SETUP</span><div className="sectionTitle">{tool.displayName}</div><p className="fieldHint">Connect for <strong>{department}</strong> · {AUTH_MODE_LABELS[tool.authMode] ?? tool.authMode}</p></div>
        <button className="btn closeButton" type="button" onClick={onClose} aria-label="Close connection form">✕</button>
      </div>

      {loadError && <div className="notice errorNotice">{loadError}</div>}

      {fields && fields.length === 0 && (
        <div className="notice">
          This auth mode needs no input from you — just confirm to create the connection.
        </div>
      )}

      {fields && fields.length > 0 && (
        <div className="formGrid">
          {fields.map((f) => (
            <label className="field" key={f.key}>
              <span className="label">
                {f.label}{f.required ? " *" : ""}
              </span>
              <input
                className="input"
                type={f.type === "secret" ? "password" : f.type === "number" ? "number" : "text"}
                value={values[f.key] ?? ""}
                onChange={(e) => setValues({ ...values, [f.key]: e.target.value })}
              />
            </label>
          ))}
        </div>
      )}

      {submitError && <div className="notice errorNotice" style={{ marginTop: 12 }}>{submitError}</div>}

      <div className="pageActions">
        <button className="btn" type="button" onClick={onClose}>Cancel</button>
        <button className="btn primary" type="submit" disabled={submitting || !fields}>
          {submitting ? "Connecting…" : "Connect"}
        </button>
      </div>
    </form>
  );
}

function PendingRequests({
  requests,
  onPickUp,
}: {
  requests: ToolConnectionRequest[];
  onPickUp: (toolId: string, department: string) => void;
}) {
  if (requests.length === 0) {
    return <div className="emptyState"><strong>No pending requests.</strong></div>;
  }
  return (
    <div className="card catalog">
      {requests.map((r) => (
        <div className="row" key={`${r.toolId}::${r.department}`}>
          <div className="rowMain">
            <b>{r.toolId}</b>
            <small>Requested for {r.department} by {r.requestedBy} · {new Date(r.requestedAt).toLocaleString()}</small>
          </div>
          <button className="btn" type="button" onClick={() => onPickUp(r.toolId, r.department)}>
            Connect now
          </button>
        </div>
      ))}
    </div>
  );
}

export default function AdminToolConnections() {
  const { instance } = useMsal();
  const [tools, setTools] = useState<AdminToolSummary[]>([]);
  const [requests, setRequests] = useState<ToolConnectionRequest[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [accessDenied, setAccessDenied] = useState(false);
  const [connecting, setConnecting] = useState<{ toolId: string; department: string } | null>(null);

  function loadAll() {
    setLoading(true);
    setError(null);
    Promise.all([listToolsAdmin(instance), listToolRequestsAdmin(instance, "pending")])
      .then(([toolsRes, requestsRes]) => {
        setTools(toolsRes.tools);
        setRequests(requestsRes.requests);
        setAccessDenied(false);
      })
      .catch((e) => {
        const message = e instanceof Error ? e.message : "Failed to load tools.";
        if (message.toLowerCase().includes("catalog-admin access")) setAccessDenied(true);
        else setError(message);
      })
      .finally(() => setLoading(false));
  }

  useEffect(loadAll, [instance]);

  if (accessDenied) {
    return (
      <section className="page">
        <p className="eyebrow">CATALOG ADMIN</p>
        <h1 className="pageTitle">Tool connections</h1>
        <div className="notice errorNotice">
          You don't have catalog-admin access. Contact your platform administrator if you believe this is wrong.
        </div>
      </section>
    );
  }

  const connectingTool = connecting ? tools.find((t) => t.id === connecting.toolId) : undefined;

  return (
    <section className="page">
      <p className="eyebrow">CATALOG ADMIN</p>
      <h1 className="pageTitle">Tool connections</h1>
      <p className="pageIntro">Manage approved tools and their department connections.</p>

      {loading && (
        <div className="card" style={{ textAlign: "center", padding: 35 }}>
          <div style={{ fontSize: 13, fontWeight: 700 }}>Loading</div>
        </div>
      )}

      {error && <div className="notice errorNotice">{error}</div>}

      {!loading && !error && (
        <>
          <div className="adminSectionHead">
            <div className="sectionTitle">Pending requests</div>
            {requests.length > 0 && <span className="countBadge">{requests.length}</span>}
          </div>
          <PendingRequests
            requests={requests}
            onPickUp={(toolId, department) => setConnecting({ toolId, department })}
          />

          <div className="adminSectionHead toolsSectionHead"><div className="sectionTitle">All tools</div><span className="countBadge">{tools.length}</span></div>
          {tools.length === 0 && (
            <div className="emptyState"><strong>No tools found in API Center.</strong></div>
          )}

          {tools.length > 0 && (
            <div className="card catalog">
              {tools.map((t) => {
                const toolNeedsConnection = needsConnection(t.authMode);
                const depts = t.department.length > 0 ? t.department : [];
                return (
                  <div key={t.id} className="adminToolGroup">
                    <div className="row adminToolRow">
                      <div className="rowMain">
                        <b>{t.displayName}</b>
                        <small>
                          {AUTH_MODE_LABELS[t.authMode] ?? t.authMode}
                          {t.provider ? ` · ${t.provider}` : ""}
                        </small>
                      </div>
                      <span className={`pill ${t.agentFactoryReady ? "green" : "amber"}`}>
                        {t.agentFactoryReady ? "Approved" : "Not approved"}
                      </span>
                    </div>
                    {toolNeedsConnection && depts.length === 0 && (
                      <div className="notice" style={{ marginLeft: 36, marginBottom: 10 }}>
                        Not approved for any department yet — approve it first, then connect it per department.
                      </div>
                    )}
                    {toolNeedsConnection && depts.map((dept) => {
                      const status = t.connections[dept];
                      const isConnecting = connecting?.toolId === t.id && connecting.department === dept;
                      return (
                        <div key={dept} className="departmentConnection">
                          <div className="row departmentRow">
                            <div className="rowMain deptName">
                              <small>{dept}</small>
                            </div>
                            <span className={`pill ${status?.configured ? "green" : "amber"}`}>
                              {status?.configured ? "Connected" : status?.requested ? "Requested" : "Not connected"}
                            </span>
                            <button
                              className="btn"
                              type="button"
                              onClick={() => setConnecting(isConnecting ? null : { toolId: t.id, department: dept })}
                            >
                              {isConnecting ? "Close" : status?.configured ? "Reconnect" : "Connect"}
                            </button>
                          </div>
                          {isConnecting && connectingTool && (
                            <ConnectToolPanel
                              tool={connectingTool}
                              department={dept}
                              onClose={() => setConnecting(null)}
                              onConnected={() => {
                                setConnecting(null);
                                loadAll();
                              }}
                            />
                          )}
                        </div>
                      );
                    })}
                  </div>
                );
              })}
            </div>
          )}
        </>
      )}
    </section>
  );
}
