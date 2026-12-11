// GitHub: fork commits waiting for approval (approver's name, Approve and run), per-repo settings,
// the GitHub tokens and webhook secret (write-only: shown only as saved or not, kept when left
// blank, cleared from the form once saved), and recent pull request commits.

import { useId, useRef, useState, type FormEvent } from "react";
import { flushSync } from "react-dom";
import { ActionButton, useFocusAfterRemoval } from "../../components/ActionButton";
import { ActionError } from "../../components/ActionError";
import { AdminCard, AdminHeader, AdminPage } from "../../components/AdminParts";
import { TableBox } from "../TableBox";
import { UtcTime } from "../../components/UtcTime";
import { PageLoading } from "../../components/Loading";
import { PageError, RefreshNote } from "../../components/PageError";
import {
  useApproveCommit,
  useGitHub,
  useSaveGitHubRepo,
  useSaveGitHubTokens,
  useSaveWebhook,
  type GitHubPage,
  type GitHubRepo,
  type GitHubSettings,
  type PrCommit,
  useDraft,
} from "../../lib/admin";
import { useRefreshError } from "../../lib/data";
import { FieldError, focusFirstInvalid, invalidProps } from "../fieldErrors";
import { AppLink } from "../../lib/links";
import { useGo } from "../../lib/nav";
import { usePageTitle } from "../../lib/page";
import { useToast } from "../../lib/toasts";
import { EmptyState } from "../../omakase";

export function Component() {
  usePageTitle("GitHub");
  const github = useGitHub();
  const refreshError = useRefreshError(github);
  const data = github.data;
  return (
    <AdminPage>
      <AdminHeader
        title="GitHub"
        lede="Optional: run CI for new pull request commits, approve fork pull requests, and post results to GitHub. Everything here is off until you turn it on."
      />
      {data ? (
        <>
          <RefreshNote error={refreshError} />
          <Waiting commits={data.waiting} />
          <Repositories data={data} />
          <TokensForm settings={data.settings} />
          <WebhookForm settings={data.settings} />
          <Recent commits={data.recent} />
        </>
      ) : github.isError ? (
        <PageError error={github.error} onRetry={() => void github.refetch()} retrying={github.isFetching} />
      ) : (
        <PageLoading />
      )}
    </AdminPage>
  );
}

function Saved({ saved }: { saved: boolean }) {
  return saved ? <span className="om-mark om-l-sec">saved</span> : null;
}

// ---- Fork commits waiting for approval ----

function Waiting({ commits }: { commits: PrCommit[] }) {
  return (
    <AdminCard
      title="Fork commits waiting for approval"
      label="Fork commits waiting for approval"
      headingId="waiting-title"
      meta={<span className="om-hint act-adm-header-end">{commits.length} waiting</span>}
    >
      <p>
        Code from forks never runs on its own. Approving runs <strong>only this commit</strong>, without secrets, saved
        credentials or Docker access. Check the changes on GitHub first, including workflow files. Each new commit needs
        a new approval.
      </p>
      {commits.length ? (
        <TableBox label="Waiting commits table">
          <thead>
            <tr>
              <th scope="col" className="act-c-fill">
                Repository
              </th>
              <th scope="col">Pull request</th>
              <th scope="col">From</th>
              <th scope="col" className="act-c-act">
                Approve
              </th>
            </tr>
          </thead>
          <tbody>
            {commits.map((c) => (
              <WaitingRow key={c.id} commit={c} />
            ))}
          </tbody>
        </TableBox>
      ) : (
        <EmptyState>Nothing waiting.</EmptyState>
      )}
    </AdminCard>
  );
}

/** Where a commit comes from: the repository over its branch, both whole (never cut: whoever
 * approves a fork's commit must be able to read where it comes from, on touch screens too). */
function From({ commit }: { commit: PrCommit }) {
  return (
    <span className="act-stack act-adm-from">
      <span>{commit.head_repo || "(deleted fork)"}</span>
      {commit.head_ref ? <span className="act-line-2">:{commit.head_ref}</span> : null}
    </span>
  );
}

