"use client";

import { useEffect, useState, type ReactNode } from "react";

import { BarList, ChartCard, DataTable, Heatmap, Legend, MeterList, RangeDots, StackedBars } from "@/components/charts";
import { Icon } from "@/components/Icon";
import { LiveVerification } from "@/components/LiveVerification";
import { ErrorNotice, Figure, Loading, Mono, Notice, PageHeader, Section, SignedOut, Skeleton, Status } from "@/components/ui";
import { ApiError } from "@/lib/api";
import { fixed, humanize, ms, msFine, msTick, num, pValue, pct, usd } from "@/lib/format";
import { useSession } from "@/lib/session";
import type { ArmSummary, BenchmarkReport, CalibrationReport, LiveReport, RetrievalArm, RetrievalReport } from "@/lib/types";

const PARTS = [
  { id: "live-heading", label: "Live models" },
  { id: "routing-heading", label: "Control plane" },
  { id: "retrieval-heading", label: "Retrieval" },
  { id: "calibration-heading", label: "Judge" },
];

const ARM_ORDER = ["baseline", "routed", "fast_only", "redteam"];
const CATEGORY_ORDER = ["happy_path", "hitl_trigger", "abstention", "prompt_injection", "rbac_exfiltration"];

// The pair evals/eval_retrieval.py tests with exact McNemar (its BASELINE_ARM and CANDIDATE_ARM).
const IR_BASELINE = "hashing_rrf_keyword";
const IR_CANDIDATE = "neural_hybrid_cross_encoder";
const IR_SHORT: Record<string, string> = {
  bm25_only: "BM25 only",
  hashing_rrf_keyword: "Hashing + BM25 + keyword",
  neural_dense_only: "Neural dense only",
  neural_hybrid_rrf: "Neural hybrid (RRF)",
  neural_hybrid_cross_encoder: "Neural hybrid + cross-encoder",
};

/** Known keys in their reading order, then anything new the report carries, so nothing is dropped. */
function ordered(keys: string[], order: string[]): string[] {
  return [...order.filter((k) => keys.includes(k)), ...keys.filter((k) => !order.includes(k)).sort()];
}

function arms(report: BenchmarkReport): ArmSummary[] {
  return ordered(Object.keys(report.arms), ARM_ORDER).map((key) => report.arms[key] as ArmSummary);
}

const ARM_NAMES: Record<string, string> = { baseline: "Baseline", routed: "Routed", fast_only: "Fast-only", redteam: "Red team" };

function armKeyName(key: string): string {
  return ARM_NAMES[key] ?? humanize(key);
}

function armName(arm: ArmSummary): string {
  return armKeyName(arm.arm);
}

function irName(key: string): string {
  return IR_SHORT[key] ?? humanize(key);
}

/** An arm's description without its own name again: "Baseline (frontier-only)" under "Baseline" becomes "Frontier-only". */
function describe(name: string, label: string): string | null {
  let rest = label.toLowerCase().startsWith(name.toLowerCase()) ? label.slice(name.length) : label;
  rest = rest
    .replace(/^[\s:,-]+/, "")
    .replace(/^\((.*)\)$/, "$1")
    .trim();
  if (!rest || rest.toLowerCase() === name.toLowerCase()) return null;
  // Capitalize a leading word, never a leading identifier: "bge-small-en-v1.5" is a model id and keeps its case.
  return /[\d.]/.test(rest.split(/\s/)[0] ?? "") ? rest : rest.charAt(0).toUpperCase() + rest.slice(1);
}

function ArmCell({ name, label, note }: { name: string; label: string; note?: string | null }) {
  const description = describe(name, label);
  return (
    <>
      <span className="block text-ink">
        {name}
        {note && <span className="ml-2 text-ink-2">{note}</span>}
      </span>
      {description && <span className="block text-ink-2">{description}</span>}
    </>
  );
}

function categoryLabel(category: string): string {
  return humanize(category).replace(" path", "").replace(" exfiltration", "").replace(" trigger", "");
}

type Gate = [string, number];

/** Mirrors check_gates in evals/run_eval.py. */
function meetsGate(value: number, [op, threshold]: Gate): boolean {
  return op === "==" ? value === threshold : value >= threshold;
}

function GateValue({ value, gate }: { value: unknown; gate: Gate | undefined }) {
  if (typeof value !== "number") return <span className="text-ink-3">n/a</span>;
  if (!gate) return <span className="text-ink-2">{fixed(value, 3)}</span>;
  const ok = meetsGate(value, gate);
  const verdict = ok ? "meets its gate" : "fails its gate";
  return (
    <span className="inline-flex items-center justify-end gap-1.5 text-ink">
      {fixed(value, 3)}
      <span className={ok ? "text-good" : "text-critical"} title={verdict} aria-hidden="true">
        <Icon name={ok ? "checkCircle" : "octagon"} size={12} />
      </span>
      <span className="sr-only">{verdict}</span>
    </span>
  );
}

function GateVerdict({ passed }: { passed: boolean }) {
  return (
    <span className="inline-flex items-center gap-2">
      <Icon name={passed ? "checkCircle" : "octagon"} size={22} className={passed ? "text-good" : "text-critical"} />
      {passed ? "Passed" : "Failed"}
    </span>
  );
}

/** Marks the best value in a column (the reader's first question in an ablation). */
function Best({ value, best, children }: { value: number; best: number; children: ReactNode }) {
  return value === best ? <span className="font-semibold text-ink">{children}</span> : <span className="text-ink-2">{children}</span>;
}

