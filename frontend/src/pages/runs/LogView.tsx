// A log, as text (never HTML). Short logs are one <pre> whose new text is added as new text
// nodes, so a selection in what was there stays selected while output arrives. Long logs render
// only the lines in view (rule 1: opening a 2 MiB step stays smooth), in their own scroll box
// that follows new output only when it was already at the bottom; Copy log copies all of it.
// The browser's own find can't see lines out of view, so long logs have Find in log (it searches
// every line, jumps to each match and highlights it) and Open as text (the whole log as
// text/plain, for the browser's find and save).

import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type KeyboardEvent } from "react";
import { firstAtOrAfter, markPieces, stepMatch, useLogFind } from "../../lib/logFind";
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

/**
 * The tallest scroll space a long log gets. Firefox can't make a box taller than about 17.9M px
 * (about 994,000 lines); past this, scroll positions are scaled to reach every line.
 */
export const MAX_SPACE_PX = 15_000_000;

export function spaceHeight(count: number): number {
  return Math.min(count * LINE_PX, MAX_SPACE_PX);
}

/** How far the content is scrolled for a box's scrollTop: the same, unless the space is scaled. */
export function contentTop(scrollTop: number, height: number, count: number): number {
  const total = count * LINE_PX;
  const space = spaceHeight(count);
  if (total <= space || space <= height) return scrollTop;
  return (scrollTop * (total - height)) / (space - height);
}

/** The box's scrollTop that shows the content from `top` (contentTop's inverse). */
export function scrollTopFor(top: number, height: number, count: number): number {
  const total = count * LINE_PX;
  const space = spaceHeight(count);
  if (total <= space || space <= height) return top;
  return (Math.min(top, total - height) * (space - height)) / (total - height);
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
  /** The same log as text/plain (long logs offer "Open as text"). */
  textHref?: string;
}

