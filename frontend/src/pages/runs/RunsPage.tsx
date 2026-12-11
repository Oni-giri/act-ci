// Runs (ACT-47): tabs, filters, columns, actions and messages.

import { useLayoutEffect, useRef, useState, type MouseEvent, type RefObject } from "react";
import { useSearchParams } from "react-router";
import { ActionButton, useFocusAfterRemoval } from "../../components/ActionButton";
import { PageError, RefreshNote } from "../../components/PageError";
import { PageLoading } from "../../components/Loading";
import { TableBox } from "../../components/TableBox";
import { UtcTime } from "../../components/UtcTime";
import { useRefreshError } from "../../lib/data";
import { AppLink } from "../../lib/links";
import { useGo } from "../../lib/nav";
import { usePageTitle } from "../../lib/page";
import { plural, ratioWidths, statusGlyph, statusLabel, triggeredBy, isActive } from "../../lib/runFormat";
import { runHref, runsHref, runsCursor, useCancelRun, useRuns, useSetDrain, type Run, type RunsList } from "../../lib/runs";
import { openSearch } from "../../lib/search";
import { dialogOpen, isTypingTarget } from "../../lib/shortcuts";
import { cx, IconIssues, IconSearch, Kbd, Select, StatusTabs, type Status, type TabItem } from "../../omakase";
import { toastHandlers } from "./actionMessage";
import { ClearLogsDialog } from "./ClearLogsDialog";
import { RunDuration } from "./RunDuration";
import { RunsPager } from "./RunsPager";
import { TriggerDialog } from "./TriggerDialog";
import "./runs.css";

type TabKey = "" | "attention" | "running" | "queued" | "passed" | "failed" | "timed_out" | "cancelled";

const STATUS_TABS: { key: Exclude<TabKey, "" | "attention">; label: string; glyph: Status }[] = [
  { key: "running", label: "Running", glyph: "progress" },
  { key: "queued", label: "Queued", glyph: "spec" },
  { key: "passed", label: "Passed", glyph: "done" },
  { key: "failed", label: "Failed", glyph: "returned" },
  { key: "timed_out", label: "Timed out", glyph: "review" },
  { key: "cancelled", label: "Cancelled", glyph: "open" },
];

const STATUS_OPTIONS: { value: string; label: string }[] = [
  { value: "", label: "All statuses" },
  { value: "attention", label: "Needs you" },
  ...["queued", "running", "passed", "failed", "cancelled", "timed_out"].map((s) => ({ value: s, label: statusLabel(s) })),
];

export function Component() {
  usePageTitle("Workflow runs");
  const [params] = useSearchParams();
  const repo = params.get("repo")?.trim() ?? "";
  const status = params.get("status")?.trim() ?? "";
  const runs = useRuns(repo, status, runsCursor(params));
  const refreshError = useRefreshError(runs);
  const [triggerOpen, setTriggerOpen] = useState(false);
  const [clearOpen, setClearOpen] = useState(false);
  const data = runs.data;
  const hasRepos = (data?.repos.length ?? 0) > 0;

  // "r" opens Run workflow: not while typing or in a dialog. From the paint that shows the page on.
  useLayoutEffect(() => {
    if (!hasRepos) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "r" || event.metaKey || event.ctrlKey || event.altKey || event.defaultPrevented) return;
      if (isTypingTarget(event.target) || dialogOpen()) return;
      event.preventDefault();
      setTriggerOpen(true);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [hasRepos]);

  return (
    <>
      <header className="om-page-h act-runs-head">
        <h1 className="om-page-t" id={RUNS_TITLE} tabIndex={-1}>
          Workflow runs
        </h1>
        <div className="act-grow" />
        <button type="button" className="om-btn om-btn-g act-search-btn" onClick={openSearch} aria-keyshortcuts="/ Control+K Meta+K">
          <IconSearch size={15} />
          Search or jump to page…
          <Kbd>⌘K</Kbd>
        </button>
        <button type="button" className="om-btn om-btn-g" onClick={() => setClearOpen(true)}>
          Clear old logs
        </button>
        {data && !data.queue.draining ? <DrainButton /> : null}
        {data ? (
          hasRepos ? (
            <button type="button" className="om-btn om-btn-p" onClick={() => setTriggerOpen(true)} aria-keyshortcuts="r">
              Run workflow
            </button>
          ) : (
            <AppLink href="/repos" className="om-btn om-btn-p">
              Add repository
            </AppLink>
          )
        ) : null}
      </header>

      {data?.queue.draining ? <DrainCard queue={data.queue} /> : null}
      <RefreshNote error={refreshError} />

      {data ? (
        <RunsCard data={data} repo={repo} status={status} loading={runs.isPlaceholderData} />
      ) : runs.isError ? (
        <PageError error={runs.error} onRetry={() => void runs.refetch()} retrying={runs.isFetching} />
      ) : (
        <PageLoading lines={6} />
      )}

      {data && hasRepos ? (
        <TriggerDialog open={triggerOpen} onClose={() => setTriggerOpen(false)} repos={data.repos} selectedRepo={data.selected_repo} />
      ) : null}
      <ClearLogsDialog open={clearOpen} onClose={() => setClearOpen(false)} />
    </>
  );
}

