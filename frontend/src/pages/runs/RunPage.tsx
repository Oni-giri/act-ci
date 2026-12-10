// Run details (ACT-47): the same header, cards, steps, Plain output and properties as
// templates/run_detail.html, with live updates (rule 1): run details every 1.5 s while the run
// is active, then only the logs of the steps shown that may have changed.

import { useEffect, useMemo, useRef, useState, type ComponentProps } from "react";
import { useParams } from "react-router";
import { ActionButton, useFocusAfterRemoval } from "../../components/ActionButton";
import { ActionError } from "../../components/ActionError";
import { PageError, RefreshNote } from "../../components/PageError";
import { PageLoading } from "../../components/Loading";
import { useRefreshError } from "../../lib/data";
import { stepKey, type StepKey } from "../../lib/logMerge";
import { useGo } from "../../lib/nav";
import { usePageTitle } from "../../lib/page";
import { isActive, statusLabel } from "../../lib/runFormat";
import {
  rerunCommitBody,
  runHref,
  runsHref,
  useRerunFailed,
  useRun,
  useRunActions,
  useRunLogs,
  useRunReport,
  useTriggerRun,
  type RunActions,
  type RunDetails,
} from "../../lib/runs";
import { toast } from "../../lib/toasts";
import { Breadcrumb, Segmented } from "../../omakase";
import {
  ArtifactsCard,
  ContainersCard,
  FailuresCard,
  OverlayCard,
  PartialCard,
  PlainOutput,
  RerunsCard,
  ReusedCard,
  RunError,
  RunMarks,
  RunRail,
  RUN_TITLE,
  SlotLifecycle,
  StepsView,
  StopBar,
} from "./RunParts";
import "./runs.css";

type View = "steps" | "raw";

/** Failed, running and last steps start open; after a click, the user's choice wins. */
export function defaultOpen(status: string, isLast: boolean): boolean {
  return status === "failed" || status === "running" || isLast;
}

export function openSteps(details: RunDetails | undefined, chosen: ReadonlyMap<StepKey, boolean>): Set<StepKey> {
  const open = new Set<StepKey>();
  for (const job of details?.jobs ?? []) {
    job.steps.forEach((step, i) => {
      const key = stepKey(step.job_id, step.step_id);
      if (chosen.get(key) ?? defaultOpen(step.status, i === job.steps.length - 1)) open.add(key);
    });
  }
  return open;
}

export function Component() {
  const { runId = "" } = useParams();
  // A different run (a link from this page) starts afresh: open steps, view and announcements.
  return <RunDetailsPage key={runId} runId={runId} />;
}

function RunDetailsPage({ runId }: { runId: string }) {
  usePageTitle(runId);
  const run = useRun(runId);
  const details = run.data;
  const refreshError = useRefreshError(run);
  const [view, setView] = useState<View>("steps");
  const [chosen, setChosen] = useState<ReadonlyMap<StepKey, boolean>>(() => new Map());
  const open = useMemo(() => openSteps(details, chosen), [details, chosen]);
  const logs = useRunLogs(runId, details, view === "raw" ? "all" : open);
  const report = useRunReport(runId, details);
  const actions = useRunActions(runId, details);

  const toggle = (key: StepKey) =>
    setChosen((prev) => {
      const next = new Map(prev);
      next.set(key, !open.has(key));
      return next;
    });

  const title = details ? (
    <>
      {details.run.repo} <span className="om-mono act-h1-ref">@ {details.run.ref}</span>
    </>
  ) : (
    runId
  );

  return (
    <div className="act-run-layout">
      <div className="act-run-main">
        <div className="act-run-top">
          <Breadcrumb
            items={[
              { label: "Workflow runs", href: "/runs" },
              ...(details ? [{ label: details.run.repo, href: runsHref(details.run.repo, "") }] : []),
              { label: runId },
            ]}
          />
          <div className="om-page-h act-run-head">
            <h1 className="om-page-t om-page-t-lg" id={RUN_TITLE} tabIndex={-1}>
              {title}
            </h1>
            <div className="act-grow" />
            {details ? (
              <>
                <Segmented<View>
                  label="Log view"
                  value={view}
                  onChange={setView}
                  options={[
                    { key: "steps", label: "Grouped steps" },
                    { key: "raw", label: "Plain output" },
                  ]}
                />
                <HeaderActions details={details} actions={actions.data} />
              </>
            ) : null}
          </div>
          {details ? <RunMarks details={details} /> : null}
          {details ? <StatusAnnouncer status={details.run.status} /> : null}
        </div>

        <RefreshNote error={refreshError} />
        {!details ? (
          run.isError ? (
            <PageError error={run.error} onRetry={() => void run.refetch()} retrying={run.isFetching} />
          ) : (
            <PageLoading lines={8} />
          )
        ) : (
          <>
            {isActive(details.run.status) ? <StopBar run={details.run} /> : null}
            <RunError run={details.run} />
            {details.run.reused ? <ReusedCard run={details.run} /> : null}
            {details.run.partial ? <PartialCard run={details.run} /> : null}
            <RerunsCard run={details.run} rerunJobs={actions.data?.rerun_jobs ?? []} />
            <FailuresCard report={report.data} />
            <OverlayCard details={details} />
            <ArtifactsCard report={report.data} isPrivate={details.run.private} />
            {view === "steps" ? (
              <div className="act-col">
                <StepsView details={details} open={open} onToggle={toggle} logs={logs} />
                <SlotLifecycle run={details.run} />
              </div>
            ) : null}
            <ContainersCard run={details.run} />
            {view === "raw" ? <PlainOutput details={details} logs={logs} /> : null}
          </>
        )}
      </div>
      {details ? <RunRail run={details.run} /> : null}
    </div>
  );
}

