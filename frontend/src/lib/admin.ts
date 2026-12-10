// Data hooks of the admin pages (ACT-49): API tokens, Activity, Backup, GitHub and Impact.
//
// Actions here use useAction, not TanStack's useMutation, on purpose: a mutation keeps its
// variables and result in the mutation cache (for minutes after the page goes), and some of these
// carry secrets: a new API token's value, GitHub tokens, the webhook secret. useAction keeps them
// only in the calling component's state, so they go when the page goes, and never reach the query
// or mutation cache or browser storage. Responses never include a secret except the new token's
// value, which only the page that created it holds.

import { useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useRef, useState } from "react";
import { apiPath, apiRequest, type ApiBody, type ApiOk, type ApiSchema } from "./api";
import { apiQuery, getQuery, polling, shellQuery } from "./data";

export type AdminToken = ApiSchema<"AdminToken">;
export type AdminTokens = ApiSchema<"AdminTokens">;
export type CreatedToken = ApiSchema<"AdminCreatedToken">;
export type ActivityPage = ApiSchema<"AdminActivity">;
export type ActivityEntry = ApiSchema<"AdminActivityEntry">;
export type BackupStatus = ApiSchema<"AdminBackup">;
export type GitHubPage = ApiSchema<"AdminGitHub">;
export type GitHubSettings = ApiSchema<"AdminGitHubSettings">;
export type GitHubRepo = ApiSchema<"AdminGitHubRepo">;
export type PrCommit = ApiSchema<"AdminPrCommit">;
export type ImpactPage = ApiSchema<"AdminImpact">;

// ---- Actions ----

export interface Action<V, R> {
  /** Sends it, unless this action is already in progress. Resolves to the result, or undefined if it failed. */
  run: (variables: V) => Promise<R | undefined>;
  pending: boolean;
  /** The last failure, for <ActionError>; cleared by the next run. */
  error: unknown;
  reset: () => void;
}

/**
 * An action (POST, PUT) whose variables and result stay in this component: nothing goes to a
 * cache. Refreshes the sidebar's counts afterwards, whatever the outcome (rule 4), and calls
 * `onDone` with the server's answer before resolving, so nothing shows as done before the server
 * confirms it.
 */
export function useAction<V, R>(
  send: (variables: V) => Promise<R>,
  onDone?: (result: R, variables: V, client: QueryClient) => unknown,
): Action<V, R> {
  const client = useQueryClient();
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const busy = useRef(false);
  const mounted = useRef(true);
  const latest = useRef({ send, onDone });
  latest.current = { send, onDone };
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const run = useCallback(
    async (variables: V): Promise<R | undefined> => {
      if (busy.current) return undefined;
      busy.current = true;
      setPending(true);
      setError(null);
      try {
        const result = await latest.current.send(variables);
        await latest.current.onDone?.(result, variables, client);
        return result;
      } catch (failure) {
        if (mounted.current) setError(failure);
        return undefined;
      } finally {
        busy.current = false;
        if (mounted.current) setPending(false);
        void client.invalidateQueries({ queryKey: shellQuery.queryKey });
      }
    },
    [client],
  );
  const reset = useCallback(() => setError(null), []);
  return { run, pending, error, reset };
}

// ---- API tokens ----

export const tokensQuery = getQuery("/admin/api/tokens");

export function useTokens() {
  return useQuery(tokensQuery);
}

export type NewToken = ApiBody<"/admin/api/tokens", "post">;
export type QueueLimits = ApiBody<"/admin/api/tokens/{token_id}/queue", "put">;

/** Replaces one token in the cached list with the server's answer. */
function putToken(client: QueryClient, token: AdminToken): void {
  client.setQueryData(tokensQuery.queryKey, (old) =>
    old ? { ...old, tokens: old.tokens.map((t) => (t.id === token.id ? token : t)) } : old,
  );
}

/**
 * Creates a token. The result holds its value: keep it in page state only (it's shown once). The
 * cached list gets the new token without its value.
 */
export function useCreateToken() {
  return useAction(
    (body: NewToken) => apiRequest<CreatedToken>("/tokens", { method: "POST", body }),
    async ({ token }, _v, client) => {
      client.setQueryData(tokensQuery.queryKey, (old) =>
        old ? { ...old, tokens: [token, ...old.tokens.filter((t) => t.id !== token.id)] } : old,
      );
      await client.invalidateQueries({ queryKey: tokensQuery.queryKey });
    },
  );
}

export function useRevokeToken(tokenId: number) {
  return useAction(
    () =>
      apiRequest<ApiOk<"/admin/api/tokens/{token_id}/revoke", "post">>(
        apiPath("/admin/api/tokens/{token_id}/revoke", { token_id: String(tokenId) }),
        { method: "POST" },
      ),
    (token, _v, client) => putToken(client, token),
  );
}