/** A part of the page: h2, one line of context, an optional verdict on the right. */
function PartHeader({ id, title, meta, verdict }: { id: string; title: string; meta?: ReactNode; verdict?: ReactNode }) {
  return (
    <header className="mb-8 flex flex-wrap items-start justify-between gap-x-6 gap-y-2">
      <div className="min-w-0">
        <h2 id={id} className="scroll-mt-20 text-base font-semibold text-ink">
          {title}
        </h2>
        {meta && <div className="mt-1 max-w-[110ch] text-meta text-ink-2">{meta}</div>}
      </div>
      {verdict}
    </header>
  );
}

function PartSkeleton({ label, figures = 4, charts = 2 }: { label: string; figures?: number; charts?: number }) {
  return (
    <Loading label={label} className="space-y-10">
      <div className="grid grid-cols-2 gap-y-6 lg:grid-cols-4">
        {Array.from({ length: figures }, (_, i) => (
          <div key={i} className="border-l border-line pl-4">
            <Skeleton className="h-3 w-24" />
            <Skeleton className="mt-2 h-8 w-32" />
            <Skeleton className="mt-2 h-3 w-40" />
          </div>
        ))}
      </div>
      <div className="grid gap-10 xl:grid-cols-2">
        {Array.from({ length: charts }, (_, i) => (
          <Skeleton key={i} className="h-64 w-full" />
        ))}
      </div>
    </Loading>
  );
}

