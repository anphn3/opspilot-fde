"use client";

import Link from "next/link";
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";

import { Icon, Spinner } from "@/components/Icon";
import { Citations, SignalsPanel } from "@/components/run";
import {
  ApprovalStatusBadge,
  Button,
  EmptyState,
  ErrorNotice,
  Field,
  JsonBlock,
  Kv,
  Loading,
  Mono,
  Notice,
  PageHeader,
  PolicyBadge,
  Section,
  Segmented,
  SignedOut,
  Skeleton,
  Stack,
  StatusBadge,
  controlClass,
  textareaClass,
} from "@/components/ui";
import { dateTime, humanize, phrase, pretty, relativeTime, usd } from "@/lib/format";
import { displayName, useSession } from "@/lib/session";
import type { ApprovalView, DecisionResponse, JsonObject } from "@/lib/types";

const REFRESH_MS = 5000;

type Scope = "pending" | "all";

function amountOf(args: JsonObject): string | null {
  const amount = args.amount;
  return typeof amount === "number" ? usd(amount) : null;
}

/** "A", "B" or "C": preset titles in running text. */
function presetNames(titles: string[]): ReactNode {
  return titles.map((title, index) => (
    <span key={title}>
      {index > 0 && (index === titles.length - 1 ? " or " : ", ")}
      &ldquo;{title}&rdquo;
    </span>
  ));
}

