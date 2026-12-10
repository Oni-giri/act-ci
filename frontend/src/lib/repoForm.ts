// The repository form's values and the body it sends (ACT-48), apart from the page so they can
// be tested on their own.

import { parseWhole, splitNetworks, type CredentialType, type Repo, type RepoCreate, type Repos, type RepoUpdate, type RunnerBuildMode } from "./repos";

export interface RepoFormState {
  name: string;
  git_url: string;
  credential_type: CredentialType;
  credential_value: string;
  default_image: string;
  timeout_seconds: string;
  secrets_text: string;
  default_branch_secrets_text: string;
  marks: string[];
  job_allowed_networks: string;
  runner_build: RunnerBuildMode;
  reuse_hours: string;
  max_active_runs: string;
  queue_priority: string;
  cancel_outdated_branches: boolean;
  default_branch: string;
  allow_dind: boolean;
  replace_secrets: boolean;
}

/** The form's first values: the repository's, or the server's defaults for a new one. */
export function initialRepoForm(data: Pick<Repos, "defaults">, repo: Repo | null): RepoFormState {
  return {
    name: repo?.name ?? "",
    git_url: repo?.git_url ?? "",
    credential_type: repo?.credential_type ?? "global",
    credential_value: "",
    default_image: repo?.default_image ?? data.defaults.default_image,
    timeout_seconds: String(repo?.timeout_seconds ?? data.defaults.timeout_seconds),
    secrets_text: "",
    default_branch_secrets_text: "",
    marks: repo?.default_branch_secret_keys ?? [],
    job_allowed_networks: (repo?.job_allowed_networks ?? []).join("\n"),
    runner_build: repo?.runner_build ?? "off",
    reuse_hours: String(repo?.reuse_max_age_hours ?? 0),
    max_active_runs: repo?.max_active_runs == null ? "" : String(repo.max_active_runs),
    queue_priority: String(repo?.queue_priority ?? 0),
    cancel_outdated_branches: repo?.cancel_outdated_branches ?? false,
    default_branch: repo?.default_branch ?? "",
    allow_dind: repo?.allow_dind ?? false,
    replace_secrets: false,
  };
}

const WHOLE_FIELDS = [
  ["timeout_seconds", "Run timeout must be a whole number of seconds"],
  ["reuse_hours", "Reuse hours must be a whole number"],
  ["max_active_runs", "Max active runs must be a whole number, or blank for no limit"],
  ["queue_priority", "Priority must be a whole number"],
] as const;

function same(a: RepoFormState[keyof RepoFormState], b: RepoFormState[keyof RepoFormState]): boolean {
  return Array.isArray(a) && Array.isArray(b) ? a.length === b.length && a.every((v, i) => v === b[i]) : a === b;
}

/**
 * What the form shows after a refresh: a field that is still as it was (`base`, the server's last
 * values) follows the server's new value (`server`); a field being changed keeps what's typed.
 */
export function followServer(form: RepoFormState, base: RepoFormState, server: RepoFormState): RepoFormState {
  const next = { ...form };
  for (const key of Object.keys(server) as (keyof RepoFormState)[]) {
    if (same(form[key], base[key])) (next as Record<string, unknown>)[key] = server[key];
  }
  return next;
}

export function sameRepoForm(a: RepoFormState, b: RepoFormState): boolean {
  return (Object.keys(a) as (keyof RepoFormState)[]).every((key) => same(a[key], b[key]));
}

/**
 * The body to send, or the first problem with what's typed. A new repository sends everything.
 * An edit sends only what was changed from `base` (the server's values the form shows), so a
 * change made elsewhere meanwhile is kept, and the server keeps every field left out: a blank
 * credential keeps the saved one, and the Docker switch and the default-branch marks are only
 * sent when the form shows them.
 */
export function repoFormBody(
  form: RepoFormState,
  base: RepoFormState,
  repo: Repo | null,
  allowDind: boolean,
): { body: RepoCreate | RepoUpdate } | { problem: string } {
  const whole: Record<string, number | null> = {};
  for (const [field, problem] of WHOLE_FIELDS) {
    const value = parseWhole(form[field]);
    if (value === "invalid") return { problem };
    whole[field] = value;
  }
  if (whole.timeout_seconds === null) return { problem: "Enter a run timeout in seconds" };
  if (form.credential_value.trim() && form.credential_type !== "token" && form.credential_type !== "deploy_key") {
    return { problem: "Only a per-repo token or deploy key saves a credential: choose one, or clear the credential secret" };
  }
  const common = {
    name: form.name,
    git_url: form.git_url,
    credential_type: form.credential_type,
    default_image: form.default_image.trim() || null,
    timeout_seconds: whole.timeout_seconds!,
    secrets_text: form.secrets_text,
    default_branch_secrets_text: form.default_branch_secrets_text,
    reuse_max_age_hours: whole.reuse_hours ?? 0,
    max_active_runs: whole.max_active_runs ?? null,
    queue_priority: whole.queue_priority ?? 0,
    cancel_outdated_branches: form.cancel_outdated_branches,
    default_branch: form.default_branch.trim() || null,
    job_allowed_networks: splitNetworks(form.job_allowed_networks),
    runner_build: form.runner_build,
  };
  if (repo === null) {
    const created: RepoCreate = {
      ...common,
      credential_value: form.credential_value,
      allow_dind: allowDind && form.allow_dind,
    };
    return { body: created };
  }
  const changed = (key: keyof RepoFormState) => !same(form[key], base[key]);
  const update: Record<string, unknown> = {};
  const plain = [
    ["name", "name"],
    ["git_url", "git_url"],
    ["default_image", "default_image"],
    ["timeout_seconds", "timeout_seconds"],
    ["reuse_hours", "reuse_max_age_hours"],
    ["max_active_runs", "max_active_runs"],
    ["queue_priority", "queue_priority"],
    ["cancel_outdated_branches", "cancel_outdated_branches"],
    ["default_branch", "default_branch"],
    ["job_allowed_networks", "job_allowed_networks"],
    ["runner_build", "runner_build"],
  ] as const;
  for (const [key, field] of plain) if (changed(key)) update[field] = common[field];
  // A pasted credential goes with its type; blank leaves both out, so the saved one stays.
  if (changed("credential_type") || form.credential_value.trim()) update.credential_type = form.credential_type;
  if (form.credential_value.trim()) update.credential_value = form.credential_value;
  // Replace is offered only when secrets are saved; it sends the (maybe empty) new lists.
  const replace = form.replace_secrets && repo.secret_keys.length > 0;
  if (replace) update.replace_secrets = true;
  if (replace || form.secrets_text.trim()) update.secrets_text = form.secrets_text;
  if (replace || form.default_branch_secrets_text.trim()) update.default_branch_secrets_text = form.default_branch_secrets_text;
  // The switch is shown only when the server allows Docker inside jobs.
  if (allowDind && changed("allow_dind")) update.allow_dind = form.allow_dind;
  // The tick boxes are shown only when secrets are saved.
  if (repo.secret_keys.length > 0 && changed("marks")) update.default_branch_secret_keys = form.marks;
  return { body: update as RepoUpdate };
}