/** The page's heading: where the focus goes when the button that had it goes. */
const RUNS_TITLE = "runs-title";
const DRAIN_TITLE = "drain-title";

function DrainButton() {
  const drain = useSetDrain();
  const button = useRef<HTMLButtonElement>(null);
  // Drain mode on: this button goes and the Draining card comes, its heading takes the focus.
  useFocusAfterRemoval(button, DRAIN_TITLE);
  return (
    <ActionButton
      ref={button}
      off={drain.pending}
      title="Stop starting new runs so Act-CI can restart without failing any"
      onClick={() =>
        void drain.run(
          true,
          toastHandlers("Turning on drain mode…", () => "Drain mode on: no new runs start, active runs finish", "Couldn't turn on drain mode."),
        )
      }
    >
      {drain.pending ? "Draining…" : "Drain"}
    </ActionButton>
  );
}

function DrainCard({ queue }: { queue: RunsList["queue"] }) {
  const drain = useSetDrain();
  const button = useRef<HTMLButtonElement>(null);
  useFocusAfterRemoval(button, RUNS_TITLE);
  return (
    <section className="om-card" aria-label="Drain mode">
      <div className="om-card-h">
        <h2 className="om-card-t" id={DRAIN_TITLE} tabIndex={-1}>
          Draining
        </h2>
        {queue.safe_to_restart ? (
          <span className="om-st om-st-ok">Safe to restart</span>
        ) : (
          <span className="om-st om-st-prog">
            {queue.active_runs} active {plural(queue.active_runs, "run", "runs")}
          </span>
        )}
      </div>
      <div className="om-card-b act-drain-b">
        <p className="act-drain-p" role="status">
          {queue.safe_to_restart
            ? "No runs are active, so you can restart Act-CI now without failing any. "
            : "No new runs start. Wait for active runs to finish before you restart; this page checks again every few seconds. "}
          {queue.queued_runs} queued {plural(queue.queued_runs, "run waits", "runs wait")} and will start after the restart, or when you stop draining.
        </p>
        <ActionButton
          ref={button}
          off={drain.pending}
          onClick={() =>
            void drain.run(false, toastHandlers("Turning off drain mode…", () => "Drain mode off: queued runs start again", "Couldn't turn off drain mode."))
          }
        >
          {drain.pending ? "Stopping…" : "Stop draining"}
        </ActionButton>
      </div>
    </section>
  );
}

