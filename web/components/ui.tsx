"use client";

import type { ReactNode } from "react";

import { describeError } from "@/lib/api";
import { humanize } from "@/lib/format";
import { ACTIVE_STATUSES, type PolicyDecision, type RunStatus } from "@/lib/types";

import { Icon, Spinner, type IconName } from "./Icon";

type Tone = "good" | "warning" | "serious" | "critical" | "accent" | "neutral";

const TONE_COLOR: Record<Tone, string> = {
  good: "text-good",
  warning: "text-warning",
  serious: "text-serious",
  critical: "text-critical",
  accent: "text-accent",
  neutral: "text-ink-2",
};

// Status color marks the icon only; the label carries the meaning in ink, so color is never alone.
export function Badge({ tone, icon, spinning, children }: { tone: Tone; icon?: IconName; spinning?: boolean; children: ReactNode }) {
  return (
    <span className="inline-flex items-center gap-1.5 rounded-full border border-line bg-surface px-2 py-0.5 text-xs font-medium text-ink whitespace-nowrap">
      <span className={TONE_COLOR[tone]}>{spinning ? <Spinner size={12} /> : icon ? <Icon name={icon} size={13} /> : null}</span>
      {children}
    </span>
  );
}

const STATUS: Record<RunStatus, { tone: Tone; icon: IconName; label: string }> = {
  PENDING: { tone: "accent", icon: "play", label: "Pending" },
  PLANNING: { tone: "accent", icon: "cpu", label: "Planning" },
  RETRIEVING: { tone: "accent", icon: "search", label: "Retrieving" },
  TOOL_EXECUTION: { tone: "accent", icon: "tool", label: "Tool execution" },
  POLICY_CHECK: { tone: "accent", icon: "shield", label: "Policy check" },
  RESUMING: { tone: "accent", icon: "play", label: "Resuming" },
  AWAITING_APPROVAL: { tone: "warning", icon: "pause", label: "Awaiting approval" },
  COMPLETED: { tone: "good", icon: "checkCircle", label: "Completed" },
  REJECTED: { tone: "serious", icon: "xCircle", label: "Rejected" },
  FAILED: { tone: "critical", icon: "octagon", label: "Failed" },
};

export function StatusBadge({ status }: { status: RunStatus }) {
  const spec = STATUS[status] ?? { tone: "neutral" as Tone, icon: "info" as IconName, label: humanize(status) };
  return (
    <Badge tone={spec.tone} icon={spec.icon} spinning={ACTIVE_STATUSES.has(status)}>
      {spec.label}
    </Badge>
  );
}

const POLICY: Record<PolicyDecision, { tone: Tone; icon: IconName; label: string }> = {
  AUTO_APPROVE: { tone: "good", icon: "shieldCheck", label: "Policy: auto-approve" },
  REQUIRE_APPROVAL: { tone: "warning", icon: "userCheck", label: "Policy: requires approval" },
  BLOCK: { tone: "critical", icon: "ban", label: "Policy: blocked" },
};

export function PolicyBadge({ decision }: { decision: string | null | undefined }) {
  if (!decision) return <Badge tone="neutral" icon="shield">No action proposed</Badge>;
  const spec = POLICY[decision as PolicyDecision] ?? { tone: "neutral" as Tone, icon: "shield" as IconName, label: decision };
  return (
    <Badge tone={spec.tone} icon={spec.icon}>
      {spec.label}
    </Badge>
  );
}

export function ApprovalStatusBadge({ status }: { status: string }) {
  const tone: Tone = status === "pending" ? "warning" : status === "approved" ? "good" : status === "rejected" ? "serious" : "neutral";
  const icon: IconName = status === "pending" ? "pause" : status === "approved" ? "checkCircle" : status === "rejected" ? "xCircle" : "info";
  return (
    <Badge tone={tone} icon={icon}>
      {humanize(status)}
    </Badge>
  );
}

export function Chip({ children, title }: { children: ReactNode; title?: string }) {
  return (
    <span title={title} className="inline-flex shrink-0 items-center whitespace-nowrap rounded-md bg-surface-2 px-1.5 py-0.5 font-mono text-[11px] text-ink-2">
      {children}
    </span>
  );
}