function ApprovalDetail({ approval, onDecided }: { approval: ApprovalView; onDecided: () => void }) {
  const { session, user, tenant, catalog, call } = useSession();
  const [argsText, setArgsText] = useState(() => pretty(approval.proposed_args));
  const [comment, setComment] = useState("");
  const [submitting, setSubmitting] = useState<string | null>(null);
  const [failure, setFailure] = useState<{ error: unknown; retry: () => void } | null>(null);
  const [result, setResult] = useState<DecisionResponse | null>(null);

  let parsedArgs: JsonObject | null = null;
  let parseError: string | null = null;
  try {
    const value: unknown = JSON.parse(argsText);
    if (value && typeof value === "object" && !Array.isArray(value)) parsedArgs = value as JsonObject;
    else parseError = "Arguments must be a JSON object.";
  } catch (error) {
    parseError = error instanceof Error ? error.message : "Invalid JSON";
  }
  const edited = parsedArgs !== null && JSON.stringify(parsedArgs) !== JSON.stringify(approval.proposed_args);
  const limit = user?.approval_limits[approval.tool_name];
  const ownRequest = session?.userId === approval.requested_by;
  const pending = approval.status === "pending" && !result;
  const tenantId = session?.tenantId ?? "";
  const amount = amountOf(approval.proposed_args);

  async function decide(decision: "approve" | "reject" | "edit_args") {
    setSubmitting(decision);
    setFailure(null);
    try {
      const body: { decision: string; comment?: string; edited_args?: JsonObject } = { decision };
      if (comment.trim()) body.comment = comment.trim();
      if (decision === "edit_args" && parsedArgs) body.edited_args = parsedArgs;
      const response = await call<DecisionResponse>(`/api/v1/approvals/${approval.id}/decision`, { body });
      setResult(response);
      onDecided();
    } catch (error) {
      setFailure({ error, retry: () => void decide(decision) });
    } finally {
      setSubmitting(null);
    }
  }

  return (
    <Stack>
      <section aria-labelledby="approval-heading">
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
          <h2 id="approval-heading" className="font-mono text-lg font-semibold text-ink">
            {approval.tool_name}
          </h2>
          {amount && <span className="text-lg font-semibold text-ink">{amount}</span>}
          <ApprovalStatusBadge status={result?.approval.status ?? approval.status} />
          <Link href={`/traces/${approval.run_id}`} className="link ml-auto inline-flex min-h-6 items-center text-meta">
            Open trace
          </Link>
        </div>
        <p className="mt-1 text-meta text-ink-2">
          Requested by {displayName(catalog, tenantId, approval.requested_by)} {relativeTime(approval.created_at)}.
          {approval.expires_at ? ` Expires ${dateTime(approval.expires_at)}.` : ""}
        </p>
        <p className="mt-4 max-w-[75ch] whitespace-pre-wrap break-words text-sm leading-6 text-ink">{approval.summary}</p>
        <div className="mt-4 space-y-2">
          <PolicyBadge decision={approval.policy_decision} />
          <ul className="space-y-1.5 text-sm text-ink">
            {approval.policy_reasons.map((reason) => (
              <li key={reason} className="flex gap-2">
                <Icon name="triangle" size={13} className="mt-1 shrink-0 text-warning" /> {reason}
              </li>
            ))}
          </ul>
        </div>
      </section>

      {pending && (
        <Section title="Decision" meta="Approve, reject, or edit the arguments. Edits are re-validated and re-checked by the policy engine.">
          <div className="max-w-3xl space-y-4">
            {ownRequest && tenant?.separation_of_duties && (
              <Notice tone="attention" title="You requested this action">
                Separation of duties is on for {tenant.display_name}, so your approval will be refused. Switch to another approver.
              </Notice>
            )}
            <p className="flex flex-wrap items-center gap-x-2 gap-y-1 text-meta text-ink-2">
              <Icon name="key" size={13} className="shrink-0" />
              {limit === "true" ? (
                <span>
                  Your role may approve <Mono>{approval.tool_name}</Mono> without a limit.
                </span>
              ) : limit ? (
                <span>
                  Your approval limit for <Mono>{approval.tool_name}</Mono>: <Mono className="text-ink">{limit}</Mono>
                </span>
              ) : (
                <span>
                  Your role ({phrase(user?.role ?? "unknown")}) has no approval authority for <Mono>{approval.tool_name}</Mono>.
                </span>
              )}
            </p>
            <Field
              id="decision-args"
              label="Arguments"
              hint={
                parseError ? (
                  <span className="text-critical-ink">Invalid JSON: {parseError}</span>
                ) : edited ? (
                  "Edited. Use Edit & resume to approve the corrected action."
                ) : (
                  "Edit them to approve a corrected action."
                )
              }
            >
              <textarea
                id="decision-args"
                aria-describedby="decision-args-hint"
                aria-invalid={parseError !== null}
                className={`${textareaClass} min-h-40 font-mono text-xs leading-5`}
                value={argsText}
                spellCheck={false}
                onChange={(event) => setArgsText(event.target.value)}
              />
            </Field>
            <Field id="decision-comment" label="Comment" hint="Stored in the audit trail.">
              <input
                id="decision-comment"
                aria-describedby="decision-comment-hint"
                className={controlClass}
                value={comment}
                onChange={(event) => setComment(event.target.value)}
                maxLength={2000}
              />
            </Field>
            <div className="flex flex-wrap gap-2">
              <Button variant="primary" disabled={submitting !== null || edited} onClick={() => void decide("approve")}>
                {submitting === "approve" ? <Spinner size={14} /> : <Icon name="check" size={14} />} Approve
              </Button>
              <Button disabled={submitting !== null} onClick={() => void decide("reject")}>
                {submitting === "reject" ? <Spinner size={14} /> : <Icon name="xCircle" size={14} />} Reject
              </Button>
              <Button disabled={submitting !== null || !edited || parseError !== null} onClick={() => void decide("edit_args")}>
                {submitting === "edit_args" ? <Spinner size={14} /> : <Icon name="play" size={13} />} Edit &amp; resume
              </Button>
            </div>
            {failure !== null && <ErrorNotice error={failure.error} onRetry={failure.retry} retrying={submitting !== null} />}
          </div>
        </Section>
      )}

      {result && (
        <div>
          <Notice
            tone={result.run.status === "FAILED" ? "critical" : "neutral"}
            icon={result.run.status === "FAILED" ? "octagon" : "checkCircle"}
            title="Decision recorded"
            live
          >
            <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
              <StatusBadge status={result.run.status} />
              {result.run.outcome && <Mono>{result.run.outcome}</Mono>}
              <Link href={`/traces/${result.run.id}`} className="link">
                Open the trace
              </Link>
            </span>
            {result.run.final_answer && <p className="mt-2 whitespace-pre-wrap break-words text-ink">{result.run.final_answer}</p>}
          </Notice>
        </div>
      )}

      {approval.status !== "pending" && !result && (
        <Section title="Decision record">
          <dl className="grid grid-cols-2 gap-x-6 gap-y-3 sm:grid-cols-4">
            <Kv label="Decided by">{approval.decided_by ? displayName(catalog, tenantId, approval.decided_by) : "Not decided"}</Kv>
            <Kv label="Role">{approval.decided_role ? humanize(approval.decided_role) : "Not recorded"}</Kv>
            <Kv label="Decision">{humanize(approval.decision ?? approval.status)}</Kv>
            <Kv label="Channel">{approval.channel ?? "Not recorded"}</Kv>
          </dl>
          {approval.comment && <p className="mt-4 text-sm text-ink">&ldquo;{approval.comment}&rdquo;</p>}
          {approval.final_args && (
            <div className="mt-4">
              <h3 className="mb-1.5 text-meta font-semibold text-ink">Executed arguments</h3>
              <JsonBlock value={approval.final_args} />
            </div>
          )}
        </Section>
      )}

      <Section title="Evidence the agent cited">
        <Citations citations={approval.citations} />
      </Section>
      <Section title="Risk signals">
        <SignalsPanel signals={approval.risk_signals} />
      </Section>
    </Stack>
  );
}