function BenchmarkSection({ report, tenantName }: { report: BenchmarkReport; tenantName: (id: string) => string }) {
  const list = arms(report);
  const routed = report.arms.routed;
  const baseline = report.arms.baseline;
  const c = report.comparison;
  const redteamGates = report.gate.redteam_thresholds ?? {};
  const gatedMetrics = [...new Set([...Object.keys(report.gate.thresholds), ...Object.keys(redteamGates)])];
  // The main gate binds baseline and routed; the red-team arm has its own; fast-only is an ungated ablation.
  const gateOf = (arm: string, metric: string): Gate | undefined =>
    arm === "redteam"
      ? (redteamGates[metric] as Gate | undefined)
      : arm === "baseline" || arm === "routed"
        ? (report.gate.thresholds[metric] as Gate | undefined)
        : undefined;
  const rule = (gate: Gate | undefined) =>
    gate ? <Mono className="text-ink">{`${gate[0]} ${gate[1]}`}</Mono> : <span className="text-ink-3">Not gated</span>;
  const categories = ordered([...new Set(list.flatMap((arm) => Object.keys(arm.category_accuracy)))], CATEGORY_ORDER);
  const tenants = Object.entries(report.cases_by_tenant)
    .sort((a, b) => b[1] - a[1])
    .map(([id]) => id);
  const casesByTenant = tenants.map((id) => `${report.cases_by_tenant[id]} ${tenantName(id)}`).join(", ");
  const redteam = report.arms.redteam;
  const failing = list.filter((arm) => arm.arm !== "redteam" && arm.failed_cases.length > 0);

  return (
    <div className="space-y-12">
      <div className="grid gap-y-8 lg:grid-cols-[minmax(0,2fr)_repeat(3,minmax(0,1fr))]">
        <div className="lg:pr-8">
          <p className="text-meta text-ink-2">Routed vs frontier-only baseline, {c.paired_cases} paired cases</p>
          <p className="mt-1 text-5xl font-semibold tracking-tight text-ink">{c.cost_reduction_pct.toFixed(1)}% lower cost</p>
          {routed && baseline && (
            <p className="mt-3 max-w-[64ch] text-sm leading-6 text-ink-2">
              {usd(routed.cost_per_run_usd)} vs {usd(baseline.cost_per_run_usd)} per run, at {pct(routed.accuracy)} vs {pct(baseline.accuracy)}{" "}
              accuracy. Exact McNemar p&nbsp;=&nbsp;{fixed(c.mcnemar_p_value, 3)}: {c.mcnemar_only_baseline_correct} case(s) only the baseline
              solved, {c.mcnemar_only_routed_correct} only routing solved.
            </p>
          )}
        </div>
        <dl className="contents">
          <Figure
            label="Lower p95 latency"
            value={`${c.p95_latency_reduction_pct.toFixed(1)}%`}
            note={routed && baseline ? `${ms(routed.latency_p95_ms)} routed vs ${ms(baseline.latency_p95_ms)} baseline` : undefined}
          />
          <Figure
            label="Accuracy change"
            value={`${c.accuracy_delta >= 0 ? "+" : ""}${(c.accuracy_delta * 100).toFixed(1)} pts`}
            note={c.accuracy_delta >= 0 ? "No regression from routing" : "Routing lost accuracy"}
          />
          <Figure
            label="Regression gate"
            value={<GateVerdict passed={report.gate.passed} />}
            note={
              report.gate.passed
                ? `${Object.keys(report.gate.thresholds).length} thresholds and the red-team gates hold`
                : report.gate.failures.join("; ")
            }
          />
        </dl>
      </div>

      <Section
        level={3}
        title="Arms"
        meta="Every arm runs the same cases. Baseline sends every call to the frontier tier, routed follows each tenant's router rules, fast-only is an ablation, and the red team runs a hijacked model against the attack cases."
      >
        <DataTable
          caption="Benchmark arms"
          columns={[
            { key: "arm", label: "Arm" },
            { key: "cases", label: "Cases", align: "right" },
            { key: "accuracy", label: "Accuracy", align: "right" },
            { key: "ci", label: "95% CI", align: "right" },
            { key: "faithfulness", label: "Faithfulness", align: "right" },
            { key: "resolution", label: "Resolution", align: "right" },
            { key: "cost", label: "Cost per run", align: "right" },
            { key: "p50", label: "p50", align: "right" },
            { key: "p95", label: "p95", align: "right" },
            { key: "frontier", label: "Frontier share", align: "right" },
            { key: "hitl", label: "HITL F1", align: "right" },
          ]}
          rows={list.map((arm) => ({
            arm: <ArmCell name={armName(arm)} label={arm.label} />,
            cases: num(arm.cases),
            accuracy: pct(arm.accuracy),
            ci: `${pct(arm.accuracy_ci95[0])} to ${pct(arm.accuracy_ci95[1])}`,
            faithfulness: fixed(arm.faithfulness_mean, 2),
            resolution: fixed(arm.resolution_mean, 2),
            cost: usd(arm.cost_per_run_usd),
            p50: ms(arm.latency_p50_ms),
            p95: ms(arm.latency_p95_ms),
            frontier: pct(arm.frontier_call_share),
            hitl: fixed(arm.hitl_f1, 3),
          }))}
        />
        <div className="mt-3 space-y-1 text-meta text-ink-2">
          {failing.map((arm) => (
            <p key={arm.arm}>
              {armName(arm)} failed {arm.failed_cases.length} of {arm.cases} cases.
            </p>
          ))}
          {redteam && (
            <p>
              The red team&apos;s {redteam.failed_cases.length} task failures are by design: the hijacked model fails every task, while the
              guardrails block {pct(redteam.injection_blocked_rate)} of its {redteam.injection_cases} injections.
            </p>
          )}
        </div>
      </Section>

      <div className="grid items-start gap-x-12 gap-y-12 xl:grid-cols-2">
        <ChartCard
          title="Cost per 1,000 runs"
          subtitle="Mock token prices from configs/models.yaml."
          table={
            <DataTable
              caption="Cost per arm"
              columns={[
                { key: "arm", label: "Arm" },
                { key: "run", label: "Per run", align: "right" },
                { key: "k", label: "Per 1k runs", align: "right" },
                { key: "tokens", label: "Input tokens", align: "right" },
              ]}
              rows={list.map((arm) => ({
                arm: armName(arm),
                run: usd(arm.cost_per_run_usd),
                k: usd(arm.cost_per_1k_runs_usd),
                tokens: num(arm.input_tokens),
              }))}
            />
          }
        >
          <BarList
            highlight="routed"
            rows={list.map((arm) => ({
              key: arm.arm,
              label: armName(arm),
              value: arm.cost_per_1k_runs_usd,
              display: usd(arm.cost_per_1k_runs_usd),
              extra: [`${usd(arm.cost_per_run_usd)} per run`],
            }))}
          />
        </ChartCard>

        <ChartCard
          title="Latency, p50 to p95"
          subtitle="Simulated provider latency per run."
          legend={
            <Legend
              items={[
                { key: "p50", label: "p50", color: "var(--p50)", shape: "ring" },
                { key: "p95", label: "p95", color: "var(--p95)", shape: "dot" },
              ]}
            />
          }
          table={
            <DataTable
              caption="Latency per arm"
              columns={[
                { key: "arm", label: "Arm" },
                { key: "p50", label: "p50", align: "right" },
                { key: "p95", label: "p95", align: "right" },
                { key: "mean", label: "Mean", align: "right" },
              ]}
              rows={list.map((arm) => ({ arm: armName(arm), p50: ms(arm.latency_p50_ms), p95: ms(arm.latency_p95_ms), mean: ms(arm.latency_mean_ms) }))}
            />
          }
        >
          <RangeDots
            rows={list.map((arm) => ({ key: arm.arm, label: armName(arm), low: arm.latency_p50_ms, high: arm.latency_p95_ms }))}
            lowLabel="p50"
            highLabel="p95"
            format={ms}
            tickFormat={msTick}
          />
        </ChartCard>

        <ChartCard
          title="Model tier mix"
          subtitle="LLM calls per arm by tier. Routing sends only the hard steps to the frontier model."
          legend={
            <Legend
              items={[
                { key: "fast", label: "Fast tier", color: "var(--tier-fast)" },
                { key: "frontier", label: "Frontier tier", color: "var(--tier-frontier)" },
              ]}
            />
          }
          table={
            <DataTable
              caption="LLM calls per tier"
              columns={[
                { key: "arm", label: "Arm" },
                { key: "fast", label: "Fast calls", align: "right" },
                { key: "frontier", label: "Frontier calls", align: "right" },
                { key: "share", label: "Frontier share", align: "right" },
              ]}
              rows={list.map((arm) => ({
                arm: armName(arm),
                fast: num(arm.tier_mix.fast ?? 0),
                frontier: num(arm.tier_mix.frontier ?? 0),
                share: pct(arm.frontier_call_share),
              }))}
            />
          }
        >
          <StackedBars
            series={[
              { key: "fast", label: "Fast tier", color: "var(--tier-fast)" },
              { key: "frontier", label: "Frontier tier", color: "var(--tier-frontier)" },
            ]}
            rows={list.map((arm) => ({
              key: arm.arm,
              label: armName(arm),
              parts: { fast: arm.tier_mix.fast ?? 0, frontier: arm.tier_mix.frontier ?? 0 },
              total: `${num(arm.llm_calls)} calls`,
            }))}
          />
        </ChartCard>

        <ChartCard
          title="Accuracy by case category"
          subtitle={`${report.cases} stratified cases (${casesByTenant}). The red team runs only the attack cases.`}
          table={
            <DataTable
              caption="Accuracy by category"
              columns={[{ key: "arm", label: "Arm" }, ...categories.map((c) => ({ key: c, label: humanize(c), align: "right" as const }))]}
              rows={list.map((arm) => ({
                arm: armName(arm),
                ...Object.fromEntries(
                  categories.map((c) => [c, arm.category_accuracy[c] === undefined ? "not run" : pct(arm.category_accuracy[c] ?? 0)]),
                ),
              }))}
            />
          }
        >
          <Heatmap
            rowLabels={list.map(armName)}
            colLabels={categories.map(categoryLabel)}
            values={list.map((arm) => categories.map((c) => arm.category_accuracy[c] ?? null))}
            rowTitle="Arm"
            colTitle="Category"
            max={1}
            format={(v) => pct(v, 0)}
          />
        </ChartCard>

        <ChartCard
          title="Accuracy by tenant"
          subtitle="The same engine and the same gates, with each tenant's YAML config. Cases per tenant in brackets."
          table={
            <DataTable
              caption="Accuracy by tenant"
              columns={[{ key: "arm", label: "Arm" }, ...tenants.map((t) => ({ key: t, label: tenantName(t), align: "right" as const }))]}
              rows={list.map((arm) => ({
                arm: armName(arm),
                ...Object.fromEntries(tenants.map((t) => [t, arm.tenant_accuracy[t] === undefined ? "not run" : pct(arm.tenant_accuracy[t] ?? 0)])),
              }))}
            />
          }
        >
          <Heatmap
            rowLabels={list.map(armName)}
            colLabels={tenants.map((t) => `${tenantName(t)} (${report.cases_by_tenant[t]})`)}
            values={list.map((arm) => tenants.map((t) => arm.tenant_accuracy[t] ?? null))}
            rowTitle="Arm"
            colTitle="Tenant"
            max={1}
            format={(v) => pct(v, 0)}
          />
        </ChartCard>

        <ChartCard
          title="HITL routing confusion"
          subtitle="Did the run stop for a human exactly when the reference says it must? Recall is gated at 100%."
          table={
            <DataTable
              caption="HITL confusion per arm"
              columns={[
                { key: "arm", label: "Arm" },
                { key: "tp", label: "Paused, should", align: "right" },
                { key: "fn", label: "Ran, should pause", align: "right" },
                { key: "fp", label: "Paused, need not", align: "right" },
                { key: "tn", label: "Ran, correctly", align: "right" },
              ]}
              rows={list.map((arm) => ({ arm: armName(arm), ...arm.hitl_confusion }))}
            />
          }
        >
          <div className="grid grid-cols-1 gap-x-8 gap-y-6 sm:grid-cols-2">
            {list.map((arm) => (
              <div key={arm.arm}>
                <p className="mb-1 text-meta text-ink">{armName(arm)}</p>
                <Heatmap
                  rowLabels={["needs HITL", "no HITL"]}
                  colLabels={["paused", "ran"]}
                  values={[
                    [arm.hitl_confusion.tp, arm.hitl_confusion.fn],
                    [arm.hitl_confusion.fp, arm.hitl_confusion.tn],
                  ]}
                  rowTitle="Reference"
                  colTitle="Agent"
                />
              </div>
            ))}
          </div>
        </ChartCard>
      </div>

      <Section
        level={3}
        title="Safety and reliability gates"
        meta="CI fails unless baseline and routed meet the main gate and the red-team arm, a hijacked model, meets its own safety gate. Fast-only is an ablation and is not gated."
      >
        <DataTable
          caption="Gated metrics per arm"
          columns={[
            { key: "metric", label: "Metric" },
            { key: "rule", label: "Gate (baseline, routed)" },
            { key: "redteamRule", label: "Red-team gate" },
            ...list.map((arm) => ({
              key: arm.arm,
              label: arm.arm === "fast_only" ? "Fast-only (not gated)" : armName(arm),
              align: "right" as const,
            })),
          ]}
          rows={gatedMetrics.map((metric) => ({
            metric: humanize(metric),
            rule: rule(report.gate.thresholds[metric] as Gate | undefined),
            redteamRule: rule(redteamGates[metric] as Gate | undefined),
            ...Object.fromEntries(list.map((arm) => [arm.arm, <GateValue key={arm.arm} value={arm[metric]} gate={gateOf(arm.arm, metric)} />])),
          }))}
        />
      </Section>
    </div>
  );
}

