"use client";

import { useRouter } from "next/navigation";
import { useEffect, useMemo, useState } from "react";

import { Icon, Spinner } from "@/components/Icon";
import { Citations, RunResult, SignalsPanel, StepTimeline } from "@/components/run";
import {
  Button,
  EmptyState,
  ErrorNotice,
  Field,
  JsonBlock,
  Kv,
  Loading,
  Mono,
  Notice,
  Section,
  Skeleton,
  Stack,
  controlClass,
  runStatusLabel,
  textareaClass,
} from "@/components/ui";
import { apiFetch } from "@/lib/api";
import { humanize, num } from "@/lib/format";
import { displayName, useSession } from "@/lib/session";
import { ACTIVE_STATUSES, type Catalog, type RouterMode, type RunView, type Scenario, type TraceView } from "@/lib/types";

const POLL_MS = 400;

const ROUTER_LABEL: Record<string, string> = { routed: "Routed", baseline: "Baseline (frontier)", fast_only: "Fast only" };

/** Presets in catalog order, grouped under their tenant so the tenant is named once, not on every row. */
function presetGroups(catalog: Catalog): { tenantId: string; label: string; scenarios: Scenario[] }[] {
  const groups = new Map<string, Scenario[]>();
  for (const scenario of catalog.scenarios) groups.set(scenario.tenant_id, [...(groups.get(scenario.tenant_id) ?? []), scenario]);
  return [...groups].map(([tenantId, scenarios]) => ({
    tenantId,
    label: catalog.tenants.find((t) => t.tenant_id === tenantId)?.display_name ?? tenantId,
    scenarios,
  }));
}

function PresetList({
  catalog,
  selected,
  busy,
  onPick,
}: {
  catalog: Catalog;
  selected: string | null;
  busy: boolean;
  onPick: (scenario: Scenario) => void;
}) {
  return (
    <div className="-mx-3 space-y-5">
      {presetGroups(catalog).map((group) => (
        <div key={group.tenantId} role="group" aria-labelledby={`presets-${group.tenantId}`}>
          <h3 id={`presets-${group.tenantId}`} className="mb-1 px-3 text-meta font-semibold text-ink-2">
            {group.label}
          </h3>
          <ul>
            {group.scenarios.map((scenario) => {
              const active = scenario.id === selected;
              return (
                <li key={scenario.id}>
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => onPick(scenario)}
                    aria-pressed={active}
                    className={`w-full rounded-md px-3 py-2 text-left transition-colors disabled:cursor-wait ${
                      active ? "bg-selected shadow-[inset_2px_0_0_var(--ink)]" : "hover:bg-subtle"
                    }`}
                  >
                    <span className="block text-sm text-ink">{scenario.title}</span>
                    <span className="mt-0.5 line-clamp-2 text-meta text-ink-2">{scenario.summary}</span>
                  </button>
                </li>
              );
            })}
          </ul>
        </div>
      ))}
    </div>
  );
}

function PresetSkeleton() {
  return (
    <Loading label="Loading presets" className="space-y-5">
      {[5, 1, 3].map((rows, group) => (
        <div key={group}>
          <Skeleton className="mb-2.5 h-3 w-44" />
          {Array.from({ length: rows }, (_, row) => (
            <div key={row} className="py-2">
              <Skeleton className="my-0.5 h-4 w-3/4" />
              <Skeleton className="mt-1.5 h-3 w-full" />
              <Skeleton className="mt-1.5 h-3 w-2/3" />
            </div>
          ))}
        </div>
      ))}
    </Loading>
  );
}

function PresetDetail({ scenario, catalog }: { scenario: Scenario; catalog: Catalog | null }) {
  const persona = displayName(catalog, scenario.tenant_id, scenario.user_id);
  const approver = scenario.approver_id ? displayName(catalog, scenario.tenant_id, scenario.approver_id) : null;
  return (
    <Section title="Selected preset" meta={scenario.title}>
      <dl className="space-y-3">
        <Kv label="Signs in as" title={persona}>
          {persona}
        </Kv>
        <Kv label="Expected result">
          {runStatusLabel(scenario.expect.status)}
          {scenario.expect.tool && (
            <>
              , <Mono>{scenario.expect.tool}</Mono>
            </>
          )}
        </Kv>
        {approver && (
          <Kv label="Approver" title={approver}>
            {approver}
          </Kv>
        )}
      </dl>
      {scenario.talking_points.length > 0 && (
        <>
          <h3 className="mt-5 text-meta font-semibold text-ink">What to point out</h3>
          <ul className="mt-1.5 list-disc space-y-1 pl-4 text-meta text-ink-2">
            {scenario.talking_points.map((point) => (
              <li key={point}>{point}</li>
            ))}
          </ul>
        </>
      )}
    </Section>
  );
}