function RunsCard({ data, repo, status, loading }: { data: RunsList; repo: string; status: string; loading: boolean }) {
  const go = useGo();
  // While another filter's list loads, the page shows the last list (dimmed), but the filters,
  // tabs and labels already follow the URL, cleaned as the server cleans them.
  const selectedRepo = loading ? repo : data.selected_repo;
  const selectedStatus: TabKey = loading
    ? ((STATUS_OPTIONS.some((o) => o.value === status) ? status : "") as TabKey)
    : data.selected_status;
  const tab = (key: TabKey) => runsHref(selectedRepo, key);
  const items: TabItem<TabKey>[] = [
    { key: "", label: "All", count: data.tab_total, href: tab("") },
    {
      key: "attention",
      label: "Needs you",
      count: data.attention_has_failed ? data.attention_count : 0,
      icon: data.attention_has_failed ? <span className="om-pri om-pri-urgent" aria-hidden="true" /> : <IconIssues size={14} />,
      href: tab("attention"),
    },
    ...STATUS_TABS.map((t) => ({ key: t.key, label: t.label, status: t.glyph, count: data.tab_counts[t.key], href: tab(t.key) })),
  ];
  const pendingRepo = repo;
  const pendingStatus = status;
  const stoppable = data.runs.some((run) => isActive(run.status));

  return (
    <section className="om-card act-runs-card" aria-label="Runs list" aria-busy={loading}>
      <StatusTabs items={items} value={selectedStatus} label="Filter runs by status" />
      <div className="act-filters">
        <label htmlFor="filter-repo" className="om-sr">
          Filter by repository
        </label>
        <Select
          id="filter-repo"
          className="act-filter-sel"
          wrapperClassName="act-filter-repo"
          value={data.repos.includes(pendingRepo) ? pendingRepo : ""}
          onChange={(e) => go(runsHref(e.target.value, pendingStatus))}
        >
          <option value="">All repositories</option>
          {data.repos.map((name) => (
            <option key={name} value={name}>
              {name}
            </option>
          ))}
        </Select>
        <label htmlFor="filter-status" className="om-sr">
          Filter by status
        </label>
        <Select
          id="filter-status"
          className="act-filter-sel"
          wrapperClassName="act-filter-status"
          value={STATUS_OPTIONS.some((o) => o.value === pendingStatus) ? pendingStatus : ""}
          onChange={(e) => go(runsHref(pendingRepo, e.target.value))}
        >
          {STATUS_OPTIONS.map((o) => (
            <option key={o.value} value={o.value}>
              {o.label}
            </option>
          ))}
        </Select>
        {selectedRepo ? (
          <span className="om-cond">
            <span className="om-cond-k">Repository</span>
            <span className="om-cond-op">is</span>
            <span className="act-cond-v">
              <span className="act-clip" title={selectedRepo}>
                {selectedRepo}
              </span>
            </span>
            <AppLink className="om-cond-x act-cond-x" href={runsHref("", selectedStatus)} aria-label="Clear repository filter">
              ×
            </AppLink>
          </span>
        ) : null}
        {selectedStatus ? (
          <span className="om-cond">
            <span className="om-cond-k">Status</span>
            <span className="om-cond-op">is</span>
            <span>{selectedStatus === "attention" ? "Needs you" : selectedStatus.replace(/_/g, " ")}</span>
            <AppLink className="om-cond-x act-cond-x" href={runsHref(selectedRepo, "")} aria-label="Clear status filter">
              ×
            </AppLink>
          </span>
        ) : null}
        {selectedRepo || selectedStatus ? (
          <AppLink href="/runs" className="om-btn om-btn-g om-btn-sm om-btn-dashed act-reset">
            Reset filters
          </AppLink>
        ) : null}
      </div>

      {data.runs.length > 0 ? (
        <TableBox label="Workflow runs table" className={cx("act-runs-table", loading && "act-dim")}>
          <thead>
            <tr>
              <th scope="col" className="act-c-fill">
                Run
              </th>
              <th scope="col">Status</th>
              <th scope="col" className="act-c-opt">
                Steps
              </th>
              <th scope="col">Ref</th>
              <th scope="col">Started</th>
              {/* Only while a run can be stopped: no empty column otherwise. */}
              {stoppable ? (
                <th scope="col" className="act-c-act">
                  <span className="om-sr">Actions</span>
                </th>
              ) : null}
            </tr>
          </thead>
          <tbody>
            {data.runs.map((run) => (
              <RunRow key={run.id} run={run} steps={data.step_summaries[run.id]} stoppable={stoppable} />
            ))}
          </tbody>
        </TableBox>
      ) : data.offset > 0 ? null : (
        <div className="act-empty-wrap">
          <div className="om-empty">
            {selectedStatus === "attention"
              ? "Nothing waiting on you. Unresolved failures appear here."
              : data.repos.length > 0
                ? "No workflow runs match the current filter. Trigger a run to execute workflows in the sidecar container."
                : "No repositories are configured yet. Add a repository on the Repositories page to start running workflows."}
          </div>
        </div>
      )}

      <RunsPager data={data} loading={loading} />

      <div className="act-runs-foot">
        <span>
          <Kbd>/</Kbd> search
        </span>
        <span>
          <Kbd>⌘K</Kbd> command palette
        </span>
        {data.repos.length > 0 ? (
          <span>
            <Kbd>r</Kbd> run workflow
          </span>
        ) : null}
      </div>
    </section>
  );
}

