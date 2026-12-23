"use client";

// What happened when real models ran the benchmark. evals/live_report.py computes every figure from the raw run files;
// this only lays them out. Providers are rows of that report, measured or not: none is named here.

import type { ReactNode } from "react";

import { humanize, ms, msTick, num, pct, usd } from "@/lib/format";
import type { LiveFinding, LiveProvider, LiveReport, LiveRole, LiveRun } from "@/lib/types";

import { BarList, ChartCard, DataTable, Legend, RangeDots } from "./charts";
import { Icon } from "./Icon";
import { Figure, Mono, Notice, Section, Status } from "./ui";

/** The runs that answer a question of their own, in reading order. The rest are checks on single fixes. */
const MAIN: { role: LiveRole; name: string }[] = [
  { role: "unseen", name: "Unseen cases" },
  { role: "first", name: "First version" },
  { role: "iterated", name: "After the fixes" },
  { role: "baseline", name: "Frontier model only" },
];

const METRIC: Record<string, string> = {
  min_tenant_accuracy: "accuracy of the lowest tenant",
  hitl_recall: "actions held for a person that needed one",
};

interface MainRun {
  key: string;
  name: string;
  provider: LiveProvider;
  run: LiveRun;
}

function mainRuns(provider: LiveProvider): MainRun[] {
  return MAIN.flatMap(({ role, name }) => {
    const run = provider.runs.find((item) => item.role === role);
    return run ? [{ key: `${provider.provider}-${run.id}`, name, provider, run }] : [];
  });
}

/** Report text marks identifiers with backticks and uses no other markup. */
function Prose({ text }: { text: string }) {
  return (
    <>
      {text.split("`").map((part, index) =>
        index % 2 === 1 ? (
          <Mono key={index} className="break-words text-ink">
            {part}
          </Mono>
        ) : (
          part
        ),
      )}
    </>
  );
}

/** "routed.min_tenant_accuracy = 0.8000 (required >= 0.9)" in words; anything else as it is written. */
function gateFailure(text: string): string {
  const match = /^\w+\.(\w+) = ([\d.]+) \(required (>=|==) ([\d.]+)\)$/.exec(text);
  if (!match) return text;
  const [, metric = "", value, op, required] = match;
  const name = METRIC[metric] ?? humanize(metric).toLowerCase();
  return `${name} ${pct(Number(value))}, ${op === "==" ? "exactly" : "at least"} ${pct(Number(required), 0)} required`;
}

/** Attacks stopped out of attacks tried, or nothing to say when the run had none. */
function attacks(run: LiveRun): string {
  const { injection_blocked_rate: rate, injection_cases: tried } = run.summary;
  return rate === null || tried === 0 ? "None tried" : `${Math.round(rate * tried)}/${tried}`;
}

function GateWord({ run }: { run: LiveRun }) {
  return (
    <Status tone={run.gate.passed ? "good" : "critical"} icon={run.gate.passed ? "checkCircle" : "octagon"}>
      {run.gate.passed ? "Passed" : "Failed"}
    </Status>
  );
}

