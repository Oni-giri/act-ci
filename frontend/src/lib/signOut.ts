// Signing out stays a real form POST to /logout (it works without JavaScript, and the server
// keeps its own rules). This clears what the app holds in memory as the form leaves the page.

import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useCallback } from "react";
import { setCsrfToken, useCsrfToken } from "./api";

/**
 * Clears the query cache and the CSRF token, just after the browser has read the form: its
 * hidden token field must still hold the token when the form is submitted.
 */
export function clearOnSignOut(queryClient: QueryClient, later: (run: () => void) => void = (run) => setTimeout(run, 0)): void {
  later(() => {
    queryClient.clear();
    setCsrfToken(null);
  });
}

/**
 * For the sign-out form (shown only when password login is on, see useSession):
 *
 *   const signOut = useSignOut();
 *   <form method="post" action="/logout" onSubmit={signOut.onSubmit}>
 *     <input type="hidden" name="csrf_token" value={signOut.csrfToken ?? ""} />
 */
export function useSignOut() {
  const queryClient = useQueryClient();
  const csrfToken = useCsrfToken();
  const onSubmit = useCallback(() => clearOnSignOut(queryClient), [queryClient]);
  return { csrfToken, onSubmit };
}
