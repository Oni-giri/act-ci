// Clear old logs: sizes now, the age choices (30 days first) and hold to confirm.
// Sizes load when it opens.

import { useEffect, useState } from "react";
import { ActionButton } from "../../components/ActionButton";
import { ActionError } from "../../components/ActionError";
import { HoldAction } from "../../components/HoldAction";
import { PageError } from "../../components/PageError";
import { PageLoading } from "../../components/Loading";
import { formatBytes, plural } from "../../lib/runFormat";
import { useClearLogs, useLogRetention } from "../../lib/runs";
import { toast } from "../../lib/toasts";
import { Field, Modal, Select } from "../../omakase";

export function ClearLogsDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const sizes = useLogRetention(open);
  const clear = useClearLogs();
  const [days, setDays] = useState<number | null>(null);
  const data = sizes.data;

  useEffect(() => {
    if (open) setDays(null);
  }, [open]);

  const chosen = days ?? data?.default_days ?? 30;
  const close = () => {
    if (clear.pending) return;
    clear.reset();
    onClose();
  };
  const confirm = () =>
    void clear.run(chosen, {
      onSuccess: (result) => {
        toast.success(result.message);
        onClose();
      },
    });

  const hasLogs = !!data && data.total.runs > 0;
  return (
    <Modal
      open={open}
      title="Clear old logs"
      onClose={close}
      footer={
        hasLogs ? (
          <>
            <ActionButton off={clear.pending} onClick={close}>
              Cancel
            </ActionButton>
            {/* One and the same button while it clears, so the focus stays on it. */}
            <HoldAction
              label="Hold to clear logs"
              busyLabel="Clearing logs…"
              busy={clear.pending}
              onConfirm={confirm}
              confirm={{
                title: `Clear logs older than ${chosen} days?`,
                body: "The log text of runs that finished before then is removed. This cannot be undone.",
                action: "Clear logs",
              }}
            />
          </>
        ) : undefined
      }
    >
      {!data ? (
        sizes.isError ? (
          <PageError error={sizes.error} onRetry={() => void sizes.refetch()} retrying={sizes.isFetching} />
        ) : (
          <PageLoading lines={3} label="Loading log sizes…" />
        )
      ) : hasLogs ? (
        <div className="act-form">
          <p className="act-modal-p">
            Logs take <span className="om-mono">{formatBytes(data.total.bytes)}</span> across {data.total.runs}{" "}
            {plural(data.total.runs, "run", "runs")}. Runs, their status and step results stay; only the log text is removed. Queued
            and running runs are never touched.
          </p>
          <Field
            id="clear-days"
            label="Clear logs of runs that finished more than"
            hint="This cannot be undone. The freed space goes back to the disk right away."
          >
            <Select id="clear-days" required value={String(chosen)} onChange={(e) => setDays(Number(e.target.value))} disabled={clear.pending}>
              {data.choices.map((c) => (
                <option key={c.days} value={c.days}>
                  {c.days} days ago · {c.runs} {plural(c.runs, "run", "runs")}, {formatBytes(c.bytes)}
                </option>
              ))}
            </Select>
          </Field>
          <ActionError error={clear.error} />
        </div>
      ) : (
        <div className="om-empty">No run logs are stored yet, so there is nothing to clear.</div>
      )}
    </Modal>
  );
}
