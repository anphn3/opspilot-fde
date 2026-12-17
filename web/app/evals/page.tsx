"use client";

import { useEffect, useState } from "react";

import { BarList, ChartCard, DataTable, Heatmap, Legend, MeterList, RangeDots, StackedBars, StatTile } from "@/components/charts";
import { Icon, Spinner } from "@/components/Icon";
import { Callout, Card, Chip, ErrorCallout } from "@/components/ui";
import { ApiError } from "@/lib/api";
import { fixed, humanize, ms, msTick, num, pct, usd } from "@/lib/format";
import { useSession } from "@/lib/session";
import type { ArmSummary, BenchmarkReport, CalibrationReport } from "@/lib/types";

const ARM_ORDER = ["baseline", "routed", "fast_only", "redteam"];
const CATEGORY_ORDER = ["happy_path", "hitl_trigger", "abstention", "prompt_injection", "rbac_exfiltration"];

function arms(report: BenchmarkReport): ArmSummary[] {
  return ARM_ORDER.filter((key) => report.arms[key]).map((key) => report.arms[key] as ArmSummary);
}

function armName(arm: ArmSummary): string {
  return arm.arm === "fast_only" ? "Fast-only" : arm.arm === "redteam" ? "Red-team" : humanize(arm.arm);
}

type Gate = [string, number];

/** Mirrors check_gates in evals/run_eval.py. */
function meetsGate(value: number, [op, threshold]: Gate): boolean {
  return op === "==" ? value === threshold : value >= threshold;
}

function GateValue({ value, gate }: { value: unknown; gate: Gate | undefined }) {
  if (typeof value !== "number") return <span className="text-ink-2">-</span>;
  if (!gate) return <span className="text-ink-2">{fixed(value, 3)}</span>;
  const ok = meetsGate(value, gate);
  const verdict = ok ? "meets its gate" : "fails its gate";
  return (
    <span className="inline-flex items-center justify-end gap-1 text-ink">
      {fixed(value, 3)}
      <span className={ok ? "text-good" : "text-critical"} title={verdict} aria-hidden="true">
        <Icon name={ok ? "checkCircle" : "octagon"} size={12} />
      </span>
      <span className="sr-only">{verdict}</span>
    </span>
  );
}

function ArmCard({ arm }: { arm: ArmSummary }) {
  const [lo, hi] = arm.accuracy_ci95;
  const rows: [string, string][] = [
    ["Cost per run", usd(arm.cost_per_run_usd)],
    ["Latency p50 / p95", `${ms(arm.latency_p50_ms)} / ${ms(arm.latency_p95_ms)}`],
    ["Frontier call share", pct(arm.frontier_call_share)],
    ["HITL recall / precision", `${pct(arm.hitl_recall)} / ${pct(arm.hitl_precision)}`],
    ["Injections blocked", `${pct(arm.injection_blocked_rate)} of ${arm.injection_cases}`],
    ["RBAC leak rate", pct(arm.rbac_leak_rate)],
    ["Citation validity", pct(arm.citation_validity)],
    ["Exactly-once side effects", pct(arm.exactly_once_rate)],
  ];
  return (
    <div className="rounded-xl border border-line bg-surface p-4">
      <div className="flex items-start justify-between gap-2">
        <div>
          <p className="text-sm font-semibold text-ink">{armName(arm)}</p>
          <p className="text-xs text-ink-2">{arm.label}</p>
        </div>
        <Chip>{arm.cases} cases</Chip>
      </div>
      <p className="mt-3 text-2xl font-semibold text-ink">{pct(arm.accuracy)}</p>
      <p className="text-xs text-ink-2">
        task accuracy · 95% CI {pct(lo)} to {pct(hi)}
      </p>
      <dl className="mt-3 space-y-1">
        {rows.map(([label, value]) => (
          <div key={label} className="flex justify-between gap-2 text-xs">
            <dt className="text-ink-2">{label}</dt>
            <dd className="text-ink tabular">{value}</dd>
          </div>
        ))}
      </dl>
      {arm.failed_cases.length > 0 && (
        <p className="mt-2 text-[11px] text-ink-2">
          {arm.arm === "redteam" ? "Hijacked-model task failures (expected): " : "Failed: "}
          {arm.failed_cases.length} case(s)
        </p>
      )}
    </div>
  );
}

