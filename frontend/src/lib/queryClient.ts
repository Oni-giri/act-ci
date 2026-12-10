import { QueryClient } from "@tanstack/react-query";
import { isLoginRedirect, shouldRetry } from "./data";

export function createQueryClient(): QueryClient {
  return new QueryClient({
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
}
