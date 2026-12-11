// "Find in log" for long logs (LogView renders only the lines in view, so the browser's own find
// can't see the rest): the lines holding a term, ignoring case and escape codes, searched a slice
// at a time so a 700,000-line Plain output never blocks the page.

import { useEffect, useState } from "react";
import { stripAnsi } from "./ansi";

/** How long one slice of a search may run before it lets the page respond. */
const SLICE_MS = 8;
/** Waits this long after the last keystroke (or log update) before searching. */
export const FIND_DELAY_MS = 150;

function escape(term: string): string {
  return term.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/** Matches the term anywhere, ignoring case; null for an empty term. */
export function findPattern(term: string): RegExp | null {
  return term === "" ? null : new RegExp(escape(term), "i");
}

/** A line cut into the term's matches and the text between, for highlighting (as text, never HTML). */
export function markPieces(line: string, term: string): { text: string; hit: boolean }[] {
  if (term === "") return [{ text: line, hit: false }];
  const re = new RegExp(escape(term), "gi");
  const out: { text: string; hit: boolean }[] = [];
  let at = 0;
  for (let m = re.exec(line); m !== null; m = re.exec(line)) {
    if (m.index > at) out.push({ text: line.slice(at, m.index), hit: false });
    out.push({ text: m[0], hit: true });
    at = m.index + m[0].length;
  }
  if (at < line.length || out.length === 0) out.push({ text: line.slice(at), hit: false });
  return out;
}

/** The lines (of the first `count`) that hold the term, in order. */
export function findLines(lines: readonly string[], count: number, term: string): number[] {
  const re = findPattern(term);
  const out: number[] = [];
  if (!re) return out;
  for (let i = 0; i < count; i++) if (re.test(stripAnsi(lines[i]!))) out.push(i);
  return out;
}

/** The position of the first match at or after `line`, or -1. */
export function firstAtOrAfter(matches: readonly number[], line: number): number {
  let lo = 0;
  let hi = matches.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (matches[mid]! < line) lo = mid + 1;
    else hi = mid;
  }
  return lo < matches.length ? lo : -1;
}

/** The next match after the line `current` (or the previous one, `back`), wrapping around. */
export function stepMatch(matches: readonly number[], current: number, back: boolean): number {
  if (matches.length === 0) return -1;
  if (back) {
    const at = firstAtOrAfter(matches, current);
    const before = (at === -1 ? matches.length : at) - 1;
    return matches[before >= 0 ? before : matches.length - 1]!;
  }
  const after = firstAtOrAfter(matches, current + 1);
  return matches[after === -1 ? 0 : after]!;
}

export interface FindResult {
  /** The term these matches are for. */
  term: string;
  /** Lines holding it, or null while searching. */
  matches: number[] | null;
}

/**
 * The lines holding `term`, searched FIND_DELAY_MS after it (or the log) last changed, in slices
 * of at most SLICE_MS. A new term or log stops the search under way.
 */
export function useLogFind(lines: readonly string[], count: number, term: string): FindResult {
  const [result, setResult] = useState<FindResult>({ term: "", matches: [] });
  useEffect(() => {
    const re = findPattern(term);
    if (!re) {
      setResult((r) => (r.term === "" && r.matches?.length === 0 ? r : { term: "", matches: [] }));
      return;
    }
    let timer: ReturnType<typeof setTimeout> | undefined;
    let cancelled = false;
    const out: number[] = [];
    let i = 0;
    const slice = () => {
      if (cancelled) return;
      const until = performance.now() + SLICE_MS;
      while (i < count) {
        const end = Math.min(count, i + 2_000);
        // stripAnsi returns a line without escape codes as it is.
        for (; i < end; i++) if (re.test(stripAnsi(lines[i]!))) out.push(i);
        if (performance.now() >= until) break;
      }
      if (i < count) {
        timer = setTimeout(slice, 0);
        return;
      }
      setResult({ term, matches: out });
    };
    // A new term shows "Searching…" at once; a log update keeps the old matches meanwhile.
    setResult((r) => (r.term === term ? r : { term, matches: null }));
    timer = setTimeout(slice, FIND_DELAY_MS);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [lines, count, term]);
  return result;
}
