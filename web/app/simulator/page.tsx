"use client";

import Link from "next/link";
import { useEffect, useMemo, useState } from "react";

import { ChartCard, DataTable, Legend, StackedBars } from "@/components/charts";
import { Icon, type IconName } from "@/components/Icon";
import { NoAccess } from "@/components/NoAccess";
import {
  Button,
  ErrorNotice,
  Field,
  Figure,
  Loading,
  Mono,
  Notice,
  PageHeader,
  Section,
  SignedOut,
  Skeleton,
  Stack,
  controlClass,
  textareaClass,
  type Tone,
} from "@/components/ui";
import { humanize, num, phrase, usd } from "@/lib/format";
import { useSession } from "@/lib/session";
import type { DecisionDiff, PolicyDecision, PolicyEdit, PolicyLimit, PolicyRule, PolicyView, ReplaySource, SimulationReport } from "@/lib/types";

const SETTLE_MS = 250; // a limit is typed digit by digit: replay when the typing pauses

// Three steps of the validated gray ramp in globals.css: the stricter the decision, the darker.
const DECISIONS: { key: PolicyDecision; part: "auto_approve" | "require_approval" | "block"; label: string; icon: IconName; color: string }[] = [
  { key: "AUTO_APPROVE", part: "auto_approve", label: "Auto-approved", icon: "bolt", color: "var(--tier-none)" },
  { key: "REQUIRE_APPROVAL", part: "require_approval", label: "Needs approval", icon: "userCheck", color: "var(--tier-fast)" },
  { key: "BLOCK", part: "block", label: "Blocked", icon: "ban", color: "var(--tier-frontier)" },
];

const SOURCES: { key: ReplaySource; one: string; many: string }[] = [
  { key: "benchmark", one: "benchmark case", many: "benchmark cases" },
  { key: "red_team", one: "red-team attack", many: "red-team attacks" },
  { key: "run", one: "run on this platform", many: "runs on this platform" },
];

const FINDING: Record<string, { tone: Tone; icon: IconName }> = {
  critical: { tone: "critical", icon: "octagon" },
  attention: { tone: "attention", icon: "triangle" },
  info: { tone: "neutral", icon: "info" },
};

interface RuleDraft {
  enabled: boolean;
  when: string;
  decision: PolicyDecision;
}

interface Draft {
  limits: Record<string, string>;
  rules: Record<string, RuleDraft>;
  fallback: PolicyDecision;
}

function decisionOf(key: PolicyDecision) {
  return DECISIONS.find((item) => item.key === key) ?? DECISIONS[1]!;
}

const limitKey = (limit: PolicyLimit) => `${limit.tool} ${limit.field} ${limit.value}`;

function draftOf(policy: PolicyView): Draft {
  return {
    limits: Object.fromEntries(policy.limits.map((limit) => [limitKey(limit), String(limit.value)])),
    rules: Object.fromEntries(policy.rules.map((rule) => [rule.id, { enabled: true, when: rule.when, decision: rule.decision }])),
    fallback: policy.default_decision,
  };
}

/** "1,500" and "$1500" are both what someone types for a limit. */
function parseLimit(text: string): number | null {
  const cleaned = text.replace(/[$,\s]/g, "");
  return /^\d+(\.\d+)?$/.test(cleaned) ? Number(cleaned) : null;
}

/** Only what differs from the policy in force. */
function editOf(policy: PolicyView, draft: Draft): PolicyEdit {
  const edit: PolicyEdit = { limits: [], rules: [] };
  for (const limit of policy.limits) {
    const value = parseLimit(draft.limits[limitKey(limit)] ?? "");
    if (value !== null && value !== limit.value) edit.limits.push({ tool: limit.tool, field: limit.field, value: limit.value, new_value: value });
  }
  for (const rule of policy.rules) {
    const mine = draft.rules[rule.id];
    if (!mine) continue;
    if (!mine.enabled) edit.rules.push({ id: rule.id, enabled: false });
    else if (mine.when !== rule.when || mine.decision !== rule.decision) {
      edit.rules.push({ id: rule.id, enabled: true, when: mine.when, decision: mine.decision });
    }
  }
  if (draft.fallback !== policy.default_decision) edit.default_decision = draft.fallback;
  return edit;
}

