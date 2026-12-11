// New API tokens whose answer came after the user started leaving the API tokens page
// (lib/newToken.ts), each in a dialog, once.
//
// The dialog's host, NewTokenElsewhere, sits at the app's root, beside the router (main.tsx):
// outside every route and lazy boundary, so it shows whatever the router is doing, even while
// the next page's code is still loading. Late tokens queue: each shows until Done.

import { lazy, Suspense, useEffect, useRef } from "react";
import { flushSync } from "react-dom";
import { doneWithNewToken, forgetNewTokens, useNewTokenElsewhere } from "../lib/newToken";

// Already loaded when it's needed: the Tokens page imports it (pages/admin/NewTokenDialog.tsx).
const NewTokenDialog = lazy(() =>
  import("../pages/admin/NewTokenDialog").then((module) => ({ default: module.NewTokenDialog })),
);

/**
 * Clears the token when the browser leaves the page by a full page load (a link to a server page,
 * a reload): otherwise Back could show it again from the back/forward cache. flushSync updates
 * the page before the browser keeps its snapshot; pageshow covers a browser that kept it anyway.
 */
export function useForgetOnPageHide(active: boolean, forget: () => void) {
  const latest = useRef(forget);
  latest.current = forget;
  useEffect(() => {
    if (!active) return;
    const onHide = () => flushSync(() => latest.current());
    const onShow = (event: PageTransitionEvent) => {
      if (event.persisted) latest.current();
    };
    window.addEventListener("pagehide", onHide);
    window.addEventListener("pageshow", onShow);
    return () => {
      window.removeEventListener("pagehide", onHide);
      window.removeEventListener("pageshow", onShow);
    };
  }, [active]);
}

/** The oldest late token, in a dialog; Done shows the next. Leaving the page forgets them all. */
export function NewTokenElsewhere() {
  const created = useNewTokenElsewhere();
  useForgetOnPageHide(created !== null, forgetNewTokens);
  if (!created) return null;
  return (
    <Suspense fallback={null}>
      {/* A new dialog for each token, so focus starts afresh in it. */}
      <NewTokenDialog key={created.token.id} created={created} onDone={doneWithNewToken} />
    </Suspense>
  );
}
