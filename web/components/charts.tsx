"use client";

// A small chart kit in plain HTML/CSS following the dataviz method: thin marks (14px bars, 4px rounded data-end,
// square at the baseline), a 2px surface gap between touching fills, a 2px surface ring on markers, hairline
// solid gridlines, dashed reference lines with their name and number, a legend for two or more series, a hover
// and focus tooltip on every mark (rows are the hit target, larger than the mark) and a table view twin for every
// chart. Labels are rendered as React text (never HTML strings): they come from API data.

import {
  createContext,
  useContext,
  useMemo,
  useRef,
  useState,
  type FocusEvent,
  type MouseEvent,
  type ReactNode,
} from "react";

import { Icon } from "./Icon";

interface TipContent {
  value: string;
  label: string;
  extra?: string[];
}

interface TipApi {
  show: (target: HTMLElement, content: TipContent) => void;
  hide: () => void;
}

const TipContext = createContext<TipApi | null>(null);

export function useTip(): TipApi {
  return useContext(TipContext) ?? { show: () => undefined, hide: () => undefined };
}

export function hoverProps(tip: TipApi, content: TipContent) {
  const show = (event: MouseEvent<HTMLElement> | FocusEvent<HTMLElement>) => tip.show(event.currentTarget, content);
  return {
    tabIndex: 0,
    "aria-label": `${content.label}: ${content.value}${content.extra ? `. ${content.extra.join(". ")}` : ""}`,
    onMouseEnter: show,
    onFocus: show,
    onMouseLeave: tip.hide,
    onBlur: tip.hide,
  };
}

export interface Column {
  key: string;
  label: string;
  align?: "left" | "right";
}

