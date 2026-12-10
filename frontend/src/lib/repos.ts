// Data hooks for the Repositories, Limits and Schedules pages (ACT-48).
//
// Credentials and secrets are only ever sent, never kept: the server never returns them, and the
// actions that carry them (`useSecretAction`) hand the body to the request through a ref that is
// emptied as the request goes out. The mutation's variables hold only the repository id, so the
// mutation cache never holds secret text, even while the page keeps watching its last mutation.
// Forms clear their secret fields after a save; nothing goes to browser storage.

import { queryOptions, useMutation, useQuery, useQueryClient, type MutateOptions, type QueryClient } from "@tanstack/react-query";
import { useCallback, useRef } from "react";
import { apiPath, apiRequest, type ApiBody, type ApiOk, type ApiPath, type ApiSchema } from "./api";
import { getQuery, polling, shellQuery } from "./data";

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
export function repoIdParam(value: string | undefined): string | null {
  return value && /^[1-9]\d{0,15}$/.test(value) ? value : null;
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

/**
 * A mutation whose body carries secrets. `submit(variables, body)` parks the body in a ref that the
 * request empties as it goes out: the mutation stores only `variables` (never secret), so neither
 * the mutation cache nor a closure kept by it can hand the body back later.
 */
function useSecretAction<V, B, R>(
  run: (variables: V, body: B) => Promise<R>,
  callbacks: { onSuccess?: (result: R) => unknown; onSettled?: () => unknown },
) {
  const parked = useRef<{ body: B } | null>(null);
  const mutation = useMutation({
    gcTime: 0,
    mutationFn: (variables: V) => {
      const held = parked.current;
      parked.current = null;
      return held ? run(variables, held.body) : Promise.reject(new Error("Nothing to send: try again."));
    },
    ...callbacks,
  });
  const { mutate } = mutation;
  const submit = useCallback(
    (variables: V, body: B, options?: MutateOptions<R, Error, V>) => {
      parked.current = { body };
      mutate(variables, options);
    },
    [mutate],
  );
  return { ...mutation, submit };
}

/** Add (id null) or change a repository. */
export function useSaveRepo() {
  const client = useQueryClient();
  return useSecretAction(
    (id: number | null, body: RepoCreate | RepoUpdate): Promise<Repo> =>
      id === null
        ? send("post", "/admin/api/repos", undefined, body as RepoCreate)
        : send("put", "/admin/api/repos/{repo_id}", { repo_id: String(id) }, body as RepoUpdate),
    {
      onSuccess: (repo) => putRepo(client, repo),
      onSettled: () => client.invalidateQueries({ queryKey: reposQuery.queryKey }),
    },
  );
}

/** Removes a repository with its runs, schedules and artifacts. */
export function useRemoveRepo() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (id: number) => send("delete", "/admin/api/repos/{repo_id}", { repo_id: String(id) }),
    onSuccess: (removed) =>
      client.setQueryData(reposQuery.queryKey, (old: Repos | undefined) =>
        old ? { ...old, repos: old.repos.filter((r) => r.id !== removed.id) } : old,
      ),
    onSettled: () => client.invalidateQueries({ queryKey: reposQuery.queryKey }),
  });
}

/** Run HEAD: every workflow of the repository's default branch head. */
export function useRunRepoHead() {
  return useMutation({
    mutationFn: (id: number) => send("post", "/admin/api/repos/{repo_id}/run", { repo_id: String(id) }),
  });
}

/** Connect, replace (a new value), keep (blank, same type) or disconnect (type none). */
export function useSaveGitConnection() {
  const client = useQueryClient();
  return useSecretAction(
    (_: null, body: ApiSchema<"GitConnectionUpdate">) => send("put", "/admin/api/git-credential", undefined, body),
    {
      onSuccess: (connection) =>
        client.setQueryData(reposQuery.queryKey, (old: Repos | undefined) => (old ? { ...old, git_connection: connection } : old)),
      onSettled: () => client.invalidateQueries({ queryKey: reposQuery.queryKey }),
    },
  );
}

export function useClearDependencyCache() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: () => send("post", "/admin/api/dependency-cache/clear"),
    onSettled: () => client.invalidateQueries({ queryKey: reposQuery.queryKey }),
  });
}

function limitsActions(client: QueryClient, repoId: string) {
  return {
    onSuccess: (limits: RepoLimits) => client.setQueryData(repoLimitsQuery(repoId).queryKey, limits),
    onSettled: () => client.invalidateQueries({ queryKey: repoLimitsQuery(repoId).queryKey }),
  };
}

/** Set or clear the repository's defaults (no workflow) or one workflow's limits. */
export function useSaveLimits(repoId: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (body: ApiSchema<"LimitsUpdate">) =>
      send("put", "/admin/api/repos/{repo_id}/limits", { repo_id: repoId }, body),
    ...limitsActions(client, repoId),
  });
}

/** Use a suggested RAM limit; the CPU limit stays. */
export function useAcceptSuggestion(repoId: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (body: ApiSchema<"SuggestionAccept">) =>
      send("post", "/admin/api/repos/{repo_id}/limits/accept", { repo_id: repoId }, body),
    ...limitsActions(client, repoId),
  });
}

/** Add (id null) or change a schedule. */
export function useSaveSchedule(repoId: string) {
  const client = useQueryClient();
  const key = repoSchedulesQuery(repoId).queryKey;
  return useMutation({
    mutationFn: ({ id, body }: { id: number | null; body: ScheduleInput }): Promise<Schedule> =>
      id === null
        ? send("post", "/admin/api/repos/{repo_id}/schedules", { repo_id: repoId }, body)
        : send("put", "/admin/api/repos/{repo_id}/schedules/{schedule_id}", { repo_id: repoId, schedule_id: String(id) }, body),
    onSuccess: (saved) =>
      client.setQueryData(key, (old: RepoSchedules | undefined) => {
        if (!old) return old;
        const others = old.schedules.filter((s) => s.id !== saved.id);
        return { ...old, schedules: [...others, saved].sort((a, b) => a.id - b.id) };
      }),
    onSettled: () => client.invalidateQueries({ queryKey: key }),
  });
}

export function useRemoveSchedule(repoId: string) {
  const client = useQueryClient();
  const key = repoSchedulesQuery(repoId).queryKey;
  return useMutation({
    mutationFn: (id: number) =>
      send("delete", "/admin/api/repos/{repo_id}/schedules/{schedule_id}", { repo_id: repoId, schedule_id: String(id) }),
    onSuccess: (removed) =>
      client.setQueryData(key, (old: RepoSchedules | undefined) =>
        old ? { ...old, schedules: old.schedules.filter((s) => s.id !== removed.id) } : old,
      ),
    onSettled: () => client.invalidateQueries({ queryKey: key }),
  });
}

/** The sidebar lists repositories: refresh it too (queryClient.ts does after every action). */
export const sidebarQueryKey = shellQuery.queryKey;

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
