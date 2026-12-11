// How runs, steps, sizes and times read on the Runs and Run details pages.

import type { Status } from "../omakase";

/** The statuses runs and steps have, plus anything else the server may send. */
export type AnyStatus = string;

const GLYPHS: Record<string, [Status, string]> = {
  queued: ["spec", "Queued"],
  running: ["progress", "Running"],
  passed: ["done", "Passed"],
  failed: ["returned", "Failed"],
  timed_out: ["review", "Timed out"],
  cancelled: ["open", "Cancelled"],
  skipped: ["open", "Skipped"],
};

/** "timed_out" -> "Timed out". */
export function statusLabel(status: AnyStatus): string {
  const known = GLYPHS[status];
  if (known) return known[1];
  const text = String(status ?? "").replace(/_/g, " ");
  return text.charAt(0).toUpperCase() + text.slice(1).toLowerCase();
}

/** Omakase's glyph for a run or step status. */
export function statusGlyph(status: AnyStatus): Status {
  return GLYPHS[status]?.[0] ?? "open";
}

export const ACTIVE_STATUSES: readonly string[] = ["queued", "running"];

export function isActive(status: AnyStatus): boolean {
  return ACTIVE_STATUSES.includes(status);
}

/** Bytes: "512 B", "1.5 KB", "2.0 MB". */
export function formatBytes(n: number | null | undefined): string {
  let size = Number(n ?? 0);
  const units = ["B", "KB", "MB", "GB"] as const;
  for (const unit of units) {
    if (size < 1024 || unit === "GB") return unit === "B" ? `${size.toFixed(0)} B` : `${size.toFixed(1)} ${unit}`;
    size /= 1024;
  }
  return `${size.toFixed(1)} GB`;
}

/** A step's duration: "4.2 s", "38 s", "3 m 05 s", "1 h 02 m". */
export function formatStepDuration(seconds: number | null | undefined): string {
  if (seconds == null) return "";
  const secs = Math.max(0, Number(seconds));
  if (secs < 9.95) return `${secs.toFixed(1)} s`;
  if (secs < 59.5) return `${secs.toFixed(0)} s`;
  const whole = Math.round(secs);
  const pad = (n: number) => String(n).padStart(2, "0");
  if (whole < 3600) return `${Math.floor(whole / 60)} m ${pad(whole % 60)} s`;
  return `${Math.floor(whole / 3600)} h ${pad(Math.floor((whole % 3600) / 60))} m`;
}

/** Seconds with one decimal, as the pages' `"%.1f s"|format(...)`, or a dash. */
export function formatSeconds(seconds: number | null | undefined, empty = "—"): string {
  return seconds == null ? empty : `${seconds.toFixed(1)} s`;
}

/** "%.1f%%" */
export function formatPercent(value: number | null | undefined, empty = "—"): string {
  return value == null ? empty : `${Number(value).toFixed(1)}%`;
}

/** CPU counts with two significant digits, like the page's "%.2g": 2 -> "2", 1.5 -> "1.5", 0.25 -> "0.25". */
export function formatCpus(cpus: number): string {
  return Number(Number(cpus).toPrecision(2)).toString();
}

/** Who started a run, as the pages show it. */
export function triggeredBy(value: string | null | undefined): string {
  return (value || "admin-ui").toLowerCase();
}

/** Percent widths of a passed/failed ratio bar, rounded down. */
export function ratioWidths(passed: number, failed: number, total: number): { pass: number; fail: number } {
  if (total <= 0) return { pass: 0, fail: 0 };
  return { pass: Math.floor((passed * 100) / total), fail: Math.floor((failed * 100) / total) };
}

export function plural(n: number, one: string, many: string): string {
  return n === 1 ? one : many;
}

let counts: Intl.NumberFormat | null = null;

/** A count in the reader's own locale: "17,523", "17.523", "17 523". */
export function formatCount(n: number): string {
  counts ??= new Intl.NumberFormat();
  return counts.format(n);
}

/**
 * How long a run has run so far, at `now` (ms): its duration once it has one, else, while it
 * runs, the time since it started ("38 s", "3 m 05 s"); null when there's nothing to show.
 */
export function runElapsed(
  run: { status: string; started_at?: string | null; duration_seconds?: number | null },
  now: number,
): { text: string; live: boolean } | null {
  if (run.duration_seconds != null) return { text: formatSeconds(run.duration_seconds), live: false };
  if (run.status !== "running" || !run.started_at) return null;
  const started = Date.parse(run.started_at);
  if (Number.isNaN(started)) return null;
  // Whole seconds: it changes once a second.
  const whole = Math.max(0, Math.floor((now - started) / 1000));
  return { text: whole < 60 ? `${whole} s` : formatStepDuration(whole), live: true };
}
