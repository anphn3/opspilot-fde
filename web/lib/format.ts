const integer = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });
const compactFormat = new Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 });

export function num(value: number): string {
  return integer.format(value);
}

export function compact(value: number): string {
  return Math.abs(value) < 10_000 ? integer.format(value) : compactFormat.format(value);
}

/** Under $1 shows three significant digits, so per-run costs of different size compare at the same precision. */
export function usd(value: number): string {
  if (value === 0) return "$0";
  if (Math.abs(value) < 1) return `$${value.toPrecision(3)}`;
  return `$${value.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

export function ms(value: number): string {
  if (value < 1000) return `${Math.round(value)} ms`;
  return `${(value / 1000).toFixed(value < 10_000 ? 2 : 1)} s`;
}

/** Millisecond-scale timings (retrieval): one decimal under 100 ms, so 3.8 ms and 4.1 ms stay apart. */
export function msFine(value: number): string {
  if (value < 100) return `${value.toFixed(1)} ms`;
  return ms(value);
}

/** Exact test p-values: four decimals, floored at the precision shown. */
export function pValue(value: number): string {
  return value < 0.0001 ? "< 0.0001" : value.toFixed(4);
}

/** Axis ticks are round numbers: "0", "500 ms", "2.5 s", "15 s". */
export function msTick(value: number): string {
  if (value === 0) return "0";
  if (value < 1000) return `${Math.round(value)} ms`;
  return `${Number((value / 1000).toFixed(2))} s`;
}

export function pct(value: number, digits = 1): string {
  return `${(value * 100).toFixed(digits)}%`;
}

export function fixed(value: number, digits = 3): string {
  return value.toFixed(digits);
}

export function dateTime(iso: string): string {
  const date = new Date(iso);
  return date.toLocaleString("en-US", {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

export function relativeTime(iso: string, now: number = Date.now()): string {
  const seconds = Math.round((now - new Date(iso).getTime()) / 1000);
  if (seconds < 5) return "just now";
  if (seconds < 60) return `${seconds}s ago`;
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 48) return `${hours} h ago`;
  return `${Math.round(hours / 24)} d ago`;
}

// Identifiers such as "hr_director" or "knowledge_qa" read better with their acronyms in capitals.
const ACRONYMS = new Set(["ap", "api", "ehr", "erp", "hitl", "hr", "id", "it", "itsm", "llm", "phi", "pii", "po", "qa", "rbac", "sla", "sre", "vp"]);

/** "hr_director" -> "HR director": for use inside a sentence. */
export function phrase(value: string): string {
  return value
    .replace(/[_-]+/g, " ")
    .trim()
    .split(/\s+/)
    .map((word) => (ACRONYMS.has(word.toLowerCase()) ? word.toUpperCase() : word))
    .join(" ");
}

/** "knowledge_qa" -> "Knowledge QA": for labels. */
export function humanize(value: string): string {
  const spaced = phrase(value);
  return spaced.charAt(0).toUpperCase() + spaced.slice(1);
}

export function pretty(value: unknown): string {
  return JSON.stringify(value, null, 2);
}
