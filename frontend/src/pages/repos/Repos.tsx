// Repositories (ACT-48): runner slots, the Git connection, add and edit a repository (?edit=id),
// the configured repositories with Run HEAD, Limits, Schedules and Hold to remove, and the
// dependency cache.

import { useEffect, useId, useRef, useState, type FormEvent, type ReactNode } from "react";
import { flushSync } from "react-dom";
import { useNavigate, useSearchParams } from "react-router";
import { ActionError } from "../../components/ActionError";
import { PageLoading } from "../../components/Loading";
import { PageError, RefreshNote } from "../../components/PageError";
import { ActionButton, focusIfLost } from "../../components/ActionButton";
import { HoldAction } from "../../components/HoldAction";
import { PageHead } from "../../components/repos/RepoParts";
import { TableBox } from "../TableBox";
import { useRefreshError } from "../../lib/data";
import { FieldError, focusFirstInvalid, hasProblems, invalidProps, type FieldProblems } from "../fieldErrors";
import { AppLink } from "../../lib/links";
import { useGo } from "../../lib/nav";
import { usePageTitle } from "../../lib/page";
import {
  formatBytes,
  useClearDependencyCache,
  useRemoveRepo,
  useRepos,
  useRunRepoHead,
  useSaveGitConnection,
  useSaveRepo,
  type CredentialType,
  type GitConnection,
  type Repo,
  type RepoSlot,
  type Repos,
  type RunnerBuildMode,
} from "../../lib/repos";
import {
  followServer,
  initialRepoForm,
  repoFormBody,
  repoFormProblems,
  repoServerProblem,
  sameRepoForm,
  type RepoField,
  type RepoFormState,
} from "./repoForm";
import { toast } from "../../lib/toasts";
import { Mark, Select, Switch, Textarea } from "../../omakase";
import "./repos.css";

export function Component() {
  usePageTitle("Repositories");
  const repos = useRepos();
  const refreshError = useRefreshError(repos);
  const [params] = useSearchParams();
  const edit = params.get("edit");
  const data = repos.data;
  return (
    <div className="act-rp">
      <PageHead title="Repositories" sub="Clone targets, runner container images, timeouts and encrypted workflow secrets.">
        {data ? <Slots slots={data.slots} /> : null}
      </PageHead>
      <RefreshNote error={refreshError} />
      {data ? (
        <ReposContent data={data} edit={edit} />
      ) : repos.isError ? (
        <PageError error={repos.error} onRetry={() => void repos.refetch()} retrying={repos.isFetching} />
      ) : (
        <PageLoading lines={6} />
      )}
    </div>
  );
}

// ---- Runner slots ----

const SLOT_GLYPHS: Record<RepoSlot["state"], [string, string]> = {
  ready: ["om-st-ok", "Ready"],
  busy: ["om-st-prog", "Busy"],
  cleaning: ["om-st-spec", "Cleaning up"],
  unavailable: ["om-st-ret", "Unavailable"],
  off: ["om-st-open", "Runner off"],
};

function Slots({ slots }: { slots: RepoSlot[] }) {
  return (
    <ul className="act-rp-slots" aria-label="Runner slots">
      {slots.map((slot) => {
        const [glyph, label] = SLOT_GLYPHS[slot.state] ?? ["om-st-open", slot.state];
        return (
          <li key={slot.slot_id} className="om-card act-rp-slot" data-slot-state={slot.state} title={slot.detail}>
            <span className={`om-st ${glyph}`} aria-hidden="true" />
            <span>
              <span className="om-mono">{slot.slot_id}</span> · {label}
              {slot.run_id ? (
                <>
                  {" · "}
                  <AppLink href={`/runs/${encodeURIComponent(slot.run_id)}`} className="om-link om-mono">
                    {slot.run_id}
                  </AppLink>
                </>
              ) : null}
            </span>
            {slot.state === "unavailable" ? <span className="act-rp-subtle">{slot.detail}</span> : null}
          </li>
        );
      })}
    </ul>
  );
}

// ---- The page's sections ----