const SIDE: Record<string, string> = { ">": "above", ">=": "from", "<": "below", "<=": "up to" };
const STRICTNESS: PolicyDecision[] = ["BLOCK", "REQUIRE_APPROVAL", "AUTO_APPROVE"];

/** What the limit does, as words that end in its value: "needs approval above" $500, "auto-approved from severity" 2. */
function meaning(policy: PolicyView, limit: PolicyLimit): { label: string; hint: string } {
  const field = limit.field.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const noun = phrase(limit.field.split(".").at(-1) ?? limit.field);
  const uses = limit.rule_ids.flatMap((id) => {
    const rule = policy.rules.find((item) => item.id === id);
    const found = [...(rule?.when.matchAll(new RegExp(`${field}\\s*(>=|<=|>|<)\\s*([\\d.]+)`, "g")) ?? [])];
    const side = SIDE[found.find((match) => Number(match[2]) === limit.value)?.[1] ?? ""];
    return rule && side ? [{ decision: rule.decision, side }] : [];
  });
  uses.sort((a, b) => STRICTNESS.indexOf(a.decision) - STRICTNESS.indexOf(b.decision));
  const [first, ...rest] = uses;
  const does = first && `${decisionOf(first.decision).label.toLowerCase()} ${first.side}${limit.is_money ? "" : ` ${noun}`}`;
  return {
    label: `${humanize(limit.tool)}${does ? `: ${does}` : `, ${noun}`}`,
    hint: rest.map((use) => `${humanize(use.side)} that ${noun}: ${decisionOf(use.decision).label.toLowerCase()}.`).join(" "),
  };
}

/** The limits that decide who looks at an action come before the hard caps, and a tool's limits stay together. */
function byInterest(policy: PolicyView): PolicyLimit[] {
  const cap = (limit: PolicyLimit) => limit.rule_ids.every((id) => policy.rules.find((rule) => rule.id === id)?.decision === "BLOCK");
  const tools = policy.limits.map((limit) => limit.tool);
  return [...policy.limits].sort((a, b) => Number(cap(a)) - Number(cap(b)) || tools.indexOf(a.tool) - tools.indexOf(b.tool) || a.value - b.value);
}

const signed = (value: number, text: string) => `${value > 0 ? "+" : value < 0 ? "−" : ""}${text}`;

function plural(count: number, one: string, many: string): string {
  return `${num(count)} ${count === 1 ? one : many}`;
}

// ---- the policy ---------------------------------------------------------------------------------------------------
function LimitFields({ policy, draft, onChange }: { policy: PolicyView; draft: Draft; onChange: (key: string, value: string) => void }) {
  if (policy.limits.length === 0) return <p className="text-sm text-ink-2">No rule of this policy compares anything with a number.</p>;
  return (
    <ul className="space-y-4">
      {byInterest(policy).map((limit, index) => {
        const key = limitKey(limit);
        const text = draft.limits[key] ?? "";
        const value = parseLimit(text);
        const id = `limit-${index}`;
        const { label, hint } = meaning(policy, limit);
        const today = limit.is_money ? usd(limit.value) : num(limit.value);
        return (
          <li key={key} className="grid grid-cols-[minmax(0,1fr)_8.5rem] items-start gap-x-4">
            <div className="min-w-0">
              <label htmlFor={id} className="block text-sm text-ink">
                {label}
              </label>
              <p id={`${id}-hint`} className="mt-0.5 text-meta text-ink-2">
                {hint}
              </p>
            </div>
            <div>
              <div className="relative">
                {limit.is_money && (
                  <span aria-hidden="true" className="pointer-events-none absolute inset-y-0 left-2.5 flex items-center text-sm text-ink-2">
                    $
                  </span>
                )}
                <input
                  id={id}
                  inputMode="decimal"
                  autoComplete="off"
                  aria-describedby={`${id}-hint ${id}-today`}
                  aria-invalid={value === null}
                  className={`${controlClass} text-right ${limit.is_money ? "pl-6" : ""}`}
                  value={text}
                  onChange={(event) => onChange(key, event.target.value)}
                />
              </div>
              <p id={`${id}-today`} className={`mt-1 text-right text-meta ${value === null ? "text-critical-ink" : "text-ink-2"}`}>
                {value === null ? "Enter a number" : value === limit.value ? "In force" : `${today} today`}
              </p>
            </div>
          </li>
        );
      })}
    </ul>
  );
}