function Commit({ sha }: { sha: string }) {
  return (
    <span className="act-adm-mono-sm act-line-2">
      <span className="om-sr">commit </span>
      <span title={sha}>{sha.slice(0, 12)}</span>
    </span>
  );
}

function WaitingRow({ commit }: { commit: PrCommit }) {
  const id = useId();
  const approve = useApproveCommit(commit.id);
  const toast = useToast();
  const go = useGo();
  const [name, setName] = useState("");
  // Approved here, it opens the run; approved elsewhere (or replaced), its row goes on refresh.
  const row = useRef<HTMLTableRowElement>(null);
  useFocusAfterRemoval(row, "waiting-title");
  const [problem, setProblem] = useState<string | null>(null);
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = event.currentTarget;
    const found = name.trim() ? null : "Enter your name to approve this commit.";
    flushSync(() => setProblem(found));
    if (found) {
      approve.reset();
      focusFirstInvalid(form);
      return;
    }
    // Only while this page is shown: an answer after the user left never takes them to the run.
    void approve.run(name, {
      onSuccess: (result) => {
        toast.success(`Approved ${commit.head_sha.slice(0, 12)}: run queued`);
        go(`/runs/${encodeURIComponent(result.run_id)}`);
      },
    });
  };
  const problemId = `${id}-problem`;
  return (
    <>
      <tr ref={row}>
        <td className="act-c-fill">
          <span className="act-clip" title={commit.repo_name}>
            {commit.repo_name}
          </span>
        </td>
        <td className="om-mono" data-label="Pull request">
          {/* The commit being approved, always beside its button. */}
          <span className="act-stack">
            #{commit.pr_number}
            <Commit sha={commit.head_sha} />
          </span>
        </td>
        <td className="act-adm-mono-sm" data-label="From">
          <From commit={commit} />
        </td>
        <td className="act-c-act">
          <form className="act-adm-inline-form" onSubmit={submit} noValidate>
            <label className="om-sr" htmlFor={`${id}-name`}>
              Your name, to approve {commit.head_sha.slice(0, 12)} of pull request #{commit.pr_number}
            </label>
            <input
              id={`${id}-name`}
              type="text"
              name="approved_by"
              className="om-fld act-adm-approver"
              required
              maxLength={64}
              placeholder="Your name"
              autoComplete="name"
              value={name}
              onChange={(e) => setName(e.target.value)}
              {...invalidProps(problem, problemId)}
            />
            <ActionButton type="submit" variant="primary" size="sm" off={approve.pending}>
              {approve.pending ? "Approving…" : "Approve and run"}
            </ActionButton>
          </form>
        </td>
      </tr>
      {approve.error || problem ? (
        <tr>
          <td colSpan={4} className="act-adm-error-cell">
            <FieldError id={problemId} problem={problem} />
            <ActionError error={approve.error} />
          </td>
        </tr>
      ) : null}
    </>
  );
}

// ---- Repositories ----

function Repositories({ data }: { data: GitHubPage }) {
  return (
    <AdminCard title="Repositories">
      <p>
        <strong>Run new PR commits</strong>: Act-CI checks GitHub every {data.settings.poll_seconds} seconds and runs
        each new pull request commit once. A newer commit replaces the older run of the same PR. Pull requests already
        open when you turn this on only run after their next commit. <strong>Post results</strong>: shows each run's
        result on its commit in GitHub.
      </p>
      {data.repos.length ? (
        <TableBox label="Repositories table">
          <thead>
            <tr>
              <th scope="col" className="act-c-fill">
                Repository
              </th>
              <th scope="col">GitHub</th>
              <th scope="col">Run new PR commits</th>
              <th scope="col">Post results</th>
              <th scope="col" className="act-c-act">
                <span className="om-sr">Save</span>
              </th>
            </tr>
          </thead>
          <tbody>
            {data.repos.map((repo) => (
              <RepoRow key={repo.id} repo={repo} />
            ))}
          </tbody>
        </TableBox>
      ) : (
        <EmptyState>Add a repository first.</EmptyState>
      )}
    </AdminCard>
  );
}

