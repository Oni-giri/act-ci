// Run workflow: the same fields, defaults and hints as the server page's dialog.

import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { ActionError } from "../../components/ActionError";
import { useGo } from "../../lib/nav";
import { runHref, useTriggerRun, type TriggerRun } from "../../lib/runs";
import { toast } from "../../lib/toasts";
import { Field, Input, Modal, Select } from "../../omakase";

export const JOB_PATTERN = "[A-Za-z_][A-Za-z0-9_\\-]*";

interface Values {
  repo: string;
  ref: string;
  event: string;
  workflow: string;
  job: string;
  private: boolean;
}

function initial(repos: readonly string[], selectedRepo: string): Values {
  return {
    repo: repos.includes(selectedRepo) ? selectedRepo : (repos[0] ?? ""),
    ref: "HEAD",
    event: "",
    workflow: "",
    job: "",
    private: false,
  };
}

export function triggerBody(values: Values): TriggerRun {
  return {
    repo: values.repo,
    ref: values.ref.trim() || "HEAD",
    private: values.private,
    ...(values.workflow.trim() ? { workflow: values.workflow.trim() } : {}),
    ...(values.event.trim() ? { event: values.event.trim() } : {}),
    ...(values.job.trim() ? { job: values.job.trim() } : {}),
  };
}

export function TriggerDialog({
  open,
  onClose,
  repos,
  selectedRepo,
}: {
  open: boolean;
  onClose: () => void;
  repos: readonly string[];
  selectedRepo: string;
}) {
  const trigger = useTriggerRun();
  const go = useGo();
  const [values, setValues] = useState<Values>(() => initial(repos, selectedRepo));
  const switchId = useId();
  const formId = useId();

  // Each time it opens: the selected repo filled in; what was typed in a failed try stays.
  const keepTyped = useRef(false);
  useEffect(() => {
    if (open && !keepTyped.current) setValues(initial(repos, selectedRepo));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const set = <K extends keyof Values>(key: K, value: Values[K]) => setValues((v) => ({ ...v, [key]: value }));

  const close = () => {
    if (trigger.isPending) return;
    keepTyped.current = trigger.isError;
    trigger.reset();
    onClose();
  };

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (trigger.isPending) return;
    trigger.mutate(triggerBody(values), {
      onSuccess: (created) => {
        toast.success(created.merged_into_existing ? `An identical run was already queued: ${created.run.id}` : `Run ${created.run.id} queued`);
        keepTyped.current = false;
        trigger.reset();
        onClose();
        go(runHref(created.run.id));
      },
    });
  };

  return (
    <Modal
      open={open}
      title="Run workflow"
      onClose={close}
      footer={
        <>
          <button type="button" className="om-btn om-btn-g" onClick={close} disabled={trigger.isPending}>
            Cancel
          </button>
          <button type="submit" form={formId} className="om-btn om-btn-p" disabled={trigger.isPending}>
            {trigger.isPending ? "Queueing…" : "Queue run"}
          </button>
        </>
      }
    >
      <form id={formId} onSubmit={submit} className="act-form">
        <Field id="trig-repo" label="Repository">
          <Select id="trig-repo" required value={values.repo} onChange={(e) => set("repo", e.target.value)}>
            {repos.map((name) => (
              <option key={name} value={name}>
                {name}
              </option>
            ))}
          </Select>
        </Field>
        <div className="act-form-grid">
          <Field id="trig-ref" label="Branch, tag or commit SHA">
            <Input id="trig-ref" className="om-mono" required maxLength={256} value={values.ref} onChange={(e) => set("ref", e.target.value)} />
          </Field>
          <Field id="trig-ev" label="Event name">
            <Input id="trig-ev" className="om-mono" placeholder="push" maxLength={64} value={values.event} onChange={(e) => set("event", e.target.value)} />
          </Field>
        </div>
        <Field id="trig-wf" label="Workflow path" hint="Leave blank to run the repository's default workflows unchanged.">
          <Input
            id="trig-wf"
            className="om-mono"
            placeholder=".github/workflows/ci.yml"
            maxLength={512}
            value={values.workflow}
            onChange={(e) => set("workflow", e.target.value)}
          />
        </Field>
        <Field
          id="trig-job"
          label="Only this job (optional)"
          hint="A job ID from the workflow. Jobs it needs also run. The run is marked partial, so a pass doesn't mean every job passed."
        >
          <Input
            id="trig-job"
            className="om-mono"
            placeholder="test"
            maxLength={100}
            pattern={JOB_PATTERN}
            title="A job ID: a letter or _, then letters, digits, _ or -"
            value={values.job}
            onChange={(e) => set("job", e.target.value)}
          />
        </Field>
        <div className="om-panel act-switch-row">
          <div className="act-switch-text">
            <span className="om-label" id={`${switchId}-l`}>
              Seal logs from viewer tokens
            </span>
            <span className="om-hint" id={`${switchId}-d`}>
              Viewer tokens still see run status, while logs stay with operators and you.
            </span>
          </div>
          <button
            type="button"
            role="switch"
            aria-checked={values.private}
            aria-labelledby={`${switchId}-l`}
            aria-describedby={`${switchId}-d`}
            className={values.private ? "om-switch om-switch-on" : "om-switch"}
            onClick={() => set("private", !values.private)}
          />
        </div>
        <ActionError error={trigger.error} />
      </form>
    </Modal>
  );
}
