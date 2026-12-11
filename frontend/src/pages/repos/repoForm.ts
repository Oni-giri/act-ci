// The repository form's values and the body it sends (ACT-48), apart from the page so they can
// be tested on their own.

import { onlyProblems, wholeNumberProblem, type FieldProblems } from "../fieldErrors";
import { parseWhole, splitNetworks, type CredentialType, type Repo, type RepoCreate, type Repos, type RepoUpdate, type RunnerBuildMode } from "../../lib/repos";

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

// ---- Checks (noValidate: each problem shows under its field) ----

/** The form's fields that can have a problem of their own. */
export type RepoField =
  | "name"
  | "git_url"
  | "credential_value"
  | "default_image"
  | "timeout_seconds"
  | "reuse_hours"
  | "max_active_runs"
  | "queue_priority"
  | "default_branch"
  | "job_allowed_networks";

/** The server's limits (src/act_ci/admin_api_repos_models.py, service.py REPO_NAME_RE). */
export const REPO_NAME_MAX = 128;
export const GIT_URL_MAX = 2048;
const REPO_NAME = /^[A-Za-z0-9][A-Za-z0-9._-]*$/;
const NAME_RULE = "Use only letters, digits, dots (.), dashes (-) and underscores (_), starting with a letter or digit.";
const NAME_TOO_LONG = `Repository names are at most ${REPO_NAME_MAX} characters.`;
const URL_TOO_LONG = `The Git clone URL is at most ${GIT_URL_MAX} characters.`;

/**
 * What's wrong with what's typed, by field, checked as the server would. An edit checks the name
 * and URL only when they were changed, so a repository saved under older rules stays editable.
 */
export function repoFormProblems(
  form: RepoFormState,
  base: RepoFormState,
  repo: Repo | null,
  limits: Repos["defaults"],
): FieldProblems<RepoField> {
  const check = (key: "name" | "git_url") => repo === null || form[key] !== base[key];
  const name = form.name.trim();
  const url = form.git_url.trim();
  return onlyProblems<RepoField>({
    name: !check("name")
      ? null
      : !name
        ? "Enter a repository name."
        : name.length > REPO_NAME_MAX
          ? `Repository names are at most ${REPO_NAME_MAX} characters; this one has ${name.length}.`
          : REPO_NAME.test(name)
            ? null
            : NAME_RULE,
    git_url: !check("git_url")
      ? null
      : !url
        ? "Enter the Git clone URL."
        : url.length > GIT_URL_MAX
          ? URL_TOO_LONG
          : url.startsWith("-")
            ? "The Git clone URL can't start with -."
            : null,
    credential_value:
      form.credential_value.trim() && form.credential_type !== "token" && form.credential_type !== "deploy_key"
        ? "Only a per-repo token or deploy key saves a credential: choose one, or clear the credential secret."
        : null,
    default_image: null,
    timeout_seconds: !form.timeout_seconds.trim()
      ? "Enter a run timeout in seconds."
      : wholeNumberProblem(form.timeout_seconds, {
          label: "Run timeout",
          unit: "seconds",
          min: 1,
          max: limits.max_timeout_seconds,
          blank: "required",
        }),
    reuse_hours: wholeNumberProblem(form.reuse_hours, { label: "Reuse hours", min: 0, max: limits.max_reuse_hours, blank: "allowed" }),
    max_active_runs: wholeNumberProblem(form.max_active_runs, {
      label: "Max active runs",
      min: 1,
      max: limits.max_active_runs_limit,
      blank: "no-limit",
    }),
    queue_priority: wholeNumberProblem(form.queue_priority, {
      label: "Priority",
      min: limits.priority_min,
      max: limits.priority_max,
      blank: "allowed",
    }),
    default_branch: null,
    job_allowed_networks: null,
  });
}

// The server's messages that are about one field (service.py), by how they start, and how to say
// them plainly where they don't already.
const SERVER_MESSAGES: readonly [RegExp, RepoField, string | null][] = [
  [/^Repo name must match/, "name", NAME_RULE],
  [/^Repository '.*' already exists$/, "name", null],
  [/^git_url is required/, "git_url", "Enter the Git clone URL."],
  [/^git_url cannot start with/, "git_url", "The Git clone URL can't start with -."],
  [/^git_url must be an https/, "git_url", "Use an https://, ssh:// or git@ address."],
  [/^git_url must include a host/, "git_url", "The Git clone URL needs a host name, such as github.com."],
  [/^git_url/, "git_url", null],
  [/^timeout_seconds must be between (\d+) and (\d+)/, "timeout_seconds", "Run timeout must be a whole number of seconds from $1 to $2."],
  [/^Reuse|^reuse/, "reuse_hours", null],
  [/^Max active runs/, "max_active_runs", null],
  [/^Priority/, "queue_priority", null],
  [/^Allowed private networks/, "job_allowed_networks", null],
  [/^default_branch|^Default branch/, "default_branch", null],
];

// A 422's field (its location's last name) and how to say each kind of problem.
const BODY_FIELDS: Record<string, RepoField> = {
  name: "name",
  git_url: "git_url",
  credential_value: "credential_value",
  default_image: "default_image",
  timeout_seconds: "timeout_seconds",
  reuse_max_age_hours: "reuse_hours",
  max_active_runs: "max_active_runs",
  queue_priority: "queue_priority",
  default_branch: "default_branch",
  job_allowed_networks: "job_allowed_networks",
};
const TOO_LONG: Partial<Record<RepoField, string>> = {
  name: NAME_TOO_LONG,
  git_url: URL_TOO_LONG,
  credential_value: "The credential secret is too long.",
  default_image: "The image name is too long.",
  default_branch: "The branch name is too long.",
  job_allowed_networks: "Too many networks.",
};

/**
 * The field a save's error is about, with the problem in plain words, or null (the error stays
 * with the form as it is). The server's own wording is kept when it's already plain.
 */
export function repoServerProblem(error: unknown): { field: RepoField; problem: string } | null {
  // An ApiError (lib/api.ts): its status, message and the 422's fields.
  if (!(error instanceof Error) || !("status" in error) || typeof error.status !== "number") return null;
  const { status, message } = error;
  const fields = "fields" in error ? error.fields : undefined;
  // FastAPI's checks: "Invalid request" with the fields (admin_api.py validation_error_response).
  if (status === 422 && Array.isArray(fields)) {
    for (const item of fields as { loc?: unknown; msg?: unknown; type?: unknown }[]) {
      const loc = Array.isArray(item.loc) ? item.loc : [];
      const field = BODY_FIELDS[String(loc[loc.length - 1] ?? "")] ?? BODY_FIELDS[String(loc[1] ?? "")];
      if (!field) continue;
      const kind = String(item.type ?? "");
      const problem = kind.endsWith("too_long") ? TOO_LONG[field] : null;
      return { field, problem: problem ?? (typeof item.msg === "string" && item.msg ? item.msg : "Check this field.") };
    }
    return null;
  }
  // Act-CI's own checks (ValidationApiError, 422) and conflicts.
  if (status !== 422 && status !== 400 && status !== 409) return null;
  for (const [pattern, field, plain] of SERVER_MESSAGES) {
    const match = pattern.exec(message);
    if (match) return { field, problem: plain ? match[0].replace(pattern, plain) : message };
  }
  return null;
}