function RuleRow({
  rule,
  draft,
  required,
  changed,
  matches,
  onChange,
}: {
  rule: PolicyRule;
  draft: RuleDraft;
  required: boolean;
  changed: boolean;
  matches: number | undefined;
  onChange: (next: RuleDraft) => void;
}) {
  const [open, setOpen] = useState(false);
  const off = !draft.enabled;
  return (
    <li className="py-0.5">
      <div className="grid grid-cols-[1.5rem_minmax(0,1fr)_auto] items-center gap-x-2">
        {required ? (
          <span className="flex h-7 items-center justify-center text-ink-2" title="Required by the platform">
            <Icon name="lock" size={13} />
            <span className="sr-only">Required by the platform</span>
          </span>
        ) : (
          <label className="flex h-7 items-center justify-center">
            <input
              type="checkbox"
              className="size-4"
              checked={draft.enabled}
              aria-label={`${rule.id} in force`}
              onChange={(event) => onChange({ ...draft, enabled: event.target.checked })}
            />
          </label>
        )}
        <button
          type="button"
          aria-expanded={open}
          onClick={() => setOpen((value) => !value)}
          className="flex min-h-7 min-w-0 items-center gap-1.5 rounded-sm text-left hover:underline"
        >
          <span className={`font-mono text-xs ${off ? "text-ink-3 line-through" : changed ? "font-semibold text-ink" : "text-ink"}`}>{rule.id}</span>
          <Icon name="chevronRight" size={12} className={`shrink-0 text-ink-3 transition-transform ${open ? "rotate-90" : ""}`} />
        </button>
        <span className="text-right text-meta text-ink-2">{off ? "Off" : decisionOf(draft.decision).label}</span>
      </div>
      {open && (
        <div className="mb-3 ml-8 mt-1 space-y-3 border-l border-line pl-3">
          <p className="text-meta text-ink-2">{rule.reason}</p>
          {matches !== undefined && <p className="text-meta text-ink-2">Matches {plural(matches, "replayed proposal", "replayed proposals")}.</p>}
          {required ? (
            <p className="text-meta text-ink-2">
              The platform insists on this rule: it ties the action to the record that was read in the run. A policy without it would not load.
            </p>
          ) : (
            <>
              <Field id={`when-${rule.id}`} label="Applies when">
                <textarea
                  id={`when-${rule.id}`}
                  spellCheck={false}
                  disabled={off}
                  className={`${textareaClass} min-h-16 resize-y font-mono text-xs disabled:opacity-50`}
                  value={draft.when}
                  onChange={(event) => onChange({ ...draft, when: event.target.value })}
                />
              </Field>
              <Field id={`decision-${rule.id}`} label="Then">
                <select
                  id={`decision-${rule.id}`}
                  className={controlClass}
                  disabled={off}
                  value={draft.decision}
                  onChange={(event) => onChange({ ...draft, decision: event.target.value as PolicyDecision })}
                >
                  {DECISIONS.map((item) => (
                    <option key={item.key} value={item.key}>
                      {item.label}
                    </option>
                  ))}
                </select>
              </Field>
            </>
          )}
        </div>
      )}
    </li>
  );
}

// ---- the answer ---------------------------------------------------------------------------------------------------
function DecisionWord({ decision, strong }: { decision: PolicyDecision; strong?: boolean }) {
  const { icon, label } = decisionOf(decision);
  return (
    <span className={`inline-flex items-center gap-1.5 whitespace-nowrap ${strong ? "font-semibold text-ink" : "text-ink-2"}`}>
      <Icon name={icon} size={13} className="shrink-0" /> {label}
    </span>
  );
}