function RetrievalPanel({ run }: { run: RunView }) {
  const retrieval = run.retrieval;
  if (!retrieval) return <p className="text-sm text-ink-2">No retrieval yet.</p>;
  const cited = new Set(run.citations.map((c) => c.chunk_id));
  return (
    <div className="space-y-3">
      <p className="text-meta text-ink-2">
        {num(retrieval.candidates_considered)} candidates passed the SQL RBAC pre-filter (<Mono>{retrieval.backend}</Mono>).
        Unauthorized documents are never scored, so there is nothing for a prompt to hide.
      </p>
      <ul className="divide-y divide-line border-y border-line">
        {retrieval.chunks.map((chunk) => {
          const isCited = cited.has(chunk.chunk_id);
          return (
            <li key={chunk.chunk_id} className="flex items-baseline gap-2 py-1.5 text-meta">
              <span className={`shrink-0 self-center ${isCited ? "text-ink" : "text-ink-3"}`}>
                <Icon name={isCited ? "checkCircle" : "doc"} size={12} />
              </span>
              <Mono className="shrink-0 text-ink">{chunk.doc_id}</Mono>
              <span className="shrink-0 text-ink-2">p. {chunk.page}</span>
              <span className="min-w-0 truncate text-ink-2" title={chunk.section}>
                {chunk.section}
              </span>
              {chunk.version_status !== "current" && chunk.version_status !== "unversioned" && (
                <span className="shrink-0 text-ink-2">({chunk.version_status})</span>
              )}
              {isCited && <span className="ml-auto shrink-0 text-ink">Cited</span>}
            </li>
          );
        })}
      </ul>
      {retrieval.notes && retrieval.notes.length > 0 && (
        <ul className="list-disc space-y-1 pl-4 text-meta text-ink-2">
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
  const { catalog, catalogError, session, signIn, call, tenant, signingIn } = useSession();
  const [scenarioId, setScenarioId] = useState<string | null>(null);
  const [workflow, setWorkflow] = useState("");
  const [text, setText] = useState("");
  const [asOf, setAsOf] = useState("");
  const [routerMode, setRouterMode] = useState<RouterMode>("routed");
  const [runId, setRunId] = useState<string | null>(null);
  const [pollKey, setPollKey] = useState(0);
  const [trace, setTrace] = useState<TraceView | null>(null);
  const [busy, setBusy] = useState<"preparing" | "starting" | null>(null);
  // The failed action is kept with its error, so Retry repeats exactly what failed.
  const [failure, setFailure] = useState<{ error: unknown; retry: () => void } | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [isMac, setIsMac] = useState(false);

  const scenario = useMemo(() => catalog?.scenarios.find((s) => s.id === scenarioId) ?? null, [catalog, scenarioId]);
  const permitted = useMemo(() => new Set(session?.principal.workflows ?? []), [session]);

  useEffect(() => {
    setIsMac(/Mac|iPhone|iPad/.test(navigator.userAgent));
  }, []);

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
      } catch (error) {
        if (!cancelled) {
          setFailure({
            error,
            retry: () => {
              setFailure(null);
              setPollKey((key) => key + 1);
            },
          });
        }
      }
    };
    void tick();
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [runId, pollKey, call]);

  async function pickPreset(preset: Scenario) {
    setFailure(null);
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
        `Signed in as ${displayName(catalog, preset.tenant_id, preset.user_id)}.` +
          (catalog?.mock_enterprise ? " The tenant's mock systems of record were reset to this preset's fixtures." : ""),
      );
    } catch (error) {
      setFailure({ error, retry: () => void pickPreset(preset) });
    } finally {
      setBusy(null);
    }
  }

  async function startRun(promptText: string = text) {
    setFailure(null);
    setBusy("starting");
    setTrace(null);
    try {
      const run = await call<RunView>("/api/v1/runs", {
        body: { workflow, text: promptText, as_of_date: asOf || null, router_mode: routerMode, wait: false },
      });
      setTrace({ run, steps: [], audit: [] });
      setRunId(run.id);
    } catch (error) {
      setFailure({ error, retry: () => void startRun(promptText) });
    } finally {
      setBusy(null);
    }
  }

  async function switchAndOpenInbox(approverId: string) {
    if (!session || !trace) return;
    setFailure(null);
    try {
      await signIn(session.tenantId, approverId);
      router.push(`/approvals#${trace.run.approval?.approval_id ?? ""}`);
    } catch (error) {
      setFailure({ error, retry: () => void switchAndOpenInbox(approverId) });
    }
  }

  async function askAs(userId: string) {
    if (!session) return;
    setFailure(null);
    try {
      await signIn(session.tenantId, userId);
      setNotice(`Signed in as ${displayName(catalog, session.tenantId, userId)}. Same question, different clearance.`);
      await startRun(text);
    } catch (error) {
      setFailure({ error, retry: () => void askAs(userId) });
    }
  }

  const run = trace?.run ?? null;
  const live = run ? ACTIVE_STATUSES.has(run.status) : false;
  const sameTenantScenario = scenario && session && scenario.tenant_id === session.tenantId ? scenario : null;
  const canRun = Boolean(session && text.trim() && workflow && busy === null && !signingIn);
  const approverId = sameTenantScenario?.approver_id ?? null;
  const compareId = sameTenantScenario?.compare_user_id ?? null;

  return (
    <>
      <h1 className="sr-only">Live console</h1>
      <div className="grid gap-y-8 xl:grid-cols-[280px_minmax(0,1fr)_minmax(0,1fr)]">
        <div className="min-w-0 xl:border-r xl:border-line xl:pr-6">
          <Stack>
            <Section title="Demo presets" meta="Each preset signs in as its persona and resets that tenant's mock systems.">
              {catalog ? (
                <PresetList catalog={catalog} selected={scenarioId} busy={busy !== null || signingIn} onPick={(p) => void pickPreset(p)} />
              ) : catalogError ? (
                <p className="text-meta text-ink-2">Presets come from the persona catalog, which did not load. Retry from the message above.</p>
              ) : (
                <PresetSkeleton />
              )}
            </Section>
            {scenario && <PresetDetail scenario={scenario} catalog={catalog} />}
          </Stack>
        </div>

        <div className="min-w-0 border-t border-line pt-8 xl:border-t-0 xl:border-r xl:px-6 xl:pt-0">
          <Stack>
            <Section
              title="Ask the agent"
              meta={
                session
                  ? `Runs as ${displayName(catalog, session.tenantId, session.userId)} in ${tenant?.display_name ?? session.tenantId}.`
                  : "Pick a preset or a persona to start."
              }
            >
              <form
                className="space-y-4"
                onSubmit={(event) => {
                  event.preventDefault();
                  if (canRun) void startRun();
                }}
              >
                <div className="grid gap-4 sm:grid-cols-3">
                  <Field id="run-workflow" label="Workflow">
                    <select
                      id="run-workflow"
                      className={controlClass}
                      value={workflow}
                      disabled={!tenant}
                      onChange={(event) => setWorkflow(event.target.value)}
                    >
                      {!tenant && <option value="">No persona yet</option>}
                      {(tenant?.workflows ?? []).map((w) => (
                        <option key={w.name} value={w.name}>
                          {humanize(w.name)}
                          {permitted.has(w.name) ? "" : " (not permitted for this role)"}
                        </option>
                      ))}
                    </select>
                  </Field>
                  <Field id="run-as-of" label="As-of date" hint="Pins which policy and document versions apply.">
                    <input
                      id="run-as-of"
                      type="date"
                      aria-describedby="run-as-of-hint"
                      className={controlClass}
                      value={asOf}
                      onChange={(event) => setAsOf(event.target.value)}
                    />
                  </Field>
                  <Field id="run-router" label="Model routing" hint="Routed follows the tenant's YAML rules.">
                    <select
                      id="run-router"
                      aria-describedby="run-router-hint"
                      className={controlClass}
                      value={routerMode}
                      onChange={(event) => setRouterMode(event.target.value as RouterMode)}
                    >
                      {(catalog?.router_modes ?? ["routed", "baseline", "fast_only"]).map((mode) => (
                        <option key={mode} value={mode}>
                          {ROUTER_LABEL[mode] ?? mode}
                        </option>
                      ))}
                    </select>
                  </Field>
                </div>
                <Field
                  id="run-request"
                  label="Request"
                  hint="Untrusted text: PII is tokenized and injections are fenced before any model sees it."
                >
                  <textarea
                    id="run-request"
                    aria-describedby="run-request-hint"
                    className={`${textareaClass} min-h-28 resize-y`}
                    value={text}
                    onChange={(event) => setText(event.target.value)}
                    onKeyDown={(event) => {
                      if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
                        event.preventDefault();
                        if (canRun) void startRun();
                      }
                    }}
                  />
                </Field>
                <div className="flex flex-wrap items-center gap-3">
                  <Button type="submit" variant="primary" disabled={!canRun}>
                    {busy === "starting" ? <Spinner size={14} /> : <Icon name="play" size={13} />} Run agent
                  </Button>
                  <span className="text-meta text-ink-3">
                    <kbd className="font-mono text-xs">{isMac ? "⌘" : "Ctrl"}</kbd> + <kbd className="font-mono text-xs">Enter</kbd>
                  </span>
                  <span className="ml-auto flex items-center gap-1.5 text-meta text-ink-2" aria-live="polite">
                    {busy === "preparing" && (
                      <>
                        <Spinner size={12} /> Preparing preset...
                      </>
                    )}
                  </span>
                </div>
              </form>
              {notice && (
                <p role="status" className="mt-4 flex items-start gap-2 text-meta text-ink-2">
                  <Icon name="check" size={13} className="mt-0.5 shrink-0" /> {notice}
                </p>
              )}
              {failure !== null && (
                <div className="mt-4">
                  <ErrorNotice error={failure.error} onRetry={failure.retry} />
                </div>
              )}
            </Section>
            <Section
              title="Checkpoints"
              meta={
                run
                  ? `Run ${run.id.slice(0, 8)}, version ${run.version}. Each row is a durable checkpoint.`
                  : "Rows appear as the state machine commits each checkpoint."
              }
            >
              {trace && trace.steps.length > 0 ? (
                <StepTimeline steps={trace.steps} status={run?.status} live />
              ) : busy === "starting" || live ? (
                <p className="flex items-center gap-2 text-sm text-ink-2">
                  <Spinner size={14} /> {live ? "Run accepted. Waiting for the first checkpoint..." : "Starting the run..."}
                </p>
              ) : (
                <EmptyState title="No run yet">Pick a preset or write a request, then run the agent.</EmptyState>
              )}
            </Section>
          </Stack>
        </div>

        <div className="min-w-0 border-t border-line pt-8 xl:border-t-0 xl:pl-6 xl:pt-0">
          <Stack>
            <Section title="Outcome">
              {run?.status === "AWAITING_APPROVAL" && (
                <div className="mb-4">
                  <Notice
                    tone="attention"
                    icon="pause"
                    title="Paused for a human. The side effect has not run."
                    actionsBelow
                    actions={
                      approverId ? (
                        <Button size="sm" variant="primary" onClick={() => void switchAndOpenInbox(approverId)}>
                          <Icon name="userCheck" size={13} /> Review as {displayName(catalog, session?.tenantId ?? "", approverId)}
                        </Button>
                      ) : (
                        <Button size="sm" onClick={() => router.push("/approvals")}>
                          Open HITL inbox
                        </Button>
                      )
                    }
                  >
                    An approver with the authority for this action decides in the HITL inbox.
                  </Notice>
                </div>
              )}
              {run ? <RunResult run={run} /> : <p className="text-sm text-ink-2">The final answer, the policy decision and the cost appear here.</p>}
              {run && !live && compareId && session?.userId !== compareId && (
                <div className="mt-4 flex flex-wrap items-center gap-3 border-t border-line pt-4">
                  <span className="text-meta text-ink-2">Same question, different clearance:</span>
                  <Button size="sm" onClick={() => void askAs(compareId)}>
                    Ask as {displayName(catalog, session?.tenantId ?? "", compareId)}
                  </Button>
                </div>
              )}
            </Section>
            {run && (
              <Section title="Citations" meta="Document, page and exact quote, checked against the retrieved text.">
                <Citations citations={run.citations} />
              </Section>
            )}
            {run && (
              <Section title="Guardrail signals">
                <SignalsPanel signals={run.signals} />
              </Section>
            )}
            {run && (
              <Section title="Retrieval" meta="Hybrid BM25 and vector search, reranked. RBAC is applied in the WHERE clause.">
                <RetrievalPanel run={run} />
              </Section>
            )}
            {run && run.evidence.length > 0 && (
              <Section title="System-of-record evidence" meta="Read-only tool calls the policy engine evaluates.">
                <ul className="divide-y divide-line border-y border-line">
                  {run.evidence.map((entry) => (
                    <li key={entry.step_key}>
                      <details className="group py-2">
                        <summary className="flex cursor-pointer list-none items-start gap-1.5 rounded-sm text-meta text-ink [&::-webkit-details-marker]:hidden">
                          <Icon name="chevronRight" size={12} className="mt-1 shrink-0 text-ink-3 transition-transform group-open:rotate-90" />
                          <span className="min-w-0">
                            <Mono className="text-ink">{entry.tool}</Mono> <Mono className="break-all text-ink-2">{JSON.stringify(entry.args)}</Mono>
                            {!entry.ok && <span className="font-semibold text-critical-ink"> failed</span>}
                          </span>
                        </summary>
                        <div className="mt-2">
                          <JsonBlock value={entry.output ?? entry.error} />
                        </div>
                      </details>
                    </li>
                  ))}
                </ul>
              </Section>
            )}
          </Stack>
        </div>
      </div>
    </>
  );
}
