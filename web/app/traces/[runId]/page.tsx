"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useEffect, useMemo, useState } from "react";

import { BarList, ChartCard, DataTable, StatTile, TickLabels, hoverProps, niceTicks, useTip } from "@/components/charts";
import { Icon, Spinner } from "@/components/Icon";
import { Citations, SignalsPanel, stepTitle } from "@/components/run";
import { Card, Chip, ErrorCallout, JsonBlock, Kv, PolicyBadge, StatusBadge } from "@/components/ui";
import { dateTime, humanize, ms, msTick, num, usd } from "@/lib/format";
import { displayName, useSession } from "@/lib/session";
import { ACTIVE_STATUSES, type StepView, type TraceView } from "@/lib/types";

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

function WaterfallPlot({ placed, total }: { placed: Placed[]; total: number }) {
  const tip = useTip();
  const { top: span, ticks } = niceTicks(total);
  return (
    <div>
      <div className="relative">
        <div className="pointer-events-none absolute inset-y-0" style={{ left: 232, right: 76 }}>
          {ticks.map((t) => (
            <div key={t} className="absolute inset-y-0 border-l border-grid" style={{ left: `${(t / span) * 100}%` }} />
          ))}
        </div>
        <div className="relative space-y-0.5">
          {placed.map(({ step, offset }) => {
            const failed = step.status !== "completed";
            return (
              <div
                key={`${step.seq}-${step.step_key}`}
                className="grid h-7 items-center gap-3 rounded-md hover:bg-surface-2 focus:bg-surface-2"
                style={{ gridTemplateColumns: "220px minmax(0,1fr) 64px" }}
                {...hoverProps(tip, {
                  value: ms(step.latency_ms),
                  label: `#${step.seq} ${stepTitle(step)}`,
                  extra: [
                    `starts at ${ms(offset)}`,
                    ...(step.model ? [`${step.model_tier ?? ""} · ${step.model}`] : []),
                    ...(step.input_tokens || step.output_tokens ? [`${num(step.input_tokens)} in / ${num(step.output_tokens)} out tokens`] : []),
                    ...(step.cost_usd > 0 ? [usd(step.cost_usd)] : []),
                  ],
                })}
              >
                <span className="flex min-w-0 items-center gap-1.5 pl-1 text-xs text-ink">
                  <span className="text-ink-2 tabular">#{step.seq}</span>
                  <span className="truncate">{stepTitle(step)}</span>
                  {failed && (
                    <span className="text-critical" title={step.status}>
                      <Icon name="octagon" size={12} />
                    </span>
                  )}
                </span>
                <div className="relative h-3.5">
                  <div
                    className="absolute inset-y-0 rounded-[4px]"
                    style={{
                      left: `${(offset / span) * 100}%`,
                      width: `${(step.latency_ms / span) * 100}%`,
                      minWidth: 2,
                      background: "var(--series-1)",
                    }}
                  />
                </div>
                <span className="text-right text-xs text-ink tabular">{ms(step.latency_ms)}</span>
              </div>
            );
          })}
        </div>
      </div>
      <div className="relative mt-1 h-4 text-[10px] text-ink-2 tabular" style={{ marginLeft: 232, marginRight: 76 }}>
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
  const evaluations = step.step_type === "policy" && Array.isArray(step.output?.evaluations) ? (step.output?.evaluations as Record<string, unknown>[]) : [];
  return (
    <details className="rounded-lg border border-line px-3 py-2">
      <summary className="flex cursor-pointer flex-wrap items-center gap-2 text-sm text-ink">
        <span className="text-xs text-ink-2 tabular">#{step.seq}</span>
        <span className="font-medium">{stepTitle(step)}</span>
        <span className="text-[11px] text-ink-2">ran in {step.state}</span>
        {step.model_tier && <Chip>{step.model_tier}</Chip>}
        <span className="ml-auto text-xs text-ink-2 tabular">
          {ms(step.latency_ms)}
          {step.cost_usd > 0 ? ` · ${usd(step.cost_usd)}` : ""}
        </span>
      </summary>
      <div className="mt-3 space-y-3">
        <dl className="grid grid-cols-2 gap-3 sm:grid-cols-4">
          <Kv label="Model">{step.model ?? "-"}</Kv>
          <Kv label="Provider">{step.provider ?? "-"}</Kv>
          <Kv label="Prompt version">{step.prompt_version ?? "-"}</Kv>
          <Kv label="Tokens in / out">
            {num(step.input_tokens)} / {num(step.output_tokens)}
          </Kv>
          <Kv label="Router reason">{step.route_reason ?? "-"}</Kv>
          <Kv label="PII tokenized">{step.redactions_applied}</Kv>
          <Kv label="Fallback / repairs">
            {step.fallback_used ? "fallback" : "no fallback"} · {step.schema_repairs}
          </Kv>
          <Kv label="Approver">{step.approver_id ?? "-"}</Kv>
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
              rule: <span className="font-mono">{String(e.rule_id)}</span>,
              decision: String(e.decision),
              matched: e.error ? `error: ${String(e.error)}` : e.matched ? "yes" : "no",
              reason: String(e.reason),
            }))}
          />
        )}
        {step.tool_io && (
          <div>
            <p className="mb-1 text-xs text-ink-2">Tool I/O</p>
            <JsonBlock value={step.tool_io} />
          </div>
        )}
        {step.citations.length > 0 && <Citations citations={step.citations} />}
        {step.output && step.step_type !== "policy" && (
          <div>
            <p className="mb-1 text-xs text-ink-2">Step output (as checkpointed)</p>
            <JsonBlock value={step.output} />
          </div>
        )}
        {step.error && <p className="text-sm text-ink">Error: {step.error}</p>}
      </div>
    </details>
  );
}