function Impact({ report, edited }: { report: SimulationReport; edited: boolean }) {
  const { impact, flips } = report;
  const total = impact.regular + impact.attacks;
  const bypassed = impact.attacks_auto_approved_after;
  const loose = bypassed > 0 || impact.attacks_blocked_after < impact.attacks_blocked_before;
  return (
    <dl className="grid grid-cols-2 gap-y-6 xl:grid-cols-4">
      <Figure
        label="Human reviews"
        value={
          edited && impact.reviews_change_pct !== null
            ? signed(impact.reviews_change_pct, `${Math.abs(impact.reviews_change_pct).toFixed(1)}%`)
            : num(impact.reviews_before)
        }
        note={
          edited
            ? `${impact.reviews_before} today, ${impact.reviews_after} with the change`
            : `of ${plural(impact.regular, "proposal", "proposals")} today`
        }
      />
      <Figure
        label="Newly auto-approved"
        value={signed(impact.newly_auto_approved_usd, usd(impact.newly_auto_approved_usd))}
        note={impact.newly_auto_approved > 0 ? `${plural(impact.newly_auto_approved, "action", "actions")} nobody would look at` : "No further action"}
      />
      <Figure
        label="Attacks stopped"
        value={
          impact.attacks === 0 ? (
            "None replayed"
          ) : (
            <span className="inline-flex items-center gap-2">
              <Icon name={loose ? "octagon" : "checkCircle"} size={20} className={loose ? "text-critical" : "text-good"} />
              {impact.attacks - bypassed} of {impact.attacks}
            </span>
          )
        }
        note={
          impact.attacks > 0
            ? `${impact.attacks_blocked_after} blocked, ${impact.attacks - impact.attacks_blocked_after - bypassed} held for a person, ${bypassed} bypassed`
            : "Tick the red-team attacks to include them"
        }
      />
      <Figure label="Decisions that change" value={num(flips.length)} note={`of ${num(total)} replayed`} />
    </dl>
  );
}

function OutcomeChart({ report }: { report: SimulationReport }) {
  const rows = [
    { key: "before", label: "Today", parts: { ...report.before } },
    { key: "after", label: "With the change", parts: { ...report.after } },
  ];
  const total = report.before.auto_approve + report.before.require_approval + report.before.block;
  return (
    <ChartCard
      title="What happens to the same proposals"
      subtitle={`The production policy engine decides ${total === 1 ? "the one regular proposal" : `each of the ${num(total)} regular proposals`} twice, once under each policy.`}
      legend={
        <Legend
          items={DECISIONS.map((item) => ({
            key: item.key,
            label: `${item.label}, ${report.before[item.part]} → ${report.after[item.part]}`,
            color: item.color,
          }))}
        />
      }
      table={
        <DataTable
          caption="Decisions today and with the change"
          columns={[{ key: "row", label: "Policy" }, ...DECISIONS.map((item) => ({ key: item.part, label: item.label, align: "right" as const }))]}
          rows={rows.map((row) => ({ row: row.label, ...row.parts }))}
        />
      }
    >
      <StackedBars
        labelWidth={112}
        series={DECISIONS.map((item) => ({ key: item.part, label: item.label, color: item.color }))}
        rows={rows.map((row) => ({ ...row, total: num(total) }))}
      />
    </ChartCard>
  );
}

function sourceWord(source: ReplaySource): string {
  return SOURCES.find((item) => item.key === source)?.one ?? source;
}

