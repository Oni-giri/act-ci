// The one pattern for every data table (Runs, Repositories, API tokens, GitHub, Schedules,
// Limits, Activity log, Impact). See table.css for how it lays out at each width.

import type { ReactNode } from "react";
import { cx } from "../omakase";
import "./table.css";

/**
 * A table that fits its box at every width, inside a named region. In its cells:
 * - `act-c-fill` on the column that takes the room left (usually the name): cut its text with
 *   `act-clip` and a `title` holding the whole of it;
 * - `act-c-act` on the row actions' column (the last), which shows whole, never under anything;
 * - `act-c-opt` on less important columns, which go when the box is under 900 px;
 * - `data-label` on every other cell: its name on a phone, where each row is a card of
 *   "label value" lines (`act-c-wide` puts the label over the value, for fields and forms).
 * The region can take focus, so keyboard users can scroll it in the rare case it must scroll.
 */
export function TableBox({ label, className, children }: { label: string; className?: string; children: ReactNode }) {
  return (
    <div className="act-tw" role="region" aria-label={label} tabIndex={0}>
      <table className={cx("om-table", className)}>{children}</table>
    </div>
  );
}
