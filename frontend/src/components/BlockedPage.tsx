// The full-page message when the app can't go on (lib/auth.ts): the login ended (401
// login_required) or this connection may not use Act-CI (403 access_refused). It replaces every
// page, so nothing keeps polling, and then clears the query cache: no data stays in memory.

import { useQueryClient } from "@tanstack/react-query";
import { useEffect } from "react";
import { ACCESS_REFUSED, type AppBlock } from "../lib/auth";
import { browser } from "../lib/browser";

/** The login page, returning here afterwards (the server checks `next`). */
export function loginHref(here: string): string {
  return `/login?next=${encodeURIComponent(here)}`;
}

export function BlockedPage({ block }: { block: AppBlock }) {
  const queryClient = useQueryClient();
  // After the pages have unmounted (their effects clean up first), so no query fetches again.
  useEffect(() => {
    queryClient.clear();
  }, [queryClient]);

  if (block.code === ACCESS_REFUSED) {
    return (
      <main className="om-main" role="alert">
        <div className="om-page-col">
          <h1>Act-CI refused this connection</h1>
          <p>{block.message}</p>
        </div>
      </main>
    );
  }
  return (
    <main className="om-main" role="alert">
      <div className="om-page-col">
        <h1>Sign in again</h1>
        <p>Your login has ended. Sign in to carry on where you were.</p>
        <p>
          <a className="om-btn om-btn-p" href={loginHref(browser.here())}>
            Sign in
          </a>
        </p>
      </div>
    </main>
  );
}