function RepoRow({ repo }: { repo: GitHubRepo }) {
  const save = useSaveGitHubRepo(repo.id);
  const toast = useToast();
  // Each box shows the server's value until ticked or unticked; a save sends only those.
  const autoRun = useDraft(repo.pr_auto_run);
  const statuses = useDraft(repo.post_statuses);
  const usable = repo.github_repo !== null;
  const submit = () => {
    const sent = [autoRun.edit, statuses.edit] as const;
    void save.run(
      {
        ...(autoRun.dirty ? { pr_auto_run: autoRun.value } : {}),
        ...(statuses.dirty ? { post_statuses: statuses.value } : {}),
      },
      {
        onSuccess: () => {
          autoRun.settle(sent[0]);
          statuses.settle(sent[1]);
          toast.success(`Saved ${repo.name}'s GitHub options`);
        },
      },
    );
  };
  return (
    <>
      <tr>
        <td className="act-c-fill">
          <span className="act-clip" title={repo.name}>
            {repo.name}
          </span>
        </td>
        <td className="act-adm-mono-sm" data-label="GitHub">
          {repo.github_repo ? (
            <span className="act-clip act-adm-gh" title={repo.github_repo}>
              {repo.github_repo}
            </span>
          ) : (
            "Not a github.com URL"
          )}
        </td>
        <td data-label="Run new PR commits">
          <input
            type="checkbox"
            aria-label={`Run new PR commits for ${repo.name}`}
            checked={autoRun.value}
            disabled={!usable}
            onChange={(e) => autoRun.set(e.target.checked)}
          />
        </td>
        <td data-label="Post results">
          <input
            type="checkbox"
            aria-label={`Post results for ${repo.name}`}
            checked={statuses.value}
            disabled={!usable}
            onChange={(e) => statuses.set(e.target.checked)}
          />
        </td>
        <td className="act-c-act">
          <ActionButton
            size="sm"
            off={!usable || save.pending}
            onClick={() => void submit()}
            aria-label={`Save GitHub options for ${repo.name}`}
          >
            {save.pending ? "Saving…" : "Save"}
          </ActionButton>
        </td>
      </tr>
      {save.error ? (
        <tr>
          <td colSpan={5} className="act-adm-error-cell">
            <ActionError error={save.error} />
          </td>
        </tr>
      ) : null}
    </>
  );
}

// ---- Tokens and webhook (write-only secrets) ----

