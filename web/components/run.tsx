"use client";

import Link from "next/link";
import { Fragment, type ReactNode } from "react";

import { humanize, ms, num, phrase, usd } from "@/lib/format";
import { displayName, useSession } from "@/lib/session";
import { ACTIVE_STATUSES, type Citation, type JsonObject, type RunView, type Signals, type StepView } from "@/lib/types";

import { Icon, Spinner, type IconName } from "./Icon";
import { Kv, Mono, PolicyBadge, RunPolicyBadge, Status, StatusBadge, runStatusLabel } from "./ui";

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

export function stepIcon(step: StepView): IconName {
  return STEP_ICON[step.step_type] ?? "info";
}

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

function DecidedBy({ userId }: { userId: string }) {
  const { catalog, session } = useSession();
  return <span>Decided by {displayName(catalog, session?.tenantId ?? "", userId)}</span>;
}

function StepDetail({ step }: { step: StepView }) {
  const out = step.output ?? {};
  const io = step.tool_io;
  if (step.step_type === "authorize") {
    const role = phrase(String(out.role ?? "unknown"));
    return <span>{out.permitted ? `Permitted as ${role}` : `Not permitted for the ${role} role`}</span>;
  }
  if (step.step_type === "llm") {
    return (
      <span className="flex flex-wrap items-baseline gap-x-2">
        {step.model_tier && <span>{humanize(step.model_tier)} tier</span>}
        {step.model && <Mono>{step.model}</Mono>}
        {step.route_reason && <span>{step.route_reason}</span>}
        {step.fallback_used && <span>fallback used</span>}
        {step.schema_repairs > 0 && <span>{step.schema_repairs} schema repair(s)</span>}
      </span>
    );
  }
  if (step.step_type === "retrieval") {
    const chunks = Array.isArray(out.chunks) ? out.chunks.length : 0;
    return (
      <span className="flex flex-wrap items-baseline gap-x-2">
        <span>
          {num(Number(out.considered ?? 0))} authorized candidates, {chunks} chunks kept
        </span>
        {out.backend ? <Mono>{String(out.backend)}</Mono> : null}
      </span>
    );
  }
  if (step.step_type === "tool" && io) {
    return (
      <Mono>
        {argSummary(io.args)}
        {io.ok === false ? ` failed: ${io.error_code ?? "error"}` : ""}
      </Mono>
    );
  }
  if (step.step_type === "policy") {
    const decision = step.policy_decision?.decision ?? (out.decision as string | undefined);
    const rules = step.policy_decision?.matched_rules ?? [];
    return (
      <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
        {decision && <PolicyBadge decision={decision} />}
        {rules.length > 0 && <Mono title="Matched rules">{rules.join(", ")}</Mono>}
      </span>
    );
  }
  if (step.step_type === "commit" && io) {
    if (io.executed === false) return <span>Not executed: the system of record changed after the decision.</span>;
    const flags = [io.replayed ? "replayed from the idempotency store" : "", io.reconciled ? "reconciled with the ERP" : ""].filter(Boolean);
    const verified = io.verified_unchanged?.length ?? 0;
    return (
      <span>
        {io.ok ? "Executed once" : `Failed: ${io.error ?? io.error_code}`}
        {flags.length > 0 && `, ${flags.join(", ")}`}
        {verified > 0 && (
          <span title={io.verified_unchanged?.join(", ")}>
            , {verified} field(s) re-verified
          </span>
        )}
      </span>
    );
  }
  if (step.step_type === "hitl") {
    return step.approver_id ? <DecidedBy userId={step.approver_id} /> : <span>No decision</span>;
  }
  return step.error ? <span>{step.error}</span> : null;
}

/**
 * The checkpoint ledger: a monospace sequence number in the gutter, one hairline rail, the step, and its latency and
 * cost right-aligned. Every view of a run's steps uses this shape.
 */
