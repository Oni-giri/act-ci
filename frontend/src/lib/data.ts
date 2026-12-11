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
  type QueryCache,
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
  LOGIN_REQUIRED_MESSAGE,
  type AdminSession,
  type ApiOk,
  type ApiParams,
  type ApiPath,
  type ApiSchema,
} from "./api";
import {
  ACCESS_REFUSED,
  appBlock,
  blockApp,
  isSignedOut,
  isSigningOut,
  LOGIN_REQUIRED,
  useAuthState,
  whenSignedIn,
} from "./auth";

export { useCsrfToken } from "./api";
export type { ApiSchema } from "./api";

export function apiQuery<T>(path: string) {
  return queryOptions({
    queryKey: ["admin-api", path] as const,
    queryFn: whileSignedIn(({ signal }) => apiRequest<T>(path, { signal })),
  });
}

/**
 * A queryFn that sends nothing while the tab is signed out (auth.ts). A query that already shows
 * data waits, keeping it, until the login is back. So does one that has nothing to show yet while
 * something else on screen has data (a section mounted later, a page opened from the sidebar):
 * the page stays, with the signed-out banner, and the query loads once signed in. Only when
 * nothing on screen has data (a first load) does a page's query (it has an observer) stop the app
 * with the full-page message instead, and so does its own 401. A prefetch (no observer) just
 * fails quietly.
 */
export function whileSignedIn<T>(queryFn: (context: QueryFunctionContext) => Promise<T>) {
  return async (context: QueryFunctionContext): Promise<T> => {
    const hasData = context.client.getQueryData(context.queryKey) !== undefined;
    const observed = () =>
      (context.client.getQueryCache().find({ queryKey: context.queryKey, exact: true })?.getObserversCount() ?? 0) > 0;
    for (;;) {
      // Signing out: wait (with nothing sent and nothing shown) until the page goes away.
      if (isSigningOut()) {
        await whenSignedIn(context.signal);
        continue;
      }
      if (isSignedOut()) {
        if (!hasData && !(observed() && somethingOnScreen(context.client.getQueryCache()))) {
          const block = appBlock() ?? { code: LOGIN_REQUIRED, message: LOGIN_REQUIRED_MESSAGE };
          if (observed()) blockApp(block);
          throw new ApiError(block.code === LOGIN_REQUIRED ? 401 : 403, block.message, block.code);
        }
        await whenSignedIn(context.signal);
      }
      try {
        return await queryFn(context);
      } catch (error) {
        // Signing out began while it was sent: wait for the page to go (loop), show nothing.
        if (isSigningOut() && !context.signal.aborted) continue;
        // A 401 older than a request that has since worked changed nothing (auth.ts): not ours to act on.
        if (!hasData && isLoginRequired(error) && observed() && isSignedOut()) {
          // Its own 401 signed the tab out: wait with the page (loop), or stop the app if there
          // is no page to keep.
          if (isSignedOut() && somethingOnScreen(context.client.getQueryCache())) continue;
          blockApp({ code: LOGIN_REQUIRED, message: (error as Error).message });
        }
        throw error;
      }
    }
  };
}