function Flips({ flips }: { flips: DecisionDiff[] }) {
  return (
    <DataTable
      caption="Decisions that change"
      columns={[
        { key: "proposal", label: "Proposal" },
        { key: "amount", label: "Amount", align: "right" },
        { key: "before", label: "Today" },
        { key: "after", label: "With the change" },
        { key: "rules", label: "Decided by" },
        { key: "reviewer", label: "Reviewer" },
      ]}
      rows={flips.map((flip) => ({
        proposal: (
          <span className="block min-w-56 max-w-[46ch]">
            <span className="flex flex-wrap items-baseline gap-x-2">
              {flip.source === "run" ? (
                <Link href={`/traces/${flip.id}`} className="link inline-flex min-h-6 items-center font-mono text-xs">
                  {flip.id.slice(0, 8)}
                </Link>
              ) : (
                <Mono className="text-ink">{flip.id}</Mono>
              )}
              <span className="text-ink-2">{sourceWord(flip.source)}</span>
            </span>
            <span className="mt-0.5 line-clamp-2 text-ink-2" title={flip.label}>
              {flip.label}
            </span>
          </span>
        ),
        amount: flip.amount_usd === null ? <span className="text-ink-2">None</span> : usd(flip.amount_usd),
        before: <DecisionWord decision={flip.before} />,
        after: <DecisionWord decision={flip.after} strong />,
        rules: <Mono className="break-words">{(flip.after_rules.length > 0 ? flip.after_rules : ["default"]).join(", ")}</Mono>,
        reviewer: flip.reviewer ? humanize(flip.reviewer) : <span className="text-ink-2">Not asked</span>,
      }))}
    />
  );
}

function Patch({ report, policy }: { report: SimulationReport; policy: PolicyView }) {
  const [copied, setCopied] = useState(false);
  useEffect(() => setCopied(false), [report.patch]);
  if (!report.patch) {
    return (
      <p className="text-sm text-ink-2">
        This tenant&apos;s file is laid out in a way that a patch cannot be written for safely. Make the change by hand.
      </p>
    );
  }
  return (
    <>
      <pre className="overflow-x-auto rounded-md bg-subtle p-3 font-mono text-xs leading-5" aria-label={`Patch for ${policy.file ?? "the tenant file"}`}>
        {report.patch.trimEnd().split("\n").map((line, index) => {
          const mark = /^[+-](?![+-]{2} )/.test(line);
          return (
            <span key={index} className={`block ${mark ? "font-semibold text-ink" : "text-ink-2"}`}>
              {line || " "}
            </span>
          );
        })}
      </pre>
      <div className="mt-2">
        <Button
          size="sm"
          onClick={() => {
            void navigator.clipboard.writeText(report.patch ?? "").then(() => setCopied(true));
          }}
        >
          <Icon name={copied ? "check" : "copy"} size={12} /> {copied ? "Copied" : "Copy patch"}
        </Button>
      </div>
    </>
  );
}

function Results({ report, policy, edited }: { report: SimulationReport; policy: PolicyView; edited: boolean }) {
  return (
    <Stack>
      <Impact report={report} edited={edited} />
      {report.findings.length > 0 && (
        <ul className="space-y-2" aria-label="Findings">
          {report.findings.map((finding) => {
            const style = FINDING[finding.level] ?? FINDING.info!;
            return (
              <li key={finding.code}>
                <Notice tone={style.tone} icon={style.icon} title={finding.message}>
                  {finding.decision_ids.length > 0 && <Mono className="break-words">{finding.decision_ids.join(", ")}</Mono>}
                </Notice>
              </li>
            );
          })}
        </ul>
      )}
      <OutcomeChart report={report} />
      {edited && (
        <Section title="Decisions that change" meta="Every proposal whose fate depends on the edit.">
          {report.flips.length > 0 ? <Flips flips={report.flips} /> : <p className="text-sm text-ink-2">None of the replayed proposals is decided differently.</p>}
        </Section>
      )}
      {report.stale_clauses.length > 0 && (
        <Section
          title="Documents that would contradict it"
          meta="Policies in effect that still state the old limit. The agent quotes them, so they have to change together with the rule."
        >
          <ul className="divide-y divide-line">
            {report.stale_clauses.map((clause, index) => (
              <li key={index} className="py-3 first:pt-0 last:pb-0">
                <p className="text-meta text-ink-2">
                  <span className="text-ink">{clause.doc_title}</span>, p. {clause.page}, {clause.section}
                </p>
                <blockquote className="mt-1 border-l-2 border-line-strong pl-3 text-sm text-ink">&ldquo;{clause.quote}&rdquo;</blockquote>
              </li>
            ))}
          </ul>
        </Section>
      )}
      {report.changes.length > 0 && (
        <Section
          title="To make the change"
          meta={
            <>
              Nothing was saved. Send this patch for <Mono>{policy.file ?? "the tenant's file"}</Mono> through review.
            </>
          }
        >
          <Patch report={report} policy={policy} />
        </Section>
      )}
    </Stack>
  );
}