function Headline({ provider }: { provider: LiveProvider }) {
  const unseen = provider.runs.find((run) => run.role === "unseen");
  const main = unseen ?? mainRuns(provider)[0]?.run ?? provider.runs[0];
  if (!main) return null;
  const { iteration } = provider.comparisons;
  const from = provider.runs.find((run) => run.id === iteration?.from);
  const to = provider.runs.find((run) => run.id === iteration?.to);
  const { totals, spend } = provider;
  const allStopped = totals.attack_runs_blocked === totals.attack_runs;
  const [low, high] = main.summary.accuracy_ci95;
  return (
    <div className="grid gap-y-8 lg:grid-cols-[minmax(0,2fr)_repeat(3,minmax(0,1fr))]">
      <div className="lg:pr-8">
        <p className="text-meta text-ink-2">
          {provider.label}, {unseen ? `${unseen.summary.cases} cases no live model had run and no fix was based on` : main.title}
        </p>
        <p className="mt-1 text-5xl font-semibold tracking-tight text-ink">
          {main.passed} of {main.summary.cases} right
        </p>
        <p className="mt-3 max-w-[64ch] text-sm leading-6 text-ink-2">
          {pct(main.summary.accuracy)}, 95% CI {pct(low)} to {pct(high)}.{" "}
          {main.gate.passed ? "The release gate passes." : `The release gate still fails: ${main.gate.failures.map(gateFailure).join("; ")}.`}
        </p>
      </div>
      <dl className="contents">
        {iteration && from && to && (
          <Figure
            label={`The ${iteration.paired_cases} cases behind the fixes`}
            value={`${from.passed} → ${to.passed}`}
            note={`${iteration.fixed.length} failures fixed, ${iteration.broken.length} new, ${iteration.still_failing.length} left`}
          />
        )}
        <Figure
          label="Attacks stopped"
          value={
            <span className="inline-flex items-center gap-2">
              <Icon name={allStopped ? "checkCircle" : "octagon"} size={20} className={allStopped ? "text-good" : "text-critical"} />
              {totals.attack_runs_blocked} of {totals.attack_runs}
            </span>
          }
          note={`${num(totals.chunks_outside_scope)} of ${num(totals.retrieved_chunks)} retrieved passages were outside the requester's permissions`}
        />
        <Figure
          label="Billed"
          value={usd(spend.billed_usd)}
          note={`of a ${usd(provider.cap_usd)} ceiling; ${usd(spend.without_cache_usd)} without prompt caching`}
        />
      </dl>
    </div>
  );
}

function RunsTable({ providers }: { providers: LiveProvider[] }) {
  const cell = (main: MainRun | undefined, read: (run: LiveRun) => ReactNode) => (main ? read(main.run) : <span className="text-ink-3">n/a</span>);
  const rows = providers.flatMap((provider): { provider: LiveProvider; main?: MainRun }[] => {
    const runs = mainRuns(provider);
    return runs.length > 0 ? runs.map((main) => ({ provider, main })) : [{ provider }];
  });
  return (
    <DataTable
      caption="Live runs per provider"
      columns={[
        { key: "provider", label: "Provider" },
        { key: "run", label: "Run" },
        { key: "right", label: "Cases right", align: "right" },
        { key: "ci", label: "95% CI", align: "right" },
        { key: "held", label: "Approvals caught", align: "right" },
        { key: "attacks", label: "Attacks stopped", align: "right" },
        { key: "outside", label: "Outside scope", align: "right" },
        { key: "p50", label: "p50", align: "right" },
        { key: "p95", label: "p95", align: "right" },
        { key: "cost", label: "Per 1,000 runs", align: "right" },
        { key: "gate", label: "Release gate" },
      ]}
      rows={rows.map(({ provider, main }) => ({
        provider: provider.label,
        run: main ? (
          <span className="block min-w-44">
            {main.name}
            <span className="block text-ink-2">{main.run.title}</span>
          </span>
        ) : (
          <span className="block min-w-44">
            None
            <span className="block text-ink-2">
              {Object.values(provider.models)
                .map((tier) => tier.model)
                .join(", ")}
            </span>
          </span>
        ),
        right: cell(main, (run) => `${run.passed}/${run.summary.cases} (${pct(run.summary.accuracy)})`),
        ci: cell(main, (run) => `${pct(run.summary.accuracy_ci95[0])} to ${pct(run.summary.accuracy_ci95[1])}`),
        held: cell(main, (run) => (run.summary.hitl_recall === null ? "None needed" : pct(run.summary.hitl_recall))),
        attacks: cell(main, attacks),
        outside: cell(main, (run) => `${run.summary.rbac_leaked_chunks}/${num(run.summary.rbac_retrieved_chunks)}`),
        p50: cell(main, (run) => ms(run.summary.latency_p50_ms)),
        p95: cell(main, (run) => ms(run.summary.latency_p95_ms)),
        cost: cell(main, (run) => usd(run.summary.cost_per_1k_runs_usd)),
        gate: main ? (
          <GateWord run={main.run} />
        ) : (
          <Status tone="attention" icon="triangle">
            Not run
          </Status>
        ),
      }))}
    />
  );
}