function ReposContent({ data, edit }: { data: Repos; edit: string | null }) {
  const found = edit === null ? null : (data.repos.find((r) => String(r.id) === edit) ?? null);
  // The repository being edited, kept when it's removed meanwhile (elsewhere, or from the table
  // below), so what's typed isn't swapped for an empty "add" form.
  const lastEdit = useRef<Repo | null>(null);
  if (found) lastEdit.current = found;
  else if (edit === null || lastEdit.current?.id !== Number(edit)) lastEdit.current = null;
  const editRepo = found ?? lastEdit.current;
  // A fresh form after each add, or when the repository being edited changes.
  const [added, setAdded] = useState(0);
  const formKey = editRepo ? `edit-${editRepo.id}` : `add-${added}`;
  // Every form mounted after the page's first render takes focus on its heading: the one before
  // held the focus (its Save or Discard button, or an Edit link), and it's gone.
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
  }, []);
  return (
    <>
      <GitConnectionCard connection={data.git_connection} />
      <RepoForm
        key={formKey}
        data={data}
        repo={editRepo}
        removed={editRepo !== null && found === null}
        focus={mounted.current}
        missingEdit={edit !== null && editRepo === null ? edit : null}
        onAdded={() => setAdded((n) => n + 1)}
      />
      <RepoTable data={data} editing={editRepo?.id ?? null} />
      {data.dependency_cache ? <DependencyCacheCard cache={data.dependency_cache} /> : null}
    </>
  );
}

// ---- Git connection ----

function GitConnectionCard({ connection }: { connection: GitConnection }) {
  const save = useSaveGitConnection();
  // The picker follows the saved type while it's unchanged; Disconnect is offered only while
  // connected, so it falls back to the saved type when the connection goes away elsewhere.
  const savedType: GitConnection["type"] = connection.type === "deploy_key" ? "deploy_key" : "token";
  const [type, setType] = useState<GitConnection["type"]>(savedType);
  const [baseType, setBaseType] = useState(savedType);
  if (savedType !== baseType) {
    setBaseType(savedType);
    if (type === baseType) setType(savedType);
  }
  if (type === "none" && !connection.configured) setType(savedType);
  const [value, setValue] = useState("");
  const typeId = useId();
  const valueId = useId();

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (save.pending) return;
    const sent = type;
    void save.run({ type: sent, value }, {
      onSuccess: (saved) => {
        setValue("");
        setType(saved.type === "deploy_key" ? "deploy_key" : "token");
        toast.success(sent === "none" ? "Git connection removed" : "Global Git connection saved");
      },
    });
  };

  return (
    <section className="om-card" aria-labelledby={`${typeId}-t`}>
      <div className="om-card-h">
        <h2 className="om-card-t" id={`${typeId}-t`}>
          Git account connection
        </h2>
        {connection.configured ? (
          <span className="om-st om-st-ok">Connected · {connection.type.replace("_", " ")}</span>
        ) : (
          <span className="om-st om-st-open">Not connected</span>
        )}
      </div>
      <form onSubmit={submit} noValidate>
        <div className="om-card-b act-rp-body">
          <p className="act-rp-text">
            Set one read-only GitHub credential here and every repository can use it, so you never paste a token again per
            repo. Repositories left on <span className="om-mono">global</span> inherit this connection.
          </p>
          <div className="act-rp-grid-3">
            <div className="act-rp-stack">
              <label htmlFor={typeId} className="om-label">
                Credential type
              </label>
              <Select
                id={typeId}
                value={type}
                onChange={(e) => setType(e.target.value as GitConnection["type"])}
                aria-describedby={`${typeId}-h`}
              >
                <option value="token">HTTPS access token</option>
                <option value="deploy_key">SSH deploy key</option>
                {connection.configured ? <option value="none">Disconnect</option> : null}
              </Select>
              <span className="om-hint" id={`${typeId}-h`}>
                A fine-grained token with read-only Contents on every repo you run.
              </span>
            </div>
            <div className="act-rp-stack">
              <label htmlFor={valueId} className="om-label">
                Token or private key
              </label>
              <Textarea
                id={valueId}
                rows={2}
                className="om-mono"
                value={value}
                onChange={(e) => setValue(e.target.value)}
                disabled={type === "none"}
                autoComplete="off"
                spellCheck={false}
                aria-describedby={`${valueId}-h`}
                placeholder={
                  connection.configured && type === connection.type
                    ? "Leave blank to keep the saved credential"
                    : "github_pat_... or -----BEGIN OPENSSH PRIVATE KEY-----"
                }
              />
              <span className="om-hint" id={`${valueId}-h`}>
                Encrypted at rest, never shown again, masked in run logs.
              </span>
            </div>
          </div>
          <ActionError error={save.error} />
          <div className="act-rp-actions">
            <ActionButton type="submit" off={save.pending}>
              {save.pending ? "Saving…" : type === "none" ? "Disconnect" : "Save Git connection"}
            </ActionButton>
          </div>
        </div>
      </form>
    </section>
  );
}

// ---- Add or edit a repository ----

