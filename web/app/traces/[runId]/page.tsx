"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useEffect, useMemo, useState } from "react";

import { BarList, ChartCard, DataTable, Legend, TickLabels, hoverProps, niceTicks, useTip } from "@/components/charts";
import { Icon } from "@/components/Icon";
import { AnswerText, Citations, SignalsPanel, stepIcon, stepTitle } from "@/components/run";
import {
  ErrorNotice,
  Figure,
  JsonBlock,
  Kv,
  Loading,
  Mono,
  PolicyBadge,
  Section,
  SignedOut,
  Skeleton,
  StatusBadge,
  runStatusLabel,
} from "@/components/ui";
import { dateTime, humanize, ms, msTick, num, usd } from "@/lib/format";
import { displayName, useSession } from "@/lib/session";
import { ACTIVE_STATUSES, type StepView, type TraceView } from "@/lib/types";

const POLL_MS = 600;

// Bars are shaded by the model tier that ran the step (the validated ordinal gray ramp in globals.css).
const TIERS = [
  { key: "frontier", label: "Frontier model", color: "var(--tier-frontier)" },
  { key: "fast", label: "Fast model", color: "var(--tier-fast)" },
  { key: "none", label: "No model call", color: "var(--tier-none)" },
];

function tierOf(step: StepView): string {
  return step.model_tier === "frontier" || step.model_tier === "fast" ? step.model_tier : "none";
}

interface Placed {
  step: StepView;
  offset: number;
}

function placeSteps(steps: StepView[]): { placed: Placed[]; total: number } {
  let cursor = 0;
  const placed = steps.map((step) => {
    const item = { step, offset: cursor };
    cursor += step.latency_ms;
    return item;
  });
  return { placed, total: cursor };
}

// The label column narrows on a phone so the bars keep room; labels truncate and carry their full text as a title.
const LABEL_W = "var(--label-w)";
const VALUE_W = 64;

function WaterfallPlot({ placed, total }: { placed: Placed[]; total: number }) {
  const tip = useTip();
  const { top: span, ticks } = niceTicks(total);
  const color = Object.fromEntries(TIERS.map((t) => [t.key, t.color]));
  return (
    <div className="[--label-w:128px] sm:[--label-w:220px]">
      <div className="relative">
        <div className="pointer-events-none absolute inset-y-0" style={{ left: `calc(${LABEL_W} + 12px)`, right: VALUE_W + 12 }}>
          {ticks.map((t) => (
            <div key={t} className="absolute inset-y-0 border-l border-grid" style={{ left: `${(t / span) * 100}%` }} />
          ))}
        </div>
        <div className="relative">
          {placed.map(({ step, offset }) => {
            const failed = step.status !== "completed";
            return (
              <div
                key={`${step.seq}-${step.step_key}`}
                className="grid h-7 items-center gap-3 rounded-md hover:bg-subtle focus:bg-subtle"
                style={{ gridTemplateColumns: `${LABEL_W} minmax(0,1fr) ${VALUE_W}px` }}
                {...hoverProps(tip, {
                  value: ms(step.latency_ms),
                  label: `Step ${step.seq}: ${stepTitle(step)}`,
                  extra: [
                    `Starts at ${ms(offset)}`,
                    ...(step.model ? [`${humanize(step.model_tier ?? "")} tier, ${step.model}`] : []),
                    ...(step.input_tokens || step.output_tokens ? [`${num(step.input_tokens)} in / ${num(step.output_tokens)} out tokens`] : []),
                    ...(step.cost_usd > 0 ? [usd(step.cost_usd)] : []),
                    ...(failed ? [`Status: ${step.status}`] : []),
                  ],
                })}
              >
                <span className="flex min-w-0 items-center gap-2 pl-1 text-meta text-ink">
                  <span className="w-5 shrink-0 text-right font-mono text-xs text-ink-3">{step.seq}</span>
                  <span className="truncate" title={stepTitle(step)}>
                    {stepTitle(step)}
                  </span>
                  {failed && <Icon name="octagon" size={12} className="shrink-0 text-critical" />}
                </span>
                <div className="relative h-3.5">
                  <div
                    className="absolute inset-y-0 rounded-[4px]"
                    style={{
                      left: `${(offset / span) * 100}%`,
                      width: `${(step.latency_ms / span) * 100}%`,
                      minWidth: 2,
                      background: color[tierOf(step)],
                    }}
                  />
                </div>
                <span className="pr-1 text-right text-meta text-ink">{ms(step.latency_ms)}</span>
              </div>
            );
          })}
        </div>
      </div>
      <div className="relative mt-1 h-4 text-xs text-ink-2" style={{ marginLeft: `calc(${LABEL_W} + 12px)`, marginRight: VALUE_W + 12 }}>
        <TickLabels ticks={ticks} top={span} format={msTick} />
      </div>
    </div>
  );
}

