// A repository's schedules (ACT-48): how schedules work, the list (edit in place, remove), the
// next run in UTC and the last run, and Add schedule.

import { useId, useRef, useState, type FormEvent } from "react";
import { flushSync } from "react-dom";
import { useParams } from "react-router";
import { ActionError } from "../../components/ActionError";
import { PageLoading } from "../../components/Loading";
import { PageError, RefreshNote } from "../../components/PageError";
import { ActionButton, focusIfLost } from "../../components/ActionButton";
import { BackToRepos, PageHead, RepoNotFound } from "../../components/repos/RepoParts";
import { TableBox } from "../TableBox";
import { FieldError, focusFirstInvalid, hasProblems, invalidProps, onlyProblems, type FieldProblems } from "../fieldErrors";
import { UtcTime as SharedUtcTime } from "../../components/UtcTime";
import { useRefreshError } from "../../lib/data";
import { AppLink } from "../../lib/links";
import { usePageTitle } from "../../lib/page";
import {
  fieldsOf,
  repoIdParam,
  sameFields,
  scheduleBody,
  useRemoveSchedule,
  useRepoSchedules,
  useSaveSchedule,
  type RepoSchedules,
  type Schedule,
  type ScheduleFields,
} from "../../lib/repos";
import { toast } from "../../lib/toasts";
import "./repos.css";

const SUB = (ref: string) => `Start runs of this repository at set times, for example a nightly run of ${ref}.`;

export function Component() {
  const repoId = repoIdParam(useParams().repoId);
  if (repoId === null) return <Missing />;
  return <SchedulesPage repoId={repoId} />;
}

function Missing() {
  usePageTitle("Schedules");
  return (
    <div className="act-rp">
      <PageHead title="Schedules" sub={SUB("main")}>
        <BackToRepos />
      </PageHead>
      <RepoNotFound />
    </div>
  );
}

function SchedulesPage({ repoId }: { repoId: string }) {
  const query = useRepoSchedules(repoId);
  const refreshError = useRefreshError(query);
  const data = query.data;
  const title = data ? `Schedules · ${data.repo_name}` : "Schedules";
  usePageTitle(title);
  const notFound = !data && query.isError && (query.error as { status?: number }).status === 404;
  return (
    <div className="act-rp">
      <PageHead title={title} sub={SUB(data?.default_ref ?? "main")}>
        <BackToRepos />
      </PageHead>
      <RefreshNote error={refreshError} />
      {data ? (
        <>
          <HowItWorks data={data} />
          <ScheduleList key={repoId} data={data} repoId={repoId} />
        </>
      ) : notFound ? (
        <RepoNotFound />
      ) : query.isError ? (
        <PageError error={query.error} onRetry={() => void query.refetch()} retrying={query.isFetching} />
      ) : (
        <PageLoading lines={6} />
      )}
    </div>
  );
}

function HowItWorks({ data }: { data: RepoSchedules }) {
  return (
    <section className="om-card" aria-label="How schedules work">
      <div className="om-card-h">
        <h2 className="om-card-t">How schedules work</h2>
        {data.draining ? <span className="om-st om-st-open">Held: draining</span> : null}
      </div>
      <div className="om-card-b act-rp-body">
        <p className="act-rp-text">
          A schedule is a 5-field cron expression in <strong>UTC</strong>: minute, hour, day of month, month, day of week. For
          example <span className="om-mono">0 3 * * *</span> is 03:00 UTC every day, <span className="om-mono">30 1 * * 1-5</span> is
          01:30 UTC Monday to Friday, and <span className="om-mono">0 */6 * * *</span> is every 6 hours.{" "}
          <span className="om-mono">@daily</span>, <span className="om-mono">@weekly</span> and{" "}
          <span className="om-mono">@hourly</span> also work. Runs must be at least {data.min_interval_minutes} minutes apart.
        </p>
        <p className="act-rp-text">
          A scheduled run is started like a run from the Runs page, by <span className="om-mono">schedule #N</span>, and never
          reuses an earlier result. If the previous run of a schedule is still queued or running, that time is skipped. If Act-CI
          was off or draining when a schedule was due, it starts one run when it's back, however many times were missed.
        </p>
      </div>
    </section>
  );
}