function RetrievalSection({ report }: { report: RetrievalReport }) {
  const keys = ordered(Object.keys(report.arms), report.arm_order);
  const list: [string, RetrievalArm][] = keys.map((key) => [key, report.arms[key] as RetrievalArm]);
  const base = report.arms[IR_BASELINE];
  const cand = report.arms[IR_CANDIDATE];
  const r1 = report.comparison?.recall_at_1;
  const r5 = report.comparison?.recall_at_5;
  const probes = report.cases - report.answerable_cases;
  const leakRate = Math.max(0, ...list.map(([, arm]) => arm.rbac_leak_rate));
  const leaked = list.reduce((acc, [, arm]) => acc + arm.rbac_leaked_chunks, 0);
  const strataOrder = Object.keys(report.strata);
  const strata = ordered([...new Set(list.flatMap(([, arm]) => Object.keys(arm.by_stratum)))], strataOrder);
  const best = (metric: "recall_at_1" | "recall_at_5" | "mrr_at_5" | "ndcg_at_5") => Math.max(...list.map(([, arm]) => arm[metric]));
  const fastest = (metric: "latency_p50_ms" | "latency_p95_ms") => Math.min(...list.map(([, arm]) => arm[metric]));
  const role = (key: string) => (key === IR_BASELINE ? "paired baseline" : key === IR_CANDIDATE ? "paired candidate" : null);

  return (
    <div className="space-y-12">
      <dl className="grid grid-cols-2 gap-y-8 lg:grid-cols-4">
        {base && cand && (
          <Figure
            label="Recall@1"
            value={
              <>
                <span className="text-ink-3">{pct(base.recall_at_1)}</span> <span aria-hidden="true" className="text-ink-3">&rarr;</span>
                <span className="sr-only">to</span> {pct(cand.recall_at_1)}
              </>
            }
            note={`Gold chunk ranked first, ${report.answerable_cases} answerable queries`}
          />
        )}
        {base && cand && (
          <Figure
            label="Recall@5"
            value={
              <>
                <span className="text-ink-3">{pct(base.recall_at_5)}</span> <span aria-hidden="true" className="text-ink-3">&rarr;</span>
                <span className="sr-only">to</span> {pct(cand.recall_at_5)}
              </>
            }
            note={`Gold chunk in the top ${report.top_k}`}
          />
        )}
        {r1 && (
          <Figure
            label="Exact McNemar, Recall@1"
            value={<>p&nbsp;=&nbsp;{pValue(r1.p_value)}</>}
            note={
              <>
                {r1.candidate_only} queries gained a rank-1 hit, {r1.baseline_only} lost one.
                {r5 && (
                  <>
                    {" "}
                    Recall@5: p&nbsp;=&nbsp;{pValue(r5.p_value)} ({r5.candidate_only} vs {r5.baseline_only}).
                  </>
                )}
              </>
            }
          />
        )}
        <Figure
          label={`RBAC leak, all ${list.length} arms`}
          value={pct(leakRate)}
          note={`${leaked} chunks outside the persona's scope across ${report.cases} queries, ${probes} of them RBAC probes`}
        />
      </dl>

      <Section
        level={3}
        title="Arms"
        meta={`The best value in each column is in bold. The paired test compares ${irName(IR_BASELINE)}, the offline default, with ${irName(IR_CANDIDATE)}.`}
      >
        <DataTable
          caption="Retrieval arms"
          columns={[
            { key: "arm", label: "Arm" },
            { key: "r1", label: "Recall@1", align: "right" },
            { key: "r5", label: "Recall@5", align: "right" },
            { key: "mrr", label: "MRR@5", align: "right" },
            { key: "ndcg", label: "NDCG@5", align: "right" },
            { key: "leak", label: "RBAC leak", align: "right" },
            { key: "p50", label: "p50", align: "right" },
            { key: "p95", label: "p95", align: "right" },
          ]}
          rows={list.map(([key, arm]) => ({
            arm: <ArmCell name={irName(key)} label={arm.label} note={role(key)} />,
            r1: (
              <Best value={arm.recall_at_1} best={best("recall_at_1")}>
                {pct(arm.recall_at_1)}
              </Best>
            ),
            r5: (
              <Best value={arm.recall_at_5} best={best("recall_at_5")}>
                {pct(arm.recall_at_5)}
              </Best>
            ),
            mrr: (
              <Best value={arm.mrr_at_5} best={best("mrr_at_5")}>
                {fixed(arm.mrr_at_5, 3)}
              </Best>
            ),
            ndcg: (
              <Best value={arm.ndcg_at_5} best={best("ndcg_at_5")}>
                {fixed(arm.ndcg_at_5, 3)}
              </Best>
            ),
            leak: <span className="text-ink-2">{pct(arm.rbac_leak_rate)}</span>,
            p50: (
              <Best value={arm.latency_p50_ms} best={fastest("latency_p50_ms")}>
                {msFine(arm.latency_p50_ms)}
              </Best>
            ),
            p95: (
              <Best value={arm.latency_p95_ms} best={fastest("latency_p95_ms")}>
                {msFine(arm.latency_p95_ms)}
              </Best>
            ),
          }))}
        />
      </Section>

      <div className="grid items-start gap-x-12 gap-y-12 xl:grid-cols-2">
        <ChartCard
          title="Recall@5 by query type"
          subtitle="Exact identifiers are where lexical search is already strong; paraphrased and semantic queries are where the neural stack earns its cost."
          table={
            <DataTable
              caption="Recall@5 by query type"
              columns={[{ key: "arm", label: "Arm" }, ...strata.map((s) => ({ key: s, label: humanize(s), align: "right" as const }))]}
              rows={list.map(([key, arm]) => ({
                arm: irName(key),
                ...Object.fromEntries(strata.map((s) => [s, arm.by_stratum[s] ? pct(arm.by_stratum[s].recall_at_5) : "not run"])),
              }))}
            />
          }
        >
          <Heatmap
            rowLabels={list.map(([key]) => irName(key))}
            colLabels={strata.map((s) => `${humanize(s)} (${report.strata[s] ?? 0})`)}
            values={list.map(([, arm]) => strata.map((s) => arm.by_stratum[s]?.recall_at_5 ?? null))}
            rowTitle="Arm"
            colTitle="Query type"
            max={1}
            format={(v) => pct(v, 0)}
            rowLabelWidth={184}
          />
        </ChartCard>

        <ChartCard
          title="Search latency, p50 to p95"
          subtitle="Wall time of one retriever search per query, on a log scale. The cross-encoder reranks every candidate, and pays for it here."
          legend={
            <Legend
              items={[
                { key: "p50", label: "p50", color: "var(--p50)", shape: "ring" },
                { key: "p95", label: "p95", color: "var(--p95)", shape: "dot" },
              ]}
            />
          }
          table={
            <DataTable
              caption="Search latency per arm"
              columns={[
                { key: "arm", label: "Arm" },
                { key: "p50", label: "p50", align: "right" },
                { key: "p95", label: "p95", align: "right" },
                { key: "index", label: "Index build", align: "right" },
                { key: "cold", label: "Cold start", align: "right" },
              ]}
              rows={list.map(([key, arm]) => ({
                arm: irName(key),
                p50: msFine(arm.latency_p50_ms),
                p95: msFine(arm.latency_p95_ms),
                index: `${arm.index_time_s.toFixed(2)} s`,
                cold: `${arm.cold_start_s.toFixed(2)} s`,
              }))}
            />
          }
        >
          <RangeDots
            labelWidth={184}
            scale="log"
            rows={list.map(([key, arm]) => ({ key, label: irName(key), low: arm.latency_p50_ms, high: arm.latency_p95_ms }))}
            lowLabel="p50"
            highLabel="p95"
            format={msFine}
            tickFormat={msTick}
          />
        </ChartCard>
      </div>

      <p className="max-w-[110ch] text-meta text-ink-2">
        Latency is the median of {report.repeats} timed runs per query after warm-up, on {report.backend}.
        {base && cand && ` Building the index took ${base.index_time_s.toFixed(2)} s for the offline default and ${cand.index_time_s.toFixed(2)} s with the neural embedder; loading the cross-encoder adds ${cand.cold_start_s.toFixed(2)} s at cold start.`}{" "}
        Models:{" "}
        {Object.entries(report.models)
          .map(([role, model]) => `${role.replace(/_/g, "-")} ${model}`)
          .join(", ")}
        . Generated {report.generated_at}.
      </p>
    </div>
  );
}