function ListSkeleton() {
  return (
    <Loading label="Loading approvals">
      {Array.from({ length: 4 }, (_, row) => (
        <div key={row} className="py-2.5">
          <Skeleton className="my-0.5 h-4 w-1/2" />
          <Skeleton className="mt-1.5 h-3 w-3/4" />
        </div>
      ))}
    </Loading>
  );
}

export default function ApprovalsPage() {
  const { session, sessionStatus, call, can, tenant, catalog, signIn, signingIn } = useSession();
  const [scope, setScope] = useState<Scope>("pending");
  // The list remembers the tenant it was loaded for: under any other tenant it reads as not loaded yet, so a tenant
  // switch never shows, or looks up a selection in, the previous tenant's approvals.
  const [list, setList] = useState<{ tenant: string; items: ApprovalView[] } | null>(null);
  const tenantId = session?.tenantId;
  const approvals = list && list.tenant === tenantId ? list.items : null;
  const [selectedId, setSelectedId] = useState<string | null>(null);
  // The selected approval's latest view. It outlives the list entry, so a decision's result stays on screen
  // after the approval leaves the pending list.
  const [detail, setDetail] = useState<ApprovalView | null>(null);
  const [loadError, setLoadError] = useState<unknown>(null);
  const [refreshKey, setRefreshKey] = useState(0);
  const allowed = can("approve") || can("view_all_runs");

  // A new tenant starts clean, selection included. The #approval-id in the URL (the console's "Review as") belongs to
  // the tenant the page opened with, so it picks the first selection only and is dropped on a later tenant switch.
  const activeTenant = useRef<string | null>(null);
  useEffect(() => {
    if (!tenantId || activeTenant.current === tenantId) return;
    const first = activeTenant.current === null;
    activeTenant.current = tenantId;
    setList(null);
    setDetail(null);
    setLoadError(null);
    if (first) {
      setSelectedId(window.location.hash.slice(1) || null);
    } else {
      if (window.location.hash) window.history.replaceState(null, "", window.location.pathname + window.location.search);
      setSelectedId(null);
    }
  }, [tenantId]);

  const load = useCallback(async () => {
    if (!session || !allowed) return;
    const forTenant = session.tenantId;
    try {
      const items = await call<ApprovalView[]>(`/api/v1/approvals?status=${scope === "pending" ? "pending" : ""}&limit=100`);
      if (forTenant !== activeTenant.current) return; // a refresh that was in flight across a tenant switch
      setList({ tenant: forTenant, items });
      setLoadError(null);
      setSelectedId((current) => current ?? items[0]?.id ?? null);
    } catch (error) {
      if (forTenant === activeTenant.current) setLoadError(error);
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
  // Shown only beside this tenant's list: until a switched-to tenant's list arrives, the old detail stays off screen.
  const selected = approvals !== null && detail?.id === selectedId ? detail : null;
  const hitlPresets = (catalog?.scenarios ?? []).filter((s) => s.tenant_id === session?.tenantId && s.approver_id);
  const requesterName = (userId: string) => tenant?.users.find((u) => u.user_id === userId)?.display_name ?? userId;

  if (!session && sessionStatus === "failed") {
    return (
      <>
        <PageHeader title="HITL inbox" />
        <SignedOut />
      </>
    );
  }

  if (session && !allowed) {
    return (
      <>
        <PageHeader title="HITL inbox" />
        <div className="max-w-2xl space-y-6">
          <Notice icon="lock" title={`${session.principal.display_name} (${phrase(session.principal.role)}) cannot see approvals`}>
            Approvals need the approve or view_all_runs permission. The API returns 403 for this role, so the inbox has nothing to
            hide.
          </Notice>
          {approvers.length > 0 && (
            <Section title="Switch to an approver">
              <div className="flex flex-wrap gap-2">
                {approvers.map((approver) => (
                  <Button
                    key={approver.user_id}
                    disabled={signingIn}
                    onClick={() => void signIn(session.tenantId, approver.user_id).catch(() => undefined)}
                  >
                    {approver.display_name} ({phrase(approver.role)})
                  </Button>
                ))}
              </div>
            </Section>
          )}
        </div>
      </>
    );
  }

  return (
    <>
      <PageHeader
        title="HITL inbox"
        meta={
          tenant
            ? `${tenant.display_name}. Approvals expire after ${tenant.approval_ttl_hours} h. The list refreshes every ${REFRESH_MS / 1000} s.`
            : undefined
        }
        actions={
          <Segmented<Scope>
            label="Approval scope"
            value={scope}
            onChange={setScope}
            options={[
              { value: "pending", label: "Pending" },
              { value: "all", label: "All" },
            ]}
          />
        }
      />
      <div className="grid gap-y-8 lg:grid-cols-[minmax(0,360px)_minmax(0,1fr)]">
        <div className="min-w-0 lg:border-r lg:border-line lg:pr-6">
          {loadError !== null && (
            <div className="mb-4">
              <ErrorNotice error={loadError} onRetry={() => setRefreshKey((key) => key + 1)} />
            </div>
          )}
          {approvals === null ? (
            loadError === null && <ListSkeleton />
          ) : approvals.length === 0 ? (
            <EmptyState
              title={scope === "pending" ? "Nothing is waiting for a decision" : "No approvals yet"}
              action={
                <Link href="/console" className="link text-meta">
                  Open the live console
                </Link>
              }
            >
              {hitlPresets.length > 0 ? (
                <>Run the {presetNames(hitlPresets.map((s) => s.title))} preset in the console to send an action here.</>
              ) : (
                "Actions the policy engine sends for approval appear here."
              )}
            </EmptyState>
          ) : (
            <ul className="-mx-3" aria-label={scope === "pending" ? "Pending approvals" : "All approvals"}>
              {approvals.map((approval) => {
                const active = approval.id === selectedId;
                const amount = amountOf(approval.proposed_args);
                return (
                  <li key={approval.id}>
                    <button
                      type="button"
                      onClick={() => setSelectedId(approval.id)}
                      aria-pressed={active}
                      className={`w-full rounded-md px-3 py-2.5 text-left transition-colors ${
                        active ? "bg-selected shadow-[inset_2px_0_0_var(--ink)]" : "hover:bg-subtle"
                      }`}
                    >
                      <span className="flex items-baseline justify-between gap-3">
                        <span className="truncate font-mono text-sm text-ink">{approval.tool_name}</span>
                        {amount && <span className="shrink-0 text-sm text-ink">{amount}</span>}
                      </span>
                      <span className="mt-0.5 flex items-center justify-between gap-3 text-meta text-ink-2">
                        <span className="truncate">
                          {requesterName(approval.requested_by)}, {relativeTime(approval.created_at)}
                        </span>
                        {scope === "all" && <ApprovalStatusBadge status={approval.status} />}
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
        </div>
        <div className="min-w-0 border-t border-line pt-8 lg:border-t-0 lg:pl-8 lg:pt-0">
          {selected ? (
            <ApprovalDetail key={`${selected.id}-${session?.userId}`} approval={selected} onDecided={() => setRefreshKey((k) => k + 1)} />
          ) : (
            <EmptyState title="Select an approval">Risk reasons, cited evidence and the decision controls appear here.</EmptyState>
          )}
        </div>
      </div>
    </>
  );
}
