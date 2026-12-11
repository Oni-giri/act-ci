import { useCallback, useEffect, useRef, useState } from "react";
import { isRouteErrorResponse, useLocation, useNavigate, useRouteError } from "react-router";
import { useAuthState } from "../lib/auth";
import { browser } from "../lib/browser";
import { chunkFailureCause, isChunkLoadError, reloadOnceForMissingChunk, serverAnswers } from "../lib/build";
import { isLoginRedirect } from "../lib/data";
import { AppLink } from "../lib/links";
import { usePageTitle } from "../lib/page";
import { SessionRecovery } from "../lib/session";
import { BlockedPage } from "./BlockedPage";

/**
 * What to do about a code file that didn't load (lib/build.ts chunkFailureCause): "checking" while
 * asking the server; "offline" and "retry" stay in the app with Try again; "reloading" loads the
 * new build; "gave-up" when it already reloaded once for this build.
 */
type ChunkPhase = "checking" | "offline" | "retry" | "reloading" | "gave-up";

// While Act-CI can't be reached: ask again after 2 s, then twice as long each time, at most 30 s.
const FIRST_ASK_MS = 2_000;
const LAST_ASK_MS = 30_000;

export function RouteError() {
  const error = useRouteError();
  const chunkError = isChunkLoadError(error);
  const [decision, setDecision] = useState<{ error: unknown; phase: ChunkPhase } | null>(null);
  const tried = useRef<unknown>(undefined);
  const mounted = useRef(true);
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

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  // A code file that didn't load. Offline (or Act-CI unreachable), the app stays and offers Try
  // again; a reload then would only show the browser's error page. Act-CI upgraded while this tab
  // was open (the server has another build): reload once per build per tab, and never without
  // sessionStorage. The server still has this build: the file is there, so Try again loads it.
  // Writing storage and reloading are side effects, so they happen after rendering, never during it.
  useEffect(() => {
    if (!chunkError || tried.current === error) return; // StrictMode runs effects twice
    tried.current = error;
    void chunkFailureCause().then((cause) => {
      if (!mounted.current || tried.current !== error) return;
      let phase: ChunkPhase;
      if (cause === "offline") phase = "offline";
      else if (cause === "same-build") phase = "retry";
      else phase = reloadOnceForMissingChunk(browser.sessionStorage(), () => browser.reload()) ? "reloading" : "gave-up";
      setDecision({ error, phase });
    });
  }, [error, chunkError]);

  // Loading the page again (React Router forgets a lazy load that failed): a new error, if any,
  // is checked afresh.
  const retry = useCallback(() => {
    void navigate(location.pathname + location.search + location.hash, { replace: true, state: location.state });
  }, [navigate, location]);
  const phase: ChunkPhase | null = chunkError ? (decision !== null && decision.error === error ? decision.phase : "checking") : null;

  // Back online: try again by itself (also while checking, in case it came back meanwhile).
  useEffect(() => {
    if (phase !== "offline" && phase !== "checking") return;
    window.addEventListener("online", retry);
    return () => window.removeEventListener("online", retry);
  }, [phase, retry]);

  // Online but Act-CI didn't answer (a restart, a proxy blip): ask it again, less and less often,
  // while the page is visible, and load the page once it answers.
  useEffect(() => {
    if (phase !== "offline") return;
    let stopped = false;
    let asking = false;
    let timer: number | undefined;
    let delay = FIRST_ASK_MS;
    const schedule = () => {
      timer = window.setTimeout(() => void ask(), delay);
      delay = Math.min(delay * 2, LAST_ASK_MS);
    };
    const ask = async () => {
      timer = undefined;
      // Hidden: asked again when it's shown.
      if (stopped || asking || document.visibilityState === "hidden") return;
      asking = true;
      const answered = await serverAnswers();
      asking = false;
      if (stopped) return;
      if (answered) retry();
      else schedule();
    };
    const onVisible = () => {
      if (document.visibilityState === "visible" && timer === undefined) void ask();
    };
    schedule();
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      stopped = true;
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [phase, retry]);

  const cantLoad = phase === "offline" || phase === "retry";
  const loginRedirect = isLoginRedirect(error);
  // BlockedPage sets its own.
  usePageTitle(
    block
      ? null
      : phase === "checking" || phase === "reloading"
        ? "Loading…"
        : cantLoad
          ? "Can't load this page"
          : loginRedirect
            ? "Sign in again"
            : "Something went wrong",
  );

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

  if (phase === "checking" || phase === "reloading") {
    return (
      <p className="om-page-col" role="status">
        {phase === "reloading" ? "Loading the latest version of Act-CI…" : "Loading this page…"}
      </p>
    );
  }

  if (cantLoad) {
    return (
      <div className="om-page-col" role="alert">
        <h1>Can't load this page</h1>
        <p>
          {phase === "offline"
            ? "You're offline, or Act-CI can't be reached. This page loads by itself when the connection is back."
            : "Part of the app didn't arrive. Try again."}
        </p>
        <p>
          <button type="button" className="om-btn om-btn-p" onClick={retry}>
            Try again
          </button>
        </p>
      </div>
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