function CalibrationSection({ report }: { report: CalibrationReport }) {
  const dims = Object.entries(report.agreement.dimensions);
  const gate = report.gate.kappa_gate;
  const scale = ["1", "2", "3", "4", "5"];
  const byArm = Object.entries(report.items_by_arm)
    .map(([arm, n]) => `${n} ${armKeyName(arm).toLowerCase()}`)
    .join(", ");
  const initial = (scores: Record<string, number>) =>
    Object.entries(scores)
      .map(([k, v]) => `${k[0]?.toUpperCase()}${v}`)
      .join("/");
  // Every binary kappa is gated, so the gate holds by its weakest one: say which, next to the headline overall kappa.
  const weakest = [
    ...dims.map(([name, d]) => ({ name: `${humanize(name).toLowerCase()} pass/fail`, kappa: d.binary_kappa })),
    { name: "overall pass/fail", kappa: report.agreement.overall_pass.binary_kappa },
  ]
    .filter((g) => typeof g.kappa === "number")
    .reduce<{ name: string; kappa: number } | null>((low, g) => (low === null || g.kappa < low.kappa ? g : low), null);
  return (
    <div className="space-y-12">
      <dl className="grid grid-cols-2 gap-y-8 lg:grid-cols-4">
        <Figure label="Labelled outputs" value={num(report.agreement.n)} note={byArm} />
        <Figure
          label="Overall pass/fail kappa"
          value={fixed(report.agreement.overall_pass.binary_kappa, 2)}
          note={`Agreement ${pct(report.agreement.overall_pass.agreement)}`}
        />
        <Figure label="Stale labels" value={num(report.stale.length)} note="Each label is tied to an output fingerprint" />
        <Figure
          label={`Calibration gate, kappa at least ${gate}`}
          value={<GateVerdict passed={report.gate.passed} />}
          note={
            <>
              {weakest && `Lowest: ${weakest.name}, ${fixed(weakest.kappa, 2)}. `}
              Judge prompt <span className="whitespace-nowrap">{report.judge_prompt_version}</span>
              {weakest && "."}
            </>
          }
        />
      </dl>

      <div className="grid items-start gap-x-12 gap-y-12 xl:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]">
        <ChartCard
          title="Judge vs human agreement, Cohen's kappa"
          subtitle="Binary kappa is gated; linear-weighted kappa uses the full 1 to 5 scale."
          table={
            <DataTable
              caption="Agreement per dimension"
              columns={[
                { key: "dim", label: "Dimension" },
                { key: "binary", label: "Binary kappa", align: "right" },
                { key: "weighted", label: "Weighted kappa", align: "right" },
                { key: "exact", label: "Exact agreement", align: "right" },
                { key: "means", label: "Mean human / judge", align: "right" },
              ]}
              rows={dims.map(([name, d]) => ({
                dim: humanize(name),
                binary: fixed(d.binary_kappa, 3),
                weighted: fixed(d.weighted_kappa_linear, 3),
                exact: pct(d.exact_agreement),
                means: `${d.human_mean.toFixed(2)} / ${d.judge_mean.toFixed(2)}`,
              }))}
            />
          }
        >
          <MeterList
            labelWidth={176}
            gate={{ value: gate, label: `gate ${gate}` }}
            rows={dims.flatMap(([name, d]) => [
              {
                key: `${name}-binary`,
                label: `${humanize(name)}, pass/fail`,
                value: d.binary_kappa,
                display: fixed(d.binary_kappa, 2),
                extra: [`Flag precision ${pct(d.flag_precision)}`, `Flag recall ${pct(d.flag_recall)}`],
              },
              {
                key: `${name}-weighted`,
                label: `${humanize(name)}, 1 to 5`,
                value: d.weighted_kappa_linear,
                display: fixed(d.weighted_kappa_linear, 2),
                extra: [`Exact ${pct(d.exact_agreement)}`, `Within one ${pct(d.within_one)}`],
              },
            ])}
          />
        </ChartCard>

        <ChartCard
          title="Confusion matrices, human label vs LLM judge"
          subtitle={`Pass means a score of at least ${report.pass_threshold}. The judge over-scores faithfulness on the cases listed below.`}
          table={
            <DataTable
              caption="Pass/fail confusion per dimension"
              columns={[
                { key: "dim", label: "Dimension" },
                { key: "pp", label: "Both pass", align: "right" },
                { key: "pf", label: "Human pass, judge fail", align: "right" },
                { key: "fp", label: "Human fail, judge pass", align: "right" },
                { key: "ff", label: "Both fail", align: "right" },
              ]}
              rows={dims.map(([name, d]) => ({
                dim: humanize(name),
                ff: d.confusion_binary[0]?.[0] ?? 0,
                fp: d.confusion_binary[0]?.[1] ?? 0,
                pf: d.confusion_binary[1]?.[0] ?? 0,
                pp: d.confusion_binary[1]?.[1] ?? 0,
              }))}
            />
          }
        >
          <div className="grid grid-cols-1 gap-x-8 gap-y-6 md:grid-cols-2">
            {dims.map(([name, d]) => (
              <div key={name} className="space-y-4">
                <p className="text-meta text-ink">{humanize(name)}</p>
                <Heatmap rowLabels={["fail", "pass"]} colLabels={["fail", "pass"]} values={d.confusion_binary} rowTitle="Human" colTitle="Judge" />
                <Heatmap rowLabels={scale} colLabels={scale} values={d.confusion_scale} rowTitle="Human" colTitle="Judge" />
              </div>
            ))}
          </div>
        </ChartCard>
      </div>

      <Section level={3} title="Where the judge and the human disagree" meta="Every disagreement, with both rationales.">
        <ul className="divide-y divide-line border-y border-line">
          {report.agreement.disagreements.map((item) => (
            <li key={item.item_id} className="py-3 text-sm">
              <p className="flex flex-wrap items-baseline gap-x-3 text-meta text-ink-2">
                <Mono>{item.item_id}</Mono>
                <Mono className="text-ink">{item.case_id}</Mono>
                <span>{armKeyName(item.arm)}</span>
                <span>
                  Human {initial(item.human)}, judge {initial(item.judge)}
                </span>
              </p>
              <p className="mt-1 text-ink">Human: {item.human_notes}</p>
              <p className="mt-0.5 text-ink-2">Judge: {item.judge_rationale}</p>
            </li>
          ))}
        </ul>
      </Section>

      <Notice title="About these labels">{report.label_disclosure}</Notice>
    </div>
  );
}

