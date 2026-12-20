"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";

import { Icon, Spinner } from "@/components/Icon";
import { Button, EmptyState, ErrorNotice, Loading, Mono, PageHeader, SignedOut, Skeleton, StatusBadge } from "@/components/ui";
import { dateTime, humanize, ms, relativeTime, usd } from "@/lib/format";
import { useSession } from "@/lib/session";
import type { RunView } from "@/lib/types";

const COLUMNS: { label: string; right?: boolean }[] = [
  { label: "Workflow" },
  { label: "Status" },
  { label: "Outcome" },
  { label: "Requested by" },
  { label: "Router" },
  { label: "Created" },
  { label: "Cost", right: true },
  { label: "Model latency", right: true },
  { label: "LLM calls", right: true },
];

// The header sticks under the app header (h-13 plus its hairline) on wide screens.
const TH = "h-9 whitespace-nowrap bg-page px-3 text-meta font-semibold text-ink-2 shadow-[inset_0_-1px_0_var(--line)] first:pl-0 last:pr-0 lg:sticky lg:top-[53px] lg:z-10";
const TD = "h-10 whitespace-nowrap px-3 first:pl-0 last:pr-0";

export default function TracesPage() {
  const { session, sessionStatus, call, can, tenant } = useSession();
  const [runs, setRuns] = useState<RunView[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [loading, setLoading] = useState(false);

  const load = useCallback(async () => {
    if (!session) return;
    setLoading(true);
    try {
      setRuns(await call<RunView[]>("/api/v1/runs?limit=100"));
      setError(null);
    } catch (failure) {
      setError(failure);
    } finally {
      setLoading(false);
    }
  }, [session, call]);

  useEffect(() => {
    void load();
  }, [load]);

  const everyone = can("view_all_runs");
  const userName = (userId: string) => tenant?.users.find((u) => u.user_id === userId)?.display_name ?? userId;

  if (!session && sessionStatus === "failed") {
    return (
      <>
        <PageHeader title="Runs" />
        <SignedOut />
      </>
    );
  }

  return (
    <>
      <PageHeader
        title="Runs"
        meta={
          session
            ? everyone
              ? `All runs in ${tenant?.display_name ?? session.tenantId}. This role has view_all_runs.`
              : `Runs requested by ${session.principal.display_name}. Other users' runs are invisible to this role: the API returns 404, never 403.`
            : "Loading the signed-in persona..."
        }
        actions={
          <Button onClick={() => void load()} disabled={loading || !session}>
            {loading ? <Spinner size={13} /> : <Icon name="refresh" size={13} />} Refresh
          </Button>
        }
      />
      {error !== null && (
        <div className="mb-4">
          <ErrorNotice error={error} onRetry={() => void load()} retrying={loading} />
        </div>
      )}
      {runs === null ? (
        error === null && (
          <Loading label="Loading runs">
            <div className="border-b border-line pb-2">
              <Skeleton className="h-4 w-full max-w-xl" />
            </div>
            {Array.from({ length: 8 }, (_, row) => (
              <div key={row} className="flex h-10 items-center gap-6 border-b border-line">
                <Skeleton className="h-3.5 w-40" />
                <Skeleton className="h-3.5 w-24" />
                <Skeleton className="h-3.5 w-32" />
                <Skeleton className="ml-auto h-3.5 w-16" />
              </div>
            ))}
          </Loading>
        )
      ) : runs.length === 0 ? (
        <EmptyState
          title="No runs yet"
          action={
            <Link href="/console" className="link text-meta">
              Open the live console
            </Link>
          }
        >
          Runs this persona can see appear here, newest first.
        </EmptyState>
      ) : (
        <div className={`relative overflow-x-auto transition-opacity lg:overflow-visible ${loading ? "opacity-60" : ""}`} aria-busy={loading}>
          <table className="w-full border-collapse text-left text-sm">
            <caption className="sr-only">Runs, newest first</caption>
            <thead>
              <tr>
                {COLUMNS.map((column) => (
                  <th key={column.label} scope="col" className={`${TH} ${column.right ? "text-right" : ""}`}>
                    {column.label}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {runs.map((run) => (
                <tr key={run.id} className="border-b border-line hover:bg-subtle">
                  <td className={TD}>
                    <Link href={`/traces/${run.id}`} className="link inline-flex min-h-6 items-center text-ink">
                      {humanize(run.workflow)}
                      {/* Many runs share a workflow: the run id tells the links apart for a screen reader. */}
                      <span className="sr-only">, run {run.id.slice(0, 8)}</span>
                    </Link>
                  </td>
                  <td className={TD}>
                    <StatusBadge status={run.status} />
                  </td>
                  <td className={TD}>{run.outcome && <Mono>{run.outcome}</Mono>}</td>
                  <td className={`${TD} text-ink-2`} title={run.requested_by}>
                    {userName(run.requested_by)}
                  </td>
                  <td className={`${TD} text-ink-2`}>{humanize(run.router_mode)}</td>
                  <td className={`${TD} text-ink-2`} title={dateTime(run.created_at)}>
                    {relativeTime(run.created_at)}
                  </td>
                  <td className={`${TD} text-right text-ink`}>{usd(run.total_cost_usd)}</td>
                  <td className={`${TD} text-right text-ink`}>{ms(run.total_latency_ms)}</td>
                  <td className={`${TD} text-right text-ink`}>{run.llm_calls}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}
