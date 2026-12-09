// Data hooks: the way pages get data. Each page's data gets a query-options factory here (used by
// both the page's hook and the route's prefetch) and a small hook, for example:
//
//   export const runQuery = (runId: string) => apiQuery<RunDetails>(`/runs/${encodeURIComponent(runId)}`);
//   export const useRun = (runId: string) => useQuery(runQuery(runId));
//
// Pages call useRun(); routes.tsx prefetches runQuery(params.runId) on hover. Pages never call
// fetch or the API client themselves, so they can also run with other data sources.

import { queryOptions, useQuery } from "@tanstack/react-query";
import { ApiError, apiRequest, LOGIN_REDIRECT } from "./api";

export function apiQuery<T>(path: string) {
  return queryOptions({
    queryKey: ["admin-api", path] as const,
    queryFn: ({ signal }) => apiRequest<T>(path, { signal }),
  });
}

export function useApiQuery<T>(path: string) {
  return useQuery(apiQuery<T>(path));
}

/** Retry network errors and server errors, never client errors such as 401, 403 or 404. */
export function shouldRetry(failureCount: number, error: unknown): boolean {
  if (failureCount >= 2) return false;
  if (error instanceof ApiError) return error.status === 0 ? false : error.status >= 500;
  return true;
}

/**
 * True when a login proxy redirected a request. The app can't continue then: queries throw it to
 * the route's error page (see queryClient.ts), which asks the user to reload and sign in.
 */
export function isLoginRedirect(error: unknown): boolean {
  return error instanceof ApiError && error.code === LOGIN_REDIRECT;
}