const CREDENTIAL_CHOICES: { value: CredentialType; title: string; hint: (connected: boolean) => string }[] = [
  {
    value: "global",
    title: "Use the Git account connection",
    hint: (connected) =>
      connected
        ? "Reuses the connection above; paste nothing."
        : "No global credential saved yet; this repo will fail to clone a private repository until you connect one above.",
  },
  { value: "none", title: "Public repository", hint: () => "Clone anonymously without a token or SSH key." },
  { value: "token", title: "Per-repo HTTPS token", hint: () => "Override the connection for this repository only." },
  { value: "deploy_key", title: "Per-repo SSH deploy key", hint: () => "Read-only private key passed to git outside the workspace." },
];

function credentialPlaceholder(form: RepoFormState, repo: Repo | null): string {
  const perRepo = form.credential_type === "token" || form.credential_type === "deploy_key";
  if (repo?.has_credential && form.credential_type === repo.credential_type) return "Leave blank to keep existing encrypted credential";
  if (form.credential_type === "deploy_key") return "-----BEGIN OPENSSH PRIVATE KEY-----";
  if (perRepo) return "github_pat_...";
  return "Only for per-repo token or deploy key; leave blank to use the Git account connection";
}

function RepoForm({
  data,
  repo,
  removed,
  focus,
  missingEdit,
  onAdded,
}: {
  data: Repos;
  repo: Repo | null;
  /** The repository being edited was removed meanwhile: what's typed stays, Save is off. */
  removed: boolean;
  /** Take focus on the heading when the form appears. */
  focus: boolean;
  missingEdit: string | null;
  onAdded: () => void;
}) {
  const save = useSaveRepo();
  const navigate = useNavigate();
  // What's typed stays while the list refreshes; a field follows the server only while unchanged.
  const server = initialRepoForm(data, repo);
  const [form, setForm] = useState(server);
  const [base, setBase] = useState(server);
  if (!removed && !sameRepoForm(server, base)) {
    setBase(server);
    setForm(followServer(form, base, server));
  }
  const [problem, setProblem] = useState<string | null>(null);
  // Each field's problem, under it: the form's own checks, then the server's (repoServerProblem).
  const [problems, setProblems] = useState<FieldProblems<RepoField>>({});
  const saveProblem = repoServerProblem(save.error);
  const shown: FieldProblems<RepoField> = saveProblem ? { ...problems, [saveProblem.field]: saveProblem.problem } : problems;
  const formEl = useRef<HTMLFormElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const id = useId();
  const f = (name: string) => `${id}-${name}`;
  const set = <K extends keyof RepoFormState>(key: K, value: RepoFormState[K]) => {
    setForm((old) => ({ ...old, [key]: value }));
    // Changing a field clears its problem (the credential's type counts for its secret).
    const field = (key === "credential_type" ? "credential_value" : key) as RepoField;
    setProblems((old) => {
      if (!(field in old)) return old;
      const next = { ...old };
      delete next[field];
      return next;
    });
    if (saveProblem?.field === field) save.reset();
  };
  // The server's answer is about one field: once it shows there, take the user to it.
  const focusedFor = useRef<unknown>(null);
  const aboutAField = saveProblem !== null;
  useEffect(() => {
    if (!aboutAField || focusedFor.current === save.error) return;
    focusedFor.current = save.error;
    focusFirstInvalid(formEl.current);
  }, [save.error, aboutAField]);
  /** A field's problem linked to it (aria-invalid, aria-describedby), with its hint if it has one. */
  const check = (field: RepoField, fieldId: string, hint = true) => invalidProps(shown[field], `${fieldId}-e`, hint ? `${fieldId}-h` : undefined);
  const allowDind = data.defaults.allow_dind_jobs;

  // Edit was clicked, or the form before this one was saved or discarded: bring the form into
  // view, with focus on its heading. Once, when the form appears (it's keyed by the repository),
  // never on a refresh.
  const editing = repo !== null;
  useEffect(() => {
    const el = heading.current;
    if (!el || !(focus || (editing && document.activeElement?.closest("main")))) return;
    el.focus({ preventScroll: true });
    el.scrollIntoView?.({ block: "start", behavior: "auto" });
  }, []);

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (save.pending || removed) return;
    const el = event.currentTarget;
    const found = repoFormProblems(form, base, repo, data.defaults);
    flushSync(() => setProblems(found));
    if (hasProblems(found)) {
      setProblem(null);
      save.reset();
      focusFirstInvalid(el);
      return;
    }
    const result = repoFormBody(form, base, repo, allowDind);
    if ("problem" in result) {
      setProblem(result.problem);
      save.reset();
      return;
    }
    setProblem(null);
    void save.run(
      { id: repo?.id ?? null, body: result.body },
      {
        onSuccess: () => {
          if (repo) {
            toast.success("Repository updated");
            void navigate("/repos");
          } else {
            toast.success("Repository saved");
            onAdded();
          }
        },
      },
    );
  };

  const savedKeys = repo?.secret_keys ?? [];
  return (
    <section className="om-card" aria-labelledby={f("title")}>
      <div className="om-card-h">
        <h2 className="om-card-t act-rp-focus" id={f("title")} ref={heading} tabIndex={-1}>
          {repo ? `Edit repository · ${repo.name}` : "Add repository"}
        </h2>
        {repo ? <Mark kind="feature">editing</Mark> : null}
      </div>
      <form ref={formEl} onSubmit={submit} noValidate>
        <div className="om-card-b act-rp-body">
          {removed ? (
            <div className="om-alert" role="alert">
              <span>This repository was removed, so these edits can't be saved. What you typed stays until you leave.</span>
            </div>
          ) : null}
          {missingEdit !== null ? (
            <p className="om-hint" role="status">
              Repository id={missingEdit} wasn't found, so this form adds a new repository.
            </p>
          ) : null}
          <div className="act-rp-grid-3">
            <Stack
              id={f("name")}
              label="Repository name"
              hint="Letters, digits, dots, dashes and underscores, up to 128. Used by API callers and MCP agents when triggering runs."
              error={shown.name}
            >
              <input
                id={f("name")}
                className="om-fld om-mono"
                required
                value={form.name}
                onChange={(e) => set("name", e.target.value)}
                placeholder="my-service"
                autoComplete="off"
                spellCheck={false}
                {...check("name", f("name"))}
              />
            </Stack>
            <Stack
              id={f("url")}
              label="Git clone URL"
              hint="Cloned read-only into a fresh workspace per run, never pushed back."
              error={shown.git_url}
            >
              <input
                id={f("url")}
                className="om-fld om-mono"
                required
                value={form.git_url}
                onChange={(e) => set("git_url", e.target.value)}
                placeholder="https://github.com/owner/repo.git"
                autoComplete="off"
                spellCheck={false}
                {...check("git_url", f("url"))}
              />
            </Stack>
          </div>

          <fieldset className="act-rp-stack">
            <legend className="om-label">Read-only clone credential</legend>
            <div className="act-rp-radios">
              {CREDENTIAL_CHOICES.map((choice) => (
                <label key={choice.value} className="act-rp-radio">
                  <span className="act-rp-radio-row">
                    <input
                      type="radio"
                      name={f("cred")}
                      value={choice.value}
                      checked={form.credential_type === choice.value}
                      onChange={() => set("credential_type", choice.value)}
                    />
                    {choice.title}
                  </span>
                  <span className="om-hint">{choice.hint(data.git_connection.configured)}</span>
                </label>
              ))}
            </div>
          </fieldset>

          <div className="act-rp-stack">
            <label htmlFor={f("cred-val")} className="om-label">
              Credential secret{" "}
              {repo?.has_credential ? <Mark kind="security">encrypted on disk</Mark> : null}
            </label>
            <Textarea
              id={f("cred-val")}
              rows={2}
              className="om-mono"
              value={form.credential_value}
              onChange={(e) => set("credential_value", e.target.value)}
              placeholder={credentialPlaceholder(form, repo)}
              autoComplete="off"
              spellCheck={false}
              {...check("credential_value", f("cred-val"), false)}
            />
            <FieldError id={`${f("cred-val")}-e`} problem={shown.credential_value} />
          </div>

          <div className="act-rp-grid-3-rev">
            <Stack id={f("image")} label="Default runner container image" error={shown.default_image}>
              <input
                id={f("image")}
                className="om-fld om-mono"
                required
                value={form.default_image}
                onChange={(e) => set("default_image", e.target.value)}
                spellCheck={false}
                {...check("default_image", f("image"), false)}
              />
            </Stack>
            <Stack id={f("timeout")} label="Run timeout (seconds)" error={shown.timeout_seconds}>
              <input
                id={f("timeout")}
                type="text"
                inputMode="numeric"
                className="om-fld om-mono"
                required
                value={form.timeout_seconds}
                onChange={(e) => set("timeout_seconds", e.target.value)}
                {...check("timeout_seconds", f("timeout"), false)}
              />
            </Stack>
          </div>

          <Stack
            id={f("secrets")}
            label="Workflow secrets"
            hint={
              <>
                One <span className="om-mono">KEY=VALUE</span> per line. Encrypted at rest, never returned by the API, and masked in
                run logs.
                {savedKeys.length ? (
                  <>
                    {" "}
                    Stored keys: <span className="om-mono">{savedKeys.join(", ")}</span>.
                  </>
                ) : null}
              </>
            }
          >
            <Textarea
              id={f("secrets")}
              rows={3}
              className="om-mono"
              value={form.secrets_text}
              onChange={(e) => set("secrets_text", e.target.value)}
              placeholder={"NPM_TOKEN=...\nTEST_API_KEY=..."}
              autoComplete="off"
              spellCheck={false}
              aria-describedby={`${f("secrets")}-h`}
            />
          </Stack>

          <div className="act-rp-stack">
            <label htmlFor={f("branch-secrets")} className="om-label">
              Default branch only secrets
            </label>
            <Textarea
              id={f("branch-secrets")}
              rows={2}
              className="om-mono"
              value={form.default_branch_secrets_text}
              onChange={(e) => set("default_branch_secrets_text", e.target.value)}
              placeholder="DEPLOY_TOKEN=..."
              autoComplete="off"
              spellCheck={false}
              aria-describedby={`${f("branch-secrets")}-h`}
            />
            <span className="om-hint" id={`${f("branch-secrets")}-h`}>
              Same format. Use this for deploy keys and anything a branch must not read. Only runs of the latest commit on the
              default branch get these, as the Git server reports it. Runs of other branches, tags or older commits, and runs with
              an overlay or replacement workflow, don't.
            </span>
            {savedKeys.length ? (
              <>
                <div className="act-rp-marks" role="group" aria-label="Stored secrets that are default branch only">
                  {savedKeys.map((key) => (
                    <label key={key} className="act-rp-check">
                      <input
                        type="checkbox"
                        className="om-chk"
                        checked={form.marks.includes(key)}
                        onChange={(e) =>
                          set("marks", e.target.checked ? [...form.marks, key] : form.marks.filter((k) => k !== key))
                        }
                      />
                      <span className="om-mono">{key}</span>
                    </label>
                  ))}
                </div>
                <span className="om-hint">Ticked stored secrets are default branch only.</span>
              </>
            ) : null}
          </div>

          <Stack
            id={f("networks")}
            label="Private networks jobs may reach"
            error={shown.job_allowed_networks}
            hint={
              <>
                With the included Compose files, jobs can't reach private networks, the tailnet, link-local or cloud metadata
                addresses
                {data.defaults.server_job_networks.length ? (
                  <>
                    , except <span className="om-mono">{data.defaults.server_job_networks.join(", ")}</span> for every repository
                  </>
                ) : null}
                . List IP addresses or networks this repository's jobs need, such as a private package server, one per line. Leave
                empty if unsure.
              </>
            }
          >
            <Textarea
              id={f("networks")}
              rows={2}
              className="om-mono"
              value={form.job_allowed_networks}
              onChange={(e) => set("job_allowed_networks", e.target.value)}
              placeholder={"192.168.1.20\n10.0.5.0/24"}
              spellCheck={false}
              {...check("job_allowed_networks", f("networks"))}
            />
          </Stack>

          <Stack
            id={f("build")}
            label="Build the runner image from the repository"
            hint={
              <>
                Before each run, build <span className="om-mono">.act-ci/runner.Dockerfile</span> from the commit, with the{" "}
                <span className="om-mono">.act-ci</span> folder as the build context, and use it instead of the default runner
                image. It's rebuilt only when a file in that folder changes. Fork pull request runs never build: they use the
                default runner image.
              </>
            }
          >
            <Select
              id={f("build")}
              value={form.runner_build}
              onChange={(e) => set("runner_build", e.target.value as RunnerBuildMode)}
              aria-describedby={`${f("build")}-h`}
            >
              <option value="off">Off</option>
              <option value="fail">On; if the build fails, fail the run (recommended)</option>
              <option value="fallback">On; if the build fails, use the default runner image</option>
            </Select>
          </Stack>

          <Stack
            id={f("reuse")}
            label="Reuse a recent passing result (hours, 0 = off)"
            error={shown.reuse_hours}
            hint={
              <>
                If an identical run passed within this many hours, show its result instead of running again. Everything must
                match: commit, workflow, event, job, overlay, secrets, runner image, act version and limits. Deployments always run.
                Actions like <span className="om-mono">@v4</span> and outside services can still change, so leave this off if that
                matters.
              </>
            }
          >
            <input
              id={f("reuse")}
              type="text"
              inputMode="numeric"
              className="om-fld om-mono"
              value={form.reuse_hours}
              onChange={(e) => set("reuse_hours", e.target.value)}
              {...check("reuse_hours", f("reuse"))}
            />
          </Stack>

          <div className="act-rp-grid-3">
            <Stack
              id={f("max")}
              label="Max active runs"
              error={shown.max_active_runs}
              hint="Most runs of this repository that run at the same time. Others wait, and runs of other repositories go first. Blank means no limit."
            >
              <input
                id={f("max")}
                type="text"
                inputMode="numeric"
                className="om-fld om-mono"
                value={form.max_active_runs}
                onChange={(e) => set("max_active_runs", e.target.value)}
                placeholder="No limit"
                {...check("max_active_runs", f("max"))}
              />
            </Stack>
            <Stack
              id={f("priority")}
              label="Queue priority"
              error={shown.queue_priority}
              hint={`From ${data.defaults.priority_min} to ${data.defaults.priority_max}, added to the token's priority. Each point lets a run go ahead of runs queued up to 10 minutes earlier.`}
            >
              <input
                id={f("priority")}
                type="text"
                className="om-fld om-mono"
                value={form.queue_priority}
                onChange={(e) => set("queue_priority", e.target.value)}
                {...check("queue_priority", f("priority"))}
              />
            </Stack>
          </div>

          <div className="om-panel act-rp-panel">
            <Switch
              checked={form.cancel_outdated_branches}
              onChange={(v) => set("cancel_outdated_branches", v)}
              title="Cancel outdated branch runs"
              description="A new run on a branch replaces older queued or running runs of the same workflow on that branch, and identical queued runs are merged. Never for HEAD, main, master, the default branch, tags or commit SHAs. Requests can still turn it off."
            />
            <div className="act-rp-narrow">
              <Stack
                id={f("branch")}
                label="Default branch"
                error={shown.default_branch}
                hint={
                  <>
                    Runs on it are never cancelled. <span className="om-mono">main</span> and{" "}
                    <span className="om-mono">master</span> never are either.
                  </>
                }
              >
                <input
                  id={f("branch")}
                  className="om-fld om-mono"
                  maxLength={255}
                  value={form.default_branch}
                  onChange={(e) => set("default_branch", e.target.value)}
                  placeholder="main"
                  spellCheck={false}
                  {...check("default_branch", f("branch"))}
                />
              </Stack>
            </div>
          </div>

          {allowDind ? (
            <div className="om-panel">
              <Switch
                checked={form.allow_dind}
                onChange={(v) => set("allow_dind", v)}
                title="Allow Docker inside workflow jobs (risky)"
                description={
                  <>
                    Exposes the isolated sidecar Docker daemon and shared temp mounts to workflow steps.{" "}
                    <span className="act-rp-risk">
                      Anyone who can push a branch of this repository can probably take over the server: the Docker sidecar is
                      privileged, so a job can reach Act-CI's master key, its database and every repository's secrets, and get
                      past the block on private networks. Only turn this on for a repository whose every branch you trust, on a
                      server that holds nothing else.
                    </span>
                  </>
                }
              />
            </div>
          ) : null}

          {savedKeys.length ? (
            <div className="om-panel">
              <Switch
                checked={form.replace_secrets}
                onChange={(v) => set("replace_secrets", v)}
                title="Replace existing secrets"
                description="Overwrite stored workflow secrets instead of merging new keys into the current set."
              />
            </div>
          ) : null}

          {problem ? (
            <div className="om-alert" role="alert">
              <span>{problem}</span>
            </div>
          ) : null}
          {/* A problem with one field shows there (shown); anything else here, by the Save button. */}
          <ActionError error={saveProblem ? null : save.error} />
          <div className="act-rp-actions">
            {repo ? (
              <AppLink href="/repos" className="om-btn om-btn-g">
                Discard edits
              </AppLink>
            ) : null}
            <ActionButton type="submit" variant="primary" off={save.pending || removed}>
              {save.pending ? "Saving…" : repo ? "Save changes" : "Save repository"}
            </ActionButton>
          </div>
        </div>
      </form>
    </section>
  );
}

