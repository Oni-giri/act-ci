// Backup: the master key warning and where the key is, the download (a real form POST to
// /backup/download, never fetch), with a busy state while a backup is made, and how to restore.

import { useEffect, useState } from "react";
import { useSearchParams } from "react-router";
import { AdminCard, AdminHeader, AdminPage } from "../../components/AdminParts";
import { PageLoading } from "../../components/Loading";
import { PageError, RefreshNote } from "../../components/PageError";
import { backupInProgress, formatBytes, useBackup, type BackupStatus } from "../../lib/admin";
import { useCsrfToken, useRefreshError } from "../../lib/data";
import { usePageTitle } from "../../lib/page";
import { InlineAlert } from "../../omakase";

export function Component() {
  usePageTitle("Backup");
  // A failed download comes back here with its message (the server's redirect).
  const [search] = useSearchParams();
  const message = search.get("flash");
  // When this tab sent the form, and whether the server has said it's busy since.
  const [sentAt, setSentAt] = useState<number | null>(null);
  const [sawBusy, setSawBusy] = useState(false);
  const [now, setNow] = useState(() => Date.now());
  const watching = sentAt !== null;
  const backup = useBackup(watching);
  const refreshError = useRefreshError(backup);
  const busyNow = backup.data?.busy;

  useEffect(() => {
    if (busyNow && watching) setSawBusy(true);
  }, [busyNow, watching]);
  useEffect(() => {
    if (!watching) return;
    const timer = setInterval(() => setNow(Date.now()), 250);
    return () => clearInterval(timer);
  }, [watching]);
  const inProgress = backupInProgress(busyNow, sentAt, sawBusy, now);
  useEffect(() => {
    if (watching && !inProgress) {
      setSentAt(null);
      setSawBusy(false);
    }
  }, [watching, inProgress]);

  return (
    <AdminPage>
      <AdminHeader
        title="Backup"
        lede="Download a copy of the database. It's safe to make one while runs are active."
      />
      {message ? <InlineAlert title={message} /> : null}
      {backup.data ? (
        <>
          <RefreshNote error={refreshError} />
          <MasterKey data={backup.data} />
          <Download
            data={backup.data}
            inProgress={inProgress}
            onSend={() => {
              setNow(Date.now());
              setSentAt(Date.now());
              setSawBusy(false);
            }}
          />
          <Restore data={backup.data} />
        </>
      ) : backup.isError ? (
        <PageError error={backup.error} onRetry={() => void backup.refetch()} retrying={backup.isFetching} />
      ) : (
        <PageLoading />
      )}
    </AdminPage>
  );
}

function MasterKey({ data }: { data: BackupStatus }) {
  return (
    <AdminCard title="Back up the master key separately" label="Master key">
      <p>
        <strong>The backup doesn't include the master key.</strong> Without it, nobody can read the saved Git
        credentials, secrets or private overlays in the backup, including you. Keep a copy of the key somewhere safe
        and apart from the backups, for example in a password manager.
      </p>
      <p className="act-adm-wrap">
        This server's key is in <span className="om-mono">{data.key_location}</span>.
        {data.key_from_env ? null : (
          <>
            {" "}
            With Docker Compose, print it with{" "}
            <span className="om-mono">docker compose exec web cat {data.key_location}</span>
          </>
        )}
      </p>
      <p>
        Key ID: <span className="om-mono">{data.key_id}</span>. Each backup records it, and a restore refuses a key
        that doesn't match.
      </p>
    </AdminCard>
  );
}

function Download({
  data,
  inProgress,
  onSend,
}: {
  data: BackupStatus;
  inProgress: boolean;
  onSend: () => void;
}) {
  const csrf = useCsrfToken();
  return (
    <section className="om-card" aria-labelledby="backup-download-title">
      <div className="om-card-h">
        <h2 className="om-card-t" id="backup-download-title">
          Download a backup
        </h2>
      </div>
      {/* A real form POST: the browser downloads the file itself (no fetch, no file in memory). */}
      <form method="post" action="/backup/download" onSubmit={onSend}>
        <input type="hidden" name="csrf_token" value={csrf ?? ""} />
        <div className="om-card-b act-adm-body">
          <p>
            A <span className="om-mono">.tar.gz</span> file with the database (repositories, settings, API tokens, runs
            and logs; secrets stay encrypted) and a small manifest. The database is {formatBytes(data.db_bytes)} now;
            the file is usually smaller.
          </p>
          <p>Not included: {data.not_included.join(", ")}.</p>
          <p className="om-hint act-adm-wrap">
            Only one backup is made at a time. From the command line:{" "}
            <span className="om-mono">docker compose exec -T web python -m act_ci backup --out - &gt; act-ci-backup.tar.gz</span>
          </p>
          <p className="om-sr" role="status">
            {inProgress ? "A backup is being made." : ""}
          </p>
          <div className="act-adm-actions">
            <button type="submit" className="om-btn om-btn-p" disabled={inProgress || !csrf} aria-disabled={inProgress || !csrf}>
              {inProgress ? "A backup is being made…" : "Download backup"}
            </button>
          </div>
        </div>
      </form>
    </section>
  );
}

function Restore({ data }: { data: BackupStatus }) {
  return (
    <AdminCard title="Restore">
      <p className="act-adm-wrap">
        Stop Act-CI, make sure the master key the backup was made with is in place, then run{" "}
        <span className="om-mono">python -m act_ci restore FILE</span> with the same data folder (
        <span className="om-mono">{data.data_dir}</span>). It checks the file and the key before changing anything, and
        keeps the old database next to the new one. Then start Act-CI again. The steps for Docker Compose are in{" "}
        <span className="om-mono">docs/vps.md</span>.
      </p>
    </AdminCard>
  );
}