function TokensForm({ settings }: { settings: GitHubSettings }) {
  const save = useSaveGitHubTokens();
  const toast = useToast();
  // The secrets are only ever in these fields' state: never cached or stored, cleared once saved.
  const [readToken, setReadToken] = useState("");
  const [statusToken, setStatusToken] = useState("");
  const [clearRead, setClearRead] = useState(false);
  const [clearStatus, setClearStatus] = useState(false);
  // The server's link until edited; sent only when edited, so a save never undoes a newer one.
  const baseUrl = useDraft(settings.public_base_url);
  const submit = (event: FormEvent) => {
    event.preventDefault();
    const sent = baseUrl.edit;
    void save.run(
      {
        read_token: readToken,
        clear_read_token: clearRead,
        status_token: statusToken,
        clear_status_token: clearStatus,
        ...(baseUrl.dirty ? { public_base_url: baseUrl.value } : {}),
      },
      {
        onSuccess: () => {
          setReadToken("");
          setStatusToken("");
          setClearRead(false);
          setClearStatus(false);
          baseUrl.settle(sent);
          toast.success("GitHub settings saved");
        },
      },
    );
  };
  return (
    <section className="om-card" aria-labelledby="gh-tokens-title">
      <div className="om-card-h">
        <h2 className="om-card-t" id="gh-tokens-title">
          GitHub tokens
        </h2>
      </div>
      <form onSubmit={submit} autoComplete="off" noValidate>
        <div className="om-card-b act-adm-body">
          <p>
            Two separate fine-grained tokens. Both are encrypted at rest, never shown again, never given to workflows,
            and masked in logs.
          </p>
          <div className="act-adm-grid-tokens">
            <div className="act-adm-stack">
              <label htmlFor="gh-read-token" className="om-label">
                Pull request token (read-only) <Saved saved={settings.has_read_token} />
              </label>
              <input
                id="gh-read-token"
                type="password"
                name="read_token"
                autoComplete="new-password"
                data-1p-ignore=""
                data-lpignore="true"
                className="om-fld om-mono"
                placeholder={settings.has_read_token ? "Leave blank to keep" : "github_pat_..."}
                aria-describedby="gh-read-token-hint"
                value={readToken}
                onChange={(e) => setReadToken(e.target.value)}
              />
              <span className="om-hint" id="gh-read-token-hint">
                Repository permission <span className="om-mono">Pull requests: Read-only</span>. Optional for public
                repositories, but without it GitHub allows only 60 checks an hour.
              </span>
              {settings.has_read_token ? (
                <label className="om-hint act-adm-check">
                  <input type="checkbox" checked={clearRead} onChange={(e) => setClearRead(e.target.checked)} /> Remove
                  this token
                </label>
              ) : null}
            </div>
            <div className="act-adm-stack">
              <label htmlFor="gh-status-token" className="om-label">
                Commit status token <Saved saved={settings.has_status_token} />
              </label>
              <input
                id="gh-status-token"
                type="password"
                name="status_token"
                autoComplete="new-password"
                data-1p-ignore=""
                data-lpignore="true"
                className="om-fld om-mono"
                placeholder={settings.has_status_token ? "Leave blank to keep" : "github_pat_..."}
                aria-describedby="gh-status-token-hint"
                value={statusToken}
                onChange={(e) => setStatusToken(e.target.value)}
              />
              <span className="om-hint" id="gh-status-token-hint">
                Only <span className="om-mono">Commit statuses: Read and write</span>. Needed to post results.
              </span>
              {settings.has_status_token ? (
                <label className="om-hint act-adm-check">
                  <input type="checkbox" checked={clearStatus} onChange={(e) => setClearStatus(e.target.checked)} />{" "}
                  Remove this token
                </label>
              ) : null}
            </div>
          </div>
          <div className="act-adm-stack">
            <label htmlFor="gh-base-url" className="om-label">
              Link results to (optional)
            </label>
            <input
              id="gh-base-url"
              type="text"
              name="public_base_url"
              className="om-fld om-mono"
              placeholder="https://ci.example.com"
              aria-describedby="gh-base-url-hint"
              value={baseUrl.value}
              onChange={(e) => baseUrl.set(e.target.value)}
            />
            <span className="om-hint" id="gh-base-url-hint">
              The address people use to open Act-CI. If set, results on GitHub link to the run page. Leave blank for no
              link, for example when Act-CI is only on your private network.
            </span>
          </div>
          <ActionError error={save.error} />
          <div className="act-adm-actions">
            <ActionButton type="submit" off={save.pending}>
              {save.pending ? "Saving…" : "Save GitHub tokens"}
            </ActionButton>
          </div>
        </div>
      </form>
    </section>
  );
}

