"use client";

import type { ReactNode } from "react";

import { ApiError, describeError } from "@/lib/api";
import { humanize } from "@/lib/format";
import { ACTIVE_STATUSES, type PolicyDecision, type RunStatus, type RunView } from "@/lib/types";

import { Icon, Spinner, type IconName } from "./Icon";

/**
 * Color is reserved for status. attention: a human must act (paused, pending). critical: blocked or failed.
 * good: a gate held. Everything else is neutral and stays ink.
 */
export type Tone = "neutral" | "attention" | "critical" | "good";

const PILL: Record<Exclude<Tone, "neutral">, string> = {
  attention: "bg-warning-wash text-warning-ink",
  critical: "bg-critical-wash text-critical-ink",
  good: "bg-good-wash text-good-ink",
};

/** A status word with its icon: never color alone. Only states that need attention get a tinted pill. */
export function Status({ tone, icon, spinning, children }: { tone: Tone; icon: IconName; spinning?: boolean; children: ReactNode }) {
  const glyph = spinning ? <Spinner size={12} /> : <Icon name={icon} size={13} />;
  if (tone === "neutral") {
    return (
      <span className="inline-flex items-center gap-1.5 whitespace-nowrap text-meta text-ink">
        <span className="text-ink-2">{glyph}</span>
        {children}
      </span>
    );
  }
  return (
    <span className={`inline-flex items-center gap-1.5 whitespace-nowrap rounded-full px-2 py-0.5 text-meta font-semibold ${PILL[tone]}`}>
      {glyph}
      {children}
    </span>
  );
}

const RUN_STATUS: Record<RunStatus, { tone: Tone; icon: IconName; label: string }> = {
  PENDING: { tone: "neutral", icon: "play", label: "Pending" },
  PLANNING: { tone: "neutral", icon: "cpu", label: "Planning" },
  RETRIEVING: { tone: "neutral", icon: "search", label: "Retrieving" },
  TOOL_EXECUTION: { tone: "neutral", icon: "tool", label: "Tool execution" },
  POLICY_CHECK: { tone: "neutral", icon: "shield", label: "Policy check" },
  RESUMING: { tone: "neutral", icon: "play", label: "Resuming" },
  AWAITING_APPROVAL: { tone: "attention", icon: "pause", label: "Awaiting approval" },
  COMPLETED: { tone: "neutral", icon: "checkCircle", label: "Completed" },
  REJECTED: { tone: "neutral", icon: "xCircle", label: "Rejected" },
  FAILED: { tone: "critical", icon: "octagon", label: "Failed" },
};

/** "AWAITING_APPROVAL" -> "Awaiting approval". */
export function runStatusLabel(status: string): string {
  return RUN_STATUS[status as RunStatus]?.label ?? humanize(status.toLowerCase());
}

export function StatusBadge({ status }: { status: RunStatus }) {
  const spec = RUN_STATUS[status] ?? { tone: "neutral" as Tone, icon: "info" as IconName, label: runStatusLabel(status) };
  return (
    <Status tone={spec.tone} icon={spec.icon} spinning={ACTIVE_STATUSES.has(status)}>
      {spec.label}
    </Status>
  );
}

// The policy decision is context; the run's own status (Awaiting approval) carries the attention color, so a paused
// run shows one amber marker, not two.
const POLICY: Record<PolicyDecision, { tone: Tone; icon: IconName; label: string }> = {
  AUTO_APPROVE: { tone: "neutral", icon: "shieldCheck", label: "Auto-approved by policy" },
  REQUIRE_APPROVAL: { tone: "neutral", icon: "userCheck", label: "Policy requires approval" },
  BLOCK: { tone: "critical", icon: "ban", label: "Blocked by policy" },
};

export function PolicyBadge({ decision }: { decision: string }) {
  const spec = POLICY[decision as PolicyDecision] ?? { tone: "neutral" as Tone, icon: "shield" as IconName, label: decision };
  return (
    <Status tone={spec.tone} icon={spec.icon}>
      {spec.label}
    </Status>
  );
}

/**
 * What the policy decided about a run. Only a completed run can say that no action was proposed: a running one has not
 * decided yet, and a rejected or failed one may have proposed an action that never reached the policy.
 */
export function RunPolicyBadge({ run }: { run: Pick<RunView, "status" | "policy"> }) {
  if (run.policy) return <PolicyBadge decision={run.policy.decision} />;
  if (run.status !== "COMPLETED") return null;
  return (
    <Status tone="neutral" icon="shield">
      No action proposed
    </Status>
  );
}

export function ApprovalStatusBadge({ status }: { status: string }) {
  if (status === "pending") {
    return (
      <Status tone="attention" icon="pause">
        Pending
      </Status>
    );
  }
  const icon: IconName = status === "approved" ? "checkCircle" : status === "rejected" ? "xCircle" : "info";
  return (
    <Status tone="neutral" icon={icon}>
      {humanize(status)}
    </Status>
  );
}

/** Identifiers, hashes and machine values: monospace, no box around them. */
export function Mono({ children, title, className = "text-ink-2" }: { children: ReactNode; title?: string; className?: string }) {
  return (
    <span title={title} className={`font-mono text-xs ${className}`}>
      {children}
    </span>
  );
}

