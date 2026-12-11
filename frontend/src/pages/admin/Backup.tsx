// Backup: the master key warning and where the key is, the download (a real form POST to
// /backup/download, never fetch), with a busy state while a backup is made, and how to restore.

import { useEffect, useRef, useState, type FormEvent } from "react";
import { useLocation, useNavigate, useSearchParams } from "react-router";
import { ActionButton } from "../../components/ActionButton";
import { ActionError } from "../../components/ActionError";
import { AdminCard, AdminHeader, AdminPage } from "../../components/AdminParts";
import { PageLoading } from "../../components/Loading";
import { PageError, RefreshNote } from "../../components/PageError";
import { backupInProgress, formatBytes, freshFormToken, useBackup, type BackupStatus } from "../../lib/admin";
import { useCsrfToken, useRefreshError } from "../../lib/data";
import { usePageTitle } from "../../lib/page";
import { InlineAlert } from "../../omakase";

export function Component() {
  usePageTitle("Backup");
  // A failed download comes back here with its message (the server's redirect). Shown until
  // dismissed, and taken out of the address so a refresh or the next download doesn't repeat it.
  const [search] = useSearchParams();
  const [message, setMessage] = useState(() => search.get("flash"));
  const navigate = useNavigate();
  const location = useLocation();
  useEffect(() => {
    if (search.has("flash")) void navigate(location.pathname, { replace: true, preventScrollReset: true });
  }, [search, navigate, location.pathname]);
  const [done, setDone] = useState(false);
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
      setDone(true);
    }
  }, [watching, inProgress]);

  return (
    <AdminPage>
      <AdminHeader
        title="Backup"
        lede="Download a copy of the database. It's safe to make one while runs are active."
      />
      {message ? (
        <InlineAlert
          title={message}
          actions={
            <button type="button" className="om-btn om-btn-sm" onClick={() => setMessage(null)}>
              Dismiss
            </button>
          }
        />
      ) : null}
      {backup.data ? (
        <>
          <RefreshNote error={refreshError} />
          <MasterKey data={backup.data} />
          <Download
            data={backup.data}
            inProgress={inProgress}
            done={done}
            onSend={() => {
              setMessage(null);
              setDone(false);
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
  done,
  onSend,
}: {
  data: BackupStatus;
  inProgress: boolean;
  done: boolean;
  onSend: () => void;
}) {
  const csrf = useCsrfToken();
  const token = useRef<HTMLInputElement>(null);
  const [preparing, setPreparing] = useState(false);
  const [error, setError] = useState<unknown>(null);
  // Still a real form POST (the browser downloads the file itself, no fetch and no file in
  // memory), sent with a token fresh from the server: the one from when the page loaded may have
  // expired, and a form isn't retried.
  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (busy) return;
    const form = event.currentTarget;
    setPreparing(true);
    setError(null);
    try {
      const fresh = await freshFormToken();
      if (token.current) token.current.value = fresh;
      onSend();
      form.submit();
    } catch (failure) {
      setError(failure);
    } finally {
      setPreparing(false);
    }
  };
  const busy = inProgress || preparing;
  return (
    <section className="om-card" aria-labelledby="backup-download-title">
      <div className="om-card-h">
        <h2 className="om-card-t" id="backup-download-title">
          Download a backup
        </h2>
      </div>
      <form method="post" action="/backup/download" onSubmit={(e) => void submit(e)} noValidate>
        <input type="hidden" name="csrf_token" defaultValue={csrf ?? ""} ref={token} />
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
          <ActionError error={error} />
          <p className="om-sr" role="status">
            {inProgress ? "A backup is being made." : done ? "The backup is made: your browser saves the file." : ""}
          </p>
          <div className="act-adm-actions">
            {/* Never `disabled`, so the focus stays on it while the backup is made. */}
            <ActionButton type="submit" variant="primary" off={busy}>
              {inProgress ? "A backup is being made…" : "Download backup"}
            </ActionButton>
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