function UtcTime({ iso }: { iso: string | null | undefined }) {
  return <SharedUtcTime iso={iso} empty={<span className="act-rp-subtle">-</span>} />;
}

function ScheduleList({ data, repoId }: { data: RepoSchedules; repoId: string }) {
  const remove = useRemoveSchedule(repoId);
  const heading = useRef<HTMLHeadingElement>(null);
  const onRemove = (s: Schedule) => {
    if (remove.pending) return;
    remove.run(s.id, {
      onSuccess: () => {
        toast.success("Schedule removed");
        // Its row, and the focused Remove button, are gone.
        heading.current?.focus();
      },
      onError: (error) => {
        toast.error(`Couldn't remove schedule #${s.id}: ${error.message}`);
        focusIfLost(heading.current);
      },
    });
  };
  return (
    <section className="om-card" aria-label="Schedules">
      <div className="om-card-h">
        <h2 className="om-card-t act-rp-focus" ref={heading} tabIndex={-1}>
          Schedules
        </h2>
        <span className="om-hint act-rp-meta">
          {data.schedules.length} of {data.max_schedules}
        </span>
      </div>
      {data.schedules.length ? (
        <TableBox label="Schedules table" className="act-rp-sched">
          <thead>
            <tr>
              <th>Cron (UTC)</th>
              <th>Ref</th>
              <th className="act-c-fill">Workflow</th>
              <th>Event</th>
              <th>On</th>
              <th className="act-c-opt">Runs</th>
              <th className="act-c-act">Actions</th>
            </tr>
          </thead>
          <tbody>
            {data.schedules.map((s) => (
              <ScheduleRow
                key={s.id}
                schedule={s}
                repoId={repoId}
                removing={remove.pending && remove.running === s.id}
                removeBusy={remove.pending}
                onRemove={() => onRemove(s)}
              />
            ))}
          </tbody>
        </TableBox>
      ) : (
        <div className="act-rp-pad">
          <div className="om-empty">No schedules yet.</div>
        </div>
      )}
      <AddSchedule data={data} repoId={repoId} />
    </section>
  );
}

