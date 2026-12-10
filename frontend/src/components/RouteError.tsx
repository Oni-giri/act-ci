import { useEffect, useRef, useState } from "react";
import { isRouteErrorResponse, useLocation, useNavigate, useRouteError } from "react-router";
import { useAuthState } from "../lib/auth";
import { browser } from "../lib/browser";
import { isChunkLoadError, reloadOnceForMissingChunk } from "../lib/build";
import { isLoginRedirect } from "../lib/data";
import { AppLink } from "../lib/links";
import { usePageTitle } from "../lib/page";
import { SessionRecovery } from "../lib/session";
import { BlockedPage } from "./BlockedPage";

export function RouteError() {
  const error = useRouteError();
  const chunkError = isChunkLoadError(error);
  const [decision, setDecision] = useState<{ error: unknown; reloading: boolean } | null>(null);
  const tried = useRef<unknown>(undefined);
  const auth = useAuthState();
  const block = auth.block;
  const out = auth.signedOut || block !== null;
  const navigate = useNavigate();
  const location = useLocation();
  const wasOut = useRef(out);

  // Signed in again (lib/session.ts): whatever went wrong while out may work now, so leave this
  // error and show the page again. Navigating to the same address (replacing it) clears the
  // route's error and loads the page afresh.
  useEffect(() => {
    if (wasOut.current && !out) {
      void navigate(location.pathname + location.search + location.hash, { replace: true, state: location.state });
    }
    wasOut.current = out;
  }, [out, navigate, location]);

  // A missing code file usually means Act-CI was upgraded while this tab was open: reload once
  // per build per tab, and never without sessionStorage. Writing storage and reloading are side
  // effects, so they happen after rendering, never during it.
  useEffect(() => {
    if (!chunkError || tried.current === error) return; // StrictMode runs effects twice
    tried.current = error;
    setDecision({ error, reloading: reloadOnceForMissingChunk(browser.sessionStorage(), () => browser.reload()) });
  }, [error, chunkError]);

  const gaveUp = decision !== null && decision.error === error && !decision.reloading;
  const reloading = chunkError && !gaveUp;
  const loginRedirect = isLoginRedirect(error);
  // BlockedPage sets its own.
  usePageTitle(block ? null : reloading ? "Loading…" : loginRedirect ? "Sign in again" : "Something went wrong");

  // Signed out or refused while loading a page: the same full-page message as AppShell's, which
  // checks again on focus too (AppShell isn't there to do it).
  if (block) {
    return (
      <>
        <SessionRecovery />
        <BlockedPage block={block} />
      </>
    );
  }

  if (reloading) {
    return (
      <p className="om-page-col" role="status">
        Loading the latest version of Act-CI…
      </p>
    );
  }

  if (loginRedirect) {
    return (
      <div className="om-page-col" role="alert">
        <h1>Sign in again</h1>
        <p>{(error as Error).message}</p>
        <p>
          <button type="button" className="om-btn om-btn-p" onClick={() => browser.reload()}>
            Reload the page
          </button>
        </p>
      </div>
    );
  }

  const message = isRouteErrorResponse(error)
    ? `${error.status} ${error.statusText}`
    : chunkError
      ? "Part of the app couldn't be loaded. Act-CI may have been updated: reload the page."
      : "Something went wrong while showing this page.";
  return (
    <div className="om-page-col" role="alert">
      <h1>Something went wrong</h1>
      <p>{message}</p>
      <p>
        <AppLink className="om-link" href="/">Go to the start page</AppLink>
      </p>
    </div>
  );
}
