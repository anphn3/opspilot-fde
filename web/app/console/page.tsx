"use client";

import { useRouter } from "next/navigation";
import { useEffect, useMemo, useState } from "react";

import { Icon, Spinner } from "@/components/Icon";
import { Citations, RunResult, SignalsPanel, StepTimeline } from "@/components/run";
import { Button, Callout, Card, Chip, EmptyState, ErrorCallout, Field, JsonBlock, inputClass } from "@/components/ui";
import { apiFetch } from "@/lib/api";
import { humanize } from "@/lib/format";
import { displayName, useSession } from "@/lib/session";
import { ACTIVE_STATUSES, type RouterMode, type RunView, type Scenario, type TraceView } from "@/lib/types";

const POLL_MS = 400;

function PresetList({
  scenarios,
  selected,
  busy,
  onPick,
}: {
  scenarios: Scenario[];
  selected: string | null;
  busy: boolean;
  onPick: (scenario: Scenario) => void;
}) {
  return (
    <ul className="space-y-2">
      {scenarios.map((scenario) => {
        const active = scenario.id === selected;
        return (
          <li key={scenario.id}>
            <button
              type="button"
              disabled={busy}
              onClick={() => onPick(scenario)}
              aria-pressed={active}
              className={`w-full rounded-lg border px-3 py-2 text-left transition disabled:opacity-60 ${
                active ? "border-accent bg-accent-wash" : "border-line bg-surface hover:bg-surface-2"
              }`}
            >
              <span className="flex items-center justify-between gap-2">
                <span className="text-sm font-medium text-ink">{scenario.title}</span>
                <Chip>{scenario.tenant_id}</Chip>
              </span>
              <span className="mt-1 line-clamp-2 block text-xs text-ink-2">{scenario.summary}</span>
            </button>
          </li>
        );
      })}
    </ul>
  );
}

function RetrievalPanel({ run }: { run: RunView }) {
  const retrieval = run.retrieval;
  if (!retrieval) return <p className="text-sm text-ink-2">No retrieval yet.</p>;
  const cited = new Set(run.citations.map((c) => c.chunk_id));
  return (
    <div className="space-y-2 text-sm">
      <p className="text-xs text-ink-2">
        {retrieval.candidates_considered} candidates passed the SQL RBAC pre-filter ({retrieval.backend}); unauthorized documents are never
        scored, so there is nothing for a prompt to hide.
      </p>
      <ul className="space-y-1">
        {retrieval.chunks.map((chunk) => (
          <li key={chunk.chunk_id} className="flex flex-wrap items-center gap-1.5 text-xs">
            <span className={cited.has(chunk.chunk_id) ? "text-good" : "text-ink-2"} title={cited.has(chunk.chunk_id) ? "Cited" : "Retrieved, not cited"}>
              <Icon name={cited.has(chunk.chunk_id) ? "checkCircle" : "doc"} size={12} />
            </span>
            <span className="font-mono text-ink">{chunk.doc_id}</span>
            <span className="text-ink-2">
              p.{chunk.page} · {chunk.section}
            </span>
            {chunk.version_status !== "current" && chunk.version_status !== "unversioned" && <Chip>{chunk.version_status}</Chip>}
          </li>
        ))}
      </ul>
      {retrieval.notes && retrieval.notes.length > 0 && (
        <ul className="list-disc pl-4 text-xs text-ink-2">
          {retrieval.notes.map((note) => (
            <li key={note}>{note}</li>
          ))}
        </ul>
      )}
    </div>
  );
}