export function LedgerRow({
  seq,
  icon,
  title,
  failed,
  status,
  figures,
  children,
  className = "",
}: {
  seq: ReactNode;
  icon: IconName;
  title: ReactNode;
  failed?: boolean;
  status?: string;
  figures?: ReactNode;
  children?: ReactNode;
  className?: string;
}) {
  return (
    <li className={`grid grid-cols-[2rem_minmax(0,1fr)] ${className}`}>
      <span className="pr-3 pt-2.5 text-right font-mono text-xs leading-5 text-ink-3">{seq}</span>
      <div className="grid min-w-0 grid-cols-[minmax(0,1fr)_auto] gap-x-4 border-b border-l border-line py-2.5 pl-3">
        <div className="min-w-0">
          <p className="flex min-w-0 items-center gap-2 text-sm text-ink">
            <span className={`shrink-0 ${failed ? "text-critical" : "text-ink-2"}`}>
              <Icon name={icon} size={14} />
            </span>
            <span className="truncate">{title}</span>
            {failed && (
              <Status tone="critical" icon="octagon">
                {humanize(status ?? "failed")}
              </Status>
            )}
          </p>
          {children}
        </div>
        {figures && <div className="text-right text-meta text-ink-2">{figures}</div>}
      </div>
    </li>
  );
}

export function StepTimeline({ steps, status, live }: { steps: StepView[]; status?: RunView["status"]; live?: boolean }) {
  const running = status ? ACTIVE_STATUSES.has(status) : false;
  return (
    <ol>
      {steps.map((step) => (
        <LedgerRow
          key={`${step.seq}-${step.step_key}`}
          className={live ? "step-in" : ""}
          seq={step.seq}
          icon={stepIcon(step)}
          title={stepTitle(step)}
          failed={step.status !== "completed"}
          status={step.status}
          figures={
            <>
              <p>{ms(step.latency_ms)}</p>
              {step.cost_usd > 0 && <p>{usd(step.cost_usd)}</p>}
            </>
          }
        >
          <div className="mt-0.5 text-meta text-ink-2">
            <StepDetail step={step} />
          </div>
          {step.redactions_applied > 0 && (
            <p className="mt-1 flex items-center gap-1.5 text-meta text-ink-2">
              <Icon name="eyeOff" size={12} /> {step.redactions_applied} PII value(s) tokenized before leaving the boundary
            </p>
          )}
          {step.error && step.step_type !== "failure" && <p className="mt-1 text-meta text-ink">{step.error}</p>}
        </LedgerRow>
      ))}
      {running && (
        <li className="grid grid-cols-[2rem_minmax(0,1fr)]">
          <span />
          <p className="flex items-center gap-2 border-l border-line py-2.5 pl-3 text-meta text-ink-2">
            <Spinner size={13} /> Next checkpoint: {runStatusLabel(status ?? "PENDING").toLowerCase()}...
          </p>
        </li>
      )}
    </ol>
  );
}

export function Citations({ citations }: { citations: Citation[] }) {
  if (citations.length === 0) return <p className="text-sm text-ink-2">No citations.</p>;
  return (
    <ul className="divide-y divide-line">
      {citations.map((citation, index) => (
        <li key={`${citation.chunk_id ?? citation.doc_id}-${index}`} className="py-3 first:pt-0 last:pb-0">
          <p className="flex flex-wrap items-baseline gap-x-2 text-meta text-ink-2">
            <Mono className="text-ink">{citation.doc_id}</Mono>
            <span>p. {citation.page}</span>
            {citation.section && <span>{citation.section}</span>}
            {citation.version_status && <span>({citation.version_status})</span>}
          </p>
          <blockquote className="mt-1.5 border-l-2 border-line-strong pl-3 text-sm text-ink">&ldquo;{citation.quote}&rdquo;</blockquote>
        </li>
      ))}
    </ul>
  );
}

