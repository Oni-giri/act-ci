// Signing out stays a real form POST to /logout (it works without JavaScript, and the server
// keeps its own rules). As the form leaves, the app stops talking to the server and keeps the
// screen as it is until the browser replaces the page (auth.ts, "signing out"): nothing races the
// logout, and no "Sign in again" message flashes. What it holds in memory is cleared as the page
// goes away.

import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useCallback } from "react";
import { setCsrfToken, useCsrfToken } from "./api";
import { beginSignOut, isSigningOut } from "./auth";
import { browser } from "./browser";

type PageEvents = Pick<Window, "addEventListener">;

// One handler of each per page (the same function added twice is only added once).
let clearOnHide: (() => void) | null = null;
let reloadOnShow: (() => void) | null = null;

function onPageHide(): void {
  clearOnHide?.();
  clearOnHide = null;
}

function onPageShow(event: Event): void {
  if ((event as PageTransitionEvent).persisted && isSigningOut()) reloadOnShow?.();
}

/**
 * Called as the Sign out form is submitted (the browser has already read its token field).
 * Stops every request (in flight or to come), then clears the query cache and the CSRF token
 * when the page is hidden. If the browser shows this page again from its back/forward cache,
 * it reloads, so the app starts from what the server says now.
 */
export function startSignOut(
  queryClient: QueryClient,
  page: PageEvents = window,
  reload: () => void = () => browser.reload(),
): void {
  if (isSigningOut()) return; // a second submit
  beginSignOut();
  void queryClient.cancelQueries();
  clearOnHide = () => {
    queryClient.clear();
    setCsrfToken(null);
  };
  reloadOnShow = reload;
  page.addEventListener("pagehide", onPageHide);
  page.addEventListener("pageshow", onPageShow);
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
  const onSubmit = useCallback(() => startSignOut(queryClient), [queryClient]);
  return { csrfToken, onSubmit };
}