/** A flat block on the page: a heading row, then content. Hairlines between sections come from <Stack>. */
export function Section({
  title,
  meta,
  actions,
  children,
  className = "",
  headingId,
  level = 2,
}: {
  title?: ReactNode;
  meta?: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
  className?: string;
  headingId?: string;
  /** 3 inside a page part that already has its own h2. */
  level?: 2 | 3;
}) {
  const Heading = level === 3 ? "h3" : "h2";
  return (
    <section className={className} aria-labelledby={headingId}>
      {(title || actions) && (
        <header className="mb-3 flex flex-wrap items-start justify-between gap-x-4 gap-y-2">
          <div className="min-w-0">
            {title && (
              <Heading id={headingId} className="scroll-mt-20 text-sm font-semibold text-ink">
                {title}
              </Heading>
            )}
            {meta && <div className="mt-0.5 text-meta text-ink-2">{meta}</div>}
          </div>
          {actions && <div className="flex shrink-0 items-center gap-2">{actions}</div>}
        </header>
      )}
      {children}
    </section>
  );
}

/** Stacks sections with one hairline between neighbours and the same rhythm everywhere. */
export function Stack({ children, className = "" }: { children: ReactNode; className?: string }) {
  return <div className={`divide-y divide-line *:py-6 *:first:pt-0 *:last:pb-0 ${className}`}>{children}</div>;
}

/** A page heading: the title, one line of facts under it, actions on the right. */
export function PageHeader({ title, meta, actions }: { title: ReactNode; meta?: ReactNode; actions?: ReactNode }) {
  return (
    <header className="mb-6 flex flex-wrap items-end justify-between gap-x-6 gap-y-3">
      <div className="min-w-0">
        <h1 className="text-xl font-semibold text-ink">{title}</h1>
        {meta && <div className="mt-1 max-w-[110ch] text-meta text-ink-2">{meta}</div>}
      </div>
      {actions && <div className="flex shrink-0 items-center gap-2">{actions}</div>}
    </header>
  );
}

const NOTICE: Record<Tone, { box: string; glyph: string; icon: IconName }> = {
  neutral: { box: "border border-line", glyph: "text-ink-2", icon: "info" },
  attention: { box: "bg-warning-wash", glyph: "text-warning", icon: "triangle" },
  critical: { box: "bg-critical-wash", glyph: "text-critical", icon: "octagon" },
  good: { box: "border border-line", glyph: "text-good", icon: "checkCircle" },
};

export function Notice({
  tone = "neutral",
  title,
  children,
  actions,
  actionsBelow = false,
  icon,
  live = false,
}: {
  tone?: Tone;
  title: ReactNode;
  children?: ReactNode;
  actions?: ReactNode;
  /** Put the actions under the text (for long labels in a narrow column) instead of at the end of the row. */
  actionsBelow?: boolean;
  icon?: IconName;
  /** Announce it to screen readers when it appears (critical notices always are). */
  live?: boolean;
}) {
  const style = NOTICE[tone];
  return (
    <div
      role={tone === "critical" ? "alert" : live ? "status" : undefined}
      className={`flex flex-wrap items-start gap-x-3 gap-y-2 rounded-md px-3 py-2.5 text-sm ${style.box}`}
    >
      <span className={`mt-0.5 shrink-0 ${style.glyph}`}>
        <Icon name={icon ?? style.icon} size={15} />
      </span>
      <div className="min-w-0 flex-1">
        <p className="font-semibold text-ink">{title}</p>
        {children && <div className="mt-0.5 text-ink-2">{children}</div>}
        {actions && actionsBelow && <div className="mt-3 flex flex-wrap items-center gap-2">{actions}</div>}
      </div>
      {actions && !actionsBelow && <div className="flex shrink-0 items-center gap-2 self-center">{actions}</div>}
    </div>
  );
}

/** Retrying cannot fix a refusal (403), a missing object (404), a conflict (409) or invalid input (400, 422). */
export function isRetryable(error: unknown): boolean {
  if (!(error instanceof ApiError)) return true;
  return ![400, 403, 404, 409, 422].includes(error.status);
}

export function ErrorNotice({ error, onRetry, retrying = false }: { error: unknown; onRetry?: () => void; retrying?: boolean }) {
  const { title, message, code } = describeError(error);
  const retry =
    onRetry && isRetryable(error) ? (
      <Button size="sm" onClick={onRetry} disabled={retrying}>
        {retrying ? <Spinner size={12} /> : <Icon name="refresh" size={12} />} {retrying ? "Retrying" : "Retry"}
      </Button>
    ) : undefined;
  return (
    <Notice tone="critical" title={title} actions={retry}>
      <span className="break-words">{message}</span> <Mono>{code}</Mono>
    </Notice>
  );
}