function humanWait(steps: StepView[]): number | null {
  const policy = steps.find((s) => s.step_type === "policy");
  const decision = steps.find((s) => s.step_type === "hitl");
  if (!policy || !decision) return null;
  return Math.max(0, new Date(decision.started_at).getTime() - new Date(policy.finished_at).getTime());
}

function StepInspector({ step }: { step: StepView }) {
  const failed = step.status !== "completed";
  const evaluations =
    step.step_type === "policy" && Array.isArray(step.output?.evaluations) ? (step.output?.evaluations as Record<string, unknown>[]) : [];
  return (
    <li className="grid grid-cols-[2rem_minmax(0,1fr)]">
      <span className="pr-3 pt-2.5 text-right font-mono text-xs leading-5 text-ink-3">{step.seq}</span>
      <details className="group min-w-0 border-b border-l border-line pl-3">
        <summary className="flex cursor-pointer list-none items-center gap-2 rounded-sm py-2.5 text-sm text-ink [&::-webkit-details-marker]:hidden">
          <Icon name="chevronRight" size={13} className="shrink-0 text-ink-3 transition-transform group-open:rotate-90" />
          <Icon name={stepIcon(step)} size={14} className={`shrink-0 ${failed ? "text-critical" : "text-ink-2"}`} />
          <span className="min-w-0 break-words">{stepTitle(step)}</span>
          <span className="hidden shrink-0 sm:inline" title={`State machine state: ${runStatusLabel(step.state)}`}>
            <Mono className="text-ink-3">{step.state}</Mono>
          </span>
          <span className="ml-auto shrink-0 pl-2 text-right text-meta text-ink-2">
            {ms(step.latency_ms)}
            {step.cost_usd > 0 && <span className="ml-3">{usd(step.cost_usd)}</span>}
          </span>
        </summary>
        <div className="space-y-4 pb-4 pl-5 pt-1">
          <dl className="grid grid-cols-2 gap-x-6 gap-y-3 sm:grid-cols-4">
            <Kv label="Model" title={step.model ?? undefined}>
              {step.model ?? "None"}
            </Kv>
            <Kv label="Provider">{step.provider ?? "None"}</Kv>
            <Kv label="Prompt version">{step.prompt_version ?? "None"}</Kv>
            <Kv label="Tokens in / out">
              {num(step.input_tokens)} / {num(step.output_tokens)}
            </Kv>
            <Kv label="Router reason" title={step.route_reason ?? undefined}>
              {step.route_reason ?? "None"}
            </Kv>
            <Kv label="PII tokenized">{step.redactions_applied}</Kv>
            <Kv label="Fallback and repairs">
              {step.fallback_used ? "Fallback used" : "No fallback"}, {step.schema_repairs} repair(s)
            </Kv>
            <Kv label="Approver">{step.approver_id ?? "None"}</Kv>
          </dl>
          {evaluations.length > 0 && (
            <DataTable
              caption="Policy rule evaluations"
              columns={[
                { key: "rule", label: "Rule" },
                { key: "decision", label: "Decision" },
                { key: "matched", label: "Matched" },
                { key: "reason", label: "Reason" },
              ]}
              rows={evaluations.map((e) => ({
                rule: <Mono className="text-ink">{String(e.rule_id)}</Mono>,
                decision: <Mono>{String(e.decision)}</Mono>,
                matched: e.error ? `Error: ${String(e.error)}` : e.matched ? "Yes" : "No",
                reason: String(e.reason),
              }))}
            />
          )}
          {step.tool_io && (
            <div>
              <h4 className="mb-1.5 text-meta font-semibold text-ink">Tool input and output</h4>
              <JsonBlock value={step.tool_io} />
            </div>
          )}
          {step.citations.length > 0 && <Citations citations={step.citations} />}
          {step.output && step.step_type !== "policy" && (
            <div>
              <h4 className="mb-1.5 text-meta font-semibold text-ink">Step output, as checkpointed</h4>
              <JsonBlock value={step.output} />
            </div>
          )}
          {step.error && <p className="text-sm text-ink">Error: {step.error}</p>}
        </div>
      </details>
    </li>
  );
}

