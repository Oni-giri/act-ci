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
      mutations: { retry: false, throwOnError: (error) => isLoginRedirect(error) },
    },
  });
}
