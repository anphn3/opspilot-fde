"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";

import { Icon, Spinner } from "@/components/Icon";
import { Citations, SignalsPanel } from "@/components/run";
import {
  ApprovalStatusBadge,
  Button,
  Callout,
  Card,
  Chip,
  EmptyState,
  ErrorCallout,
  Field,
  JsonBlock,
  Kv,
  PolicyBadge,
  StatusBadge,
  inputClass,
} from "@/components/ui";
import { dateTime, humanize, pretty, relativeTime, usd } from "@/lib/format";
import { displayName, useSession } from "@/lib/session";
import type { ApprovalView, DecisionResponse, JsonObject } from "@/lib/types";

const REFRESH_MS = 5000;

function amountOf(args: JsonObject): string | null {
  const amount = args.amount;
  return typeof amount === "number" ? usd(amount) : null;
}

function ApprovalDetail({ approval, onDecided }: { approval: ApprovalView; onDecided: () => void }) {
  const { session, user, tenant, catalog, call } = useSession();
  const [argsText, setArgsText] = useState(() => pretty(approval.proposed_args));
  const [comment, setComment] = useState("");
  const [submitting, setSubmitting] = useState<string | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [result, setResult] = useState<DecisionResponse | null>(null);

  let parsedArgs: JsonObject | null = null;
  let parseError: string | null = null;
  try {
    const value: unknown = JSON.parse(argsText);
    if (value && typeof value === "object" && !Array.isArray(value)) parsedArgs = value as JsonObject;
    else parseError = "Arguments must be a JSON object.";
  } catch (failure) {
    parseError = failure instanceof Error ? failure.message : "Invalid JSON";
  }
  const edited = parsedArgs !== null && JSON.stringify(parsedArgs) !== JSON.stringify(approval.proposed_args);
  const limit = user?.approval_limits[approval.tool_name];
  const ownRequest = session?.userId === approval.requested_by;
  const pending = approval.status === "pending" && !result;

  async function decide(decision: "approve" | "reject" | "edit_args") {
    setSubmitting(decision);
    setError(null);
    try {
      const body: { decision: string; comment?: string; edited_args?: JsonObject } = { decision };
      if (comment.trim()) body.comment = comment.trim();
      if (decision === "edit_args" && parsedArgs) body.edited_args = parsedArgs;
      const response = await call<DecisionResponse>(`/api/v1/approvals/${approval.id}/decision`, { body });
      setResult(response);
      onDecided();
    } catch (failure) {
      setError(failure);
    } finally {
      setSubmitting(null);
    }
  }

  return (
    <div className="space-y-4">
      <Card
        title={
          <span className="flex flex-wrap items-center gap-2">
            <span className="font-mono">{approval.tool_name}</span>
            {amountOf(approval.proposed_args) && <span>{amountOf(approval.proposed_args)}</span>}
            <ApprovalStatusBadge status={result?.approval.status ?? approval.status} />
          </span>
        }
        subtitle={`Requested by ${displayName(catalog, session?.tenantId ?? "", approval.requested_by)} · ${relativeTime(approval.created_at)}${
          approval.expires_at ? ` · expires ${dateTime(approval.expires_at)}` : ""
        }`}
        actions={
          <Link href={`/traces/${approval.run_id}`} className="inline-flex items-center gap-1 text-xs font-medium text-accent-ink hover:underline">
            Trace <Icon name="arrowRight" size={12} />
          </Link>
        }
      >
        <p className="text-sm text-ink">{approval.summary}</p>
        <div className="mt-3 space-y-1.5">
          <PolicyBadge decision={approval.policy_decision} />
          <ul className="space-y-1 text-sm text-ink">
            {approval.policy_reasons.map((reason) => (
              <li key={reason} className="flex gap-1.5">
                <span className="mt-0.5 text-warning">
                  <Icon name="triangle" size={13} />
                </span>
                {reason}
              </li>
            ))}
          </ul>
        </div>
      </Card>

      {pending && (
        <Card title="Decision" subtitle="Approve, reject, or edit the arguments: edits are re-validated and re-checked by the policy engine.">
          <div className="space-y-3">
            {ownRequest && tenant?.separation_of_duties && (
              <Callout tone="warning" title="You requested this action">
                Separation of duties is on for {tenant.display_name}: your approval will be refused. Switch to another approver.
              </Callout>
            )}
            <p className="flex items-center gap-1.5 text-xs text-ink-2">
              <Icon name="key" size={12} />
              {limit
                ? `Your approval limit for ${approval.tool_name}: ${limit}`
                : `Your role (${user?.role ?? "unknown"}) has no approval authority for ${approval.tool_name}.`}
            </p>
            <Field label="Arguments (edit to approve a corrected action)" hint={parseError ? `Invalid: ${parseError}` : edited ? "Edited: use Edit & resume." : undefined}>
              <textarea
                className={`${inputClass} min-h-40 font-mono text-xs`}
                value={argsText}
                spellCheck={false}
                onChange={(event) => setArgsText(event.target.value)}
                aria-invalid={parseError !== null}
              />
            </Field>
            <Field label="Comment (stored in the audit trail)">
              <input className={inputClass} value={comment} onChange={(event) => setComment(event.target.value)} maxLength={2000} />
            </Field>
            <div className="flex flex-wrap gap-2">
              <Button variant="primary" disabled={submitting !== null || edited} onClick={() => void decide("approve")}>
                {submitting === "approve" ? <Spinner size={14} /> : <Icon name="check" size={14} />} Approve
              </Button>
              <Button variant="danger" disabled={submitting !== null} onClick={() => void decide("reject")}>
                {submitting === "reject" ? <Spinner size={14} /> : <Icon name="xCircle" size={14} />} Reject
              </Button>
              <Button disabled={submitting !== null || !edited || parseError !== null} onClick={() => void decide("edit_args")}>
                {submitting === "edit_args" ? <Spinner size={14} /> : <Icon name="play" size={14} />} Edit &amp; resume
              </Button>
            </div>
            {error !== null && <ErrorCallout error={error} />}
          </div>
        </Card>
      )}

      {result && (
        <Callout tone={result.run.status === "COMPLETED" ? "good" : result.run.status === "FAILED" ? "critical" : "info"} title="Decision recorded">
          <span className="flex flex-wrap items-center gap-2">
            <StatusBadge status={result.run.status} />
            {result.run.outcome && <Chip>{result.run.outcome}</Chip>}
            <Link href={`/traces/${result.run.id}`} className="text-accent-ink hover:underline">
              Open the trace
            </Link>
          </span>
          {result.run.final_answer && <p className="mt-2 whitespace-pre-wrap text-ink">{result.run.final_answer}</p>}
        </Callout>
      )}

      {approval.status !== "pending" && !result && (
        <Card title="Decision record">
          <dl className="grid grid-cols-2 gap-3 sm:grid-cols-4">
            <Kv label="Decided by">{approval.decided_by ?? "-"}</Kv>
            <Kv label="Role">{approval.decided_role ? humanize(approval.decided_role) : "-"}</Kv>
            <Kv label="Decision">{approval.decision ?? approval.status}</Kv>
            <Kv label="Channel">{approval.channel ?? "-"}</Kv>
          </dl>
          {approval.comment && <p className="mt-3 text-sm text-ink">&ldquo;{approval.comment}&rdquo;</p>}
          {approval.final_args && (
            <div className="mt-3">
              <p className="mb-1 text-xs text-ink-2">Executed arguments</p>
              <JsonBlock value={approval.final_args} />
            </div>
          )}
        </Card>
      )}

      <Card title="Evidence the agent cited">
        <Citations citations={approval.citations} />
      </Card>
      <Card title="Risk signals">
        <SignalsPanel signals={approval.risk_signals} />
      </Card>
    </div>
  );
}