export function LogView({ lines, text, chars, label, follow = false, empty = "(no output)", textHref }: LogViewProps) {
  if (chars === 0) {
    return <pre className="om-log-pre act-log-pre">{empty}</pre>;
  }
  if (!isVirtual(chars, lines.length)) return <ShortLog text={text()} />;
  return <LongLog lines={lines} text={text} label={label} follow={follow} textHref={textHref} />;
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

interface LongLogProps {
  lines: readonly string[];
  text: () => string;
  label: string;
  follow: boolean;
  textHref: string | undefined;
}

function LongLog({ lines, text, label, follow, textHref }: LongLogProps) {
  const box = useRef<HTMLDivElement>(null);
  const atBottom = useRef(follow);
  const [view, setView] = useState({ top: 0, height: 480 });
  const [copied, setCopied] = useState<"" | "done" | "failed">("");
  const count = visibleLineCount(lines);
  const frame = useRef(0);
  const findId = useId();
  const [term, setTerm] = useState("");
  const found = useLogFind(lines, count, term);
  const matches = found.term === term ? found.matches : null;
  /** The line of the match shown (-1: none). */
  const [current, setCurrent] = useState(-1);
  /** Bumped on each jump, so the match is scrolled into view sideways too once it's rendered. */
  const [jumped, setJumped] = useState(0);
  /**
   * What screen readers hear: the count, when the term or the match shown changes. Not when new
   * lines arrive (logs aren't live regions), though the count shown follows them.
   */
  const [announce, setAnnounce] = useState("");
  const lastFound = useRef<{ term: string; matches: number[] | null }>({ term: "", matches: [] });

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

  const jumpTo = useCallback(
    (line: number, all: readonly number[]) => {
      setCurrent(line);
      setJumped((n) => n + 1);
      setAnnounce(countText(all, line));
      const el = box.current;
      if (!el || line < 0) return;
      atBottom.current = false;
      const top = Math.max(0, line * LINE_PX - Math.max(0, el.clientHeight - LINE_PX) / 2);
      el.scrollTop = scrollTopFor(top, el.clientHeight, count);
      measure();
    },
    [measure, count],
  );

  // New matches: for a new term, go to the first at or after the top line in view; after a log
  // update, keep the match shown (or the next one) without moving.
  useEffect(() => {
    if (found.matches === null || lastFound.current.matches === found.matches) return;
    const fresh = lastFound.current.term !== found.term;
    lastFound.current = found;
    const all = found.matches;
    if (all.length === 0) {
      setCurrent(-1);
      if (fresh) setAnnounce(found.term === "" ? "" : "No matches");
      return;
    }
    if (fresh) {
      const el = box.current;
      const top = el ? Math.floor(contentTop(el.scrollTop, el.clientHeight, count) / LINE_PX) : 0;
      const at = firstAtOrAfter(all, top);
      jumpTo(all[at === -1 ? 0 : at]!, all);
    } else {
      setCurrent((line) => {
        const at = firstAtOrAfter(all, Math.max(0, line));
        return all[at === -1 ? all.length - 1 : at]!;
      });
    }
    // Only a new result: `count` changing alone doesn't move the match.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [found]);

  // A match in a long line: scroll the box sideways to it.
  useLayoutEffect(() => {
    const el = box.current;
    const mark = el?.querySelector(".act-log-now mark");
    if (!el || !mark) return;
    const boxRect = el.getBoundingClientRect();
    const rect = mark.getBoundingClientRect();
    if (rect.left < boxRect.left || rect.right > boxRect.right) el.scrollLeft += rect.left - boxRect.left - 40;
  }, [jumped, view]);

  const onFindKey = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key === "Escape" && term !== "") {
      event.preventDefault();
      setTerm("");
      return;
    }
    if (event.key !== "Enter") return;
    event.preventDefault();
    if (matches && matches.length > 0) jumpTo(stepMatch(matches, current, event.shiftKey), matches);
  };
  const step = (back: boolean) => {
    if (matches && matches.length > 0) jumpTo(stepMatch(matches, current, back), matches);
  };
  const findStatus = term === "" ? "" : matches === null ? "Searching…" : countText(matches, current);

  const top = contentTop(view.top, view.height, count);
  const { start, end } = visibleRange(top, view.height, count);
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
          {count.toLocaleString("en")} lines. Only the lines in view are shown: Find in log searches all of them.
        </span>
        {textHref ? (
          <a className="om-btn om-btn-g om-btn-sm" href={textHref} target="_blank" rel="noopener">
            Open as text
          </a>
        ) : null}
        <button type="button" className="om-btn om-btn-g om-btn-sm" onClick={copy}>
          Copy log
        </button>
        <span className="om-sr" role="status">
          {copied === "done" ? "Log copied" : copied === "failed" ? "Couldn't copy the log" : ""}
        </span>
      </div>
      <div className="act-log-find">
        <label className="om-sr" htmlFor={findId}>
          Find in log
        </label>
        <input
          id={findId}
          type="search"
          className="om-fld act-log-find-input"
          placeholder="Find in log"
          autoComplete="off"
          spellCheck={false}
          enterKeyHint="search"
          aria-describedby={`${findId}-status`}
          value={term}
          onChange={(e) => setTerm(e.target.value)}
          onKeyDown={onFindKey}
        />
        <span className="om-hint act-log-find-status" id={`${findId}-status`}>
          {findStatus}
        </span>
        <span className="om-sr" role="status">
          {announce}
        </span>
        <button type="button" className="om-btn om-btn-g om-btn-sm" disabled={!matches?.length} onClick={() => step(true)}>
          Previous
        </button>
        <button type="button" className="om-btn om-btn-g om-btn-sm" disabled={!matches?.length} onClick={() => step(false)}>
          Next
        </button>
      </div>
      <div ref={box} className="om-log-pre act-log-box" tabIndex={0} role="region" aria-label={label} onScroll={onScroll}>
        <div className="act-log-space" style={{ height: spaceHeight(count) }}>
          <div className="act-log-rows" style={{ transform: `translateY(${view.top + start * LINE_PX - top}px)` }}>
            {rows.map((line, i) => (
              <LogLine key={start + i} line={line} term={matches?.length ? term : ""} now={start + i === current} />
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}

/** "3 of 41" for the match on `line`, "– of 41" when it isn't one, or "No matches". */
function countText(matches: readonly number[], line: number): string {
  if (matches.length === 0) return "No matches";
  const at = line >= 0 ? firstAtOrAfter(matches, line) : -1;
  const position = at >= 0 && matches[at] === line ? (at + 1).toLocaleString("en") : "–";
  return `${position} of ${matches.length.toLocaleString("en")}`;
}

/** One rendered line of a long log, with the find term's matches marked (text, never HTML). */
function LogLine({ line, term, now }: { line: string; term: string; now: boolean }) {
  const pieces = term === "" ? null : markPieces(line, term);
  const hit = pieces !== null && pieces.some((p) => p.hit);
  return (
    <div className={now && hit ? "act-log-line act-log-now" : "act-log-line"}>
      {hit ? pieces.map((p, i) => (p.hit ? <mark key={i} className="act-log-mark">{p.text}</mark> : p.text)) : line}
    </div>
  );
}
