// Data hooks for the Repositories, Limits and Schedules pages (ACT-48).
//
// Credentials and secrets are only ever sent, never kept: the server never returns them, and every
// action uses the shared useAction (lib/action.ts), which keeps its variables out of every cache.
// Forms clear their secret fields after a save; nothing goes to browser storage.

import { queryOptions, useQuery, type QueryClient } from "@tanstack/react-query";
import { useAction } from "./action";
import { apiPath, apiRequest, type ApiBody, type ApiOk, type ApiPath, type ApiSchema } from "./api";
import { getQuery, polling } from "./data";
import { PARAM_PATTERNS } from "../routePaths";

export type Repos = ApiSchema<"AdminRepos">;
export type Repo = ApiSchema<"AdminRepo">;
export type RepoSlot = ApiSchema<"RunnerSlot">;
export type GitConnection = ApiSchema<"GitConnection">;
export type RepoCreate = ApiSchema<"RepoCreate">;
export type RepoUpdate = ApiSchema<"RepoUpdate">;
export type RepoLimits = ApiSchema<"AdminRepoLimits">;
export type RamSuggestion = ApiSchema<"RamSuggestion">;
export type RepoSchedules = ApiSchema<"AdminRepoSchedules">;
export type Schedule = ApiSchema<"ScheduleView">;
export type ScheduleInput = ApiSchema<"ScheduleInput">;
export type CredentialType = Repo["credential_type"];
export type RunnerBuildMode = Repo["runner_build"];

// ---- Queries ----

/** Slot statuses change on their own: refresh while the page is open (paused in hidden tabs). */
export const REPOS_POLL_MS = 10_000;
/** Next and last run times of schedules. */
export const SCHEDULES_POLL_MS = 30_000;

export const reposQuery = queryOptions(polling(getQuery("/admin/api/repos"), REPOS_POLL_MS));

/** Repositories (no credential or secret values), the Git connection, slots and defaults. */
export function useRepos() {
  return useQuery(reposQuery);
}

/** A repository id from the address, or null when it can't be one (the page shows "not found"). */
const REPO_ID = new RegExp(`^(?:${PARAM_PATTERNS.repoId})$`);

/** The route's repository ID, or null when it isn't one (then nothing is loaded). */
export function repoIdParam(value: string | undefined): string | null {
  return value && REPO_ID.test(value) ? value : null;
}

export function repoLimitsQuery(repoId: string) {
  return queryOptions(getQuery("/admin/api/repos/{repo_id}/limits", { repo_id: repoId }));
}

export function useRepoLimits(repoId: string) {
  return useQuery(repoLimitsQuery(repoId));
}

export function repoSchedulesQuery(repoId: string) {
  return queryOptions(polling(getQuery("/admin/api/repos/{repo_id}/schedules", { repo_id: repoId }), SCHEDULES_POLL_MS));
}

export function useRepoSchedules(repoId: string) {
  return useQuery(repoSchedulesQuery(repoId));
}

// ---- Actions ----

type ActionMethod = "post" | "put" | "delete";

function send<P extends ApiPath, M extends ActionMethod>(
  method: M,
  template: P,
  params?: Record<string, string>,
  body?: ApiBody<P, M>,
): Promise<ApiOk<P, M>> {
  const path = (apiPath as (template: string, params?: Record<string, string>) => string)(template, params);
  return apiRequest<ApiOk<P, M>>(path, { method: method.toUpperCase() as "POST" | "PUT" | "DELETE", body });
}

function putRepo(client: QueryClient, repo: Repo): void {
  client.setQueryData(reposQuery.queryKey, (old: Repos | undefined) => {
    if (!old) return old;
    const others = old.repos.filter((r) => r.id !== repo.id);
    return { ...old, repos: [...others, repo].sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0)) };
  });
}

/** Add (id null) or change a repository. The body may carry its credential and webhook secret. */
export function useSaveRepo() {
  return useAction(
    ({ id, body }: { id: number | null; body: RepoCreate | RepoUpdate }): Promise<Repo> =>
      id === null
        ? send("post", "/admin/api/repos", undefined, body as RepoCreate)
        : send("put", "/admin/api/repos/{repo_id}", { repo_id: String(id) }, body as RepoUpdate),
    (repo, _v, client) => putRepo(client, repo),
    [reposQuery.queryKey],
  );
}

/** Removes a repository with its runs, schedules and artifacts. */
export function useRemoveRepo() {
  return useAction(
    (id: number) => send("delete", "/admin/api/repos/{repo_id}", { repo_id: String(id) }),
    (removed, _v, client) =>
      client.setQueryData(reposQuery.queryKey, (old: Repos | undefined) =>
        old ? { ...old, repos: old.repos.filter((r) => r.id !== removed.id) } : old,
      ),
    [reposQuery.queryKey],
  );
}

/** Run HEAD: every workflow of the repository's default branch head. */
export function useRunRepoHead() {
  return useAction((id: number) => send("post", "/admin/api/repos/{repo_id}/run", { repo_id: String(id) }));
}

/** Connect, replace (a new value), keep (blank, same type) or disconnect (type none). */
export function useSaveGitConnection() {
  return useAction(
    (body: ApiSchema<"GitConnectionUpdate">) => send("put", "/admin/api/git-credential", undefined, body),
    (connection, _v, client) =>
      client.setQueryData(reposQuery.queryKey, (old: Repos | undefined) => (old ? { ...old, git_connection: connection } : old)),
    [reposQuery.queryKey],
  );
}

export function useClearDependencyCache() {
  return useAction(() => send("post", "/admin/api/dependency-cache/clear"), undefined, [reposQuery.queryKey]);
}

