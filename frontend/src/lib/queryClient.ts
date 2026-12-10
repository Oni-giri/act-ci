import { MutationCache, QueryClient } from "@tanstack/react-query";
import { isLoginRedirect, shellQuery, shouldRetry } from "./data";

export function createQueryClient(): QueryClient {
  // Refresh the sidebar's counts after every action, whatever its outcome (rule 4): a failed one
  // may still have changed something. useAction (lib/action.ts), which every page uses, does this
  // itself; this covers any useMutation still to come.
  const mutationCache = new MutationCache({
    onSettled: () => client.invalidateQueries({ queryKey: shellQuery.queryKey }),
  });
  const client: QueryClient = new QueryClient({
    mutationCache,
    defaultOptions: {
      queries: {
        // Show cached data straight away, then refresh it (rule 4).
        staleTime: 5_000,
        gcTime: 5 * 60_000,
        retry: shouldRetry,
        refetchOnWindowFocus: true,
        // A login redirect stops the app: show the full-page error rather than a stale page.
        throwOnError: (error) => isLoginRedirect(error),
      },
      // Actions keep their errors, login redirects included, for the form to show inline
      // (components/ActionError.tsx), so nothing the user typed is lost.
      mutations: { retry: false },
    },
  });
  return client;
}
