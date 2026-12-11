// The full-page message when there's nothing to keep (lib/auth.ts): a page's first load found the
// login ended (401 login_required), or this connection may not use Act-CI (403 access_refused).
// It replaces every page. For access_refused it also clears the query cache: no data stays in
// memory. "Try again" (and showing or focusing the tab, see lib/session.ts) checks again.

import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { ACCESS_REFUSED, type AppBlock } from "../lib/auth";
import { browser } from "../lib/browser";
import { usePageTitle } from "../lib/page";
import { checkSignedIn, loginHref } from "../lib/session";
import { ActionButton } from "./ActionButton";

export function BlockedPage({ block }: { block: AppBlock }) {
  const queryClient = useQueryClient();
  const refused = block.code === ACCESS_REFUSED;
  usePageTitle(refused ? "Access refused" : "Sign in again");
  // After the pages have unmounted (their effects clean up first), so no query fetches again.
  useEffect(() => {
    if (refused) queryClient.clear();
  }, [queryClient, refused]);

  return (
    <main className="om-main">
      <div className="om-page-col" role="alert">
        {refused ? (
          <>
            <h1>Act-CI refused this connection</h1>
            <p>{block.message}</p>
          </>
        ) : (
          <>
            <h1>Sign in again</h1>
            <p>Your login has ended. Sign in to carry on where you were.</p>
            <p>
              <a className="om-btn om-btn-p" href={loginHref(browser.here())}>
                Sign in
              </a>
            </p>
          </>
        )}
      </div>
      <div className="om-page-col">
        <TryAgain still={refused ? "Act-CI still refuses this connection." : "You're still signed out. Sign in, then try again."} />
      </div>
    </main>
  );
}

function TryAgain({ still }: { still: string }) {
  const [state, setState] = useState<"idle" | "checking" | "still">("idle");
  const tryAgain = async () => {
    setState("checking");
    // On success the app leaves this page by itself (lib/session.ts).
    if (!(await checkSignedIn(true))) setState("still");
  };
  return (
    <>
      <p>
        <ActionButton off={state === "checking"} onClick={() => void tryAgain()}>
          Try again
        </ActionButton>
      </p>
      <p role="status">{state === "still" ? still : ""}</p>
    </>
  );
}
