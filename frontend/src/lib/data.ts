// Data hooks: the way pages get data. Each page's data gets a query-options factory here (used by
// both the page's hook and the route's prefetch) and a small hook, for example:
//
//   export const runQuery = (runId: string) => apiQuery<RunDetails>(`/runs/${encodeURIComponent(runId)}`);
//   export const useRun = (runId: string) => useQuery(runQuery(runId));
//
// Pages call useRun(); routes.tsx prefetches runQuery(params.runId) on hover. Pages never call
// fetch or the API client themselves, so they can also run with other data sources.

import {
  hashKey,
  queryOptions,
  useQuery,
  type QueryFunctionContext,
  type QueryKey,
  type UseQueryResult,
} from "@tanstack/react-query";
import {
  ApiError,
  apiPath,
  apiRequest,
  loadSession,
  LOGIN_REDIRECT,
  type AdminSession,
  type ApiOk,
  type ApiParams,
  type ApiPath,
  type ApiSchema,
} from "./api";
import { ACCESS_REFUSED, LOGIN_REQUIRED } from "./auth";

export { useCsrfToken } from "./api";
export type { ApiSchema } from "./api";

export function apiQuery<T>(path: string) {
  return queryOptions({
    queryKey: ["admin-api", path] as const,
    queryFn: ({ signal }) => apiRequest<T>(path, { signal }),
  });
}

export function useApiQuery<T>(path: string) {
  return useQuery(apiQuery<T>(path));
}

/** A GET route's query, typed from the server's schema: getQuery("/admin/api/runs/{run_id}", { run_id }). */
export function getQuery<P extends ApiPath>(template: P, ...params: ApiParams<P> extends undefined ? [] : [ApiParams<P>]) {
  return apiQuery<ApiOk<P>>(apiPath(template, ...params));
}

// ---- Polling (rule 4) ----

/** The longest wait between polls after errors. */
export const MAX_POLL_BACKOFF_MS = 30_000;

/** How long to wait before the next poll: `every`, doubled for each failure in a row, up to 30 s. */
export function pollDelay(everyMs: number, failures: number, maxMs: number = MAX_POLL_BACKOFF_MS): number {
  if (failures <= 0) return everyMs;
  return Math.max(everyMs, Math.min(maxMs, everyMs * 2 ** Math.min(failures, 30)));
}

// Failed fetches in a row, per query. Kept outside the query because TanStack resets its own
// count at each fetch.
const pollFailures = new Map<string, number>();

/** For tests. */
export function pollFailureCount(queryKey: QueryKey): number {
  return pollFailures.get(hashKey(queryKey)) ?? 0;
}

/**
 * Makes a query poll: every `every` ms (or a function of the data, e.g. faster while a run is
 * active). Polling pauses while the tab is hidden and refreshes as soon as it's visible again,
 * waits longer after errors (up to 30 s), and keeps showing the cached data when a refresh fails
 * (see refreshError).
 */
export function polling<TOptions extends { queryKey: QueryKey; queryFn?: unknown }>(
  options: TOptions,
  every: number | ((data: PolledData<TOptions> | undefined) => number),
) {
  const queryFn = options.queryFn;
  if (typeof queryFn !== "function") throw new Error("polling() needs a query with a queryFn");
  const counted = async (context: QueryFunctionContext) => {
    const key = hashKey(context.queryKey);
    try {
      const data = await (queryFn as (c: QueryFunctionContext) => unknown)(context);
      pollFailures.delete(key);
      return data;
    } catch (error) {
      if (!context.signal.aborted) pollFailures.set(key, (pollFailures.get(key) ?? 0) + 1);
      throw error;
    }
  };
  return {
    ...options,
    queryFn: counted as TOptions["queryFn"],
    refetchInterval: (query: { queryHash: string; state: { data: unknown } }) => {
      const data = query.state.data as PolledData<TOptions> | undefined;
      const base = typeof every === "function" ? every(data) : every;
      return pollDelay(base, pollFailures.get(query.queryHash) ?? 0);
    },
    // TanStack skips interval fetches while the tab is hidden; this refreshes on return.
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: "always" as const,
  };
}

/** The data a query's queryFn resolves to. */
type PolledData<TOptions> = TOptions extends { queryFn?: infer F }
  ? F extends (...args: never[]) => infer R
    ? Awaited<R>
    : unknown
  : unknown;

/** The error of a failed refresh while cached data is still shown, for a "couldn't refresh" note. */
export function refreshError(result: Pick<UseQueryResult<unknown>, "isRefetchError" | "error">): Error | null {
  return result.isRefetchError ? result.error : null;
}

// ---- Session and sidebar ----

/** What the app needs from /session. The CSRF token stays out of the query cache (api.ts). */
export type AppSession = Omit<AdminSession, "csrf_token">;
export type Shell = ApiSchema<"AdminShell">;

export const sessionQuery = queryOptions({
  queryKey: ["admin-api", "/session"] as const,
  queryFn: async ({ signal }): Promise<AppSession> => {
    const { csrf_token: _token, ...session } = await loadSession(undefined, { signal });
    return session;
  },
  // It changes only with an upgrade, which reloads the app (buildWatch.ts).
  staleTime: Infinity,
});

/** Whether password login is on (so Sign out shows), the version and build. Loads a CSRF token. */
export function useSession() {
  return useQuery(sessionQuery);
}

/** How often the sidebar's counts refresh by themselves (rule 4); actions refresh them too. */
export const SHELL_POLL_MS = 30_000;
export const shellQuery = queryOptions(polling(getQuery("/admin/api/shell"), SHELL_POLL_MS));

/** The sidebar's repos and counts, the same numbers as the server's pages. */
export function useShell() {
  return useQuery(shellQuery);
}

/** Retry network errors and server errors (twice), never client errors such as 401, 403 or 404. */
export function shouldRetry(failureCount: number, error: unknown): boolean {
  if (failureCount >= 2) return false;
  if (error instanceof ApiError) return error.status === 0 ? false : error.status >= 500;
  return true;
}

/**
 * True when a login proxy redirected a request. For a query the app can't continue: it's thrown
 * to the route's error page (see queryClient.ts), after one automatic reload at most. For an
 * action nothing reloads; the form shows it with <ActionError>, whose "Sign in again" link the
 * user opens when ready (in a new tab, to keep what they typed).
 *
 * The pattern for every form (ACT-46 onwards):
 *
 *   const save = useSaveRepo();                    // a useMutation hook in this file
 *   <form onSubmit={...save.mutate(values)}> ... <ActionError error={save.error} /> </form>
 */
export function isLoginRedirect(error: unknown): boolean {
  return error instanceof ApiError && error.code === LOGIN_REDIRECT;
}

/** True for the errors that stop the whole app (auth.ts): the login ended, or access refused. */
export function isAppBlocking(error: unknown): boolean {
  return error instanceof ApiError && (error.code === LOGIN_REQUIRED || error.code === ACCESS_REFUSED);
}