/** True when a query that's on screen (it has an observer) shows data. */
export function somethingOnScreen(cache: QueryCache): boolean {
  return cache.getAll().some((query) => query.state.data !== undefined && query.getObserversCount() > 0);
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
// count at each fetch. An entry goes when its query leaves the cache.
const pollFailures = new Map<string, number>();
const prunedCaches = new WeakSet<QueryCache>();

function prunePollFailures(cache: QueryCache): void {
  if (prunedCaches.has(cache)) return;
  prunedCaches.add(cache);
  cache.subscribe((event) => {
    if (event.type === "removed") pollFailures.delete(hashKey(event.query.queryKey));
  });
}

/** For tests: how many queries have failures counted. */
export function pollFailureEntries(): number {
  return pollFailures.size;
}

/** For tests. */
export function pollFailureCount(queryKey: QueryKey): number {
  return pollFailures.get(hashKey(queryKey)) ?? 0;
}

/**
 * Makes a query poll: every `every` ms (or a function of the data, e.g. faster while a run is
 * active). Polling pauses while the tab is hidden and refreshes as soon as it's visible again,
 * waits longer after errors (up to 30 s), stops after an answer that won't change (isFinalAnswer:
 * not found, refused), and keeps showing the cached data when a refresh fails (see refreshError).
 */
export function polling<TOptions extends { queryKey: QueryKey; queryFn?: unknown }>(
  options: TOptions,
  every: number | ((data: PolledData<TOptions> | undefined) => number),
) {
  const queryFn = options.queryFn;
  if (typeof queryFn !== "function") throw new Error("polling() needs a query with a queryFn");
  const counted = async (context: QueryFunctionContext) => {
    prunePollFailures(context.client.getQueryCache());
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
    refetchInterval: (query: { queryHash: string; state: { data: unknown; status: string; error: unknown } }) => {
      // Not found or refused won't change by asking again (a deleted or unknown run): the page
      // says so and stops; Try again, focus or a new visit asks once more.
      if (query.state.status === "error" && isFinalAnswer(query.state.error)) return false;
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

/**
 * The error of a failed refresh while cached data is still shown, for a "couldn't refresh" note.
 * Never the login ending: the signed-out banner says so once for the whole page.
 */
export function refreshError(result: Pick<UseQueryResult<unknown>, "isRefetchError" | "error">): Error | null {
  if (!result.isRefetchError || isAppBlocking(result.error) || isLoginRedirect(result.error)) return null;
  return result.error;
}

/** refreshError, and nothing while the tab is signed out (the banner covers it). */
export function useRefreshError(result: Pick<UseQueryResult<unknown>, "isRefetchError" | "error">): Error | null {
  const auth = useAuthState();
  return auth.signedOut || auth.block ? null : refreshError(result);
}

// ---- Session and sidebar ----

/** What the app needs from /session. The CSRF token stays out of the query cache (api.ts). */
export type AppSession = Omit<AdminSession, "csrf_token">;
export type Shell = ApiSchema<"AdminShell">;

export const sessionQuery = queryOptions({
  queryKey: ["admin-api", "/session"] as const,
  queryFn: whileSignedIn(async ({ signal }): Promise<AppSession> => {
    const { csrf_token: _token, ...session } = await loadSession(undefined, { signal });
    return session;
  }),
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

/** The sidebar's repos and counts. */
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
 * A refusal the same request would get again (not found, refused, invalid): not signed out (401),
 * a timeout (408) or too many requests (429). A page mounting on one (after the first load or a
 * hover prefetch got it) shows it without asking again; Try again does.
 */
export function isFinalAnswer(error: unknown): boolean {
  return error instanceof ApiError && error.status >= 400 && error.status < 500 && ![401, 408, 429].includes(error.status);
}

/**
 * True when a login proxy redirected a request. For a query the app can't continue: it's thrown
 * to the route's error page (see queryClient.ts), after one automatic reload at most. For an
 * action nothing reloads; the form shows it with <ActionError>, whose "Sign in again" link the
 * user opens when ready (in a new tab, to keep what they typed).
 *
 * The pattern for every form (ACT-46 onwards):
 *
 *   const save = useSaveRepo();                    // a useAction hook (lib/action.ts)
 *   <form onSubmit={...save.run(values)}> ... <ActionError error={save.error} /> </form>
 */
export function isLoginRedirect(error: unknown): boolean {
  return error instanceof ApiError && error.code === LOGIN_REDIRECT;
}

/** True when the login has ended (401): an action's form shows it with a "Sign in again" link. */
export function isLoginRequired(error: unknown): boolean {
  return error instanceof ApiError && error.status === 401 && error.code === LOGIN_REQUIRED;
}

/** True for the errors that stop the app or sign it out (auth.ts): the login ended, or access refused. */
export function isAppBlocking(error: unknown): boolean {
  return error instanceof ApiError && (error.code === LOGIN_REQUIRED || error.code === ACCESS_REFUSED);
}
