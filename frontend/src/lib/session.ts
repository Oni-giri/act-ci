// Getting back from signed out or blocked (auth.ts) without losing anything.
//
// While signed out or blocked, the tab asks /session once (probeSession, shared by events that
// come together) when it's shown or focused, and when a "Sign in again" link or "Try again" is
// used. Never on a timer: a tab left alone sends nothing. Once it works, every query is marked
// stale and the ones on screen refresh.

import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { probeSession } from "./api";
import { useAuthState } from "./auth";

/** The login page, returning here afterwards (the server checks `next`). */
export function loginHref(here: string): string {
  return `/login?next=${encodeURIComponent(here)}`;
}

/** Checks /session now: true when the login is back. `force` for a button the user pressed. */
export function checkSignedIn(force = false): Promise<boolean> {
  return probeSession({ force });
}

/** For RouteError, which shows BlockedPage in AppShell's place. */
export function SessionRecovery(): null {
  useSessionRecovery();
  return null;
}

/** Used once, by the app's outermost component (AppShell, or RouteError in its place). */
export function useSessionRecovery(): void {
  const queryClient = useQueryClient();
  const auth = useAuthState();
  const out = auth.signedOut || auth.block !== null;

  useEffect(() => {
    if (!out) return;
    const check = () => {
      if (document.visibilityState !== "hidden") void probeSession();
    };
    window.addEventListener("focus", check);
    document.addEventListener("visibilitychange", check);
    return () => {
      window.removeEventListener("focus", check);
      document.removeEventListener("visibilitychange", check);
    };
  }, [out]);

  const wasOut = useRef(out);
  useEffect(() => {
    if (wasOut.current && !out) {
      // Queries that were waiting have already sent their request: don't cancel and repeat them.
      void queryClient.invalidateQueries(undefined, { cancelRefetch: false });
    }
    wasOut.current = out;
  }, [out, queryClient]);
}