function TraceSkeleton() {
  return (
    <Loading label="Loading trace" className="space-y-8">
      <div className="space-y-3">
        <Skeleton className="h-3 w-16" />
        <Skeleton className="h-7 w-72" />
        <Skeleton className="h-4 w-full max-w-2xl" />
      </div>
      <div className="grid grid-cols-2 gap-y-6 md:grid-cols-3 xl:grid-cols-6">
        {Array.from({ length: 6 }, (_, i) => (
          <div key={i} className="border-l border-line pl-4">
            <Skeleton className="h-3 w-20" />
            <Skeleton className="mt-2 h-7 w-24" />
          </div>
        ))}
      </div>
      <Skeleton className="h-72 w-full" />
    </Loading>
  );
}

export default function TraceDetailPage() {
  const params = useParams<{ runId: string }>();
  const runId = params.runId;
  const { session, sessionStatus, call, catalog } = useSession();
  const [trace, setTrace] = useState<TraceView | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [pollKey, setPollKey] = useState(0);

  useEffect(() => {
    if (!session || !runId) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const tick = async () => {
      try {
        const next = await call<TraceView>(`/api/v1/runs/${runId}/trace`);
        if (cancelled) return;
        setTrace(next);
        setError(null);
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
  }, [runId, session, call, pollKey]);

  const layout = useMemo(() => placeSteps(trace?.steps ?? []), [trace]);
  const retry = () => setPollKey((key) => key + 1);

  if (!session && sessionStatus === "failed") return <SignedOut />;
  if (error !== null && !trace) {
    return (
      <div className="max-w-2xl space-y-3">
        <Link href="/traces" className="link inline-flex min-h-6 items-center text-meta text-ink-2">
          All runs
        </Link>
        <ErrorNotice error={error} onRetry={retry} />
        <p className="text-meta text-ink-2">
          Runs are visible to their requester, to approvers and to roles with view_all_runs. Other personas get the same 404 as a run that
          does not exist.
        </p>
      </div>
    );
  }
  if (!trace) return <TraceSkeleton />;

  const { run, steps, audit } = trace;
  const llmSteps = steps.filter((s) => s.step_type === "llm");
  const tiers = llmSteps.reduce<Record<string, number>>((acc, s) => {
    const key = s.model_tier ?? "unknown";
    acc[key] = (acc[key] ?? 0) + s.llm_calls;
    return acc;
  }, {});
  const tierMix = Object.entries(tiers)
    .map(([tier, calls]) => `${calls} ${tier}`)
    .join(", ");
  const redactions = (run.signals.pii_redactions ?? 0) + steps.reduce((acc, s) => acc + s.redactions_applied, 0);
  const wait = humanWait(steps);
  const tiersPresent = new Set(steps.map(tierOf));

  return (
    <div className="space-y-10">
      <header>
        <Link href="/traces" className="link inline-flex min-h-6 items-center text-meta text-ink-2">
          All runs
        </Link>
        <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-2">
          <h1 className="text-xl font-semibold text-ink">{humanize(run.workflow)}</h1>
          <StatusBadge status={run.status} />
          <PolicyBadge decision={run.policy?.decision} />
          {run.outcome && <Mono title="Outcome">{run.outcome}</Mono>}
        </div>
        <dl className="mt-4 grid grid-cols-2 gap-x-8 gap-y-3 sm:grid-cols-3 lg:grid-cols-[minmax(0,2.2fr)_repeat(4,minmax(0,1fr))]">
          <Kv label="Run ID" title={run.id}>
            <Mono className="text-ink">{run.id}</Mono>
          </Kv>
          <Kv label="Requested by">{displayName(catalog, run.tenant_id, run.requested_by)}</Kv>
          <Kv label="Created" title={run.created_at}>
            {dateTime(run.created_at)}
          </Kv>
          <Kv label="Router">{humanize(run.router_mode)}</Kv>
          <Kv label="Version">{run.version}</Kv>
        </dl>
        {run.final_answer && (
          <AnswerText text={run.final_answer} className="mt-5 max-w-[90ch]" />
        )}
      </header>

      <dl className="grid grid-cols-2 gap-y-6 md:grid-cols-3 xl:grid-cols-6">
        <Figure label="Run cost" value={usd(run.total_cost_usd)} note={`${run.llm_calls} LLM call(s)`} />
        <Figure label="Model latency" value={ms(run.total_latency_ms)} note="Sum of LLM step latency" />
        <Figure label="Tokens in" value={num(run.total_input_tokens)} />
        <Figure label="Tokens out" value={num(run.total_output_tokens)} />
        <Figure label="PII tokenized" value={num(redactions)} note="Before any payload left the boundary" />
        <Figure label="Checkpoints" value={num(steps.length)} note="One per committed step" />
      </dl>

      <div className="grid items-start gap-x-12 gap-y-10 xl:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
        <ChartCard
          title="Execution waterfall"
          subtitle="Each bar is a durable checkpoint, placed after the steps before it: the state machine runs one step at a time."
          legend={<Legend items={TIERS.filter((t) => tiersPresent.has(t.key))} />}
          footnote={wait !== null ? `Excludes ${ms(wait)} spent waiting for a human decision between the policy check and the decision.` : undefined}
          table={
            <DataTable
              caption="Steps"
              columns={[
                { key: "seq", label: "Step" },
                { key: "step", label: "Name" },
                { key: "tier", label: "Tier" },
                { key: "start", label: "Starts at", align: "right" },
                { key: "latency", label: "Latency", align: "right" },
                { key: "tokens", label: "Tokens in / out", align: "right" },
                { key: "cost", label: "Cost", align: "right" },
              ]}
              rows={layout.placed.map(({ step, offset }) => ({
                seq: step.seq,
                step: stepTitle(step),
                tier: step.model_tier ? humanize(step.model_tier) : "None",
                start: ms(offset),
                latency: ms(step.latency_ms),
                tokens: `${num(step.input_tokens)} / ${num(step.output_tokens)}`,
                cost: usd(step.cost_usd),
              }))}
            />
          }
        >
          <WaterfallPlot placed={layout.placed} total={layout.total} />
        </ChartCard>

        <div className="space-y-8">
          <ChartCard
            title="Cost by model call"
            subtitle={llmSteps.length > 0 ? `Tier mix: ${tierMix}.` : "No LLM calls."}
            table={
              <DataTable
                caption="Cost by LLM step"
                columns={[
                  { key: "step", label: "Step" },
                  { key: "tier", label: "Tier and model" },
                  { key: "tokens", label: "Tokens in / out", align: "right" },
                  { key: "cost", label: "Cost", align: "right" },
                ]}
                rows={llmSteps.map((s) => ({
                  step: humanize(s.step_key),
                  tier: `${humanize(s.model_tier ?? "unknown")}, ${s.model ?? "no model"}`,
                  tokens: `${num(s.input_tokens)} / ${num(s.output_tokens)}`,
                  cost: usd(s.cost_usd),
                }))}
              />
            }
          >
            {llmSteps.length > 0 ? (
              <BarList
                labelWidth={150}
                rows={llmSteps.map((s) => ({
                  key: `${s.seq}`,
                  label: `${humanize(s.step_key)} (${s.model_tier ?? "unknown"})`,
                  value: s.cost_usd,
                  display: usd(s.cost_usd),
                  extra: [`${num(s.input_tokens)} in / ${num(s.output_tokens)} out tokens`, s.route_reason ?? ""].filter(Boolean),
                }))}
              />
            ) : (
              <p className="text-sm text-ink-2">No model calls in this run.</p>
            )}
          </ChartCard>
          {llmSteps.length > 0 && (
            <Section title="Router decisions" meta="Which tier each model call went to, and the rule that sent it there.">
              <ul className="divide-y divide-line border-y border-line">
                {llmSteps.map((s) => (
                  <li key={s.seq} className="grid grid-cols-[2rem_minmax(0,1fr)] py-2.5">
                    <span className="pr-3 text-right font-mono text-xs leading-5 text-ink-3">{s.seq}</span>
                    <div className="min-w-0 text-meta">
                      <p className="flex flex-wrap items-baseline gap-x-2 text-ink">
                        <span>{humanize(s.step_key)}</span>
                        <span className="text-ink-2">to the {s.model_tier ?? "unknown"} tier</span>
                        <Mono>{s.model ?? "no model"}</Mono>
                        {s.fallback_used && <span className="text-ink-2">(fallback)</span>}
                      </p>
                      <p className="mt-0.5 flex flex-wrap gap-x-4 text-ink-2">
                        <span>{s.route_reason ?? "No router reason recorded."}</span>
                        <span>
                          {num(s.input_tokens)} in / {num(s.output_tokens)} out tokens
                        </span>
                        <span>{usd(s.cost_usd)}</span>
                      </p>
                    </div>
                  </li>
                ))}
              </ul>
            </Section>
          )}
        </div>
      </div>

      <div className="grid items-start gap-x-12 gap-y-10 xl:grid-cols-2">
        {/* The two chronological records, checkpoints and audit events, share a column; the policy and guardrail
            verdicts share the other. */}
        <div className="divide-y divide-line *:py-8 *:first:pt-0 *:last:pb-0">
          <Section title="Step inspector" meta="Open a checkpoint for its router decision, tool input and output, policy evaluations and checkpointed output.">
            <ol>
              {steps.map((step) => (
                <StepInspector key={`${step.seq}-${step.step_key}`} step={step} />
              ))}
            </ol>
          </Section>
          <Section title="Audit timeline" meta="Append-only events for this run.">
            <ol className="divide-y divide-line border-y border-line">
              {audit.map((event, index) => (
                <li key={`${event.action}-${index}`} className="py-2.5">
                  <p className="flex flex-wrap items-baseline gap-x-2 text-meta">
                    <Mono className="text-ink">{event.action}</Mono>
                    <span className="text-ink-2" title={event.actor}>
                      by {displayName(catalog, run.tenant_id, event.actor)}
                    </span>
                    <span className="ml-auto text-ink-2">{dateTime(event.created_at)}</span>
                  </p>
                  {Object.keys(event.details).length > 0 && (
                    <details className="group mt-1">
                      <summary className="flex min-h-6 w-fit cursor-pointer list-none items-center gap-1.5 rounded-sm text-meta text-ink-2 [&::-webkit-details-marker]:hidden">
                        <Icon name="chevronRight" size={12} className="shrink-0 text-ink-3 transition-transform group-open:rotate-90" />
                        Details
                      </summary>
                      <div className="mt-2">
                        <JsonBlock value={event.details} maxHeight={180} />
                      </div>
                    </details>
                  )}
                </li>
              ))}
            </ol>
          </Section>
        </div>
        <div className="divide-y divide-line *:py-8 *:first:pt-0 *:last:pb-0">
          {run.policy && (
            <Section title="Policy trace" meta={`${run.policy.tool}: the most restrictive matching rule wins.`}>
              <DataTable
                caption="Policy evaluations"
                columns={[
                  { key: "rule", label: "Rule" },
                  { key: "decision", label: "If matched" },
                  { key: "matched", label: "Matched" },
                ]}
                rows={run.policy.evaluations.map((e) => ({
                  rule: <Mono className={e.matched ? "font-semibold text-ink" : "text-ink-2"}>{e.rule_id}</Mono>,
                  decision: <Mono>{e.decision}</Mono>,
                  matched: e.error ? `Error, fails closed: ${e.error}` : e.matched ? "Yes" : "No",
                }))}
              />
            </Section>
          )}
          <Section title="Guardrails and PII">
            <SignalsPanel signals={run.signals} />
            {steps.some((s) => s.redactions_applied > 0) && (
              <ul className="mt-3 space-y-1 text-meta text-ink-2">
                {steps
                  .filter((s) => s.redactions_applied > 0)
                  .map((s) => (
                    <li key={s.seq}>
                      Step {s.seq}, {stepTitle(s)}: {s.redactions_applied} value(s) tokenized
                    </li>
                  ))}
              </ul>
            )}
          </Section>
        </div>
      </div>
    </div>
  );
}