export default function TraceDetailPage() {
  const params = useParams<{ runId: string }>();
  const runId = params.runId;
  const { session, call, catalog } = useSession();
  const [trace, setTrace] = useState<TraceView | null>(null);
  const [error, setError] = useState<unknown>(null);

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
        if (ACTIVE_STATUSES.has(next.run.status)) timer = setTimeout(tick, 600);
      } catch (failure) {
        if (!cancelled) setError(failure);
      }
    };
    void tick();
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [runId, session, call]);

  const layout = useMemo(() => placeSteps(trace?.steps ?? []), [trace]);
  if (error !== null && !trace) {
    return (
      <div className="mx-auto max-w-2xl space-y-3">
        <ErrorCallout error={error} />
        <p className="text-sm text-ink-2">
          Runs are visible to their requester, approvers and view_all_runs roles. Other personas get the same 404 as a run that does not exist.
        </p>
      </div>
    );
  }
  if (!trace) {
    return (
      <p className="flex items-center gap-2 text-sm text-ink-2">
        <Spinner size={14} /> Loading trace...
      </p>
    );
  }

  const { run, steps, audit } = trace;
  const llmSteps = steps.filter((s) => s.step_type === "llm");
  const tiers = llmSteps.reduce<Record<string, number>>((acc, s) => {
    const key = s.model_tier ?? "unknown";
    acc[key] = (acc[key] ?? 0) + s.llm_calls;
    return acc;
  }, {});
  const redactions = (run.signals.pii_redactions ?? 0) + steps.reduce((acc, s) => acc + s.redactions_applied, 0);
  const wait = humanWait(steps);

  return (
    <div className="space-y-4">
      <Card
        title={
          <span className="flex flex-wrap items-center gap-2">
            <span>{humanize(run.workflow)}</span>
            <StatusBadge status={run.status} />
            <PolicyBadge decision={run.policy?.decision} />
            {run.outcome && <Chip>{run.outcome}</Chip>}
          </span>
        }
        subtitle={`Run ${run.id} · requested by ${displayName(catalog, run.tenant_id, run.requested_by)} · ${dateTime(run.created_at)} · router ${run.router_mode} · version ${run.version}`}
        actions={
          <Link href="/traces" className="text-xs font-medium text-accent-ink hover:underline">
            All runs
          </Link>
        }
      >
        {run.final_answer && <p className="whitespace-pre-wrap break-words text-sm text-ink">{run.final_answer}</p>}
      </Card>

      <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6">
        <StatTile label="Run cost" value={usd(run.total_cost_usd)} note={`${run.llm_calls} LLM call(s)`} />
        <StatTile label="Model latency" value={ms(run.total_latency_ms)} note="Sum of LLM step latency" />
        <StatTile label="Tokens in" value={num(run.total_input_tokens)} />
        <StatTile label="Tokens out" value={num(run.total_output_tokens)} />
        <StatTile label="PII tokenized" value={num(redactions)} note="Before any payload left the boundary" />
        <StatTile label="Checkpoints" value={num(steps.length)} note="Optimistic-lock version = steps" />
      </div>

      <div className="grid items-start gap-4 xl:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
        <ChartCard
          title="Execution waterfall"
          subtitle="Each bar is a durable checkpoint, placed after the steps before it (the state machine runs one step at a time)."
          footnote={wait !== null ? `Excludes ${ms(wait)} spent waiting for a human decision between the policy check and the decision.` : undefined}
          table={
            <DataTable
              caption="Steps"
              columns={[
                { key: "seq", label: "#" },
                { key: "step", label: "Step" },
                { key: "tier", label: "Tier" },
                { key: "start", label: "Starts at", align: "right" },
                { key: "latency", label: "Latency", align: "right" },
                { key: "tokens", label: "Tokens in/out", align: "right" },
                { key: "cost", label: "Cost", align: "right" },
              ]}
              rows={layout.placed.map(({ step, offset }) => ({
                seq: step.seq,
                step: stepTitle(step),
                tier: step.model_tier ?? "-",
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

        <ChartCard
          title="Cost by model call"
          subtitle={`Tier mix: ${Object.entries(tiers).map(([tier, calls]) => `${calls} ${tier}`).join(", ") || "no LLM calls"}`}
          table={
            <DataTable
              caption="Cost by LLM step"
              columns={[
                { key: "step", label: "Step" },
                { key: "tier", label: "Tier / model" },
                { key: "tokens", label: "Tokens in/out", align: "right" },
                { key: "cost", label: "Cost", align: "right" },
              ]}
              rows={llmSteps.map((s) => ({
                step: humanize(s.step_key),
                tier: `${s.model_tier ?? "-"} / ${s.model ?? "-"}`,
                tokens: `${num(s.input_tokens)} / ${num(s.output_tokens)}`,
                cost: usd(s.cost_usd),
              }))}
            />
          }
        >
          {llmSteps.length > 0 ? (
            <BarList
              rows={llmSteps.map((s) => ({
                key: `${s.seq}`,
                label: `${humanize(s.step_key)} (${s.model_tier ?? "?"})`,
                value: s.cost_usd,
                display: usd(s.cost_usd),
                extra: [`${num(s.input_tokens)} in / ${num(s.output_tokens)} out tokens`, s.route_reason ?? ""].filter(Boolean),
              }))}
            />
          ) : (
            <p className="text-sm text-ink-2">No model calls in this run.</p>
          )}
          {llmSteps.length > 0 && (
            <div className="mt-4 border-t border-line pt-3">
              <p className="mb-2 text-xs font-medium text-ink">Router decisions</p>
              <ul className="space-y-2">
                {llmSteps.map((s) => (
                  <li key={s.seq} className="text-xs">
                    <p className="flex flex-wrap items-center gap-1.5 text-ink">
                      <span className="text-ink-2 tabular">#{s.seq}</span>
                      <span className="font-medium">{humanize(s.step_key)}</span>
                      <Icon name="arrowRight" size={11} />
                      <Chip>{s.model_tier ?? "?"}</Chip>
                      <span className="font-mono text-ink-2">{s.model ?? "-"}</span>
                      {s.fallback_used && <Chip>fallback</Chip>}
                    </p>
                    <p className="mt-0.5 text-ink-2">
                      {s.route_reason ?? "no router reason recorded"} · {num(s.input_tokens)} in / {num(s.output_tokens)} out · {usd(s.cost_usd)}
                    </p>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </ChartCard>
      </div>

      <div className="grid gap-4 xl:grid-cols-2">
        <Card title="Step inspector" subtitle="Router decisions, tool I/O, policy evaluations and checkpointed outputs">
          <div className="space-y-2">
            {steps.map((step) => (
              <StepInspector key={`${step.seq}-${step.step_key}`} step={step} />
            ))}
          </div>
        </Card>
        <div className="space-y-4">
          {run.policy && (
            <Card title="Policy trace" subtitle={`${run.policy.tool}: most restrictive matching rule wins`}>
              <DataTable
                caption="Policy evaluations"
                columns={[
                  { key: "rule", label: "Rule" },
                  { key: "decision", label: "If matched" },
                  { key: "matched", label: "Matched" },
                ]}
                rows={run.policy.evaluations.map((e) => ({
                  rule: <span className={`font-mono ${e.matched ? "font-semibold" : ""}`}>{e.rule_id}</span>,
                  decision: e.decision,
                  matched: e.error ? `error (fails closed): ${e.error}` : e.matched ? "yes" : "no",
                }))}
              />
            </Card>
          )}
          <Card title="Guardrails and PII">
            <SignalsPanel signals={run.signals} />
            <ul className="mt-3 space-y-1 text-xs text-ink-2">
              {steps
                .filter((s) => s.redactions_applied > 0)
                .map((s) => (
                  <li key={s.seq}>
                    #{s.seq} {stepTitle(s)}: {s.redactions_applied} value(s) tokenized
                  </li>
                ))}
            </ul>
          </Card>
          <Card title="Audit timeline" subtitle="Append-only events for this run">
            <ol className="space-y-2">
              {audit.map((event, index) => (
                <li key={`${event.action}-${index}`} className="border-l-2 border-axis pl-3">
                  <p className="text-sm text-ink">
                    <span className="font-mono">{event.action}</span> <span className="text-xs text-ink-2">by {event.actor}</span>
                  </p>
                  <p className="text-[11px] text-ink-2">{dateTime(event.created_at)}</p>
                  {Object.keys(event.details).length > 0 && (
                    <details className="mt-1">
                      <summary className="cursor-pointer text-[11px] text-ink-2">details</summary>
                      <JsonBlock value={event.details} maxHeight={180} />
                    </details>
                  )}
                </li>
              ))}
            </ol>
          </Card>
        </div>
      </div>
    </div>
  );
}
