"use client";

// A small chart kit in plain HTML/CSS following the dataviz method, in the dashboard's monochrome system: thin marks
// (14px bars, 4px rounded data end, square at the baseline), a 2px surface gap between touching fills, a 2px surface
// ring on markers, solid hairline gridlines, dashed reference lines with their name and number, a legend for two or
// more series, a hover and focus tooltip on every mark (rows are the hit target, larger than the mark) and a table
// view twin for every chart. Marks use the validated gray ramps in globals.css: one series in ink, ordinal pairs as
// two gray steps (and two marker shapes), magnitude as a sequential gray ramp. Labels are rendered as React text
// (never HTML strings): they come from API data.

import {
  createContext,
  useContext,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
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
    // Positioned, so visually hidden text in a cell (absolute) scrolls and clips with the table instead of widening the page.
    <div className="relative overflow-x-auto">
      <table className="w-full border-collapse text-left text-meta">
        {caption && <caption className="sr-only">{caption}</caption>}
        <thead>
          <tr className="border-b border-line">
            {columns.map((column) => (
              <th
                key={column.key}
                scope="col"
                className={`py-2 pr-4 font-semibold text-ink-2 last:pr-0 ${column.align === "right" ? "text-right" : ""}`}
              >
                {column.label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, index) => (
            <tr key={index} className="border-b border-line last:border-0">
              {columns.map((column) => (
                <td key={column.key} className={`py-2 pr-4 text-ink last:pr-0 ${column.align === "right" ? "text-right" : ""}`}>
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

/** A chart as a flat figure: title row, an optional legend, the plot (or its table twin), an optional footnote. */
export function ChartCard({
  title,
  subtitle,
  legend,
  table,
  children,
  footnote,
}: {
  title: string;
  subtitle?: ReactNode;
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
        const x = Math.min(Math.max(mark.left - frame.left + mark.width / 2, 96), Math.max(frame.width - 96, 96));
        setTip({ ...content, x, y: mark.top - frame.top });
      },
      hide() {
        setTip(null);
      },
    }),
    [],
  );
  return (
    <figure className="min-w-0">
      <header className="mb-3 flex items-start justify-between gap-4">
        <div className="min-w-0">
          <figcaption className="text-sm font-semibold text-ink">{title}</figcaption>
          {subtitle && <p className="mt-0.5 text-meta text-ink-2">{subtitle}</p>}
        </div>
        <button
          type="button"
          onClick={() => setTableView((v) => !v)}
          aria-label={`${tableView ? "Chart" : "Table"} view of ${title}`}
          className="inline-flex h-7 shrink-0 items-center gap-1.5 rounded-md px-2 text-meta text-ink-2 transition-colors hover:bg-subtle hover:text-ink"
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
            className="pointer-events-none absolute z-20 -translate-x-1/2 -translate-y-full rounded-md border border-line bg-raised px-2.5 py-1.5"
            style={{ left: tip.x, top: tip.y - 6, boxShadow: "var(--float-shadow)" }}
          >
            <p className="text-sm font-semibold text-ink">{tip.value}</p>
            <p className="text-xs text-ink-2">{tip.label}</p>
            {tip.extra?.map((line) => (
              <p key={line} className="text-xs text-ink-2">
                {line}
              </p>
            ))}
          </div>
        )}
      </div>
      {footnote && <p className="mt-3 text-meta text-ink-2">{footnote}</p>}
    </figure>
  );
}

type Swatch = "rect" | "dot" | "ring" | "line";

/** Legend keys mirror the mark: a bar swatch, a filled or hollow marker, or a dashed reference line. */
function SwatchGlyph({ shape, color }: { shape: Swatch; color: string }) {
  if (shape === "line") {
    return (
      <svg width="16" height="8" aria-hidden="true">
        <line x1="0" y1="4" x2="16" y2="4" stroke={color} strokeWidth="1.5" strokeDasharray="4 3" />
      </svg>
    );
  }
  if (shape === "dot" || shape === "ring") {
    return (
      <svg width="12" height="12" aria-hidden="true">
        <circle cx="6" cy="6" r="4" fill={shape === "dot" ? color : "var(--page)"} stroke={color} strokeWidth="2" />
      </svg>
    );
  }
  return (
    <svg width="12" height="10" aria-hidden="true">
      <rect width="12" height="10" rx="2" fill={color} />
    </svg>
  );
}

export function Legend({ items }: { items: { key: string; label: string; color: string; shape?: Swatch }[] }) {
  return (
    <ul className="flex flex-wrap gap-x-4 gap-y-1 text-meta text-ink-2">
      {items.map((item) => (
        <li key={item.key} className="flex items-center gap-1.5">
          <SwatchGlyph shape={item.shape ?? "rect"} color={item.color} />
          {item.label}
        </li>
      ))}
    </ul>
  );
}

// ---- horizontal bars, one series (a single measure per named row) -------------------------------------------
export interface BarRow {
  key: string;
  label: string;
  value: number;
  display: string;
  extra?: string[];
}

/** One series in ink. With `highlight`, that row stays ink and the rest recede (emphasis, not a second series). */
export function BarList({ rows, highlight, labelWidth = 128 }: { rows: BarRow[]; highlight?: string; labelWidth?: number }) {
  const tip = useTip();
  const top = Math.max(...rows.map((r) => r.value), 0) || 1;
  return (
    <div className="space-y-1">
      {rows.map((row) => {
        const strong = highlight === undefined || highlight === row.key;
        return (
          <div
            key={row.key}
            className="grid items-center gap-3 rounded-md px-1 py-1 hover:bg-subtle focus:bg-subtle"
            style={{ gridTemplateColumns: `${labelWidth}px minmax(0,1fr)` }}
            {...hoverProps(tip, { value: row.display, label: row.label, extra: row.extra })}
          >
            <span className={`truncate text-meta ${strong && highlight ? "font-semibold text-ink" : "text-ink"}`} title={row.label}>
              {row.label}
            </span>
            <div className="flex items-center gap-2 border-l border-axis">
              <div
                className="h-3.5 rounded-r-[4px]"
                style={{
                  width: `${(row.value / top) * 82}%`,
                  minWidth: row.value > 0 ? 2 : 0,
                  background: highlight === undefined ? "var(--mark)" : strong ? "var(--mark-strong)" : "var(--mark-muted)",
                }}
              />
              <span className="text-meta text-ink">{row.display}</span>
            </div>
          </div>
        );
      })}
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
export function TickLabels({
  ticks,
  top = 1,
  at,
  format,
}: {
  ticks: number[];
  top?: number;
  /** Position of a value from 0 to 1 along the axis; linear (value / top) when omitted. */
  at?: (value: number) => number;
  format: (value: number) => string;
}) {
  const position = at ?? ((value: number) => value / top);
  // A phone leaves a narrow plot: only the end labels stay, plus a tick near the centre when one sits there (a log axis
  // may have none), so no two labels collide. Gridlines keep every tick.
  const nearest = ticks.reduce(
    (best, value, index) => (Math.abs(position(value) - 0.5) < best.gap ? { index, gap: Math.abs(position(value) - 0.5) } : best),
    { index: -1, gap: Infinity },
  );
  const middle = nearest.gap <= 0.12 ? nearest.index : -1;
  return (
    <>
      {ticks.map((value, index) => (
        <span
          key={value}
          className={`absolute whitespace-nowrap ${index === 0 || index === middle || index === ticks.length - 1 ? "" : "max-sm:hidden"} ${
            index === 0 ? "" : index === ticks.length - 1 ? "-translate-x-full" : "-translate-x-1/2"
          }`}
          style={{ left: `${position(value) * 100}%` }}
        >
          {format(value)}
        </span>
      ))}
    </>
  );
}

/**
 * The x axis of a range plot. Linear from 0 by default; "log" spans whole decades (1, 10, 100, 1000), for values that
 * differ by orders of magnitude, where a linear axis would stack the small ones on top of each other.
 */
function rangeAxis(rows: RangeRow[], scale: "linear" | "log"): { ticks: number[]; at: (value: number) => number } {
  if (scale === "log") {
    const positives = rows.flatMap((r) => [r.low, r.high]).filter((v) => v > 0);
    const low = Math.floor(Math.log10(Math.min(...positives, 1)));
    let high = Math.ceil(Math.log10(Math.max(...positives, 10)));
    if (high <= low) high = low + 1;
    const ticks = Array.from({ length: high - low + 1 }, (_, i) => 10 ** (low + i));
    return { ticks, at: (value) => (Math.log10(Math.max(value, 10 ** low)) - low) / (high - low) };
  }
  const { top, ticks } = niceTicks(Math.max(...rows.map((r) => r.high), 0), 4);
  return { ticks, at: (value) => value / top };
}

/** A 10px marker with a 2px surface ring: filled for the upper value, hollow for the lower, so shape carries it too. */
function Marker({ left, color, hollow }: { left: string; color: string; hollow?: boolean }) {
  return (
    <svg
      width="14"
      height="14"
      viewBox="0 0 14 14"
      aria-hidden="true"
      className="absolute top-1/2 -translate-x-1/2 -translate-y-1/2"
      style={{ left }}
    >
      <circle cx="7" cy="7" r="6.5" fill="var(--page)" />
      <circle cx="7" cy="7" r="4" fill={hollow ? "var(--page)" : color} stroke={color} strokeWidth="2" />
    </svg>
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
  scale = "linear",
}: {
  rows: RangeRow[];
  lowLabel: string;
  highLabel: string;
  format: (value: number) => string;
  tickFormat?: (value: number) => string;
  labelWidth?: number;
  scale?: "linear" | "log";
}) {
  const tip = useTip();
  const { ticks, at } = rangeAxis(rows, scale);
  const x = (value: number) => `${at(value) * 100}%`;
  // The label column gives way on a narrow screen (at most 38% of the chart), so the plot keeps room for its marks.
  const frame = { "--range-label": `min(${labelWidth}px, 38%)` } as CSSProperties;
  return (
    <div style={frame}>
      <div className="relative" style={{ marginLeft: "calc(var(--range-label) + 12px)", marginRight: 76 }}>
        {ticks.map((t) => (
          <div key={t} className="absolute top-0 bottom-0 border-l border-grid" style={{ left: x(t), height: rows.length * 32 }} />
        ))}
      </div>
      <div>
        {rows.map((row) => (
          <div
            key={row.key}
            className="relative grid h-8 items-center gap-3 rounded-md hover:bg-subtle focus:bg-subtle"
            style={{ gridTemplateColumns: "var(--range-label) minmax(0,1fr) 64px" }}
            {...hoverProps(tip, {
              value: `${format(row.low)} to ${format(row.high)}`,
              label: row.label,
              extra: [`${lowLabel} ${format(row.low)}`, `${highLabel} ${format(row.high)}`],
            })}
          >
            <span className="truncate pl-1 text-meta text-ink" title={row.label}>
              {row.label}
            </span>
            <div className="relative h-full">
              <div
                className="absolute top-1/2 h-[2px] -translate-y-1/2 bg-axis"
                style={{ left: x(row.low), width: `calc(${x(row.high)} - ${x(row.low)})` }}
              />
              <Marker left={x(row.low)} color="var(--p50)" hollow />
              <Marker left={x(row.high)} color="var(--p95)" />
            </div>
            <span className="pr-1 text-right text-meta text-ink">{format(row.high)}</span>
          </div>
        ))}
      </div>
      <div className="relative mt-1 h-4 text-xs text-ink-2" style={{ marginLeft: "calc(var(--range-label) + 12px)", marginRight: 76 }}>
        <TickLabels ticks={ticks} at={at} format={tickFormat} />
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
        // Spans exactly the tracks: 4px row padding + the 48px value column + the 12px gap on the right.
        <div className="pointer-events-none absolute inset-y-0" style={{ left: labelWidth + 12, right: 64 }}>
          <div
            className="absolute top-5 bottom-0 border-l-[1.5px] border-dashed border-ink-2"
            style={{ left: `${(gate.value / max) * 100}%` }}
          />
          <span
            className="absolute top-0 -translate-x-1/2 whitespace-nowrap text-xs leading-4 text-ink-2"
            style={{ left: `${(gate.value / max) * 100}%` }}
          >
            {gate.label}
          </span>
        </div>
      )}
      <div className={`space-y-1 ${gate ? "pt-6" : ""}`}>
        {rows.map((row) => (
          <div
            key={row.key}
            className="grid items-center gap-3 rounded-md px-1 py-1.5 hover:bg-subtle focus:bg-subtle"
            style={{ gridTemplateColumns: `${labelWidth - 4}px minmax(0,1fr) 48px` }}
            {...hoverProps(tip, { value: row.display, label: row.label, extra: row.extra })}
          >
            <span className="truncate text-meta text-ink" title={row.label}>
              {row.label}
            </span>
            <div className="h-2 overflow-hidden rounded-full" style={{ background: "var(--meter-track)" }}>
              <div
                className="h-full rounded-full"
                style={{ width: `${Math.max(0, Math.min(1, row.value / max)) * 100}%`, background: "var(--mark-strong)" }}
              />
            </div>
            <span className="text-right text-meta text-ink">{row.display}</span>
          </div>
        ))}
      </div>
    </div>
  );
}

// ---- 100% stacked bars (a whole per row, split into a few ordered parts) ---------------------------------------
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
            <span className="truncate text-meta text-ink" title={row.label}>
              {row.label}
            </span>
            {/* Each segment is a 24px hover and focus target around its 14px mark; the baseline stays at mark height. */}
            <div className="relative flex h-6 gap-[2px] pl-px">
              <span aria-hidden="true" className="absolute left-0 top-[5px] h-3.5 border-l border-axis" />
              {present.map((s, index) => {
                const value = row.parts[s.key] ?? 0;
                const share = value / sum;
                return (
                  <div
                    key={s.key}
                    className="group/segment flex h-full items-center rounded-sm"
                    style={{ width: `${share * 100}%` }}
                    {...hoverProps(tip, { value: `${value} (${(share * 100).toFixed(1)}%)`, label: `${row.label}, ${s.label}` })}
                  >
                    <div
                      className={`h-3.5 w-full group-hover/segment:opacity-80 ${index === present.length - 1 ? "rounded-r-[4px]" : ""}`}
                      style={{ background: s.color }}
                    />
                  </div>
                );
              })}
            </div>
            <span className="text-right text-meta text-ink">{row.total}</span>
          </div>
        );
      })}
    </div>
  );
}