function WebhookForm({ settings }: { settings: GitHubSettings }) {
  const save = useSaveWebhook();
  const toast = useToast();
  const [secret, setSecret] = useState("");
  // The server's state until ticked or unticked; sent only then.
  const enabled = useDraft(settings.webhook_enabled);
  const submit = (event: FormEvent) => {
    event.preventDefault();
    const sent = enabled.edit;
    void save.run(
      { ...(enabled.dirty ? { enabled: enabled.value } : {}), secret },
      {
        onSuccess: () => {
          setSecret("");
          enabled.settle(sent);
          toast.success("Webhook settings saved");
        },
      },
    );
  };
  return (
    <section className="om-card" aria-labelledby="gh-webhook-title">
      <div className="om-card-h">
        <h2 className="om-card-t" id="gh-webhook-title">
          Webhook (optional)
        </h2>
        {settings.webhook_enabled ? (
          <span className="om-st om-st-ok">On</span>
        ) : (
          <span className="om-st om-st-open">Off</span>
        )}
      </div>
      <form onSubmit={submit} autoComplete="off" noValidate>
        <div className="om-card-b act-adm-body">
          <p className="act-adm-wrap">
            Only if GitHub can reach this server. Starts PR runs as soon as GitHub sends an event, instead of waiting for
            the next check. The same rules apply, including fork approvals. Webhook address:{" "}
            <span className="om-mono">{settings.webhook_path}</span>, content type{" "}
            <span className="om-mono">application/json</span>, event <span className="om-mono">Pull requests</span>.
            Expose only this path, never the whole app: see the README.
          </p>
          <div className="act-adm-grid-3">
            <div className="act-adm-stack">
              <label htmlFor="gh-webhook-secret" className="om-label">
                Webhook secret <Saved saved={settings.has_webhook_secret} />
              </label>
              <input
                id="gh-webhook-secret"
                type="password"
                name="webhook_secret"
                autoComplete="new-password"
                data-1p-ignore=""
                data-lpignore="true"
                className="om-fld om-mono"
                placeholder={settings.has_webhook_secret ? "Leave blank to keep" : "At least 16 characters"}
                aria-describedby="gh-webhook-secret-hint"
                value={secret}
                onChange={(e) => setSecret(e.target.value)}
              />
              <span className="om-hint" id="gh-webhook-secret-hint">
                Use the same secret in GitHub. Requests without a valid signature are refused.
              </span>
            </div>
            <fieldset className="act-adm-stack act-adm-fieldset">
              <legend className="om-label">Accept webhooks</legend>
              <label className="act-adm-check">
                <input type="checkbox" checked={enabled.value} onChange={(e) => enabled.set(e.target.checked)} /> Turn the
                webhook on
              </label>
            </fieldset>
          </div>
          <ActionError error={save.error} />
          <div className="act-adm-actions">
            <ActionButton type="submit" off={save.pending}>
              {save.pending ? "Saving…" : "Save webhook"}
            </ActionButton>
          </div>
        </div>
      </form>
    </section>
  );
}

// ---- Recent pull request commits ----

function Recent({ commits }: { commits: PrCommit[] }) {
  return (
    <section className="om-card act-adm-flush" aria-labelledby="gh-recent-title">
      <div className="om-card-h">
        <h2 className="om-card-t" id="gh-recent-title">
          Recent pull request commits
        </h2>
      </div>
      {commits.length ? (
        <TableBox label="Recent commits table">
          <thead>
            <tr>
              <th scope="col" className="act-c-fill">
                Repository
              </th>
              <th scope="col">PR</th>
              <th scope="col">From</th>
              <th scope="col">State</th>
              <th scope="col" className="act-c-opt">
                Approved by
              </th>
              <th scope="col">Run</th>
            </tr>
          </thead>
          <tbody>
            {commits.map((c) => (
              <tr key={c.id}>
                <td className="act-c-fill">
                  <span className="act-stack">
                    <span className="act-clip" title={c.repo_name}>
                      {c.repo_name}
                    </span>
                    {/* The Approved by column's, while it's gone. */}
                    {c.approved_by ? (
                      <span className="act-line-2 act-alt">
                        Approved by {c.approved_by} · <UtcTime iso={c.approved_at} date />
                      </span>
                    ) : null}
                  </span>
                </td>
                <td className="om-mono" data-label="PR">
                  <span className="act-stack">
                    #{c.pr_number}
                    <Commit sha={c.head_sha} />
                  </span>
                </td>
                <td data-label="From">
                  {c.is_fork ? (
                    <span className="om-mark om-m-block">fork</span>
                  ) : (
                    <span className="om-mark om-m-all">same repository</span>
                  )}
                </td>
                <td data-label="State">{c.state.replace(/_/g, " ")}</td>
                <td className="act-c-opt" data-label="Approved by">
                  {c.approved_by ? (
                    <span className="act-stack">
                      <span className="act-clip act-adm-approver-name" title={c.approved_by}>
                        {c.approved_by}
                      </span>
                      <span className="act-line-2">
                        <UtcTime iso={c.approved_at} date />
                      </span>
                    </span>
                  ) : null}
                </td>
                <td data-label="Run">
                  {c.run_id ? (
                    <AppLink className="om-link om-mono" href={`/runs/${encodeURIComponent(c.run_id)}`}>
                      {c.run_id}
                    </AppLink>
                  ) : null}
                </td>
              </tr>
            ))}
          </tbody>
        </TableBox>
      ) : (
        <div className="act-adm-padded">
          <EmptyState>No pull request commits yet.</EmptyState>
        </div>
      )}
    </section>
  );
}
