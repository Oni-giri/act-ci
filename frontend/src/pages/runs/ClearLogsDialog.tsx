// Clear old logs: sizes now, the age choices (30 days first) and hold to confirm, as on the
// server's page. Sizes load when it opens.

import { useEffect, useState } from "react";
import { ActionError } from "../../components/ActionError";
import { PageError } from "../../components/PageError";
import { PageLoading } from "../../components/Loading";
import { formatBytes, plural } from "../../lib/runFormat";
import { useClearLogs, useLogRetention } from "../../lib/runs";
import { toast } from "../../lib/toasts";
import { Field, HoldButton, Modal, Select } from "../../omakase";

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
    if (clear.isPending) return;
    clear.reset();
    onClose();
  };
  const confirm = () => {
    if (clear.isPending) return;
    clear.mutate(chosen, {
      onSuccess: (result) => {
        toast.success(result.message);
        clear.reset();
        onClose();
      },
    });
  };

  const hasLogs = !!data && data.total.runs > 0;
  return (
    <Modal
      open={open}
      title="Clear old logs"
      onClose={close}
      footer={
        hasLogs ? (
          <>
            <button type="button" className="om-btn om-btn-g" onClick={close} disabled={clear.isPending}>
              Cancel
            </button>
            {clear.isPending ? (
              <button type="button" className="om-btn om-btn-d om-btn-sm" disabled>
                Clearing logs…
              </button>
            ) : (
              <HoldButton onConfirm={confirm}>Hold to clear logs</HoldButton>
            )}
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
            <Select id="clear-days" required value={String(chosen)} onChange={(e) => setDays(Number(e.target.value))} disabled={clear.isPending}>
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