export function Card({
  title,
  subtitle,
  actions,
  children,
  className = "",
}: {
  title?: ReactNode;
  subtitle?: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <section className={`rounded-xl border border-line bg-surface p-4 ${className}`}>
      {(title || actions) && (
        <header className="mb-3 flex items-start justify-between gap-3">
          <div>
            {title && <h2 className="text-sm font-semibold text-ink">{title}</h2>}
            {subtitle && <p className="mt-0.5 text-xs text-ink-2">{subtitle}</p>}
          </div>
          {actions && <div className="flex shrink-0 items-center gap-2">{actions}</div>}
        </header>
      )}
      {children}
    </section>
  );
}

export function Callout({
  tone,
  title,
  children,
  icon,
}: {
  tone: "info" | "warning" | "critical" | "good";
  title: ReactNode;
  children?: ReactNode;
  icon?: IconName;
}) {
  const color = tone === "info" ? "text-accent" : tone === "warning" ? "text-warning" : tone === "good" ? "text-good" : "text-critical";
  const border =
    tone === "info" ? "border-l-accent" : tone === "warning" ? "border-l-warning" : tone === "good" ? "border-l-good" : "border-l-critical";
  const glyph: IconName = icon ?? (tone === "info" ? "info" : tone === "good" ? "checkCircle" : tone === "warning" ? "triangle" : "octagon");
  return (
    <div role={tone === "critical" ? "alert" : "status"} className={`flex gap-3 rounded-lg border border-line border-l-4 ${border} bg-surface px-3 py-2.5`}>
      <span className={`mt-0.5 ${color}`}>
        <Icon name={glyph} size={16} />
      </span>
      <div className="min-w-0 text-sm text-ink">
        <p className="font-semibold">{title}</p>
        {children && <div className="mt-0.5 text-ink-2">{children}</div>}
      </div>
    </div>
  );
}

export function ErrorCallout({ error }: { error: unknown }) {
  const { title, message, code } = describeError(error);
  return (
    <Callout tone="critical" title={title}>
      <span className="break-words">{message}</span> <Chip>{code}</Chip>
    </Callout>
  );
}

export function Button({
  children,
  onClick,
  disabled,
  variant = "secondary",
  type = "button",
  title,
}: {
  children: ReactNode;
  onClick?: () => void;
  disabled?: boolean;
  variant?: "primary" | "secondary" | "danger" | "ghost";
  type?: "button" | "submit";
  title?: string;
}) {
  const styles = {
    primary: "bg-accent text-white hover:brightness-110 border-transparent",
    secondary: "bg-surface text-ink border-line hover:bg-surface-2",
    danger: "bg-surface text-ink border-critical/60 hover:bg-surface-2",
    ghost: "bg-transparent text-ink-2 border-transparent hover:bg-surface-2 hover:text-ink",
  }[variant];
  return (
    <button
      type={type}
      onClick={onClick}
      disabled={disabled}
      title={title}
      className={`inline-flex items-center justify-center gap-1.5 rounded-lg border px-3 py-1.5 text-sm font-medium transition disabled:cursor-not-allowed disabled:opacity-50 ${styles}`}
    >
      {children}
    </button>
  );
}

export function Field({ label, children, hint }: { label: string; children: ReactNode; hint?: ReactNode }) {
  return (
    <label className="block text-xs font-medium text-ink-2">
      <span>{label}</span>
      <div className="mt-1">{children}</div>
      {hint && <p className="mt-1 text-[11px] font-normal text-ink-2">{hint}</p>}
    </label>
  );
}

export const inputClass =
  "w-full rounded-lg border border-line bg-surface px-2.5 py-1.5 text-sm text-ink placeholder:text-ink-2 focus:border-accent focus:outline-none";

export function Kv({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="min-w-0">
      <dt className="text-[11px] uppercase tracking-wide text-ink-2">{label}</dt>
      <dd className="mt-0.5 truncate text-sm text-ink">{children}</dd>
    </div>
  );
}

export function JsonBlock({ value, maxHeight = 260 }: { value: unknown; maxHeight?: number }) {
  return (
    <pre
      className="overflow-auto rounded-lg bg-surface-2 p-2.5 font-mono text-[11.5px] leading-relaxed text-ink"
      style={{ maxHeight }}
    >
      {JSON.stringify(value, null, 2)}
    </pre>
  );
}

export function EmptyState({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <div className="rounded-xl border border-dashed border-line px-6 py-10 text-center">
      <p className="text-sm font-medium text-ink">{title}</p>
      {children && <div className="mt-1 text-sm text-ink-2">{children}</div>}
    </div>
  );
}