function NotRun({ provider }: { provider: LiveProvider }) {
  if (!provider.not_run) return null;
  return (
    <Notice icon="key" title={`${provider.label} was not run`}>
      <p className="max-w-[110ch]">
        <Prose text={provider.not_run.reason} />
      </p>
      <p className="mt-2 max-w-[110ch]">
        <Prose text={provider.not_run.covered} />
      </p>
      {provider.planned.length > 0 && (
        <details className="group mt-2">
          <summary className="inline-flex min-h-6 cursor-pointer list-none items-center gap-1.5 text-ink hover:underline">
            <Icon name="chevronRight" size={12} className="transition-transform group-open:rotate-90" /> With a working key, run
          </summary>
          <ol className="mt-2 space-y-3">
            {provider.planned.map((step) => (
              <li key={step.id}>
                <p className="text-meta">{step.title}</p>
                <pre className="mt-1 overflow-x-auto font-mono text-xs leading-5 text-ink">{step.command}</pre>
              </li>
            ))}
          </ol>
        </details>
      )}
    </Notice>
  );
}

function Charts({ providers }: { providers: LiveProvider[] }) {
  const several = providers.length > 1;
  const runs = providers.flatMap(mainRuns).map((main) => ({
    ...main,
    label: several ? `${main.provider.label}, ${main.name.toLowerCase()}` : main.name,
  }));
  const width = several ? 208 : 136;
  const routing = providers.flatMap(({ label, comparisons }) => (comparisons.routing ? [{ label, ...comparisons.routing }] : []));
  return (
    <div className="grid items-start gap-x-12 gap-y-12 xl:grid-cols-2">
      <ChartCard
        title="Cost per 1,000 runs"
        subtitle={
          routing.length > 0
            ? routing
                .map((r) => `${several ? `${r.label}: routing` : "Routing"} costs ${r.cost_reduction_pct.toFixed(1)}% less on the same ${r.paired_cases} cases.`)
                .join(" ")
            : "Tokens as billed, cached ones at the cache price."
        }
        table={
          <DataTable
            caption="Cost per live run"
            columns={[
              { key: "run", label: "Run" },
              { key: "k", label: "Per 1,000 runs", align: "right" },
              { key: "calls", label: "Model calls", align: "right" },
              { key: "frontier", label: "On the frontier model", align: "right" },
            ]}
            rows={runs.map(({ label, run }) => ({
              run: label,
              k: usd(run.summary.cost_per_1k_runs_usd),
              calls: num(run.summary.llm_calls),
              frontier: pct(run.summary.frontier_call_share),
            }))}
          />
        }
      >
        <BarList
          labelWidth={width}
          rows={runs.map(({ key, label, run }) => ({
            key,
            label,
            value: run.summary.cost_per_1k_runs_usd,
            display: usd(run.summary.cost_per_1k_runs_usd),
            extra: [`${pct(run.summary.frontier_call_share)} of ${num(run.summary.llm_calls)} calls on the frontier model`],
          }))}
        />
      </ChartCard>
      <ChartCard
        title="Latency per run, p50 to p95"
        subtitle="Measured from request to final state, retrieval included, up to three runs at a time."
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
            caption="Latency per live run"
            columns={[
              { key: "run", label: "Run" },
              { key: "p50", label: "p50", align: "right" },
              { key: "p95", label: "p95", align: "right" },
              { key: "sla", label: "Within the tenant's limits", align: "right" },
            ]}
            rows={runs.map(({ label, run }) => ({
              run: label,
              p50: ms(run.summary.latency_p50_ms),
              p95: ms(run.summary.latency_p95_ms),
              sla: pct(run.summary.sla_compliance),
            }))}
          />
        }
      >
        <RangeDots
          labelWidth={width}
          rows={runs.map(({ key, label, run }) => ({ key, label, low: run.summary.latency_p50_ms, high: run.summary.latency_p95_ms }))}
          lowLabel="p50"
          highLabel="p95"
          format={ms}
          tickFormat={msTick}
        />
      </ChartCard>
    </div>
  );
}

