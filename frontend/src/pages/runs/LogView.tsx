// A log, as text (never HTML). Short logs are one <pre> whose new text is added as new text
// nodes, so a selection in what was there stays selected while output arrives. Long logs render
// only the lines in view (rule 1: opening a 2 MiB step stays smooth), in their own scroll box
// that follows new output only when it was already at the bottom; Copy log copies all of it.

import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { visibleLineCount } from "../../lib/logMerge";

/** Above this many characters or lines, only the lines in view are rendered. */
export const VIRTUAL_CHARS = 100_000;
export const VIRTUAL_LINES = 2_000;
/** Must match .act-log-line's height in runs.css. */
export const LINE_PX = 18;
const OVERSCAN = 30;

export function isVirtual(chars: number, lines: number): boolean {
  return chars > VIRTUAL_CHARS || lines > VIRTUAL_LINES;
}

/**
 * Pieces to render for a text that usually grows: the same pieces plus the new end when it only
 * grew, else the whole text as one piece.
 */
export function growPieces(prev: { text: string; pieces: readonly string[] }, text: string): readonly string[] {
  if (text === prev.text) return prev.pieces;
  if (prev.text !== "" && text.length > prev.text.length && text.startsWith(prev.text)) {
    return [...prev.pieces, text.slice(prev.text.length)];
  }
  return text === "" ? [] : [text];
}

/** The rows in view, with some extra above and below. */
export function visibleRange(scrollTop: number, height: number, count: number): { start: number; end: number } {
  const first = Math.floor(Math.max(0, scrollTop) / LINE_PX);
  const shown = Math.ceil(Math.max(height, LINE_PX) / LINE_PX);
  const start = Math.max(0, first - OVERSCAN);
  const end = Math.min(count, first + shown + OVERSCAN);
  return { start, end };
}

export interface LogViewProps {
  /** Lines of the text (the last one unfinished, possibly ""). */
  lines: readonly string[];
  /** The whole text, built only when needed (short logs, Copy). */
  text: () => string;
  chars: number;
  /** What the log is, for screen readers ("Log of Build / Test"). */
  label: string;
  /** Start at the end (a running step), and keep following new output while at the bottom. */
  follow?: boolean;
  empty?: string;
}

export function LogView({ lines, text, chars, label, follow = false, empty = "(no output)" }: LogViewProps) {
  if (chars === 0) {
    return <pre className="om-log-pre act-log-pre">{empty}</pre>;
  }
  if (!isVirtual(chars, lines.length)) return <ShortLog text={text()} />;
  return <LongLog lines={lines} text={text} label={label} follow={follow} />;
}

function ShortLog({ text }: { text: string }) {
  // Refs, not state: what was rendered last decides whether this render only adds a piece.
  const last = useRef<{ text: string; pieces: readonly string[]; generation: number }>({ text: "", pieces: [], generation: 0 });
  const prev = last.current;
  const pieces = growPieces(prev, text);
  const grew = pieces === prev.pieces || (pieces.length === prev.pieces.length + 1 && pieces[0] === prev.pieces[0]);
  const generation = grew ? prev.generation : prev.generation + 1;
  last.current = { text, pieces, generation };
  // Growth only adds text nodes; a reset (the text replaced) renders new ones.
  return (
    <pre className="om-log-pre act-log-pre" key={generation}>
      {pieces.map((piece, i) => (
        <span key={i}>{piece}</span>
      ))}
    </pre>
  );
}

function LongLog({ lines, text, label, follow }: { lines: readonly string[]; text: () => string; label: string; follow: boolean }) {
  const box = useRef<HTMLDivElement>(null);
  const atBottom = useRef(follow);
  const [view, setView] = useState({ top: 0, height: 480 });
  const [copied, setCopied] = useState<"" | "done" | "failed">("");
  const count = visibleLineCount(lines);
  const frame = useRef(0);

  const measure = useCallback(() => {
    const el = box.current;
    if (!el) return;
    atBottom.current = el.scrollTop + el.clientHeight >= el.scrollHeight - LINE_PX * 2;
    setView((v) => (v.top === el.scrollTop && v.height === el.clientHeight ? v : { top: el.scrollTop, height: el.clientHeight }));
  }, []);

  const onScroll = useCallback(() => {
    if (frame.current) return;
    frame.current = requestAnimationFrame(() => {
      frame.current = 0;
      measure();
    });
  }, [measure]);

  useEffect(() => () => cancelAnimationFrame(frame.current), []);

  useEffect(() => {
    const el = box.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => measure());
    observer.observe(el);
    return () => observer.disconnect();
  }, [measure]);

  // New output: stay at the bottom only if the reader was there.
  useLayoutEffect(() => {
    const el = box.current;
    if (!el) return;
    if (atBottom.current) {
      el.scrollTop = el.scrollHeight;
      setView((v) => (v.top === el.scrollTop && v.height === el.clientHeight ? v : { top: el.scrollTop, height: el.clientHeight }));
    }
  }, [count]);

  const { start, end } = visibleRange(view.top, view.height, count);
  const rows: string[] = [];
  for (let i = start; i < end; i++) rows.push(lines[i]!);

  const copy = () => {
    const done = (ok: boolean) => {
      setCopied(ok ? "done" : "failed");
      setTimeout(() => setCopied(""), 2_000);
    };
    if (!navigator.clipboard) return done(false);
    navigator.clipboard.writeText(text()).then(
      () => done(true),
      () => done(false),
    );
  };

  return (
    <div className="act-log-long">
      <div className="act-log-bar">
        <span className="om-hint">
          {count.toLocaleString("en")} lines. Only the lines in view are shown; Copy log copies all of it.
        </span>
        <button type="button" className="om-btn om-btn-g om-btn-sm" onClick={copy}>
          Copy log
        </button>
        <span className="om-sr" role="status">
          {copied === "done" ? "Log copied" : copied === "failed" ? "Couldn't copy the log" : ""}
        </span>
      </div>
      <div ref={box} className="om-log-pre act-log-box" tabIndex={0} role="region" aria-label={label} onScroll={onScroll}>
        <div className="act-log-space" style={{ height: count * LINE_PX }}>
          <div className="act-log-rows" style={{ transform: `translateY(${start * LINE_PX}px)` }}>
            {rows.map((line, i) => (
              <div key={start + i} className="act-log-line">
                {line}
              </div>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}