/** A click on the row (not on its link or button) opens the run; Ctrl/Cmd or the middle button open it in a new tab. */
function useRowOpen(href: string) {
  const go = useGo();
  const inControl = (event: MouseEvent) => (event.target as Element).closest("a, button, input, select, textarea, label") !== null;
  const selecting = () => (window.getSelection?.()?.toString() ?? "") !== "";
  return {
    onClick(event: MouseEvent) {
      if (event.defaultPrevented || inControl(event)) return;
      // Ctrl/Cmd opens a new tab even with a selection: Firefox's Ctrl-click selects the cell.
      if (event.metaKey || event.ctrlKey) window.open(href, "_blank", "noopener");
      else if (selecting()) return;
      else if (event.shiftKey) window.open(href, "_blank", "noopener");
      else go(href);
    },
    onAuxClick(event: MouseEvent) {
      if (event.button !== 1 || inControl(event)) return;
      event.preventDefault();
      window.open(href, "_blank", "noopener");
    },
  };
}

function RunRow({
  run,
  steps,
  stoppable,
}: {
  run: Run;
  steps: RunsList["step_summaries"][string] | undefined;
  /** The table has a column for Stop buttons. */
  stoppable: boolean;
}) {
  const href = runHref(run.id);
  const open = useRowOpen(href);
  const s = steps ?? { passed: 0, failed: 0, total: 0 };
  const failedLike = run.status === "failed" || run.status === "timed_out";
  const row = useRef<HTMLTableRowElement>(null);
  useFocusStaysInList(row);
  return (
    <tr ref={row} className="act-row-link" onClick={open.onClick} onAuxClick={open.onAuxClick}>
      <td className="act-c-fill">
        <div className="act-run-cell">
          <span
            className={cx("om-pri", failedLike ? "om-pri-urgent" : run.status === "running" ? "om-pri-high" : "om-pri-low")}
            role="img"
            aria-label={`${run.status} run`}
          />
          <div className="act-stack">
            <span className="act-run-line">
              <span className="act-run-repo act-clip" title={run.repo}>
                {run.repo}
              </span>
              {run.group ? (
                <span className="om-mark om-m-all om-mono act-mark-clip">
                  <span className="act-clip" title={run.group}>
                    {run.group}
                  </span>
                </span>
              ) : null}
              {run.private ? <span className="om-mark om-m-sealed">Private</span> : null}
              {run.has_overlay ? <span className="om-mark om-l-feat">overlay</span> : null}
            </span>
            <AppLink href={href} className="om-mono act-run-id act-clip" title={run.id}>
              {run.id}
            </AppLink>
          </div>
        </div>
      </td>
      <td className="act-status-cell" data-label="Status">
        <span className={`om-st om-st-${glyphClass(run.status)}`}>{statusLabel(run.status)}</span>
        {run.partial ? (
          <span
            className="om-mark om-m-adv om-mk-hollow act-mark-gap"
            title={`Only some jobs ran${run.job ? `: ${run.job} and the jobs it needs` : ""}`}
          >
            Partial{run.job ? <> · <span className="om-mono">{run.job}</span></> : null}
          </span>
        ) : null}
        {run.reused ? (
          <span className="om-mark om-l-feat act-mark-gap" title="Nothing ran: the result of an identical recent pass was reused">
            Reused
          </span>
        ) : null}
        {run.status === "queued" && run.wait_reason && run.wait_reason !== "Ready to start" ? (
          <div className="act-wait">{run.wait_reason}</div>
        ) : null}
        {/* The Steps column's, while it's gone. */}
        <span className="act-line-2 act-alt">{stepsText(s.passed, s.failed, s.total)}</span>
      </td>
      <td className="act-steps-cell act-c-opt" data-label="Steps">
        <StepRatio passed={s.passed} failed={s.failed} total={s.total} />
      </td>
      <td data-label="Ref">
        <div className="act-stack">
          <span className="om-mono act-cell-mono act-ref act-clip" title={run.ref}>
            {run.ref}
          </span>
          <span
            className="act-line-2 act-clip"
            title={`${run.commit_sha ? `${run.commit_sha.slice(0, 8)} · ` : ""}by ${triggeredBy(run.triggered_by)}`}
          >
            {run.commit_sha ? <span className="om-mono">{run.commit_sha.slice(0, 8)} · </span> : null}
            by <span className="om-mono">{triggeredBy(run.triggered_by)}</span>
          </span>
        </div>
      </td>
      <td className="act-started" data-label="Started">
        <div className="act-stack">
          <UtcTime iso={run.started_at || run.created_at} empty="—" />
          <span className="act-line-2 act-num">
            <RunDuration run={run} empty={run.status === "running" ? "Running…" : "—"} />
          </span>
        </div>
      </td>
      {stoppable ? <td className="act-c-act">{isActive(run.status) ? <StopButton runId={run.id} /> : null}</td> : null}
    </tr>
  );
}