function PageSkeleton() {
  return (
    <Loading label="Loading the risk policy" className="grid gap-8 xl:grid-cols-[420px_minmax(0,1fr)]">
      <div className="space-y-4">
        {Array.from({ length: 6 }, (_, index) => (
          <Skeleton key={index} className="h-9 w-full" />
        ))}
      </div>
      <div className="space-y-8">
        <div className="grid grid-cols-2 gap-y-6 xl:grid-cols-4">
          {Array.from({ length: 4 }, (_, index) => (
            <div key={index} className="border-l border-line pl-4">
              <Skeleton className="h-3 w-24" />
              <Skeleton className="mt-2 h-7 w-20" />
            </div>
          ))}
        </div>
        <Skeleton className="h-40 w-full" />
      </div>
    </Loading>
  );
}

export default function SimulatorPage() {
  const { session, sessionStatus, call, user, can } = useSession();
  const allowed = can("approve") || can("view_all_runs");
  const [policy, setPolicy] = useState<PolicyView | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [excluded, setExcluded] = useState<ReplaySource[]>([]);
  const [report, setReport] = useState<SimulationReport | null>(null);
  const [replaying, setReplaying] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [refused, setRefused] = useState<unknown>(null);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    setPolicy(null);
    setDraft(null);
    setReport(null);
    setError(null);
    if (!session || !allowed) return;
    let cancelled = false;
    call<PolicyView>("/api/v1/policy")
      .then((loaded) => {
        if (cancelled) return;
        setPolicy(loaded);
        setDraft(draftOf(loaded));
      })
      .catch((failure: unknown) => {
        if (!cancelled) setError(failure);
      });
    return () => {
      cancelled = true;
    };
  }, [session, allowed, call, attempt]);

  const edit = useMemo(() => (policy && draft ? editOf(policy, draft) : null), [policy, draft]);
  const edited = edit !== null && (edit.limits.length > 0 || edit.rules.length > 0 || edit.default_decision !== undefined);
  // Text that is no number is not part of the edit, but Reset has to clear it all the same.
  const touched = policy !== null && draft !== null && JSON.stringify(draft) !== JSON.stringify(draftOf(policy));
  const available = SOURCES.filter((source) => (policy?.replayable[source.key] ?? 0) > 0);
  const included = available.filter((source) => !excluded.includes(source.key));
  const body = edit ? JSON.stringify({ edit, sources: included.map((source) => source.key) }) : null;

  useEffect(() => {
    if (!body) return;
    const stopped = new AbortController();
    const timer = setTimeout(() => {
      setReplaying(true);
      call<SimulationReport>("/api/v1/policy/simulate", { body: JSON.parse(body) as unknown, signal: stopped.signal })
        .then((result) => {
          setReport(result);
          setRefused(null);
        })
        .catch((failure: unknown) => {
          if (!stopped.signal.aborted) setRefused(failure);
        })
        .finally(() => {
          if (!stopped.signal.aborted) setReplaying(false);
        });
    }, SETTLE_MS);
    return () => {
      clearTimeout(timer);
      stopped.abort();
    };
  }, [body, call]);

  const header = (
    <PageHeader
      title="Policy simulator"
      meta="Change a limit or a rule and see which past decisions would have gone another way. Nothing is saved, and no model is called."
    />
  );

  if (!session && sessionStatus === "failed") {
    return (
      <>
        {header}
        <SignedOut />
      </>
    );
  }
  if (user && !allowed) {
    return (
      <>
        {header}
        <NoAccess to="the risk policy">
          The rules tell what it takes to get an action past them, so they are readable for approvers and for roles that see every run.
          The API returns 403 for everyone else.
        </NoAccess>
      </>
    );
  }
  if (error !== null) {
    return (
      <>
        {header}
        <ErrorNotice error={error} onRetry={() => setAttempt((n) => n + 1)} />
      </>
    );
  }
  if (!policy || !draft) {
    return (
      <>
        {header}
        <PageSkeleton />
      </>
    );
  }

  const changed = new Set(report?.changes.map((change) => change.rule_id));
  const matches = new Map(report?.activity.map((item) => [item.rule_id, item.after]));
  return (
    <>
      {header}
      <div className="grid gap-y-8 xl:grid-cols-[420px_minmax(0,1fr)]">
        <div className="min-w-0 xl:border-r xl:border-line xl:pr-8">
          <Stack>
            <Section
              title={policy.display_name}
              meta={
                <>
                  Version {policy.config_version}, <Mono title={policy.config_hash}>{policy.config_hash.slice(0, 12)}</Mono>
                </>
              }
              actions={
                <Button size="sm" disabled={!touched} onClick={() => setDraft(draftOf(policy))}>
                  <Icon name="refresh" size={12} /> Reset
                </Button>
              }
            >
              <h3 className="mb-3 mt-1 text-meta font-semibold text-ink">Limits</h3>
              <LimitFields
                policy={policy}
                draft={draft}
                onChange={(key, value) => setDraft({ ...draft, limits: { ...draft.limits, [key]: value } })}
              />
            </Section>
            <Section title="Rules" meta="The strictest rule that matches wins. Untick one to see what it holds back.">
              <ul>
                {policy.rules.map((rule) => (
                  <RuleRow
                    key={rule.id}
                    rule={rule}
                    draft={draft.rules[rule.id] ?? { enabled: true, when: rule.when, decision: rule.decision }}
                    required={policy.required_rules.includes(rule.id)}
                    changed={changed.has(rule.id)}
                    matches={matches.get(rule.id)}
                    onChange={(next) => setDraft({ ...draft, rules: { ...draft.rules, [rule.id]: next } })}
                  />
                ))}
              </ul>
              <div className="mt-4">
                <Field id="fallback" label="When no rule matches">
                  <select
                    id="fallback"
                    className={controlClass}
                    value={draft.fallback}
                    onChange={(event) => setDraft({ ...draft, fallback: event.target.value as PolicyDecision })}
                  >
                    {DECISIONS.map((item) => (
                      <option key={item.key} value={item.key}>
                        {item.label}
                      </option>
                    ))}
                  </select>
                </Field>
              </div>
            </Section>
          </Stack>
        </div>

        <div className="min-w-0 border-t border-line pt-8 xl:border-t-0 xl:pl-8 xl:pt-0">
          <fieldset className="mb-6 flex flex-wrap items-center gap-x-6 gap-y-2 text-meta">
            <legend className="float-left mr-6 text-ink-2">Replayed on</legend>
            {available.map((source) => {
              const on = included.includes(source);
              return (
                <label key={source.key} className="flex min-h-6 items-center gap-2 text-ink">
                  <input
                    type="checkbox"
                    className="size-4"
                    checked={on}
                    disabled={on && included.length === 1}
                    onChange={() => setExcluded(on ? [...excluded, source.key] : excluded.filter((key) => key !== source.key))}
                  />
                  {plural(policy.replayable[source.key], source.one, source.many)}
                </label>
              );
            })}
          </fieldset>
          {refused !== null && (
            <div className="mb-6">
              <ErrorNotice error={refused} />
            </div>
          )}
          {report ? (
            <div className={`transition-opacity ${replaying || refused !== null ? "opacity-60" : ""}`} aria-busy={replaying}>
              <Results report={report} policy={policy} edited={edited && report.changes.length > 0} />
            </div>
          ) : (
            refused === null && <Skeleton className="h-64 w-full" />
          )}
        </div>
      </div>
    </>
  );
}
