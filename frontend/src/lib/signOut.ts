// Signing out stays a real form POST to /logout (it works without JavaScript, and the server
// keeps its own rules). As the form leaves, the app stops talking to the server and keeps the
// screen as it is until the browser replaces the page (auth.ts, "signing out"): nothing races the
// logout, and no "Sign in again" message flashes. What it holds in memory is cleared as the page
// goes away.

import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useCallback, useRef, useState, type FormEvent } from "react";
import { ApiError, loadSession, setCsrfToken, useCsrfToken } from "./api";
import { beginSignOut, isSigningOut, LOGIN_REQUIRED } from "./auth";
import { browser } from "./browser";
import { toast } from "./toasts";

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
 * Called just before the Sign out form is sent (its token field already holds the fresh token).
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
 *
 * The form is sent with a token fresh from the server, like Backup's: the one the tab got when it
 * loaded expires after 12 hours (and its cookie with it), and a tab is often open longer than
 * that. If the login has already ended, there's nothing to sign out of: it goes to the login page.
 */
export function useSignOut() {
  const queryClient = useQueryClient();
  const csrfToken = useCsrfToken();
  const sending = useRef(false);
  const [pending, setPending] = useState(false);
  const onSubmit = useCallback(
    async (event: FormEvent<HTMLFormElement>) => {
      event.preventDefault();
      if (sending.current || isSigningOut()) return;
      const form = event.currentTarget;
      sending.current = true;
      setPending(true);
      try {
        const fresh = (await loadSession(undefined, { forAction: true })).csrf_token;
        const field = form.elements.namedItem("csrf_token");
        if (field instanceof HTMLInputElement) field.value = fresh;
        startSignOut(queryClient);
        form.submit();
      } catch (error) {
        sending.current = false;
        setPending(false);
        if (error instanceof ApiError && error.status === 401 && error.code === LOGIN_REQUIRED) {
          browser.assign("/login");
          return;
        }
        toast.error(`Couldn't sign out. ${error instanceof Error ? error.message : "Try again."}`);
      }
    },
    [queryClient],
  );
  return { csrfToken, onSubmit, pending };
}