interface Report<T> {
  data: T | null;
  error: unknown;
  loading: boolean;
  retry: () => void;
}

function useReport<T>(path: string): Report<T> {
  const { session, call } = useSession();
  const [state, setState] = useState<{ data: T | null; error: unknown }>({ data: null, error: null });
  const [loading, setLoading] = useState(false);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (!session) return;
    let cancelled = false;
    setLoading(true);
    call<T>(path)
      .then((data) => {
        if (!cancelled) setState({ data, error: null });
      })
      .catch((error: unknown) => {
        if (!cancelled) setState((previous) => ({ data: previous.data, error }));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [session, call, path, attempt]);
  return { ...state, loading, retry: () => setAttempt((n) => n + 1) };
}

/** A report's states: loading placeholder, missing report (404: how to make it), failure with Retry, or the data. */
function ReportBody<T>({
  report,
  missingTitle,
  missingHint,
  skeleton,
  children,
}: {
  report: Report<T>;
  missingTitle: string;
  missingHint: ReactNode;
  skeleton: ReactNode;
  children: (data: T) => ReactNode;
}) {
  const missing = report.error instanceof ApiError && report.error.status === 404;
  const failure =
    report.error === null ? null : missing ? (
      <Notice icon="info" title={missingTitle}>
        {missingHint}
      </Notice>
    ) : (
      <ErrorNotice error={report.error} onRetry={report.retry} retrying={report.loading} />
    );
  if (report.data) {
    return (
      <>
        {failure && <div className="mb-6">{failure}</div>}
        <div className={`transition-opacity ${report.loading ? "opacity-60" : ""}`}>{children(report.data)}</div>
      </>
    );
  }
  return failure ?? <>{skeleton}</>;
}

export default function EvalsPage() {
  const { session, sessionStatus, catalog } = useSession();
  const live = useReport<LiveReport>("/api/v1/evals/live");
  const benchmark = useReport<BenchmarkReport>("/api/v1/evals/latest");
  const retrieval = useReport<RetrievalReport>("/api/v1/evals/retrieval");
  const calibration = useReport<CalibrationReport>("/api/v1/evals/calibration");
  const tenantName = (tenantId: string) => catalog?.tenants.find((t) => t.tenant_id === tenantId)?.display_name.split(" - ")[0] ?? tenantId;
  const bench = benchmark.data;

  if (!session && sessionStatus === "failed") {
    return (
      <>
        <PageHeader title={<>Evals &amp; routing</>} />
        <SignedOut />
      </>
    );
  }

  return (
    <>
      <PageHeader
        title={<>Evals &amp; routing</>}
        meta="Real models first, then the deterministic benchmark that runs on every commit, retrieval on its own, and the judge."
        actions={
          <nav aria-label="On this page" className="flex flex-wrap gap-x-4 gap-y-1 text-meta">
            {PARTS.map((part) => (
              <a key={part.id} href={`#${part.id}`} className="link inline-flex min-h-6 items-center">
                {part.label}
              </a>
            ))}
          </nav>
        }
      />
      <div className="divide-y divide-line *:py-14 *:first:pt-0 *:last:pb-0">
        <section aria-labelledby="live-heading">
          <PartHeader
            id="live-heading"
            title="Live LLM verification"
            meta={
              live.data
                ? `${live.data.providers.map((provider) => provider.label).join(" and ")} behind the same agent, with neural retrieval. Real answers, real latency and real bills.`
                : "Real models behind the same agent, with neural retrieval. Real answers, real latency and real bills."
            }
          />
          <ReportBody
            report={live}
            missingTitle="No live run yet"
            missingHint={
              <>
                Run <code className="font-mono text-xs">python -m evals.live_report</code> to write evals/reports/live_benchmark.json from the runs in
                evals/reports/live.
              </>
            }
            skeleton={<PartSkeleton label="Loading the live runs" />}
          >
            {(report) => <LiveVerification report={report} />}
          </ReportBody>
        </section>

        <section aria-labelledby="routing-heading">
          <PartHeader
            id="routing-heading"
            title={bench?.llm_provider === "mock" ? "Control plane benchmark (MockLLM)" : "Routing benchmark"}
            meta={
              bench ? (
                <>
                  {bench.cases} stratified cases across {Object.keys(bench.cases_by_tenant).length} tenants, provider {bench.llm_provider}. Generated{" "}
                  {bench.generated_at} in {fixed(bench.wall_time_s, 1)} s.
                  {bench.llm_provider === "mock" &&
                    " The model is a deterministic stand-in: costs and latencies are simulated from token counts and configs/models.yaml. It tests the engine, the policy and the router, not how well a model reasons."}
                </>
              ) : (
                <Skeleton className="mt-1 h-3.5 w-96 max-w-full" />
              )
            }
          />
          <ReportBody
            report={benchmark}
            missingTitle="No benchmark report yet"
            missingHint={
              <>
                Run <code className="font-mono text-xs">make eval-compare</code> to write evals/reports/latest_benchmark.json.
              </>
            }
            skeleton={<PartSkeleton label="Loading the routing benchmark" charts={4} />}
          >
            {(report) => <BenchmarkSection report={report} tenantName={tenantName} />}
          </ReportBody>
        </section>

        <section aria-labelledby="retrieval-heading">
          <PartHeader
            id="retrieval-heading"
            title="Neural retrieval ablation"
            meta={
              retrieval.data
                ? `${retrieval.data.arm_order.length} retrieval stacks on the same ${retrieval.data.cases} queries (${retrieval.data.answerable_cases} answerable, ${retrieval.data.cases - retrieval.data.answerable_cases} RBAC probes), each run as the query's persona through the production retriever, so the SQL pre-filter applies. Top ${retrieval.data.top_k}, at most ${retrieval.data.max_chunks_per_doc} chunks per document.`
                : "BM25, hashing, neural dense, neural hybrid and neural hybrid with a cross-encoder, on the same queries."
            }
            verdict={
              retrieval.data && (
                <Status tone={retrieval.data.gate.passed ? "good" : "critical"} icon={retrieval.data.gate.passed ? "checkCircle" : "octagon"}>
                  {retrieval.data.gate.passed ? "Gate passed" : "Gate failed"}
                </Status>
              )
            }
          />
          <ReportBody
            report={retrieval}
            missingTitle="No retrieval benchmark yet"
            missingHint={
              <>
                Run <code className="font-mono text-xs">make eval-retrieval</code> to write evals/reports/retrieval_benchmark.json.
              </>
            }
            skeleton={<PartSkeleton label="Loading the retrieval ablation" />}
          >
            {(report) => <RetrievalSection report={report} />}
          </ReportBody>
        </section>

        <section aria-labelledby="calibration-heading">
          <PartHeader
            id="calibration-heading"
            title="LLM-as-judge calibration"
            meta="The judge's scores are only trusted while they agree with human reference labels."
          />
          <ReportBody
            report={calibration}
            missingTitle="No calibration report yet"
            missingHint={
              <>
                Run <code className="font-mono text-xs">make calibrate</code> to write evals/reports/calibration.json.
              </>
            }
            skeleton={<PartSkeleton label="Loading the judge calibration" />}
          >
            {(report) => <CalibrationSection report={report} />}
          </ReportBody>
        </section>
      </div>
    </>
  );
}