export function useSaveTokenQueue(tokenId: number) {
  return useAction(
    (body: QueueLimits) =>
      apiRequest<ApiOk<"/admin/api/tokens/{token_id}/queue", "put">>(
        apiPath("/admin/api/tokens/{token_id}/queue", { token_id: String(tokenId) }),
        { method: "PUT", body },
      ),
    (token, _v, client) => putToken(client, token),
  );
}

/**
 * A whole number from a number field, or null when blank (no limit). Anything else (a decimal,
 * "1e3") is sent as typed so the server's message explains it.
 */
export function wholeOrBlank(text: string): number | null | string {
  const value = text.trim();
  if (value === "") return null;
  return /^[+-]?\d{1,9}$/.test(value) ? Number(value) : value;
}

// ---- Activity ----

export const ACTIVITY_DEFAULT_LIMIT = 200;
export const ACTIVITY_MAX_LIMIT = 1000;
export type ActivityView = "table" | "feed";

export interface ActivityParams {
  limit: number;
  offset: number;
  view: ActivityView;
}

function intParam(raw: string | null, fallback: number, min: number, max: number): number {
  if (raw === null || !/^\d{1,16}$/.test(raw.trim())) return fallback;
  return Math.min(max, Math.max(min, Number(raw.trim())));
}

/** `limit`, `offset` and `view` from the address, clamped to what the server accepts. */
export function activityParams(search: URLSearchParams): ActivityParams {
  return {
    limit: intParam(search.get("limit"), ACTIVITY_DEFAULT_LIMIT, 1, ACTIVITY_MAX_LIMIT),
    offset: intParam(search.get("offset"), 0, 0, Number.MAX_SAFE_INTEGER),
    view: search.get("view") === "feed" ? "feed" : "table",
  };
}

/** The address of another page of the log; defaults are left out. */
export function activityHref({ limit, offset, view }: ActivityParams): string {
  const params = new URLSearchParams();
  if (limit !== ACTIVITY_DEFAULT_LIMIT) params.set("limit", String(limit));
  if (offset > 0) params.set("offset", String(offset));
  if (view !== "table") params.set("view", view);
  const query = params.toString();
  return query ? `/activity?${query}` : "/activity";
}

export const ACTIVITY_POLL_MS = 30_000;

export function activityQuery(limit: number, offset: number) {
  return polling(
    apiQuery<ApiOk<"/admin/api/activity">>(`/activity?limit=${limit}&offset=${offset}`),
    ACTIVITY_POLL_MS,
  );
}

/** One page of the audit log; the newest page refreshes every 30 s. */
export function useActivity(limit: number, offset: number) {
  const query = activityQuery(limit, offset);
  return useQuery({ ...query, refetchInterval: offset === 0 ? query.refetchInterval : false, placeholderData: (prev) => prev });
}

// ---- Backup ----

export const backupQuery = getQuery("/admin/api/backup");

/**
 * Backup status. While `watching` (this tab sent the form) it's checked every second; while
 * another backup is being made, every 2 s until it's done; otherwise not polled.
 */
export function useBackup(watching: boolean) {
  const polled = polling(backupQuery, () => (watching ? 1_000 : 2_000));
  return useQuery({
    ...polled,
    refetchInterval: (query) => (watching || query.state.data?.busy ? polled.refetchInterval(query) : false),
  });
}

/**
 * Whether the page shows "being made" after the form was sent at `sentAt`: until the server says
 * it isn't busy, having said it was, or after `graceMs` (a quick backup may finish before the
 * first check).
 */
export function backupInProgress(
  busy: boolean | undefined,
  sentAt: number | null,
  sawBusy: boolean,
  now: number,
  graceMs = 2_000,
): boolean {
  if (busy) return true;
  if (sentAt === null) return false;
  return !sawBusy && now - sentAt < graceMs;
}

// ---- GitHub ----

export const githubQuery = getQuery("/admin/api/github");

export function useGitHub() {
  return useQuery(githubQuery);
}

export type GitHubTokensBody = ApiBody<"/admin/api/github/settings", "put">;
export type WebhookBody = ApiBody<"/admin/api/github/webhook-settings", "put">;

function putGitHubSettings(client: QueryClient, settings: GitHubSettings): void {
  client.setQueryData(githubQuery.queryKey, (old) => (old ? { ...old, settings } : old));
}

/** Saves the GitHub tokens (blank keeps a saved one). The answer says only what's saved. */
export function useSaveGitHubTokens() {
  return useAction(
    (body: GitHubTokensBody) =>
      apiRequest<ApiOk<"/admin/api/github/settings", "put">>("/github/settings", { method: "PUT", body }),
    (settings, _v, client) => putGitHubSettings(client, settings),
  );
}

export function useSaveWebhook() {
  return useAction(
    (body: WebhookBody) =>
      apiRequest<ApiOk<"/admin/api/github/webhook-settings", "put">>("/github/webhook-settings", {
        method: "PUT",
        body,
      }),
    (settings, _v, client) => putGitHubSettings(client, settings),
  );
}