export default function ApprovalsPage() {
  const { session, call, can, tenant, signIn, signingIn } = useSession();
  const [scope, setScope] = useState<"pending" | "all">("pending");
  const [approvals, setApprovals] = useState<ApprovalView[] | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  // The selected approval's latest view. It outlives the list entry, so a decision's result stays on screen
  // after the approval leaves the pending list.
  const [detail, setDetail] = useState<ApprovalView | null>(null);
  const [loadError, setLoadError] = useState<unknown>(null);
  const [refreshKey, setRefreshKey] = useState(0);
  const allowed = can("approve") || can("view_all_runs");

  useEffect(() => {
    const focus = window.location.hash.slice(1);
    if (focus) setSelectedId(focus);
  }, []);

  const load = useCallback(async () => {
    if (!session || !allowed) return;
    try {
      const list = await call<ApprovalView[]>(`/api/v1/approvals?status=${scope === "pending" ? "pending" : ""}&limit=100`);
      setApprovals(list);
      setLoadError(null);
      setSelectedId((current) => current ?? list[0]?.id ?? null);
    } catch (failure) {
      setLoadError(failure);
    }
  }, [session, allowed, scope, call]);

  useEffect(() => {
    void load();
    const timer = setInterval(() => void load(), REFRESH_MS);
    return () => clearInterval(timer);
  }, [load, refreshKey]);

  useEffect(() => {
    if (!selectedId || !session || !allowed || approvals === null) return;
    const listed = approvals.find((a) => a.id === selectedId);
    if (listed) {
      setDetail(listed);
      return;
    }
    // Decided, expired or outside the current scope: read it directly (404 if this persona may not see it).
    let cancelled = false;
    call<ApprovalView>(`/api/v1/approvals/${selectedId}`)
      .then((view) => !cancelled && setDetail(view))
      .catch(() => {
        if (cancelled) return;
        setDetail(null);
        setSelectedId(approvals[0]?.id ?? null);
      });
    return () => {
      cancelled = true;
    };
  }, [selectedId, approvals, session, allowed, call]);

  const approvers = (tenant?.users ?? []).filter((u) => u.permissions.includes("approve"));
  const selected = detail?.id === selectedId ? detail : null;

  if (session && !allowed) {
    return (
      <div className="mx-auto max-w-2xl space-y-4">
        <Callout tone="warning" title={`${session.principal.display_name} (${humanize(session.principal.role)}) cannot see approvals`}>
          Approvals need the approve or view_all_runs permission. The API returns 403 for this role; the inbox does not hide anything the
          role could see.
        </Callout>
        {approvers.length > 0 && (
          <Card title="Switch to an approver">
            <div className="flex flex-wrap gap-2">
              {approvers.map((approver) => (
                <Button key={approver.user_id} disabled={signingIn} onClick={() => void signIn(session.tenantId, approver.user_id).catch(() => undefined)}>
                  {approver.display_name} - {humanize(approver.role)}
                </Button>
              ))}
            </div>
          </Card>
        )}
      </div>
    );
  }

  return (
    <div className="grid gap-4 lg:grid-cols-[minmax(0,380px)_minmax(0,1fr)]">
      <div className="space-y-3">
        <Card
          title="HITL inbox"
          subtitle={tenant ? `${tenant.display_name} · approvals expire after ${tenant.approval_ttl_hours} h` : undefined}
          actions={
            <div className="flex rounded-lg border border-line p-0.5 text-xs" role="group" aria-label="Approval scope">
              {(["pending", "all"] as const).map((value) => (
                <button
                  key={value}
                  type="button"
                  aria-pressed={scope === value}
                  onClick={() => setScope(value)}
                  className={`rounded-md px-2 py-1 ${scope === value ? "bg-accent-wash font-medium text-ink" : "text-ink-2 hover:text-ink"}`}
                >
                  {value === "pending" ? "Pending" : "All"}
                </button>
              ))}
            </div>
          }
        >
          {loadError !== null && <ErrorCallout error={loadError} />}
          {approvals === null ? (
            <p className="flex items-center gap-2 text-sm text-ink-2">
              <Spinner size={14} /> Loading...
            </p>
          ) : approvals.length === 0 ? (
            <EmptyState title={scope === "pending" ? "Nothing waiting for you" : "No approvals yet"}>
              Run the &ldquo;High-risk refund&rdquo; or &ldquo;Sev-1 production restart&rdquo; preset in the console.
            </EmptyState>
          ) : (
            <ul className="space-y-1.5">
              {approvals.map((approval) => {
                const active = approval.id === selectedId;
                return (
                  <li key={approval.id}>
                    <button
                      type="button"
                      onClick={() => setSelectedId(approval.id)}
                      aria-pressed={active}
                      className={`w-full rounded-lg border px-3 py-2 text-left ${active ? "border-accent bg-accent-wash" : "border-line hover:bg-surface-2"}`}
                    >
                      <span className="flex items-center justify-between gap-2">
                        <span className="font-mono text-sm text-ink">{approval.tool_name}</span>
                        <ApprovalStatusBadge status={approval.status} />
                      </span>
                      <span className="mt-0.5 flex items-center justify-between gap-2 text-xs text-ink-2">
                        <span className="truncate">
                          {amountOf(approval.proposed_args) ?? humanize(approval.workflow)} · by {tenant?.users.find((u) => u.user_id === approval.requested_by)?.display_name ?? approval.requested_by}
                        </span>
                        <span className="shrink-0">{relativeTime(approval.created_at)}</span>
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
        </Card>
      </div>
      <div>
        {selected ? (
          <ApprovalDetail key={`${selected.id}-${session?.userId}`} approval={selected} onDecided={() => setRefreshKey((k) => k + 1)} />
        ) : (
          <EmptyState title="Select an approval">Risk reasons, cited evidence and the decision controls appear here.</EmptyState>
        )}
      </div>
    </div>
  );
}
