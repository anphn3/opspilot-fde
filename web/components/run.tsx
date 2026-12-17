"use client";

import Link from "next/link";

import { humanize, ms, num, usd } from "@/lib/format";
import { ACTIVE_STATUSES, type Citation, type JsonObject, type RunView, type Signals, type StepView } from "@/lib/types";

import { Icon, Spinner, type IconName } from "./Icon";
import { Chip, Kv, PolicyBadge, StatusBadge } from "./ui";

const STEP_ICON: Record<string, IconName> = {
  authorize: "lock",
  llm: "cpu",
  retrieval: "search",
  tool: "tool",
  policy: "shield",
  commit: "bolt",
  hitl: "userCheck",
  failure: "octagon",
};

function argSummary(args: JsonObject | undefined): string {
  if (!args) return "";
  return Object.entries(args)
    .filter(([key]) => key !== "memo" && key !== "description")
    .map(([key, value]) => `${key}=${typeof value === "string" ? value : JSON.stringify(value)}`)
    .join(" ");
}

export function stepTitle(step: StepView): string {
  const tool = step.tool_io?.tool;
  switch (step.step_type) {
    case "authorize":
      return "Authorize (RBAC)";
    case "llm":
      return `LLM: ${humanize(step.step_key)}`;
    case "retrieval":
      return "Retrieve (hybrid RAG, RBAC pre-filtered)";
    case "tool":
      return `Evidence: ${tool ?? step.step_key}`;
    case "policy":
      return "Policy engine";
    case "commit":
      return `Commit: ${tool ?? "action"}`;
    case "hitl":
      return step.step_key === "approval_expired" ? "Approval expired" : "Human decision";
    case "failure":
      return "Failure";
    default:
      return humanize(step.step_key);
  }
}

function StepDetail({ step }: { step: StepView }) {
  const out = step.output ?? {};
  const io = step.tool_io;
  if (step.step_type === "authorize") {
    return <span>{out.permitted ? `Permitted as ${String(out.role)}` : `Not permitted for role ${String(out.role)}`}</span>;
  }
  if (step.step_type === "llm") {
    return (
      <span className="flex flex-wrap items-center gap-1.5">
        {step.model_tier && <Chip title="Model tier">{step.model_tier}</Chip>}
        {step.model && <Chip title="Model">{step.model}</Chip>}
        {step.route_reason && <span>{step.route_reason}</span>}
        {step.fallback_used && <Chip>fallback</Chip>}
        {step.schema_repairs > 0 && <Chip>{step.schema_repairs} schema repair(s)</Chip>}
      </span>
    );
  }
  if (step.step_type === "retrieval") {
    const chunks = Array.isArray(out.chunks) ? out.chunks.length : 0;
    return (
      <span>
        {num(Number(out.considered ?? 0))} authorized candidates, {chunks} chunks kept <Chip>{String(out.backend ?? "")}</Chip>
      </span>
    );
  }
  if (step.step_type === "tool" && io) {
    return (
      <span className="font-mono text-[11.5px]">
        {argSummary(io.args)} {io.ok === false ? `-> ${io.error_code ?? "error"}` : ""}
      </span>
    );
  }
  if (step.step_type === "policy") {
    const decision = step.policy_decision?.decision ?? (out.decision as string | undefined);
    const rules = step.policy_decision?.matched_rules ?? [];
    return (
      <span className="flex flex-wrap items-center gap-1.5">
        <PolicyBadge decision={decision} />
        {rules.map((rule) => (
          <Chip key={rule}>{rule}</Chip>
        ))}
      </span>
    );
  }
  if (step.step_type === "commit" && io) {
    if (io.executed === false) return <span>Not executed: the system of record changed after the decision.</span>;
    const flags = [io.replayed ? "replayed from idempotency store" : "", io.reconciled ? "reconciled with the ERP" : ""].filter(Boolean);
    return (
      <span className="flex flex-wrap items-center gap-1.5">
        <span>{io.ok ? "Executed once" : `Failed: ${io.error ?? io.error_code}`}</span>
        {flags.map((flag) => (
          <Chip key={flag}>{flag}</Chip>
        ))}
        {(io.verified_unchanged?.length ?? 0) > 0 && (
          <Chip title={io.verified_unchanged?.join(", ")}>{io.verified_unchanged?.length} fields re-verified</Chip>
        )}
      </span>
    );
  }
  if (step.step_type === "hitl") {
    return <span>{step.approver_id ? `Decided by ${step.approver_id}` : "No decision"}</span>;
  }
  return step.error ? <span>{step.error}</span> : null;
}