export function useSaveGitHubRepo(repoId: number) {
  return useAction(
    (body: ApiBody<"/admin/api/github/repos/{repo_id}", "put">) =>
      apiRequest<ApiOk<"/admin/api/github/repos/{repo_id}", "put">>(
        apiPath("/admin/api/github/repos/{repo_id}", { repo_id: String(repoId) }),
        { method: "PUT", body },
      ),
    (repo, _v, client) =>
      client.setQueryData(githubQuery.queryKey, (old) =>
        old ? { ...old, repos: old.repos.map((r) => (r.id === repo.id ? repo : r)) } : old,
      ),
  );
}

/** Approves one fork commit and queues its run; resolves to the run's ID. */
export function useApproveCommit(commitId: number) {
  return useAction(
    (approvedBy: string) =>
      apiRequest<ApiOk<"/admin/api/github/commits/{commit_id}/approve", "post">>(
        apiPath("/admin/api/github/commits/{commit_id}/approve", { commit_id: String(commitId) }),
        { method: "POST", body: { approved_by: approvedBy } },
      ),
    (_run, _v, client) => client.invalidateQueries({ queryKey: githubQuery.queryKey }),
  );
}

// ---- Impact ----

export const IMPACT_DEFAULT_DAYS = 30;

/** `days` from the address; the server answers with the default for a period it doesn't offer. */
export function impactDays(search: URLSearchParams): number {
  return intParam(search.get("days"), IMPACT_DEFAULT_DAYS, 0, 100_000);
}

export function impactQuery(days: number) {
  return getQueryWith("/impact", { days: String(days) });
}

function getQueryWith(path: "/impact", params: Record<string, string>) {
  return apiQuery<ApiOk<"/admin/api/impact">>(`${path}?${new URLSearchParams(params)}`);
}

export function useImpact(days: number) {
  return useQuery({ ...impactQuery(days), placeholderData: (prev) => prev });
}

export function useSaveImpactSettings(days: number) {
  return useAction(
    (body: ApiBody<"/admin/api/impact/settings", "put">) =>
      apiRequest<ApiOk<"/admin/api/impact/settings", "put">>(`/impact/settings?days=${days}`, {
        method: "PUT",
        body,
      }),
    async (summary, _v, client) => {
      // Other periods' estimates changed too.
      await client.invalidateQueries({ queryKey: ["admin-api"], predicate: (q) => String(q.queryKey[1]).startsWith("/impact?") });
      client.setQueryData(impactQuery(days).queryKey, summary);
    },
  );
}

// ---- Formatting (as the server's pages show them) ----

/** Round half away from zero, like Jinja's round(0, 'common'). */
function roundCommon(value: number): number {
  return Math.sign(value) * Math.round(Math.abs(value));
}

/** "42 s", "3 min 5 s", "2 h 14 min", like the Impact page. */
export function formatWait(seconds: number): string {
  const s = roundCommon(seconds);
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min ${s % 60} s`;
  return `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} min`;
}

/** "512 B", "1.5 KB", "3.2 MB", "1.0 GB", like the server's filesize filter. */
export function formatBytes(n: number): string {
  let size = n;
  for (const unit of ["B", "KB", "MB", "GB"]) {
    if (size < 1024 || unit === "GB") return unit === "B" ? `${fixed(size, 0)} B` : `${fixed(size, 1)} ${unit}`;
    size /= 1024;
  }
  return `${fixed(size, 1)} GB`;
}

/** Like Python's f"{value:.{digits}f}": an exact half rounds to even (3.25 -> "3.2"). */
function fixed(value: number, digits: number): string {
  const scale = 10 ** digits;
  const scaled = value * scale;
  const floor = Math.floor(scaled);
  if (scaled - floor === 0.5) return ((floor % 2 === 0 ? floor : floor + 1) / scale).toFixed(digits);
  return value.toFixed(digits);
}

/** "$12.34". */
export function formatDollars(value: number): string {
  return `$${value.toFixed(2)}`;
}

/** A rate as Python's '%g' shows it: 0.008, 0.0125, 1e-05. */
export function formatRate(value: number): string {
  if (value === 0 || !Number.isFinite(value)) return String(value);
  const exponent = Math.floor(Math.log10(Math.abs(Number(value.toPrecision(6)))));
  if (exponent < -4 || exponent >= 6) {
    const [mantissa = "", power = "0"] = value.toExponential(5).split("e");
    const n = Number(power);
    return `${mantissa.replace(/\.?0+$/, "")}e${n < 0 ? "-" : "+"}${String(Math.abs(n)).padStart(2, "0")}`;
  }
  return String(Number(value.toPrecision(6)));
}

export function plural(n: number, word: string): string {
  return `${n} ${word}${n === 1 ? "" : "s"}`;
}