const GLYPH_CLASS: Record<Status, string> = { spec: "spec", open: "open", progress: "prog", review: "review", returned: "ret", done: "ok" };

function glyphClass(status: string): string {
  return GLYPH_CLASS[statusGlyph(status)];
}

export function StepRatio({ passed, failed, total }: { passed: number; failed: number; total: number }) {
  const w = ratioWidths(passed, failed, total);
  if (total <= 0) {
    return (
      <span className="om-tline">
        <span className="om-ratio act-ratio-84" aria-hidden="true" />
        <span className="act-subtle">{stepsText(passed, failed, total)}</span>
      </span>
    );
  }
  return (
    <span className="om-tline">
      <span className="om-ratio act-ratio-84" aria-hidden="true">
        {w.pass > 0 ? <span className="om-r-pass" style={{ width: `${w.pass}%` }} /> : null}
        {w.fail > 0 ? <span className="om-r-fail" style={{ width: `${w.fail}%` }} /> : null}
      </span>
      {stepsText(passed, failed, total)}
    </span>
  );
}

function stepsText(passed: number, failed: number, total: number): string {
  if (total <= 0) return "0 steps";
  return failed > 0 ? `${passed} passed, ${failed} failed` : `${passed} of ${total} steps`;
}

/**
 * Where the focus goes when the element that had it leaves the list: the row's own run link when
 * only its Stop button went (the run ended), or, when the row went too (it left a filtered list),
 * the next row's Stop button or link, else the previous row's; the page's heading only when no
 * row is left. Keyboard users stay where they were in the list.
 */
function focusAfterStop(row: Element | null, next: Element | null, previous: Element | null): HTMLElement | null {
  const inRow = (r: Element | null, stop: boolean) =>
    r?.isConnected
      ? ((stop ? r.querySelector<HTMLElement>(".act-c-act button") : null) ?? r.querySelector<HTMLElement>("a.act-run-id"))
      : null;
  return inRow(row, false) ?? inRow(next, true) ?? inRow(previous, true) ?? document.getElementById(RUNS_TITLE);
}

/** For a row and its Stop button (a stopped run's row may go a moment after its button). */
function useFocusStaysInList(ref: RefObject<HTMLElement | null>) {
  // A layout effect's cleanup runs before React takes the element out of the page, while it still
  // knows whether it has the focus and which rows are around it.
  useLayoutEffect(() => {
    const el = ref.current;
    return () => {
      if (!el?.contains(document.activeElement)) return;
      const row = el.closest("tr");
      const next = row?.nextElementSibling ?? null;
      const previous = row?.previousElementSibling ?? null;
      requestAnimationFrame(() => {
        const active = document.activeElement;
        if (active && active !== document.body && active.isConnected) return;
        focusAfterStop(row, next, previous)?.focus();
      });
    };
  }, [ref]);
}

function StopButton({ runId }: { runId: string }) {
  const cancel = useCancelRun();
  const button = useRef<HTMLButtonElement>(null);
  useFocusStaysInList(button);
  return (
    <ActionButton
      ref={button}
      variant="danger"
      size="sm"
      off={cancel.pending}
      aria-label={`Stop run ${runId}`}
      onClick={() =>
        void cancel.run(
          runId,
          toastHandlers(
            `Stopping run ${runId}…`,
            (run) => (run.status === "cancelled" ? `Run ${runId} stopped` : `Stop requested: run ${runId} stops in a moment`),
            `Couldn't stop run ${runId}.`,
          ),
        )
      }
    >
      {cancel.pending ? "Stopping…" : "Stop run"}
    </ActionButton>
  );
}