export function DataTable({ columns, rows, caption }: { columns: Column[]; rows: Record<string, ReactNode>[]; caption?: string }) {
  return (
    <div className="overflow-x-auto">
      <table className="w-full border-collapse text-left text-xs">
        {caption && <caption className="sr-only">{caption}</caption>}
        <thead>
          <tr className="border-b border-line">
            {columns.map((column) => (
              <th key={column.key} scope="col" className={`px-2 py-1.5 font-medium text-ink-2 ${column.align === "right" ? "text-right" : ""}`}>
                {column.label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, index) => (
            <tr key={index} className="border-b border-line last:border-0">
              {columns.map((column) => (
                <td key={column.key} className={`px-2 py-1.5 text-ink ${column.align === "right" ? "text-right tabular" : ""}`}>
                  {row[column.key]}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function ChartCard({
  title,
  subtitle,
  legend,
  table,
  children,
  footnote,
}: {
  title: string;
  subtitle?: string;
  legend?: ReactNode;
  table: ReactNode;
  children: ReactNode;
  footnote?: ReactNode;
}) {
  const plot = useRef<HTMLDivElement>(null);
  const [tip, setTip] = useState<(TipContent & { x: number; y: number }) | null>(null);
  const [tableView, setTableView] = useState(false);
  const api = useMemo<TipApi>(
    () => ({
      show(target, content) {
        const frame = plot.current?.getBoundingClientRect();
        const mark = target.getBoundingClientRect();
        if (!frame) return;
        const x = Math.min(Math.max(mark.left - frame.left + mark.width / 2, 90), Math.max(frame.width - 90, 90));
        setTip({ ...content, x, y: mark.top - frame.top });
      },
      hide() {
        setTip(null);
      },
    }),
    [],
  );
  return (
    <figure className="rounded-xl border border-line bg-surface p-4">
      <header className="mb-3 flex items-start justify-between gap-3">
        <div>
          <figcaption className="text-sm font-semibold text-ink">{title}</figcaption>
          {subtitle && <p className="mt-0.5 text-xs text-ink-2">{subtitle}</p>}
        </div>
        <button
          type="button"
          onClick={() => setTableView((v) => !v)}
          aria-pressed={tableView}
          className="inline-flex shrink-0 items-center gap-1 rounded-md border border-line px-2 py-1 text-xs text-ink-2 hover:bg-surface-2 hover:text-ink"
        >
          <Icon name={tableView ? "chart" : "table"} size={12} /> {tableView ? "Chart" : "Table"}
        </button>
      </header>
      {!tableView && legend && <div className="mb-3">{legend}</div>}
      <div ref={plot} className="relative">
        <TipContext.Provider value={api}>{tableView ? table : children}</TipContext.Provider>
        {tip && !tableView && (
          <div
            role="tooltip"
            className="pointer-events-none absolute z-20 -translate-x-1/2 -translate-y-full rounded-lg border border-line bg-surface px-2.5 py-1.5 shadow-lg"
            style={{ left: tip.x, top: tip.y - 6 }}
          >
            <p className="text-sm font-semibold text-ink tabular">{tip.value}</p>
            <p className="text-xs text-ink-2">{tip.label}</p>
            {tip.extra?.map((line) => (
              <p key={line} className="text-xs text-ink-2">
                {line}
              </p>
            ))}
          </div>
        )}
      </div>
      {footnote && <p className="mt-3 text-[11px] text-ink-2">{footnote}</p>}
    </figure>
  );
}

export function Legend({ items }: { items: { key: string; label: string; color: string; shape?: "rect" | "dot" | "line" }[] }) {
  return (
    <ul className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-ink-2">
      {items.map((item) => (
        <li key={item.key} className="flex items-center gap-1.5">
          {item.shape === "dot" ? (
            <span className="inline-block h-2.5 w-2.5 rounded-full" style={{ background: item.color }} />
          ) : item.shape === "line" ? (
            <span className="inline-block h-0 w-4 border-t-[1.5px] border-dashed" style={{ borderColor: item.color }} />
          ) : (
            <span className="inline-block h-2.5 w-3 rounded-[2px]" style={{ background: item.color }} />
          )}
          {item.label}
        </li>
      ))}
    </ul>
  );
}

// ---- horizontal bars, one hue (a single measure per named row) ----------------------------------------------
export interface BarRow {
  key: string;
  label: string;
  value: number;
  display: string;
  extra?: string[];
}

export function BarList({ rows, color = "var(--series-1)", labelWidth = 128 }: { rows: BarRow[]; color?: string; labelWidth?: number }) {
  const tip = useTip();
  const top = Math.max(...rows.map((r) => r.value), 0) || 1;
  return (
    <div className="space-y-1">
      {rows.map((row) => (
        <div
          key={row.key}
          className="grid items-center gap-3 rounded-md px-1 py-1 hover:bg-surface-2 focus:bg-surface-2"
          style={{ gridTemplateColumns: `${labelWidth}px minmax(0,1fr)` }}
          {...hoverProps(tip, { value: row.display, label: row.label, extra: row.extra })}
        >
          <span className="truncate text-xs text-ink" title={row.label}>
            {row.label}
          </span>
          <div className="flex items-center gap-2 border-l border-axis">
            <div
              className="h-3.5 rounded-r-[4px]"
              style={{ width: `${(row.value / top) * 82}%`, minWidth: row.value > 0 ? 2 : 0, background: color }}
            />
            <span className="text-xs text-ink tabular">{row.display}</span>
          </div>
        </div>
      ))}
    </div>
  );
}

// ---- two points per row on one scale (p50 -> p95 latency) ---------------------------------------------------
/** Round ticks from 0 that cover `max`: about `intervals` steps of 1, 2, 2.5 or 5 x 10^k. */
export function niceTicks(max: number, intervals = 5): { top: number; ticks: number[] } {
  if (!(max > 0)) return { top: 1, ticks: [0, 1] };
  const raw = max / intervals;
  const magnitude = 10 ** Math.floor(Math.log10(raw));
  const step = ([1, 2, 2.5, 5, 10].find((s) => s * magnitude >= raw) ?? 10) * magnitude;
  const count = Math.max(1, Math.ceil(max / step - 1e-9));
  return { top: count * step, ticks: Array.from({ length: count + 1 }, (_, i) => i * step) };
}

/** Axis labels under a plot: the outer two align to the plot edges so they never overflow or wrap. */
export function TickLabels({ ticks, top, format }: { ticks: number[]; top: number; format: (value: number) => string }) {
  return (
    <>
      {ticks.map((value, index) => (
        <span
          key={value}
          className={`absolute whitespace-nowrap ${index === 0 ? "" : index === ticks.length - 1 ? "-translate-x-full" : "-translate-x-1/2"}`}
          style={{ left: `${(value / top) * 100}%` }}
        >
          {format(value)}
        </span>
      ))}
    </>
  );
}

export interface RangeRow {
  key: string;
  label: string;
  low: number;
  high: number;
}

export function RangeDots({
  rows,
  lowLabel,
  highLabel,
  format,
  tickFormat = format,
  labelWidth = 128,
}: {
  rows: RangeRow[];
  lowLabel: string;
  highLabel: string;
  format: (value: number) => string;
  tickFormat?: (value: number) => string;
  labelWidth?: number;
}) {
  const tip = useTip();
  const { top, ticks } = niceTicks(Math.max(...rows.map((r) => r.high), 0), 4);
  const x = (value: number) => `${(value / top) * 100}%`;
  return (
    <div>
      <div className="relative" style={{ marginLeft: labelWidth + 12, marginRight: 64 }}>
        {ticks.map((t) => (
          <div key={t} className="absolute top-0 bottom-0 border-l border-grid" style={{ left: x(t), height: rows.length * 32 }} />
        ))}
      </div>
      <div className="space-y-0">
        {rows.map((row) => (
          <div
            key={row.key}
            className="relative grid h-8 items-center gap-3 rounded-md hover:bg-surface-2 focus:bg-surface-2"
            style={{ gridTemplateColumns: `${labelWidth}px minmax(0,1fr) 52px` }}
            {...hoverProps(tip, { value: `${format(row.low)} → ${format(row.high)}`, label: row.label, extra: [`${lowLabel} ${format(row.low)}`, `${highLabel} ${format(row.high)}`] })}
          >
            <span className="truncate pl-1 text-xs text-ink">{row.label}</span>
            <div className="relative h-full">
              <div className="absolute top-1/2 h-[2px] -translate-y-1/2 bg-axis" style={{ left: x(row.low), width: `calc(${x(row.high)} - ${x(row.low)})` }} />
              <span
                className="absolute top-1/2 h-3 w-3 -translate-x-1/2 -translate-y-1/2 rounded-full"
                style={{ left: x(row.low), background: "var(--p50)", boxShadow: "0 0 0 2px var(--surface)" }}
              />
              <span
                className="absolute top-1/2 h-3 w-3 -translate-x-1/2 -translate-y-1/2 rounded-full"
                style={{ left: x(row.high), background: "var(--p95)", boxShadow: "0 0 0 2px var(--surface)" }}
              />
            </div>
            <span className="text-right text-xs text-ink tabular">{format(row.high)}</span>
          </div>
        ))}
      </div>
      <div className="relative mt-1 h-4 text-[10px] text-ink-2 tabular" style={{ marginLeft: labelWidth + 12, marginRight: 64 }}>
        <TickLabels ticks={ticks} top={top} format={tickFormat} />
      </div>
    </div>
  );
}

// ---- ratios against a gate (kappa, rates) ---------------------------------------------------------------------
export interface MeterRow {
  key: string;
  label: string;
  value: number;
  display: string;
  extra?: string[];
}

export function MeterList({
  rows,
  max = 1,
  gate,
  labelWidth = 150,
}: {
  rows: MeterRow[];
  max?: number;
  gate?: { value: number; label: string };
  labelWidth?: number;
}) {
  const tip = useTip();
  return (
    <div className="relative">
      {gate && (
        <div className="pointer-events-none absolute inset-y-0" style={{ left: labelWidth + 12, right: 56 }}>
          <div
            className="absolute -top-1 bottom-0 border-l-[1.5px] border-dashed border-ink-2"
            style={{ left: `${(gate.value / max) * 100}%` }}
          />
          <span className="absolute -top-5 -translate-x-1/2 text-[10px] text-ink-2 whitespace-nowrap" style={{ left: `${(gate.value / max) * 100}%` }}>
            {gate.label}
          </span>
        </div>
      )}
      <div className={`space-y-1 ${gate ? "pt-4" : ""}`}>
        {rows.map((row) => (
          <div
            key={row.key}
            className="grid items-center gap-3 rounded-md px-1 py-1.5 hover:bg-surface-2 focus:bg-surface-2"
            style={{ gridTemplateColumns: `${labelWidth - 4}px minmax(0,1fr) 48px` }}
            {...hoverProps(tip, { value: row.display, label: row.label, extra: row.extra })}
          >
            <span className="truncate text-xs text-ink">{row.label}</span>
            <div className="h-2.5 overflow-hidden rounded-full" style={{ background: "var(--meter-track)" }}>
              <div className="h-full rounded-full" style={{ width: `${Math.max(0, Math.min(1, row.value / max)) * 100}%`, background: "var(--accent)" }} />
            </div>
            <span className="text-right text-xs text-ink tabular">{row.display}</span>
          </div>
        ))}
      </div>
    </div>
  );
}

// ---- 100% stacked bars (a whole per row, split into a few parts) ----------------------------------------------
export interface StackSeries {
  key: string;
  label: string;
  color: string;
}

export interface StackRow {
  key: string;
  label: string;
  parts: Record<string, number>;
  total: string;
}

export function StackedBars({ rows, series, labelWidth = 128 }: { rows: StackRow[]; series: StackSeries[]; labelWidth?: number }) {
  const tip = useTip();
  return (
    <div className="space-y-1">
      {rows.map((row) => {
        const sum = series.reduce((acc, s) => acc + (row.parts[s.key] ?? 0), 0) || 1;
        const present = series.filter((s) => (row.parts[s.key] ?? 0) > 0);
        return (
          <div key={row.key} className="grid items-center gap-3 px-1 py-1" style={{ gridTemplateColumns: `${labelWidth}px minmax(0,1fr) 72px` }}>
            <span className="truncate text-xs text-ink">{row.label}</span>
            <div className="flex h-3.5 gap-[2px] border-l border-axis">
              {present.map((s, index) => {
                const value = row.parts[s.key] ?? 0;
                const share = value / sum;
                return (
                  <div
                    key={s.key}
                    className={`h-full outline-offset-1 hover:brightness-110 ${index === present.length - 1 ? "rounded-r-[4px]" : ""}`}
                    style={{ width: `${share * 100}%`, background: s.color }}
                    {...hoverProps(tip, { value: `${value} (${(share * 100).toFixed(1)}%)`, label: `${row.label} · ${s.label}` })}
                  />
                );
              })}
            </div>
            <span className="text-right text-xs text-ink tabular">{row.total}</span>
          </div>
        );
      })}
    </div>
  );
}

// ---- heatmap / confusion matrix (sequential blue, one hue light -> dark) ------------------------------------
export function Heatmap({
  rowLabels,
  colLabels,
  values,
  rowTitle,
  colTitle,
  format = (v: number) => String(v),
  max,
}: {
  rowLabels: string[];
  colLabels: string[];
  /** null marks a cell with no data (e.g. a category an arm never ran): it is labelled, never drawn as 0. */
  values: (number | null)[][];
  rowTitle: string;
  colTitle: string;
  format?: (value: number) => string;
  max?: number;
}) {
  const tip = useTip();
  const top = max ?? Math.max(0, ...values.flat().filter((v): v is number => v !== null));
  const step = (v: number) => (top <= 0 ? 100 : 100 + Math.round((Math.max(0, v) / top) * 6) * 100);
  return (
    <div className="overflow-x-auto">
      <div className="mb-1 text-[11px] text-ink-2" style={{ marginLeft: 92 }}>
        {colTitle} →
      </div>
      <div className="inline-grid gap-[2px]" style={{ gridTemplateColumns: `88px repeat(${colLabels.length}, minmax(44px, 1fr))` }}>
        <div className="flex items-end pb-1 text-[11px] text-ink-2">{rowTitle} ↓</div>
        {colLabels.map((label) => (
          <div key={label} className="px-1 pb-1 text-center text-[11px] text-ink-2">
            {label}
          </div>
        ))}
        {rowLabels.map((rowLabel, r) => (
          <div key={rowLabel} className="contents">
            <div className="flex items-center pr-2 text-[11px] text-ink-2">{rowLabel}</div>
            {colLabels.map((colLabel, c) => {
              const value = values[r]?.[c] ?? null;
              if (value === null) {
                return (
                  <div
                    key={colLabel}
                    className="flex h-10 items-center justify-center rounded-[4px] border border-dashed border-axis text-[11px] text-ink-2 hover:outline hover:outline-2 hover:outline-accent focus:outline focus:outline-2 focus:outline-accent"
                    {...hoverProps(tip, { value: "not run", label: `${rowTitle} ${rowLabel} · ${colTitle} ${colLabel}` })}
                  >
                    not run
                  </div>
                );
              }
              const s = step(value);
              return (
                <div
                  key={colLabel}
                  className="flex h-10 items-center justify-center rounded-[4px] text-xs font-medium tabular hover:outline hover:outline-2 hover:outline-accent focus:outline focus:outline-2 focus:outline-accent"
                  style={{ background: `var(--seq-${s})`, color: s <= 400 ? "var(--seq-ink-low)" : "var(--seq-ink-high)" }}
                  {...hoverProps(tip, { value: format(value), label: `${rowTitle} ${rowLabel} · ${colTitle} ${colLabel}` })}
                >
                  {format(value)}
                </div>
              );
            })}
          </div>
        ))}
      </div>
    </div>
  );
}

// ---- figures ----------------------------------------------------------------------------------------------------
export function StatTile({
  label,
  value,
  delta,
  note,
}: {
  label: string;
  value: string;
  delta?: { text: string; good: boolean; direction: "up" | "down" | "flat" };
  note?: string;
}) {
  return (
    <div className="rounded-xl border border-line bg-surface p-4">
      <p className="text-xs text-ink-2">{label}</p>
      <p className="mt-1 text-2xl font-semibold text-ink">{value}</p>
      {delta && (
        <p className={`mt-1 flex items-center gap-1 text-xs ${delta.good ? "text-good-ink" : "text-ink"}`}>
          <span className={delta.good ? "text-good" : delta.direction === "flat" ? "text-ink-2" : "text-critical"}>
            {delta.direction === "flat" ? "=" : delta.direction === "up" ? "▲" : "▼"}
          </span>
          {delta.text}
        </p>
      )}
      {note && <p className="mt-1 text-[11px] text-ink-2">{note}</p>}
    </div>
  );
}
