"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";

import { Spinner } from "@/components/Icon";
import { Button, Card, Chip, EmptyState, ErrorCallout, StatusBadge } from "@/components/ui";
import { humanize, ms, relativeTime, usd } from "@/lib/format";
import { useSession } from "@/lib/session";
import type { RunView } from "@/lib/types";

export default function TracesPage() {
  const { session, call, can } = useSession();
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
  return (
    <Card
      title="Runs"
      subtitle={
        session
          ? everyone
            ? `All runs in ${session.tenantId} (view_all_runs)`
            : `Runs requested by ${session.principal.display_name}: other users' runs are invisible to this role (returned as 404, never 403)`
          : "Pick a persona"
      }
      actions={
        <Button onClick={() => void load()} disabled={loading || !session}>
          {loading ? <Spinner size={13} /> : null} Refresh
        </Button>
      }
    >
      {error !== null && <ErrorCallout error={error} />}
      {runs === null ? (
        <p className="flex items-center gap-2 text-sm text-ink-2">
          <Spinner size={14} /> Loading...
        </p>
      ) : runs.length === 0 ? (
        <EmptyState title="No runs yet">Start one from the live console.</EmptyState>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full border-collapse text-left text-sm">
            <thead>
              <tr className="border-b border-line text-xs text-ink-2">
                <th className="px-2 py-2 font-medium">Created</th>
                <th className="px-2 py-2 font-medium">Workflow</th>
                <th className="px-2 py-2 font-medium">Status</th>
                <th className="px-2 py-2 font-medium">Outcome</th>
                <th className="px-2 py-2 font-medium">Router</th>
                <th className="px-2 py-2 font-medium">Requested by</th>
                <th className="px-2 py-2 text-right font-medium">Cost</th>
                <th className="px-2 py-2 text-right font-medium">Model latency</th>
                <th className="px-2 py-2 text-right font-medium">LLM calls</th>
              </tr>
            </thead>
            <tbody>
              {runs.map((run) => (
                <tr key={run.id} className="border-b border-line last:border-0 hover:bg-surface-2">
                  <td className="px-2 py-2 text-xs text-ink-2 whitespace-nowrap">
                    <Link href={`/traces/${run.id}`} className="font-medium text-accent-ink hover:underline">
                      {relativeTime(run.created_at)}
                    </Link>
                  </td>
                  <td className="px-2 py-2 text-ink">{humanize(run.workflow)}</td>
                  <td className="px-2 py-2">
                    <StatusBadge status={run.status} />
                  </td>
                  <td className="px-2 py-2">{run.outcome ? <Chip>{run.outcome}</Chip> : null}</td>
                  <td className="px-2 py-2 text-xs text-ink-2">{run.router_mode}</td>
                  <td className="px-2 py-2 text-xs text-ink-2">{run.requested_by}</td>
                  <td className="px-2 py-2 text-right text-ink tabular">{usd(run.total_cost_usd)}</td>
                  <td className="px-2 py-2 text-right text-ink tabular">{ms(run.total_latency_ms)}</td>
                  <td className="px-2 py-2 text-right text-ink tabular">{run.llm_calls}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}
