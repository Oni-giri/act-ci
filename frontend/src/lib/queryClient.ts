import { QueryClient } from "@tanstack/react-query";
import { isFinalAnswer, isLoginRedirect, shouldRetry } from "./data";

export function createQueryClient(): QueryClient {
  // Actions go through useAction (lib/action.ts), never TanStack mutations: it refreshes the
  // sidebar's counts after each one itself.
  return new QueryClient({
    defaultOptions: {
      queries: {
        // Show cached data straight away, then refresh it (rule 4).
        staleTime: 5_000,
        gcTime: 5 * 60_000,
        retry: shouldRetry,
        // An unknown run or repository is read once on a direct load, not again as its page mounts.
        retryOnMount: (query) => !(query.state.status === "error" && isFinalAnswer(query.state.error)),
        refetchOnWindowFocus: true,
        // A login redirect stops the app: show the full-page error rather than a stale page.
        throwOnError: (error) => isLoginRedirect(error),
      },
    },
  });
}