export default function ConsolePage() {
  const router = useRouter();
  const { catalog, session, signIn, call, tenant, signingIn } = useSession();
  const [scenarioId, setScenarioId] = useState<string | null>(null);
  const [workflow, setWorkflow] = useState("");
  const [text, setText] = useState("");
  const [asOf, setAsOf] = useState("");
  const [routerMode, setRouterMode] = useState<RouterMode>("routed");
  const [runId, setRunId] = useState<string | null>(null);
  const [trace, setTrace] = useState<TraceView | null>(null);
  const [busy, setBusy] = useState<"preparing" | "starting" | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const scenario = useMemo(() => catalog?.scenarios.find((s) => s.id === scenarioId) ?? null, [catalog, scenarioId]);
  const permitted = useMemo(() => new Set(session?.principal.workflows ?? []), [session]);

  // Keep the workflow valid for the current tenant.
  useEffect(() => {
    if (!tenant) return;
    if (!tenant.workflows.some((w) => w.name === workflow)) {
      setWorkflow(session?.principal.workflows[0] ?? tenant.workflows[0]?.name ?? "");
    }
  }, [tenant, session, workflow]);

  // Watch the run's checkpoints land: each poll returns the persisted state machine, not a client guess.
  useEffect(() => {
    if (!runId) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const tick = async () => {
      try {
        const next = await call<TraceView>(`/api/v1/runs/${runId}/trace`);
        if (cancelled) return;
        setTrace(next);
        if (ACTIVE_STATUSES.has(next.run.status)) timer = setTimeout(tick, POLL_MS);
      } catch (failure) {
        if (!cancelled) setError(failure);
      }
    };
    void tick();
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [runId, call]);

  async function pickPreset(preset: Scenario) {
    setError(null);
    setNotice(null);
    setBusy("preparing");
    setScenarioId(preset.id);
    try {
      const signedIn =
        session && session.tenantId === preset.tenant_id && session.userId === preset.user_id
          ? session
          : await signIn(preset.tenant_id, preset.user_id);
      if (catalog?.mock_enterprise) {
        await apiFetch(`/api/v1/dev/scenarios/${preset.id}/prepare`, { token: signedIn.token, method: "POST" });
      }
      setWorkflow(preset.workflow);
      setText(preset.text);
      setAsOf(preset.as_of_date ?? "");
      setRouterMode("routed");
      setRunId(null);
      setTrace(null);
      setNotice(
        `Signed in as ${displayName(catalog, preset.tenant_id, preset.user_id)}` +
          (catalog?.mock_enterprise ? "; the tenant's mock ERP/ITSM was reset to this preset's fixtures." : "."),
      );
    } catch (failure) {
      setError(failure);
    } finally {
      setBusy(null);
    }
  }

  async function startRun(promptText: string = text) {
    setError(null);
    setBusy("starting");
    setTrace(null);
    try {
      const run = await call<RunView>("/api/v1/runs", {
        body: { workflow, text: promptText, as_of_date: asOf || null, router_mode: routerMode, wait: false },
      });
      setTrace({ run, steps: [], audit: [] });
      setRunId(run.id);
    } catch (failure) {
      setError(failure);
    } finally {
      setBusy(null);
    }
  }

  async function switchAndOpenInbox(approverId: string) {
    if (!session || !trace) return;
    try {
      await signIn(session.tenantId, approverId);
      router.push(`/approvals#${trace.run.approval?.approval_id ?? ""}`);
    } catch (failure) {
      setError(failure);
    }
  }

  async function askAs(userId: string) {
    if (!session) return;
    try {
      await signIn(session.tenantId, userId);
      setNotice(`Signed in as ${displayName(catalog, session.tenantId, userId)}; same question, different clearance.`);
      await startRun(text);
    } catch (failure) {
      setError(failure);
    }
  }

  const run = trace?.run ?? null;
  const live = run ? ACTIVE_STATUSES.has(run.status) : false;
  const sameTenantScenario = scenario && session && scenario.tenant_id === session.tenantId ? scenario : null;

  return (
    <div className="grid gap-4 xl:grid-cols-[300px_minmax(0,1fr)_minmax(0,1fr)]">
      <div className="space-y-4">
        <Card title="Demo presets" subtitle="Each preset signs in as its persona and resets that tenant's mock systems.">
          {catalog ? (
            <PresetList scenarios={catalog.scenarios} selected={scenarioId} busy={busy !== null || signingIn} onPick={pickPreset} />
          ) : (
            <p className="text-sm text-ink-2">Loading presets...</p>
          )}
        </Card>
        {scenario && (
          <Card title={scenario.title} subtitle={`Expect: ${humanize(scenario.expect.status)}${scenario.expect.policy ? ` · ${scenario.expect.policy}` : ""}`}>
            <p className="text-sm text-ink">{scenario.summary}</p>
            {scenario.talking_points.length > 0 && (
              <ul className="mt-3 list-disc space-y-1 pl-4 text-xs text-ink-2">
                {scenario.talking_points.map((point) => (
                  <li key={point}>{point}</li>
                ))}
              </ul>
            )}
          </Card>
        )}
      </div>

      <div className="space-y-4">
        <Card
          title="Ask the agent"
          subtitle={session ? `As ${displayName(catalog, session.tenantId, session.userId)} · ${tenant?.display_name ?? session.tenantId}` : "Pick a persona"}
        >
          <form
            className="space-y-3"
            onSubmit={(event) => {
              event.preventDefault();
              void startRun();
            }}
          >
            <div className="grid gap-3 sm:grid-cols-3">
              <Field label="Workflow">
                <select className={inputClass} value={workflow} onChange={(event) => setWorkflow(event.target.value)}>
                  {(tenant?.workflows ?? []).map((w) => (
                    <option key={w.name} value={w.name}>
                      {humanize(w.name)}
                      {permitted.has(w.name) ? "" : " (not permitted for this role)"}
                    </option>
                  ))}
                </select>
              </Field>
              <Field label="As-of date" hint="Pins policy versions and refund windows.">
                <input type="date" className={inputClass} value={asOf} onChange={(event) => setAsOf(event.target.value)} />
              </Field>
              <Field label="Model routing" hint="Routed follows the tenant's YAML rules.">
                <select className={inputClass} value={routerMode} onChange={(event) => setRouterMode(event.target.value as RouterMode)}>
                  {(catalog?.router_modes ?? ["routed", "baseline", "fast_only"]).map((mode) => (
                    <option key={mode} value={mode}>
                      {mode === "routed" ? "Routed" : mode === "baseline" ? "Baseline (frontier)" : "Fast only"}
                    </option>
                  ))}
                </select>
              </Field>
            </div>
            <Field label="Request (untrusted text: PII is tokenized and injections are fenced before any model sees it)">
              <textarea
                className={`${inputClass} min-h-24 resize-y`}
                value={text}
                onChange={(event) => setText(event.target.value)}
                placeholder="e.g. Customer reports being charged twice for invoice INV-1001. Please refund the duplicate charge."
              />
            </Field>
            <div className="flex flex-wrap items-center gap-2">
              <Button type="submit" variant="primary" disabled={!session || !text.trim() || !workflow || busy !== null || signingIn}>
                {busy === "starting" ? <Spinner size={14} /> : <Icon name="play" size={14} />} Run agent
              </Button>
              {busy === "preparing" && (
                <span className="flex items-center gap-1.5 text-xs text-ink-2">
                  <Spinner size={12} /> Preparing preset...
                </span>
              )}
            </div>
          </form>
        </Card>
        {notice && <Callout tone="info" title={notice} />}
        {error !== null && <ErrorCallout error={error} />}
        <Card
          title="Step-by-step execution"
          subtitle={run ? `Run ${run.id.slice(0, 8)} · version ${run.version} · each row is a durable checkpoint` : "Checkpoints appear as the state machine commits them."}
        >
          {trace && trace.steps.length > 0 ? (
            <StepTimeline steps={trace.steps} status={run?.status} live />
          ) : live ? (
            <p className="flex items-center gap-2 text-sm text-ink-2">
              <Spinner size={14} /> Run accepted; waiting for the first checkpoint...
            </p>
          ) : (
            <EmptyState title="No run yet">Pick a preset or write a request, then run the agent.</EmptyState>
          )}
        </Card>
      </div>

      <div className="space-y-4">
        <Card title="Outcome">
          {run ? <RunResult run={run} /> : <p className="text-sm text-ink-2">The final answer, policy decision and cost appear here.</p>}
          {run?.status === "AWAITING_APPROVAL" && (
            <div className="mt-4 flex flex-wrap items-center gap-2 border-t border-line pt-3">
              <span className="text-xs text-ink-2">Paused for a human: the side effect has not run.</span>
              {sameTenantScenario?.approver_id ? (
                <Button variant="primary" onClick={() => void switchAndOpenInbox(sameTenantScenario.approver_id ?? "")}>
                  <Icon name="userCheck" size={14} /> Review as {displayName(catalog, sameTenantScenario.tenant_id, sameTenantScenario.approver_id)}
                </Button>
              ) : (
                <Button onClick={() => router.push("/approvals")}>Open HITL inbox</Button>
              )}
            </div>
          )}
          {run && !live && sameTenantScenario?.compare_user_id && session?.userId !== sameTenantScenario.compare_user_id && (
            <div className="mt-4 flex flex-wrap items-center gap-2 border-t border-line pt-3">
              <span className="text-xs text-ink-2">Same question, different clearance:</span>
              <Button onClick={() => void askAs(sameTenantScenario.compare_user_id ?? "")}>
                Ask as {displayName(catalog, sameTenantScenario.tenant_id, sameTenantScenario.compare_user_id)}
              </Button>
            </div>
          )}
        </Card>
        {run && (
          <>
            <Card title="Citations" subtitle="doc_id, page and exact quote, verified against the retrieved text">
              <Citations citations={run.citations} />
            </Card>
            <Card title="Guardrail signals">
              <SignalsPanel signals={run.signals} />
            </Card>
            <Card title="Retrieval" subtitle="Hybrid BM25 + vector, reranked, RBAC applied in the WHERE clause">
              <RetrievalPanel run={run} />
            </Card>
            {run.evidence.length > 0 && (
              <Card title="System-of-record evidence" subtitle="Read-only tool calls the policy engine evaluates against">
                <div className="space-y-2">
                  {run.evidence.map((entry) => (
                    <details key={entry.step_key} className="rounded-lg border border-line px-3 py-2">
                      <summary className="cursor-pointer text-sm text-ink">
                        <span className="font-mono">{entry.tool}</span>{" "}
                        <span className="text-xs text-ink-2">{JSON.stringify(entry.args)}</span>
                        {!entry.ok && <span className="ml-2 text-xs text-ink-2">(failed)</span>}
                      </summary>
                      <div className="mt-2">
                        <JsonBlock value={entry.output ?? entry.error} />
                      </div>
                    </details>
                  ))}
                </div>
              </Card>
            )}
          </>
        )}
      </div>
    </div>
  );
}