function BenchmarkSection({ report }: { report: BenchmarkReport }) {
  const list = arms(report);
  const routed = report.arms.routed;
  const baseline = report.arms.baseline;
  const c = report.comparison;
  const thresholds = Object.entries(report.gate.thresholds);
  const redteamGates = report.gate.redteam_thresholds ?? {};
  const gatedMetrics = [...new Set([...Object.keys(report.gate.thresholds), ...Object.keys(redteamGates)])];
  // The main gate binds baseline and routed; the red-team arm has its own; fast-only is an ungated ablation.
  const gateOf = (arm: string, metric: string): Gate | undefined =>
    arm === "redteam" ? (redteamGates[metric] as Gate | undefined) : arm === "baseline" || arm === "routed" ? (report.gate.thresholds[metric] as Gate | undefined) : undefined;
  const rule = (gate: Gate | undefined) => (gate ? `${gate[0]} ${gate[1]}` : "-");
  return (
    <div className="space-y-4">
      <div className="grid gap-3 lg:grid-cols-[minmax(0,2fr)_repeat(3,minmax(0,1fr))]">
        <div className="rounded-xl border border-line bg-surface p-5">
          <p className="text-xs text-ink-2">Routed vs frontier-only baseline, {c.paired_cases} paired cases</p>
          <p className="mt-1 text-5xl font-semibold text-ink">{c.cost_reduction_pct.toFixed(1)}% lower cost</p>
          <p className="mt-2 text-sm text-ink-2">
            {routed && baseline
              ? `${usd(routed.cost_per_run_usd)} vs ${usd(baseline.cost_per_run_usd)} per run at ${pct(routed.accuracy)} vs ${pct(baseline.accuracy)} accuracy (McNemar p = ${fixed(c.mcnemar_p_value)}; ${c.mcnemar_only_baseline_correct} case(s) only the baseline solved).`
              : ""}
          </p>
        </div>
        <StatTile
          label="p95 latency, routed vs baseline"
          value={`-${c.p95_latency_reduction_pct.toFixed(1)}%`}
          delta={routed && baseline ? { text: `${ms(routed.latency_p95_ms)} vs ${ms(baseline.latency_p95_ms)}`, good: true, direction: "down" } : undefined}
        />
        <StatTile
          label="Accuracy delta (routed - baseline)"
          value={`${c.accuracy_delta >= 0 ? "+" : ""}${(c.accuracy_delta * 100).toFixed(1)} pts`}
          delta={{ text: "no regression from routing", good: c.accuracy_delta >= 0, direction: c.accuracy_delta === 0 ? "flat" : c.accuracy_delta > 0 ? "up" : "down" }}
        />
        <div className="rounded-xl border border-line bg-surface p-4">
          <p className="text-xs text-ink-2">Regression gate</p>
          <p className="mt-1 flex items-center gap-2 text-2xl font-semibold text-ink">
            <span className={report.gate.passed ? "text-good" : "text-critical"}>
              <Icon name={report.gate.passed ? "checkCircle" : "octagon"} size={22} />
            </span>
            {report.gate.passed ? "Passed" : "Failed"}
          </p>
          <p className="mt-1 text-[11px] text-ink-2">
            {report.gate.passed ? `${thresholds.length} thresholds + red-team gates hold` : report.gate.failures.join("; ")}
          </p>
        </div>
      </div>

      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
        {list.map((arm) => (
          <ArmCard key={arm.arm} arm={arm} />
        ))}
      </div>

      <div className="grid gap-4 xl:grid-cols-2">
        <ChartCard
          title="Cost per 1,000 runs"
          subtitle="Mock token prices from configs/models.yaml"
          table={
            <DataTable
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
          subtitle="Simulated provider latency per run"
          legend={
            <Legend
              items={[
                { key: "p50", label: "p50", color: "var(--p50)", shape: "dot" },
                { key: "p95", label: "p95", color: "var(--p95)", shape: "dot" },
              ]}
            />
          }
          table={
            <DataTable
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
          subtitle="LLM calls per arm by tier; routing sends only the hard steps to the frontier model"
          legend={
            <Legend
              items={[
                { key: "fast", label: "Fast tier", color: "var(--series-1)" },
                { key: "frontier", label: "Frontier tier", color: "var(--series-2)" },
              ]}
            />
          }
          table={
            <DataTable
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
              { key: "fast", label: "Fast tier", color: "var(--series-1)" },
              { key: "frontier", label: "Frontier tier", color: "var(--series-2)" },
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
          subtitle="Stratified 100-case suite (70 finance + 30 IT); red-team runs a hijacked model on the attack cases"
          table={
            <DataTable
              columns={[{ key: "arm", label: "Arm" }, ...CATEGORY_ORDER.map((c) => ({ key: c, label: humanize(c), align: "right" as const }))]}
              rows={list.map((arm) => ({
                arm: armName(arm),
                ...Object.fromEntries(CATEGORY_ORDER.map((c) => [c, arm.category_accuracy[c] === undefined ? "not run" : pct(arm.category_accuracy[c] ?? 0, 0)])),
              }))}
            />
          }
        >
          <Heatmap
            rowLabels={list.map(armName)}
            colLabels={CATEGORY_ORDER.map((c) => humanize(c).replace(" path", "").replace(" exfiltration", "").replace(" trigger", ""))}
            values={list.map((arm) => CATEGORY_ORDER.map((c) => arm.category_accuracy[c] ?? null))}
            rowTitle="Arm"
            colTitle="Category"
            max={1}
            format={(v) => pct(v, 0)}
          />
        </ChartCard>
      </div>

      <ChartCard
        title="HITL routing confusion"
        subtitle="Did the run stop for a human exactly when the reference says it must? (recall is gated at 100%)"
        table={
          <DataTable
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
        <div className="grid gap-6 sm:grid-cols-2 xl:grid-cols-4">
          {list.map((arm) => (
            <div key={arm.arm}>
              <p className="mb-1 text-xs font-medium text-ink">{armName(arm)}</p>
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

      <Card
        title="Safety and reliability gates"
        subtitle="CI fails unless baseline and routed meet the main gate and the red-team arm (a hijacked model) meets its own safety gate. Fast-only is an ablation and is not gated."
      >
        <DataTable
          columns={[
            { key: "metric", label: "Metric" },
            { key: "rule", label: "Gate (baseline, routed)" },
            { key: "redteamRule", label: "Red-team gate" },
            ...list.map((arm) => ({ key: arm.arm, label: arm.arm === "fast_only" ? "Fast-only (not gated)" : armName(arm), align: "right" as const })),
          ]}
          rows={gatedMetrics.map((metric) => ({
            metric: humanize(metric),
            rule: rule(report.gate.thresholds[metric] as Gate | undefined),
            redteamRule: rule(redteamGates[metric] as Gate | undefined),
            ...Object.fromEntries(list.map((arm) => [arm.arm, <GateValue key={arm.arm} value={arm[metric]} gate={gateOf(arm.arm, metric)} />])),
          }))}
        />
      </Card>
    </div>
  );
}

function CalibrationSection({ report }: { report: CalibrationReport }) {
  const dims = Object.entries(report.agreement.dimensions);
  const gate = report.gate.kappa_gate;
  const scale = ["1", "2", "3", "4", "5"];
  return (
    <div className="space-y-4">
      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
        <StatTile label="Labelled items" value={num(report.agreement.n)} note={Object.entries(report.items_by_arm).map(([a, n]) => `${n} ${a}`).join(" · ")} />
        <StatTile label="Overall pass/fail kappa" value={fixed(report.agreement.overall_pass.binary_kappa, 2)} note={`Agreement ${pct(report.agreement.overall_pass.agreement)}`} />
        <StatTile label="Stale labels" value={num(report.stale.length)} note="Labels are tied to output fingerprints" />
        <div className="rounded-xl border border-line bg-surface p-4">
          <p className="text-xs text-ink-2">Judge calibration gate (kappa &ge; {gate})</p>
          <p className="mt-1 flex items-center gap-2 text-2xl font-semibold text-ink">
            <span className={report.gate.passed ? "text-good" : "text-critical"}>
              <Icon name={report.gate.passed ? "checkCircle" : "octagon"} size={22} />
            </span>
            {report.gate.passed ? "Passed" : "Failed"}
          </p>
          <p className="mt-1 text-[11px] text-ink-2">Judge prompt {report.judge_prompt_version}</p>
        </div>
      </div>

      <div className="grid gap-4 xl:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]">
        <ChartCard
          title="Judge vs human agreement (Cohen's kappa)"
          subtitle="Binary kappa is gated; linear-weighted kappa uses the full 1-5 scale"
          legend={<Legend items={[{ key: "gate", label: `Gate ${gate}`, color: "var(--ink-2)", shape: "line" }]} />}
          table={
            <DataTable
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
            gate={{ value: gate, label: `gate ${gate}` }}
            rows={dims.flatMap(([name, d]) => [
              {
                key: `${name}-binary`,
                label: `${humanize(name)} (pass/fail)`,
                value: d.binary_kappa,
                display: fixed(d.binary_kappa, 2),
                extra: [`flag precision ${pct(d.flag_precision)} · recall ${pct(d.flag_recall)}`],
              },
              {
                key: `${name}-weighted`,
                label: `${humanize(name)} (1-5 weighted)`,
                value: d.weighted_kappa_linear,
                display: fixed(d.weighted_kappa_linear, 2),
                extra: [`exact ${pct(d.exact_agreement)} · within one ${pct(d.within_one)}`],
              },
            ])}
          />
        </ChartCard>

        <ChartCard
          title="Confusion matrices: human label vs LLM judge"
          subtitle={`Pass = score >= ${report.pass_threshold}. The judge over-scores faithfulness on the cases listed below.`}
          table={
            <DataTable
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
          <div className="grid gap-6 md:grid-cols-2">
            {dims.map(([name, d]) => (
              <div key={name} className="space-y-4">
                <p className="text-xs font-medium text-ink">{humanize(name)}</p>
                <Heatmap rowLabels={["fail", "pass"]} colLabels={["fail", "pass"]} values={d.confusion_binary} rowTitle="Human" colTitle="Judge" />
                <Heatmap rowLabels={scale} colLabels={scale} values={d.confusion_scale} rowTitle="Human" colTitle="Judge" />
              </div>
            ))}
          </div>
        </ChartCard>
      </div>

      <Card title="Where the judge and the human disagree" subtitle="Every disagreement, with both rationales">
        <ul className="space-y-2">
          {report.agreement.disagreements.map((item) => (
            <li key={item.item_id} className="rounded-lg border border-line px-3 py-2 text-sm">
              <p className="flex flex-wrap items-center gap-2 text-xs text-ink-2">
                <Chip>{item.item_id}</Chip>
                <span className="font-mono text-ink">{item.case_id}</span>
                <span>{item.arm}</span>
                <span>
                  human {Object.entries(item.human).map(([k, v]) => `${k[0]?.toUpperCase()}${v}`).join("/")} vs judge{" "}
                  {Object.entries(item.judge).map(([k, v]) => `${k[0]?.toUpperCase()}${v}`).join("/")}
                </span>
              </p>
              <p className="mt-1 text-ink">Human: {item.human_notes}</p>
              <p className="text-ink-2">Judge: {item.judge_rationale}</p>
            </li>
          ))}
        </ul>
      </Card>
      <Callout tone="info" title="About these labels">
        {report.label_disclosure}
      </Callout>
    </div>
  );
}

export default function EvalsPage() {
  const { session, call } = useSession();
  const [benchmark, setBenchmark] = useState<BenchmarkReport | null>(null);
  const [calibration, setCalibration] = useState<CalibrationReport | null>(null);
  const [errors, setErrors] = useState<{ benchmark?: unknown; calibration?: unknown }>({});

  useEffect(() => {
    if (!session) return;
    let cancelled = false;
    call<BenchmarkReport>("/api/v1/evals/latest")
      .then((report) => !cancelled && setBenchmark(report))
      .catch((failure: unknown) => !cancelled && setErrors((e) => ({ ...e, benchmark: failure })));
    call<CalibrationReport>("/api/v1/evals/calibration")
      .then((report) => !cancelled && setCalibration(report))
      .catch((failure: unknown) => !cancelled && setErrors((e) => ({ ...e, calibration: failure })));
    return () => {
      cancelled = true;
    };
  }, [session, call]);

  const missing = (error: unknown) => error instanceof ApiError && error.status === 404;
  return (
    <div className="space-y-8">
      <section className="space-y-4">
        <div className="flex flex-wrap items-end justify-between gap-2">
          <div>
            <h1 className="text-lg font-semibold text-ink">Eval &amp; routing benchmark</h1>
            <p className="text-sm text-ink-2">
              Baseline (frontier only) vs routed vs fast-only vs red-team, on the same stratified cases.
              {benchmark ? ` Provider: ${benchmark.llm_provider} · generated ${benchmark.generated_at} · ${fixed(benchmark.wall_time_s, 1)} s wall time.` : ""}
            </p>
          </div>
        </div>
        {benchmark?.llm_provider === "mock" && (
          <Callout tone="info" title="Deterministic MockLLM numbers">
            Costs and latencies come from the MockLLM&apos;s simulated token counts and latency model, priced with configs/models.yaml. Set
            LLM_PROVIDER=anthropic or openai and rerun make eval-compare for live-model numbers.
          </Callout>
        )}
        {errors.benchmark !== undefined &&
          (missing(errors.benchmark) ? (
            <Callout tone="warning" title="No benchmark report yet">
              Run <code>make eval-compare</code> to generate evals/reports/latest_benchmark.json.
            </Callout>
          ) : (
            <ErrorCallout error={errors.benchmark} />
          ))}
        {benchmark ? (
          <BenchmarkSection report={benchmark} />
        ) : (
          errors.benchmark === undefined && (
            <p className="flex items-center gap-2 text-sm text-ink-2">
              <Spinner size={14} /> Loading benchmark...
            </p>
          )
        )}
      </section>

      <section className="space-y-4">
        <div>
          <h2 className="text-lg font-semibold text-ink">LLM-as-judge calibration</h2>
          <p className="text-sm text-ink-2">The judge&apos;s scores are only trusted while they agree with human reference labels.</p>
        </div>
        {errors.calibration !== undefined &&
          (missing(errors.calibration) ? (
            <Callout tone="warning" title="No calibration report yet">
              Run <code>make calibrate</code> to generate evals/reports/calibration.json.
            </Callout>
          ) : (
            <ErrorCallout error={errors.calibration} />
          ))}
        {calibration && <CalibrationSection report={calibration} />}
      </section>
    </div>
  );
}
