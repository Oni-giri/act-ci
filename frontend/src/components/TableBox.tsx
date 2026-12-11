// The one pattern for every data table (Runs, Repositories, API tokens, GitHub, Schedules,
// Limits, Activity log, Impact). See pages/table.css for how it lays out at each width.

import { useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { cx } from "../omakase";
import "../pages/table.css";

/**
 * A table that fits its box at every width, inside a named region. In its cells:
 * - `act-c-fill` on the column that takes the room left (usually the name): cut its text with
 *   `act-clip` and a `title` holding the whole of it;
 * - `act-c-act` on the row actions' column (the last), which shows whole, never under anything;
 * - `act-c-opt` on less important columns, which go when the box is under 940 px; what they
 *   hold then shows in the row instead, in an `act-alt` line (usually under the name), so
 *   nothing is lost;
 * - `data-label` on every other cell: its name on a phone, where each row is a card of
 *   "label value" lines, nothing cut (`act-clip` text wraps there).
 * In the rare case the box must scroll sideways, it takes the focus too, so keyboard users can
 * scroll it; otherwise it's no extra stop on the way to the rows.
 */
export function TableBox({ label, className, children }: { label: string; className?: string; children: ReactNode }) {
  const box = useRef<HTMLDivElement>(null);
  const scrolls = useScrolls(box);
  return (
    <div ref={box} className="act-tw" role="region" aria-label={label} tabIndex={scrolls ? 0 : undefined}>
      <table className={cx("om-table", className)}>{children}</table>
    </div>
  );
}

/** Whether the box is narrower than its table, as the box or the table change size. */
function useScrolls(box: RefObject<HTMLDivElement | null>): boolean {
  const [scrolls, setScrolls] = useState(false);
  useLayoutEffect(() => {
    const el = box.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const check = () => setScrolls(el.scrollWidth > el.clientWidth + 1);
    const observer = new ResizeObserver(check);
    observer.observe(el);
    if (el.firstElementChild) observer.observe(el.firstElementChild);
    check();
    return () => observer.disconnect();
  }, [box]);
  return scrolls;
}
