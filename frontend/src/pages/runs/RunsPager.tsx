// Below the runs list: which runs it shows ("Showing 101–200 of 1,234 runs"), with Newer and
// Older, so every run the tab counts can be reached. Like the Activity log's pager.

import { useEffect, useRef } from "react";
import { AppLink } from "../../lib/links";
import { formatCount, plural } from "../../lib/runFormat";
import { runsHref, type RunsList } from "../../lib/runs";

/**
 * From the page the server answered (its runs, data.offset, data.limit), never the address alone:
 * while the next page loads, the last one is still shown. Focus stays in the pager when the link
 * that was used goes (first or last page), and the new range is announced.
 */
export function RunsPager({ data, loading }: { data: RunsList; loading: boolean }) {
  const { offset, limit, total } = data;
  const shown = data.runs.length;
  const first = offset + 1;
  const last = offset + shown;
  const repo = data.selected_repo;
  const status = data.selected_status;
  // Within a page of the top, Newer is the first page, so it lines up with the newest run.
  const top = data.runs[0];
  const newer = offset <= 0 ? null : !top || offset <= limit ? runsHref(repo, status) : runsHref(repo, status, { after: top.id });
  const bottom = data.runs[shown - 1];
  const older = bottom && last < total ? runsHref(repo, status, { before: bottom.id }) : null;
  const note = useRef<HTMLSpanElement>(null);
  const used = useRef(false);
  useEffect(() => {
    if (!used.current || loading) return;
    used.current = false;
    const focused = document.activeElement;
    if (!focused || focused === document.body || !focused.isConnected) note.current?.focus();
  }, [newer, older, loading]);
  if (!newer && !older) return null;
  return (
    <nav className="act-runs-pager" aria-label="Runs pages" onClick={() => (used.current = true)}>
      <span className="om-hint act-runs-pager-note" role="status" tabIndex={-1} ref={note}>
        {loading
          ? "Loading…"
          : shown > 0
            ? `Showing ${formatCount(first)}–${formatCount(last)} of ${formatCount(total)} ${plural(total, "run", "runs")}`
            : `Nothing this far back: ${formatCount(total)} ${plural(total, "run matches", "runs match")}`}
      </span>
      <span className="act-runs-pager-links">
        {newer ? (
          <AppLink className="om-btn om-btn-g om-btn-sm" href={newer}>
            Newer
          </AppLink>
        ) : null}
        {older ? (
          <AppLink className="om-btn om-btn-g om-btn-sm" href={older}>
            Older
          </AppLink>
        ) : null}
      </span>
    </nav>
  );
}