export function SignalsPanel({ signals }: { signals: Signals }) {
  const findings = signals.findings ?? [];
  return (
    <div className="space-y-3 text-sm">
      <div className="space-y-1.5">
        <p className="flex items-center gap-2 text-ink">
          <span className={signals.injection_detected ? "text-warning" : "text-ink-2"}>
            <Icon name={signals.injection_detected ? "triangle" : "shieldCheck"} size={14} />
          </span>
          {signals.injection_detected ? `Injection tripwire: ${findings.length} finding(s)` : "No injection findings"}
        </p>
        <p className="flex items-center gap-2 text-ink">
          <span className="text-ink-2">
            <Icon name="eyeOff" size={14} />
          </span>
          {signals.pii_redactions ?? 0} PII value(s) in the request tokenized
        </p>
      </div>
      {findings.length > 0 && (
        <ul className="divide-y divide-line border-t border-line">
          {findings.map((finding, index) => (
            <li key={`${finding.pattern_id}-${index}`} className="py-2 text-meta">
              <p>
                <Mono className="text-ink">{finding.pattern_id}</Mono> <span className="text-ink-2">in {finding.source}</span>
              </p>
              <p className="mt-0.5 break-words text-ink-2">
                {finding.excerpt ? <>&hellip;{finding.excerpt}&hellip;</> : finding.description}
              </p>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function RunTotals({ run }: { run: RunView }) {
  return (
    <dl className="grid grid-cols-2 gap-x-6 gap-y-3 sm:grid-cols-5">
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

/** The engine's "Executed {tool}. Receipt: {json}" ending, written when a side effect commits. */
const RECEIPT = /^([\s\S]*?)Executed (\S+)\. Receipt: (\{[\s\S]*\})$/;

function parseReceipt(text: string): { before: string; tool: string; fields: [string, unknown][] } | null {
  const match = RECEIPT.exec(text);
  if (!match) return null;
  try {
    const value: unknown = JSON.parse(match[3]);
    if (!value || typeof value !== "object" || Array.isArray(value)) return null;
    return { before: match[1].trim(), tool: match[2], fields: Object.entries(value) };
  } catch {
    return null; // the engine caps a receipt at 400 characters, so a long one may not parse: keep it as text
  }
}

/** A run's final answer, with a committed side effect's receipt laid out as fields instead of a wrapped JSON string. */
export function AnswerText({ text, className = "" }: { text: string; className?: string }) {
  const receipt = parseReceipt(text);
  const prose = "whitespace-pre-wrap break-words text-sm leading-6 text-ink";
  if (!receipt) return <p className={`${prose} ${className}`}>{text}</p>;
  return (
    <div className={className}>
      {receipt.before && <p className={prose}>{receipt.before}</p>}
      <p className={`text-sm text-ink ${receipt.before ? "mt-4" : ""}`}>
        Executed <Mono>{receipt.tool}</Mono>. Receipt:
      </p>
      <dl className="mt-2 grid grid-cols-[max-content_minmax(0,1fr)] gap-x-6 gap-y-1 border-l border-line pl-4 text-meta">
        {receipt.fields.map(([key, value]) => (
          <Fragment key={key}>
            <dt className="text-ink-2">{humanize(key)}</dt>
            <dd className="min-w-0 break-all">
              <Mono className="text-ink">{typeof value === "string" ? value : JSON.stringify(value)}</Mono>
            </dd>
          </Fragment>
        ))}
      </dl>
    </div>
  );
}

export function RunResult({ run }: { run: RunView }) {
  // A paused or blocked run's answer already ends with the policy reasons (the engine appends them, "; "-joined).
  const reasons = run.policy?.reasons ?? [];
  const reasonsInAnswer = reasons.length > 0 && Boolean(run.final_answer?.includes(reasons.join("; ")));
  // "awaiting_approval" says again what the status says.
  const outcome = run.outcome && run.outcome !== run.status.toLowerCase() ? run.outcome : null;
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <StatusBadge status={run.status} />
        <RunPolicyBadge run={run} />
        {outcome && <Mono title="Outcome">{outcome}</Mono>}
        <Link href={`/traces/${run.id}`} className="link ml-auto text-meta">
          Trace waterfall
        </Link>
      </div>
      {run.final_answer && <AnswerText text={run.final_answer} />}
      {run.policy && reasons.length > 0 && !reasonsInAnswer && (
        <ul className="space-y-1 text-meta text-ink-2">
          {run.policy.reasons.map((reason) => (
            <li key={reason} className="flex gap-2">
              <Icon name="shield" size={13} className="mt-0.5 shrink-0" /> {reason}
            </li>
          ))}
        </ul>
      )}
      <div className="border-t border-line pt-4">
        <RunTotals run={run} />
      </div>
    </div>
  );
}