function ScheduleRow({
  schedule,
  repoId,
  removing,
  removeBusy,
  onRemove,
}: {
  schedule: Schedule;
  repoId: string;
  removing: boolean;
  removeBusy: boolean;
  onRemove: () => void;
}) {
  const save = useSaveSchedule(repoId);
  // What's typed stays while the list refreshes; a field follows the server only while unchanged.
  const saved = fieldsOf(schedule);
  const [fields, setFields] = useState(saved);
  const [base, setBase] = useState(saved);
  const dirty = !sameFields(fields, base);
  if (!sameFields(saved, base)) {
    setBase(saved);
    if (!dirty) setFields(saved);
  }
  // Each field's problem, shown under the row and linked to its field; changing it clears it.
  const [problems, setProblems] = useState<FieldProblems<RowField>>({});
  const set = <K extends keyof ScheduleFields>(key: K, value: ScheduleFields[K]) => {
    setFields((old) => ({ ...old, [key]: value }));
    setProblems((old) => {
      if (!(key in old)) return old;
      const next = { ...old };
      delete next[key as RowField];
      return next;
    });
  };
  const formId = `sched-${repoId}-${schedule.id}`;
  const n = schedule.id;
  const check = (field: RowField) => invalidProps(problems[field], `${formId}-${field}-e`);

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (save.pending) return;
    const form = event.currentTarget;
    const found = scheduleProblems(fields);
    flushSync(() => setProblems(found));
    if (hasProblems(found)) {
      focusFirstInvalid(form);
      return;
    }
    save.run(
      { id: schedule.id, body: scheduleBody(fields) },
      {
        onSuccess: (updated) => {
          setFields(fieldsOf(updated));
          setBase(fieldsOf(updated));
          toast.success("Schedule saved");
        },
        onError: (error) => toast.error(`Schedule #${n} wasn't saved: ${error.message}`),
      },
    );
  };

  return (
    <>
      <tr>
        <td data-label="Cron (UTC)">
          <input form={formId} className="om-fld om-mono act-rp-fld-cron" required value={fields.cron}
            onChange={(e) => set("cron", e.target.value)} aria-label={`Cron expression for schedule #${n}`} spellCheck={false}
            {...check("cron")} />
        </td>
        <td data-label="Ref">
          <input form={formId} className="om-fld om-mono act-rp-fld-ref" required value={fields.ref}
            onChange={(e) => set("ref", e.target.value)} aria-label={`Ref for schedule #${n}`} spellCheck={false}
            {...check("ref")} />
        </td>
        <td className="act-c-fill" data-label="Workflow">
          <input form={formId} className="om-fld om-mono" value={fields.workflow} placeholder="All workflows"
            onChange={(e) => set("workflow", e.target.value)} aria-label={`Workflow for schedule #${n}`} spellCheck={false} />
          {/* The Runs column's, while it's gone. */}
          <span className="act-alt act-rp-alt">
            <ScheduleRuns schedule={schedule} />
          </span>
        </td>
        <td data-label="Event">
          <input form={formId} className="om-fld om-mono act-rp-fld-event" value={fields.event} placeholder="push"
            onChange={(e) => set("event", e.target.value)} aria-label={`Event for schedule #${n}`} spellCheck={false} />
        </td>
        <td data-label="On">
          <input form={formId} type="checkbox" className="om-chk" checked={fields.enabled}
            onChange={(e) => set("enabled", e.target.checked)} aria-label={`Schedule #${n} is on`} />
        </td>
        <td className="act-rp-small act-c-opt" data-label="Runs">
          <ScheduleRuns schedule={schedule} />
        </td>
        <td className="act-c-act">
          <span className="act-acts">
            <span className="om-hint">#{n}</span>
            <form id={formId} onSubmit={submit} noValidate>
              <ActionButton type="submit" size="sm" off={save.pending} aria-label={`Save schedule #${n}`}>
                {save.pending ? "Saving…" : "Save"}
              </ActionButton>
            </form>
            <ActionButton variant="danger" size="sm" off={removeBusy} onClick={onRemove} aria-label={`Remove schedule #${n}`}>
              {removing ? "Removing…" : "Remove"}
            </ActionButton>
          </span>
        </td>
      </tr>
      {hasProblems(problems) ? (
        <tr>
          <td colSpan={7} className="act-rp-error-cell">
            <FieldError id={`${formId}-cron-e`} problem={problems.cron} />
            <FieldError id={`${formId}-ref-e`} problem={problems.ref} />
          </td>
        </tr>
      ) : null}
    </>
  );
}

type RowField = "cron" | "ref";

/** What's wrong with a schedule's cron and ref before it's sent (the server checks the rest). */
export function scheduleProblems(fields: ScheduleFields): FieldProblems<RowField> {
  const cron = fields.cron.trim().split(/\s+/).filter(Boolean);
  return onlyProblems({
    cron: !cron.length
      ? "Enter a cron expression, for example 0 3 * * *"
      : cron.length === 1 && cron[0]!.startsWith("@")
        ? null
        : cron.length !== 5
          ? `Use 5 fields: minute hour day-of-month month day-of-week (got ${cron.length}), for example 0 3 * * *`
          : null,
    ref: fields.ref.trim() ? null : "Enter a branch, tag or commit to run, for example main",
  });
}