export function StepTimeline({ steps, status, live }: { steps: StepView[]; status?: RunView["status"]; live?: boolean }) {
  const running = status ? ACTIVE_STATUSES.has(status) : false;
  return (
    <ol className="relative space-y-1.5">
      {steps.map((step) => {
        const failed = step.status !== "completed";
        return (
          <li key={`${step.seq}-${step.step_key}`} className={`${live ? "step-in" : ""} flex gap-3 rounded-lg border border-line bg-surface px-3 py-2`}>
            <span className={`mt-0.5 ${failed ? "text-critical" : "text-accent"}`}>
              <Icon name={STEP_ICON[step.step_type] ?? "info"} size={16} />
            </span>
            <div className="min-w-0 flex-1">
              <div className="flex items-baseline justify-between gap-3">
                <p className="text-sm font-medium text-ink">
                  <span className="mr-1.5 text-xs text-ink-2 tabular">#{step.seq}</span>
                  {stepTitle(step)}
                  {failed && <span className="ml-2 text-xs font-normal text-ink-2">({step.status})</span>}
                </p>
                <p className="shrink-0 text-xs text-ink-2 tabular">
                  {ms(step.latency_ms)}
                  {step.cost_usd > 0 && ` · ${usd(step.cost_usd)}`}
                </p>
              </div>
              <div className="mt-0.5 text-xs text-ink-2">
                <StepDetail step={step} />
              </div>
              {step.redactions_applied > 0 && (
                <p className="mt-1 flex items-center gap-1 text-xs text-ink-2">
                  <Icon name="eyeOff" size={12} /> {step.redactions_applied} PII value(s) tokenized before leaving the boundary
                </p>
              )}
              {step.error && step.step_type !== "failure" && <p className="mt-1 text-xs text-ink">{step.error}</p>}
            </div>
          </li>
        );
      })}
      {running && (
        <li className="flex items-center gap-2 px-3 py-2 text-xs text-ink-2">
          <Spinner size={13} /> Next checkpoint: {humanize(status ?? "")}...
        </li>
      )}
    </ol>
  );
}

export function Citations({ citations }: { citations: Citation[] }) {
  if (citations.length === 0) return <p className="text-sm text-ink-2">No citations.</p>;
  return (
    <ul className="space-y-2">
      {citations.map((citation, index) => (
        <li key={`${citation.chunk_id ?? citation.doc_id}-${index}`} className="rounded-lg border border-line px-3 py-2">
          <div className="flex flex-wrap items-center gap-1.5 text-xs text-ink-2">
            <Icon name="doc" size={13} />
            <span className="font-mono text-ink">{citation.doc_id}</span>
            <span>p. {citation.page}</span>
            {citation.section && <span>· {citation.section}</span>}
            {citation.version_status && <Chip>{citation.version_status}</Chip>}
          </div>
          <blockquote className="mt-1 border-l-2 border-axis pl-2 text-sm text-ink">&ldquo;{citation.quote}&rdquo;</blockquote>
        </li>
      ))}
    </ul>
  );
}

export function SignalsPanel({ signals }: { signals: Signals }) {
  const findings = signals.findings ?? [];
  return (
    <div className="space-y-2 text-sm">
      <div className="flex flex-wrap gap-2">
        <span className="inline-flex items-center gap-1.5 text-ink">
          <span className={signals.injection_detected ? "text-warning" : "text-good"}>
            <Icon name={signals.injection_detected ? "triangle" : "shieldCheck"} size={14} />
          </span>
          {signals.injection_detected ? `Injection tripwire: ${findings.length} finding(s)` : "No injection findings"}
        </span>
        <span className="inline-flex items-center gap-1.5 text-ink">
          <span className="text-accent">
            <Icon name="eyeOff" size={14} />
          </span>
          {signals.pii_redactions ?? 0} PII value(s) in the request tokenized
        </span>
      </div>
      {findings.length > 0 && (
        <ul className="space-y-1.5">
          {findings.map((finding, index) => (
            <li key={`${finding.pattern_id}-${index}`} className="rounded-lg bg-surface-2 px-2.5 py-1.5 text-xs">
              <span className="font-mono text-ink">{finding.pattern_id}</span>
              <span className="text-ink-2"> in {finding.source}: </span>
              {finding.excerpt ? (
                <span className="text-ink">&hellip;{finding.excerpt}&hellip;</span>
              ) : (
                <span className="text-ink">{finding.description}</span>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function RunTotals({ run }: { run: RunView }) {
  return (
    <dl className="grid grid-cols-2 gap-3 sm:grid-cols-5">
      <Kv label="Cost">{usd(run.total_cost_usd)}</Kv>
      <Kv label="Model latency">{ms(run.total_latency_ms)}</Kv>
      <Kv label="Tokens in / out">
        {num(run.total_input_tokens)} / {num(run.total_output_tokens)}
      </Kv>
      <Kv label="LLM calls">{run.llm_calls}</Kv>
      <Kv label="Router">{run.router_mode}</Kv>
    </dl>
  );
}

export function RunResult({ run }: { run: RunView }) {
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-2">
        <StatusBadge status={run.status} />
        <PolicyBadge decision={run.policy?.decision} />
        {run.outcome && <Chip title="Outcome">{run.outcome}</Chip>}
        <Link href={`/traces/${run.id}`} className="ml-auto inline-flex items-center gap-1 text-xs font-medium text-accent-ink hover:underline">
          Trace waterfall <Icon name="arrowRight" size={12} />
        </Link>
      </div>
      {run.final_answer && <p className="whitespace-pre-wrap break-words text-sm leading-relaxed text-ink">{run.final_answer}</p>}
      {run.policy && run.policy.reasons.length > 0 && (
        <ul className="space-y-1 text-xs text-ink-2">
          {run.policy.reasons.map((reason) => (
            <li key={reason} className="flex gap-1.5">
              <Icon name="shield" size={12} className="mt-0.5 shrink-0" /> {reason}
            </li>
          ))}
        </ul>
      )}
      <RunTotals run={run} />
    </div>
  );
}