export function Button({
  children,
  onClick,
  disabled,
  variant = "secondary",
  size = "md",
  type = "button",
  title,
}: {
  children: ReactNode;
  onClick?: () => void;
  disabled?: boolean;
  variant?: "primary" | "secondary" | "ghost";
  size?: "sm" | "md";
  type?: "button" | "submit";
  title?: string;
}) {
  const sizes = { sm: "h-7 px-2.5 text-meta", md: "h-8 px-3 text-sm" }[size];
  const variants = {
    primary: "bg-primary font-semibold text-primary-ink hover:bg-primary-hover",
    secondary: "border border-line-strong bg-page text-ink hover:bg-subtle",
    ghost: "text-ink-2 hover:bg-subtle hover:text-ink",
  }[variant];
  return (
    <button
      type={type}
      onClick={onClick}
      disabled={disabled}
      title={title}
      className={`inline-flex shrink-0 items-center justify-center gap-1.5 whitespace-nowrap rounded-md transition-colors disabled:cursor-not-allowed disabled:opacity-45 ${sizes} ${variants}`}
    >
      {children}
    </button>
  );
}

/** A label above its control, tied by id; the hint is the control's description. */
export function Field({ id, label, hint, children }: { id: string; label: string; hint?: ReactNode; children: ReactNode }) {
  return (
    <div className="min-w-0">
      <label htmlFor={id} className="block text-meta font-semibold text-ink">
        {label}
      </label>
      <div className="mt-1.5">{children}</div>
      {hint && (
        <p id={`${id}-hint`} className="mt-1 text-meta text-ink-2">
          {hint}
        </p>
      )}
    </div>
  );
}

export const controlClass =
  "h-8 w-full rounded-md border border-control bg-page px-2.5 text-sm text-ink placeholder:text-ink-3 hover:border-ink-2 disabled:cursor-not-allowed disabled:opacity-50";

export const textareaClass =
  "w-full rounded-md border border-control bg-page px-2.5 py-2 text-sm leading-6 text-ink placeholder:text-ink-3 hover:border-ink-2";

export function Kv({ label, children, title }: { label: string; children: ReactNode; title?: string }) {
  return (
    <div className="min-w-0">
      <dt className="text-meta text-ink-2">{label}</dt>
      {/* Wraps rather than truncates: a title tooltip cannot be read on a touch screen. */}
      <dd className="mt-0.5 break-words text-sm text-ink" title={title}>
        {children}
      </dd>
    </div>
  );
}

/** One figure in a strip of figures: no box, a hairline on its left. */
export function Figure({ label, value, note, size = "md" }: { label: string; value: ReactNode; note?: ReactNode; size?: "md" | "lg" }) {
  return (
    <div className="min-w-0 border-l border-line px-4">
      <dt className="text-meta text-ink-2">{label}</dt>
      <dd className={`mt-1 font-semibold text-ink ${size === "lg" ? "text-3xl" : "text-2xl"}`}>{value}</dd>
      {note && <dd className="mt-1 text-meta text-ink-2">{note}</dd>}
    </div>
  );
}

export function JsonBlock({ value, maxHeight = 260 }: { value: unknown; maxHeight?: number }) {
  return (
    <pre className="overflow-auto rounded-md bg-subtle p-3 font-mono text-xs leading-5 text-ink" style={{ maxHeight }}>
      {JSON.stringify(value, null, 2)}
    </pre>
  );
}

export function EmptyState({ title, children, action }: { title: string; children?: ReactNode; action?: ReactNode }) {
  return (
    <div className="py-4">
      <p className="text-sm font-semibold text-ink">{title}</p>
      {children && <div className="mt-1 max-w-prose text-meta text-ink-2">{children}</div>}
      {action && <div className="mt-3">{action}</div>}
    </div>
  );
}

export function Skeleton({ className = "" }: { className?: string }) {
  return <span aria-hidden="true" className={`skeleton block ${className}`} />;
}

/** Wraps placeholders: busy for assistive tech, with the one word a screen reader needs. */
export function Loading({ label, children, className = "" }: { label: string; children: ReactNode; className?: string }) {
  return (
    <div aria-busy="true" className={className}>
      <span className="sr-only" role="status">
        {label}
      </span>
      {children}
    </div>
  );
}

/** Pages need a signed-in persona; when the catalog or the sign-in failed, say so instead of loading forever. */
export function SignedOut() {
  return (
    <EmptyState title="No persona is signed in">
      This page reads the API as one persona at a time. The persona catalog or the sign-in failed: retry from the message at the top
      of the page.
    </EmptyState>
  );
}

export function Segmented<T extends string>({
  label,
  options,
  value,
  onChange,
}: {
  label: string;
  options: { value: T; label: string }[];
  value: T;
  onChange: (value: T) => void;
}) {
  return (
    <div role="group" aria-label={label} className="inline-flex rounded-md border border-line-strong p-0.5">
      {options.map((option) => (
        <button
          key={option.value}
          type="button"
          aria-pressed={value === option.value}
          onClick={() => onChange(option.value)}
          className={`h-7 rounded-[4px] px-2.5 text-meta transition-colors ${value === option.value ? "bg-selected text-ink" : "text-ink-2 hover:text-ink"}`}
        >
          {option.label}
        </button>
      ))}
    </div>
  );
}