function AddSchedule({ data, repoId }: { data: RepoSchedules; repoId: string }) {
  const save = useSaveSchedule(repoId);
  const empty = (): ScheduleFields => ({ cron: "", ref: data.default_ref, workflow: "", event: "", enabled: true });
  const [fields, setFields] = useState(empty);
  const [problem, setProblem] = useState<string | null>(null);
  const id = useId();
  const set = <K extends keyof ScheduleFields>(key: K, value: ScheduleFields[K]) => setFields((old) => ({ ...old, [key]: value }));
  const full = data.schedules.length >= data.max_schedules;

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (save.pending) return;
    const body = scheduleBody(fields);
    if (!body.cron) {
      setProblem("Enter a cron expression, for example 0 3 * * *");
      save.reset();
      return;
    }
    if (!body.ref) {
      setProblem("Enter a branch, tag or commit to run, for example main");
      save.reset();
      return;
    }
    setProblem(null);
    save.run(
      { id: null, body },
      {
        onSuccess: () => {
          toast.success("Schedule added");
          setFields(empty());
        },
      },
    );
  };

  return (
    <form onSubmit={submit} noValidate aria-label="Add schedule">
      <div className="om-card-b act-rp-body">
        <div className="act-rp-grid">
          <div className="act-rp-stack">
            <label htmlFor={`${id}-cron`} className="om-label">
              Cron (UTC)
            </label>
            <input id={`${id}-cron`} className="om-fld om-mono" required value={fields.cron} placeholder="0 3 * * *"
              onChange={(e) => set("cron", e.target.value)} spellCheck={false} />
          </div>
          <div className="act-rp-stack">
            <label htmlFor={`${id}-ref`} className="om-label">
              Ref
            </label>
            <input id={`${id}-ref`} className="om-fld om-mono" required value={fields.ref}
              onChange={(e) => set("ref", e.target.value)} spellCheck={false} aria-describedby={`${id}-ref-h`} />
            <span className="om-hint" id={`${id}-ref-h`}>
              Branch, tag or commit.
            </span>
          </div>
          <div className="act-rp-stack">
            <label htmlFor={`${id}-wf`} className="om-label">
              Workflow file
            </label>
            <input id={`${id}-wf`} className="om-fld om-mono" value={fields.workflow} placeholder=".github/workflows/ci.yml"
              onChange={(e) => set("workflow", e.target.value)} spellCheck={false} aria-describedby={`${id}-wf-h`} />
            <span className="om-hint" id={`${id}-wf-h`}>
              Leave blank for all workflows.
            </span>
          </div>
          <div className="act-rp-stack">
            <label htmlFor={`${id}-event`} className="om-label">
              Event
            </label>
            <input id={`${id}-event`} className="om-fld om-mono" value={fields.event} placeholder="push"
              onChange={(e) => set("event", e.target.value)} spellCheck={false} aria-describedby={`${id}-event-h`} />
            <span className="om-hint" id={`${id}-event-h`}>
              Leave blank for the same event as a run from the Runs page.
            </span>
          </div>
          <fieldset className="act-rp-stack">
            <legend className="om-label">On</legend>
            <label className="act-rp-check">
              <input type="checkbox" className="om-chk" checked={fields.enabled} onChange={(e) => set("enabled", e.target.checked)} />
              Start runs on this schedule
            </label>
          </fieldset>
        </div>
        {problem ? (
          <div className="om-alert" role="alert">
            <span>{problem}</span>
          </div>
        ) : null}
        <ActionError error={save.error} />
        {full ? <p className="om-hint">This repository has {data.max_schedules} schedules, the most it can have.</p> : null}
        <div className="act-rp-actions">
          <ActionButton type="submit" variant="primary" off={save.pending}>
            {save.pending ? "Adding…" : "Add schedule"}
          </ActionButton>
        </div>
      </div>
    </form>
  );
}

/** A schedule's next run over its last one (and what that last one did). */
function ScheduleRuns({ schedule }: { schedule: Schedule }) {
  return (
    <span className="act-stack">
      <span>
        {schedule.enabled ? (
          <>
            Next <UtcTime iso={schedule.next_run_at} />
          </>
        ) : (
          <span className="act-rp-subtle">off</span>
        )}
      </span>
      {schedule.last_run_id ? (
        <>
          <span className="act-line-2 act-rp-last">
            Last{" "}
            <AppLink
              href={`/runs/${encodeURIComponent(schedule.last_run_id)}`}
              className="om-link om-mono act-clip act-rp-last-run"
              title={schedule.last_run_id}
            >
              {schedule.last_run_id}
            </AppLink>
          </span>
          <span className="act-line-2">
            <UtcTime iso={schedule.last_run_at} />
          </span>
        </>
      ) : null}
      {schedule.last_result ? <span className="om-hint act-rp-hint-wrap act-rp-result">{schedule.last_result}</span> : null}
    </span>
  );
}