function putLimits(repoId: string) {
  return (limits: RepoLimits, _v: unknown, client: QueryClient) => client.setQueryData(repoLimitsQuery(repoId).queryKey, limits);
}

/** Set or clear the repository's defaults (no workflow) or one workflow's limits. */
export function useSaveLimits(repoId: string) {
  return useAction(
    (body: ApiSchema<"LimitsUpdate">) => send("put", "/admin/api/repos/{repo_id}/limits", { repo_id: repoId }, body),
    putLimits(repoId),
    [repoLimitsQuery(repoId).queryKey],
  );
}

/** Use a suggested RAM limit; the CPU limit stays. */
export function useAcceptSuggestion(repoId: string) {
  return useAction(
    (body: ApiSchema<"SuggestionAccept">) => send("post", "/admin/api/repos/{repo_id}/limits/accept", { repo_id: repoId }, body),
    putLimits(repoId),
    [repoLimitsQuery(repoId).queryKey],
  );
}

/** Add (id null) or change a schedule. */
export function useSaveSchedule(repoId: string) {
  const key = repoSchedulesQuery(repoId).queryKey;
  return useAction(
    ({ id, body }: { id: number | null; body: ScheduleInput }): Promise<Schedule> =>
      id === null
        ? send("post", "/admin/api/repos/{repo_id}/schedules", { repo_id: repoId }, body)
        : send("put", "/admin/api/repos/{repo_id}/schedules/{schedule_id}", { repo_id: repoId, schedule_id: String(id) }, body),
    (saved, _v, client) =>
      client.setQueryData(key, (old: RepoSchedules | undefined) => {
        if (!old) return old;
        const others = old.schedules.filter((s) => s.id !== saved.id);
        return { ...old, schedules: [...others, saved].sort((a, b) => a.id - b.id) };
      }),
    [key],
  );
}

export function useRemoveSchedule(repoId: string) {
  const key = repoSchedulesQuery(repoId).queryKey;
  return useAction(
    (id: number) =>
      send("delete", "/admin/api/repos/{repo_id}/schedules/{schedule_id}", { repo_id: repoId, schedule_id: String(id) }),
    (removed, _v, client) =>
      client.setQueryData(key, (old: RepoSchedules | undefined) =>
        old ? { ...old, schedules: old.schedules.filter((s) => s.id !== removed.id) } : old,
      ),
    [key],
  );
}

// ---- Formatting (the same as the server's pages) ----

/** Like the server's `filesize`: "512 B", "4.0 KB", "1.5 GB". */
export function formatBytes(n: number): string {
  let size = n;
  for (const unit of ["B", "KB", "MB", "GB"] as const) {
    if (size < 1024 || unit === "GB") return unit === "B" ? `${Math.round(size)} B` : `${size.toFixed(1)} ${unit}`;
    size /= 1024;
  }
  return `${size.toFixed(1)} GB`;
}

/** "2026-12-10 03:00 UTC" from the server's ISO time, or null. */
export function formatUtc(iso: string | null | undefined): string | null {
  if (!iso) return null;
  return `${iso.slice(0, 16).replace("T", " ")} UTC`;
}

/** Like Python's '%g' for the limits pages: 1.5, 2, 0.25. */
export function formatCpus(value: number): string {
  return String(Number(value.toPrecision(6)));
}

// ---- Form values ----

/** A whole number field: "" is null, anything else must be a whole number. */
export function parseWhole(text: string): number | null | "invalid" {
  const t = text.trim();
  if (t === "") return null;
  return /^[+-]?\d+$/.test(t) ? Number(t) : "invalid";
}

/** A number field: "" is null. */
export function parseNumber(text: string): number | null | "invalid" {
  const t = text.trim();
  if (t === "") return null;
  return /^[+-]?(\d+\.?\d*|\.\d+)$/.test(t) ? Number(t) : "invalid";
}

/** Text with one address or network per line (or spaces, commas) as a list. */
export function splitNetworks(text: string): string[] {
  return text.split(/[\s,]+/).filter(Boolean);
}

/** Blank clears a limit; anything else must be a number (the server's page says the same). */
export function parseLimits(ram: string, cpus: string): { ram_mb: number | null; cpus: number | null } | { problem: string } {
  const ramMb = parseWhole(ram);
  if (ramMb === "invalid") return { problem: "RAM must be a whole number of MB, or blank" };
  const cpuCount = parseNumber(cpus);
  if (cpuCount === "invalid") return { problem: "CPUs must be a number, or blank" };
  return { ram_mb: ramMb, cpus: cpuCount };
}

/** A schedule form's fields, as typed. */
export interface ScheduleFields {
  cron: string;
  ref: string;
  workflow: string;
  event: string;
  enabled: boolean;
}

export function fieldsOf(s: Schedule): ScheduleFields {
  return { cron: s.cron, ref: s.ref, workflow: s.workflow ?? "", event: s.event ?? "", enabled: s.enabled };
}

export function sameFields(a: ScheduleFields, b: ScheduleFields): boolean {
  return a.cron === b.cron && a.ref === b.ref && a.workflow === b.workflow && a.event === b.event && a.enabled === b.enabled;
}

/** What a schedule form sends: blank workflow and event mean "all" and "the default". */
export function scheduleBody(fields: ScheduleFields): ScheduleInput {
  return {
    cron: fields.cron.trim(),
    ref: fields.ref.trim(),
    workflow: fields.workflow.trim() || null,
    event: fields.event.trim() || null,
    enabled: fields.enabled,
  };
}