/** A label above its control and a hint below, linked by id (the control sets aria-describedby). */
function Stack({
  id,
  label,
  hint,
  error,
  children,
}: {
  id: string;
  label: ReactNode;
  hint?: ReactNode;
  /** The field's problem, under it (its control links to `${id}-e`). */
  error?: string;
  children: ReactNode;
}) {
  return (
    <div className="act-rp-stack">
      <label htmlFor={id} className="om-label">
        {label}
      </label>
      {children}
      <FieldError id={`${id}-e`} problem={error} />
      {hint ? (
        <span className="om-hint" id={`${id}-h`}>
          {hint}
        </span>
      ) : null}
    </div>
  );
}

// ---- Configured repositories ----

function CredentialMark({ repo, connected }: { repo: Repo; connected: boolean }) {
  if (repo.credential_type === "none") return <Mark kind="all">public</Mark>;
  if (repo.credential_type === "global") return <Mark kind={connected ? "feature" : "blocking"}>account connection</Mark>;
  return <Mark kind="security">{repo.credential_type.replace("_", " ")}</Mark>;
}

function RepoTable({ data, editing }: { data: Repos; editing: number | null }) {
  const runHead = useRunRepoHead();
  const remove = useRemoveRepo();
  const go = useGo();
  const navigate = useNavigate();
  const heading = useRef<HTMLHeadingElement>(null);
  const allowDind = data.defaults.allow_dind_jobs;

  const onRun = (repo: Repo) => {
    if (runHead.pending) return;
    runHead.run(repo.id, {
      onSuccess: (started) => go(`/runs/${encodeURIComponent(started.run_id)}`),
      onError: (error) => {
        toast.error(`Couldn't start ${repo.name}: ${error.message}`);
        focusIfLost(heading.current);
      },
    });
  };
  const onRemove = (repo: Repo) => {
    if (remove.pending) return;
    remove.run(repo.id, {
      onSuccess: () => {
        toast.success("Repository removed");
        // Its row (and the focused button) is gone: the form takes focus when it was being
        // edited, the table's heading otherwise.
        if (editing === repo.id) void navigate("/repos");
        else heading.current?.focus();
      },
      onError: (error) => {
        toast.error(`Couldn't remove ${repo.name}: ${error.message}`);
        focusIfLost(heading.current);
      },
    });
  };

  return (
    <section className="om-card" aria-label="Configured repositories">
      <div className="om-card-h">
        <h2 className="om-card-t act-rp-focus" ref={heading} tabIndex={-1}>
          Configured repositories
        </h2>
        <span className="om-hint act-rp-meta">{data.repos.length} configured</span>
      </div>
      {data.repos.length ? (
        <TableBox label="Configured repositories table">
          <thead>
            <tr>
              <th className="act-c-fill">Repository</th>
              <th>Runner</th>
              <th className="act-c-opt">Queue</th>
              <th className="act-c-opt">Secrets</th>
              <th className="act-c-act">Actions</th>
            </tr>
          </thead>
          <tbody>
            {data.repos.map((r) => (
              <tr key={r.id}>
                <td className="act-c-fill">
                  {/* The name, cut with an ellipsis when long (whole in its title), over its credential
                      and clone URL. */}
                  <span className="act-stack">
                    <span className={`om-proj act-rp-proj act-rp-proj-${r.color}`}>
                      <span className="act-clip" title={r.name}>
                        {r.name}
                      </span>
                    </span>
                    <span className="act-rp-cred-line">
                      <CredentialMark repo={r} connected={data.git_connection.configured} />
                      <span className="om-mono act-rp-url act-clip" title={r.git_url}>
                        {r.git_url}
                      </span>
                    </span>
                    {/* The Queue and Secrets columns', while they're gone. */}
                    <span className="act-line-2 act-alt">
                      <span className="act-rp-cell-marks">
                        <span>Queue</span>
                        <QueueMarks repo={r} />
                        <span>
                          · Secrets: <SecretCount repo={r} />
                        </span>
                      </span>
                    </span>
                  </span>
                </td>
                <td data-label="Runner">
                  {/* The image over its timeout and options. */}
                  <span className="act-stack">
                    <span className="om-mono act-rp-xsmall act-rp-image act-clip" title={r.default_image}>
                      {r.default_image}
                    </span>
                    <span className="act-rp-cell-marks act-line-2">
                      <span className="om-mono act-rp-num">{r.timeout_seconds} s timeout</span>
                      {allowDind && r.allow_dind ? <Mark kind="feature">dind</Mark> : null}
                      {r.reuse_max_age_hours ? <Mark kind="all">reuse {r.reuse_max_age_hours}h</Mark> : null}
                      {r.runner_build !== "off" ? <Mark kind="feature">builds image</Mark> : null}
                    </span>
                  </span>
                </td>
                <td className="act-c-opt act-rp-small" data-label="Queue">
                  <span className="act-rp-cell-marks">
                    <QueueMarks repo={r} />
                  </span>
                </td>
                <td className="act-c-opt act-rp-num" data-label="Secrets">
                  <span className="act-rp-secrets">
                    <SecretCount repo={r} />
                  </span>
                </td>
                <td className="act-c-act">
                  <span className="act-acts act-rp-acts">
                    <ActionButton size="sm" off={runHead.pending} onClick={() => onRun(r)} aria-label={`Run HEAD of ${r.name}`}>
                      {runHead.pending && runHead.running === r.id ? "Starting…" : "Run HEAD"}
                    </ActionButton>
                    <AppLink href={`/repos?edit=${r.id}`} className="om-btn om-btn-g om-btn-sm" aria-label={`Edit ${r.name}`}>
                      Edit
                    </AppLink>
                    <AppLink href={`/repos/${r.id}/limits`} className="om-btn om-btn-g om-btn-sm" aria-label={`Limits of ${r.name}`}>
                      Limits
                    </AppLink>
                    <AppLink
                      href={`/repos/${r.id}/schedules`}
                      className="om-btn om-btn-g om-btn-sm"
                      aria-label={`Schedules of ${r.name}`}
                    >
                      Schedules
                    </AppLink>
                    <HoldAction
                      label="Hold to remove"
                      ariaLabel={`Hold to remove ${r.name}`}
                      busyAriaLabel={`Removing ${r.name}…`}
                      busyLabel="Removing…"
                      busy={remove.pending && remove.running === r.id}
                      disabled={remove.pending}
                      onConfirm={() => onRemove(r)}
                      confirm={{
                        title: `Remove ${r.name}?`,
                        body: "Its runs, logs, artifacts and schedules are deleted with it. This cannot be undone.",
                        action: "Remove",
                      }}
                    />
                  </span>
                </td>
              </tr>
            ))}
          </tbody>
        </TableBox>
      ) : (
        <div className="act-rp-pad-top">
          <div className="om-empty">No repositories configured yet. Fill in the form above to register your first Git repository.</div>
        </div>
      )}
    </section>
  );
}