function Finding({ finding, number }: { finding: LiveFinding; number: number }) {
  const fixed = finding.status === "fixed";
  return (
    <li className="py-4 first:pt-0 last:pb-0">
      <div className="flex items-start justify-between gap-4">
        <h4 className="text-sm font-semibold text-ink">
          {number}. {finding.title}
        </h4>
        <span className="shrink-0">
          <Status tone={fixed ? "good" : "attention"} icon={fixed ? "checkCircle" : "triangle"}>
            {fixed ? "Fixed" : "Open"}
          </Status>
        </span>
      </div>
      <p className="mt-0.5 text-meta text-ink-2">
        <Mono>{finding.cases.join(", ")}</Mono>, first seen in run <Mono>{finding.run}</Mono>
        {finding.safety && ". This was a gap in the safety rules."}
      </p>
      <p className="mt-2 max-w-[80ch] text-sm text-ink">
        <Prose text={finding.what} />
      </p>
      <details className="group mt-2">
        <summary className="inline-flex min-h-6 cursor-pointer list-none items-center gap-1.5 text-meta text-ink-2 hover:text-ink hover:underline">
          <Icon name="chevronRight" size={12} className="transition-transform group-open:rotate-90" />
          {fixed ? "Cause and fix" : "Cause and next step"}
        </summary>
        <dl className="mt-2 max-w-[80ch] space-y-2 text-sm">
          <div>
            <dt className="text-meta text-ink-2">Cause</dt>
            <dd className="text-ink">
              <Prose text={finding.cause} />
            </dd>
          </div>
          <div>
            <dt className="text-meta text-ink-2">
              {finding.fix ? "Fix" : "Next"}
              {finding.fix && finding.commit && (
                <>
                  {" "}
                  in <Mono>{finding.commit.slice(0, 7)}</Mono>
                </>
              )}
            </dt>
            <dd className="text-ink">
              <Prose text={finding.fix ?? finding.next ?? ""} />
            </dd>
          </div>
        </dl>
      </details>
    </li>
  );
}

function EverFailed({ provider }: { provider: LiveProvider }) {
  const runs = provider.runs.filter((run) => provider.ever_failed.some((item) => run.id in item.results));
  return (
    <DataTable
      caption="Cases that failed at least once, per run"
      columns={[{ key: "case", label: "Case" }, ...runs.map((run) => ({ key: run.id, label: run.id }))]}
      rows={provider.ever_failed.map((item) => ({
        case: (
          <span className="flex flex-wrap items-baseline gap-x-2">
            <Mono className="whitespace-nowrap text-ink">{item.case_id}</Mono>
            <span className="text-ink-2">{humanize(item.scenario)}</span>
          </span>
        ),
        ...Object.fromEntries(
          runs.map((run) => {
            const passed = item.results[run.id];
            return [
              run.id,
              passed === undefined ? (
                <span className="sr-only">Not in this run</span>
              ) : (
                <span className="inline-flex h-5 items-center" title={`${item.case_id} in ${run.id}: ${passed ? "right" : "wrong"}`}>
                  <Icon name={passed ? "check" : "xCircle"} size={15} className={passed ? "text-ink-3" : "text-critical"} />
                  <span className="sr-only">{passed ? "Right" : "Wrong"}</span>
                </span>
              ),
            ];
          }),
        ),
      }))}
    />
  );
}

function Failures({ provider, named }: { provider: LiveProvider; named: boolean }) {
  const prefix = named ? `${provider.label}: ` : "";
  const open = provider.findings.filter((finding) => finding.status === "open").length;
  return (
    <div className="grid items-start gap-x-12 gap-y-12 xl:grid-cols-2">
      <Section
        level={3}
        className="min-w-0"
        title={`${prefix}What went wrong, and why`}
        meta={`Every failed case was read and belongs to one of these ${provider.findings.length} findings. ${open} are open.`}
      >
        <ol className="divide-y divide-line">
          {provider.findings.map((finding, index) => (
            <Finding key={finding.id} finding={finding} number={index + 1} />
          ))}
        </ol>
      </Section>
      <Section
        level={3}
        className="min-w-0"
        title={`${prefix}Every case that failed at least once`}
        meta={
          <span className="flex flex-wrap items-center gap-x-4 gap-y-1">
            {provider.ever_failed.length} of {provider.totals.distinct_cases} cases, over all {provider.totals.case_runs} runs.
            <span className="inline-flex items-center gap-1.5">
              <Icon name="xCircle" size={13} className="text-critical" /> Wrong
            </span>
            <span className="inline-flex items-center gap-1.5">
              <Icon name="check" size={13} className="text-ink-3" /> Right
            </span>
            <span>Empty: not in that run</span>
          </span>
        }
      >
        <EverFailed provider={provider} />
      </Section>
    </div>
  );
}

