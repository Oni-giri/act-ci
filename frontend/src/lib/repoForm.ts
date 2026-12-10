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

/**
 * The body to send, or the first problem with what's typed. For an edit, the fields the form
 * doesn't show are left out, so the server keeps them (the Docker switch when the server doesn't
 * allow it, the default-branch marks and Replace when no secret is saved), and a blank credential
 * is left out, so the saved one stays.
 */
export function repoFormBody(
  form: RepoFormState,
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
  const update: RepoUpdate = { ...common, replace_secrets: form.replace_secrets && repo.secret_keys.length > 0 };
  // Blank: left out, so the saved credential stays.
  if (form.credential_value.trim()) update.credential_value = form.credential_value;
  // The switch is shown only when the server allows Docker inside jobs.
  if (allowDind) update.allow_dind = form.allow_dind;
  // The tick boxes are shown only when secrets are saved.
  if (repo.secret_keys.length > 0) update.default_branch_secret_keys = form.marks;
  return { body: update };
}