// ---- Dependency cache ----

function DependencyCacheCard({ cache }: { cache: NonNullable<Repos["dependency_cache"]> }) {
  const clear = useClearDependencyCache();
  const onClear = () =>
    clear.run(undefined, {
      onSuccess: (done) => toast.success(`Cleared ${formatBytes(done.cleared_bytes)} from the dependency cache`),
      onError: (error) => toast.error(error.message || "The dependency cache could not be cleared"),
    });
  return (
    <section className="om-card" aria-label="Dependency cache">
      <div className="om-card-h">
        <h2 className="om-card-t">Dependency cache</h2>
        <span className="om-hint act-rp-meta">
          {formatBytes(cache.saved_bytes)} of {formatBytes(cache.max_bytes)}
        </span>
      </div>
      <div className="om-card-b act-rp-cache">
        {cache.problem ? <span className="om-st om-st-ret">Not working: {cache.problem}</span> : null}
        <span className="om-hint">
          Each repository has its own cache. Runs of the latest commit on a branch save to that branch's entries, and read them
          before the default branch's. If you clear it, later runs may be slower until it's filled again.
        </span>
        <HoldAction
          label="Hold to clear cache"
          busyLabel="Clearing…"
          busy={clear.pending}
          onConfirm={onClear}
          confirm={{
            title: "Clear the dependency cache?",
            body: "Every repository's cache is emptied. Later runs may be slower until it's filled again.",
            action: "Clear cache",
          }}
        />
      </div>
    </section>
  );
}

/** A repository's queue settings, as marks ("default" when it has none). */
function QueueMarks({ repo: r }: { repo: Repo }) {
  return (
    <>
      {r.max_active_runs == null && !r.queue_priority && !r.cancel_outdated_branches ? (
        <span className="act-rp-subtle">default</span>
      ) : null}
      {r.max_active_runs != null ? <Mark kind="all">max {r.max_active_runs}</Mark> : null}
      {r.queue_priority ? (
        <Mark kind="feature">priority {r.queue_priority > 0 ? `+${r.queue_priority}` : r.queue_priority}</Mark>
      ) : null}
      {r.cancel_outdated_branches ? <Mark kind="feature">cancels outdated</Mark> : null}
    </>
  );
}

/** How many secrets a repository has, and how many only reach its default branch. */
function SecretCount({ repo: r }: { repo: Repo }) {
  if (!r.secret_keys.length) return <span className="act-rp-subtle">0 keys</span>;
  return (
    <>
      {r.secret_keys.length} key(s)
      {r.default_branch_secret_keys.length ? ` · ${r.default_branch_secret_keys.length} default branch only` : ""}
    </>
  );
}