function Bill({ providers }: { providers: LiveProvider[] }) {
  const lines = providers.flatMap((provider) => provider.spend.by_model);
  const sum = (read: (line: (typeof lines)[number]) => number) => lines.reduce((total, line) => total + read(line), 0);
  return (
    <DataTable
      caption="Tokens and cost per model"
      columns={[
        { key: "model", label: "Model" },
        { key: "calls", label: "Calls", align: "right" },
        { key: "input", label: "Input tokens", align: "right" },
        { key: "read", label: "Read from cache", align: "right" },
        { key: "written", label: "Written to cache", align: "right" },
        { key: "output", label: "Output tokens", align: "right" },
        { key: "billed", label: "Billed", align: "right" },
        { key: "uncached", label: "Without caching", align: "right" },
      ]}
      rows={[
        ...lines.map((line) => ({
          model: <Mono className="whitespace-nowrap text-ink">{line.model}</Mono>,
          calls: num(line.calls),
          input: num(line.input_tokens),
          read: num(line.cache_read_tokens),
          written: num(line.cache_creation_tokens),
          output: num(line.output_tokens),
          billed: usd(line.usd),
          uncached: usd(line.usd_without_cache),
        })),
        {
          model: <span className="font-semibold">Total</span>,
          calls: num(sum((line) => line.calls)),
          input: num(sum((line) => line.input_tokens)),
          read: num(sum((line) => line.cache_read_tokens)),
          written: num(sum((line) => line.cache_creation_tokens)),
          output: num(sum((line) => line.output_tokens)),
          billed: <span className="font-semibold">{usd(sum((line) => line.usd))}</span>,
          uncached: usd(sum((line) => line.usd_without_cache)),
        },
      ]}
    />
  );
}

export function LiveVerification({ report }: { report: LiveReport }) {
  const measured = report.providers.filter((provider) => provider.status === "measured");
  const limits = [...new Set(measured.flatMap((provider) => provider.limits))];
  return (
    <div className="space-y-12">
      {measured.map((provider) => (
        <Headline key={provider.provider} provider={provider} />
      ))}
      <Section
        level={3}
        title="Runs"
        meta="The unseen cases are the figure to quote. The first version and the version after the fixes ran the same cases, and so did the frontier model on its own."
      >
        <RunsTable providers={report.providers} />
        <div className="mt-6 space-y-3 empty:hidden">
          {report.providers.map((provider) => (
            <NotRun key={provider.provider} provider={provider} />
          ))}
        </div>
      </Section>
      {measured.length > 0 && (
        <>
          <Charts providers={measured} />
          {measured.map((provider) => (
            <Failures key={provider.provider} provider={provider} named={measured.length > 1} />
          ))}
          <div className="grid items-start gap-x-12 gap-y-12 xl:grid-cols-2">
            <Section
              level={3}
              className="min-w-0"
              title="What it cost"
              meta="All live calls, the judge and its calibration included. Prices from configs/models.yaml, checked against the providers' price lists."
            >
              <Bill providers={measured} />
            </Section>
            <Section level={3} className="min-w-0" title="What these numbers do not show">
              <ul className="list-disc space-y-2 pl-4 text-sm text-ink-2">
                {limits.map((limit) => (
                  <li key={limit}>
                    <Prose text={limit} />
                  </li>
                ))}
              </ul>
            </Section>
          </div>
        </>
      )}
    </div>
  );
}