/** Announces the run's status when it changes (not on load), for screen readers. */
function StatusAnnouncer({ status }: { status: string }) {
  const first = useRef(status);
  const [said, setSaid] = useState("");
  useEffect(() => {
    if (status !== first.current) {
      first.current = status;
      setSaid(`Run ${statusLabel(status).toLowerCase()}`);
    }
  }, [status]);
  return (
    <span className="om-sr" role="status">
      {said}
    </span>
  );
}

/** A header action's button: if it goes while focused (the run's actions changed), the heading takes the focus. */
function HeaderButton(props: ComponentProps<typeof ActionButton>) {
  const button = useRef<HTMLButtonElement>(null);
  useFocusAfterRemoval(button, RUN_TITLE);
  return <ActionButton ref={button} {...props} />;
}

function HeaderActions({ details, actions }: { details: RunDetails; actions: RunActions | undefined }) {
  const run = details.run;
  const go = useGo();
  const trigger = useTriggerRun();
  const rerun = useRerunFailed();
  const rerunJobs = actions?.rerun_jobs ?? [];
  // One header action at a time: both queue runs of this commit.
  const busy = trigger.pending || rerun.pending;
  return (
    <>
      {actions?.can_rerun_commit ? (
        <HeaderButton
          variant="primary"
          off={busy}
          onClick={() =>
            void trigger.run(rerunCommitBody(run), {
              onStart: rerun.reset,
              onSuccess: (created) => {
                toast.success(
                  created.merged_into_existing ? `An identical run was already queued: ${created.run.id}` : `Run ${created.run.id} queued`,
                );
                go(runHref(created.run.id));
              },
            })
          }
        >
          {trigger.pending ? "Queueing…" : "Re-run commit"}
        </HeaderButton>
      ) : null}
      {rerunJobs.length > 0 ? (
        <HeaderButton
          plain
          off={busy}
          title={`Starts one partial run per failed job (${rerunJobs.join(", ")}) at commit ${run.commit_sha ?? ""}. Jobs a failed job needs run again too.`}
          onClick={() =>
            void rerun.run(run.id, {
              onStart: trigger.reset,
              onSuccess: (result) => {
                if (result.runs.length === 1) {
                  toast.success(`Run ${result.runs[0]!.id} queued`);
                  go(runHref(result.runs[0]!.id));
                } else {
                  toast.success(`Queued ${result.runs.length} partial runs, one per failed job`);
                }
              },
            })
          }
        >
          {rerun.pending ? "Queueing…" : "Rerun failed jobs"}
        </HeaderButton>
      ) : null}
      {trigger.error || rerun.error ? (
        <div className="act-head-error">
          <ActionError error={trigger.error ?? rerun.error} />
        </div>
      ) : null}
    </>
  );
}