// ---- heatmap / confusion matrix (sequential gray, light -> dark) ---------------------------------------------
export function Heatmap({
  rowLabels,
  colLabels,
  values,
  rowTitle,
  colTitle,
  format = (v: number) => String(v),
  max,
  rowLabelWidth = 88,
}: {
  rowLabels: string[];
  colLabels: string[];
  /** null marks a cell with no data (e.g. a category an arm never ran): it is labelled, never drawn as 0. */
  values: (number | null)[][];
  rowTitle: string;
  colTitle: string;
  format?: (value: number) => string;
  max?: number;
  rowLabelWidth?: number;
}) {
  const tip = useTip();
  const top = max ?? Math.max(0, ...values.flat().filter((v): v is number => v !== null));
  // Six steps, 100 to 600: the darkest ramp step (700) would turn a row of 100% cells into a black wall.
  const step = (v: number) => (top <= 0 ? 100 : 100 + Math.round((Math.max(0, v) / top) * 5) * 100);
  return (
    <div className="relative overflow-x-auto">
      <div className="mb-1 text-xs text-ink-2" style={{ marginLeft: rowLabelWidth + 4 }}>
        {colTitle} &rarr;
      </div>
      <div className="inline-grid gap-[2px]" style={{ gridTemplateColumns: `${rowLabelWidth}px repeat(${colLabels.length}, minmax(44px, 1fr))` }}>
        <div className="flex items-end pb-1 text-xs text-ink-2">{rowTitle} &darr;</div>
        {colLabels.map((label) => (
          <div key={label} className="px-1 pb-1 text-center text-xs text-ink-2">
            {label}
          </div>
        ))}
        {rowLabels.map((rowLabel, r) => (
          <div key={rowLabel} className="contents">
            <div className="flex items-center pr-2 text-xs text-ink-2">{rowLabel}</div>
            {colLabels.map((colLabel, c) => {
              const value = values[r]?.[c] ?? null;
              if (value === null) {
                return (
                  <div
                    key={colLabel}
                    className="flex h-10 items-center justify-center rounded-[4px] border border-dashed border-line-strong text-xs text-ink-2 hover:outline-2 hover:outline-ink focus:outline-2 focus:outline-ink"
                    {...hoverProps(tip, { value: "not run", label: `${rowTitle} ${rowLabel}, ${colTitle} ${colLabel}` })}
                  >
                    not run
                  </div>
                );
              }
              const s = step(value);
              return (
                <div
                  key={colLabel}
                  className="flex h-10 items-center justify-center rounded-[4px] text-xs font-semibold hover:outline-2 hover:outline-ink focus:outline-2 focus:outline-ink"
                  style={{ background: `var(--seq-${s})`, color: `var(--seq-label-${s})` }}
                  {...hoverProps(tip, { value: format(value), label: `${rowTitle} ${rowLabel}, ${colTitle} ${colLabel}` })}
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
