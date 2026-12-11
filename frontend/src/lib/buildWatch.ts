// After an upgrade, the next navigation loads the whole page, whatever starts it: a link, Back or
// Forward, or code calling router.navigate. RouterLink also catches link clicks itself.
//
// It uses React Router's blocker, so React Router never commits the navigation with the old code:
// - PUSH / REPLACE: the navigation is blocked (no history entry, no code loaded) and the browser
//   loads the target instead (location.assign, or location.replace for a REPLACE).
// - POP (Back, Forward): the address bar already shows the target. Blocking would make React Router
//   step history back again, racing with the reload, so it isn't blocked: the page reloads at the
//   new address, and React Router (which writes no history for a POP) is gone with the old page.
//
// A router has one active blocker: the last one registered wins. A page that adds its own (an
// "unsaved changes" prompt with useBlocker) replaces this one while it's mounted, and must check
// buildChanged() itself if it should still load the new app.

import { NavigationType, type BlockerFunction, type DataRouter } from "react-router";
import { browser } from "./browser";
import { buildChanged } from "./build";

export const BUILD_BLOCKER_KEY = "act-ci:new-build";

export interface BuildWatchDeps {
  changed: () => boolean;
  assign: (href: string) => void;
  replace: (href: string) => void;
  reload: () => void;
}

const defaults: BuildWatchDeps = {
  changed: buildChanged,
  assign: (href) => browser.assign(href),
  replace: (href) => browser.replace(href),
  reload: () => browser.reload(),
};

/** Starts watching the router's navigations. Returns a function that stops. */
export function reloadOnNewBuild(
  router: Pick<DataRouter, "getBlocker" | "deleteBlocker" | "createHref">,
  deps: BuildWatchDeps = defaults,
): () => void {
  let leaving = false;
  const block: BlockerFunction = ({ nextLocation, historyAction }) => {
    const pop = historyAction === NavigationType.Pop;
    // Once a full load has started, keep React Router from doing anything more.
    if (leaving) return !pop;
    if (!deps.changed()) return false;
    leaving = true;
    if (pop) {
      deps.reload();
      return false;
    }
    const href = router.createHref(nextLocation);
    if (historyAction === NavigationType.Replace) deps.replace(href);
    else deps.assign(href);
    return true;
  };
  router.getBlocker(BUILD_BLOCKER_KEY, block);
  return () => router.deleteBlocker(BUILD_BLOCKER_KEY);
}
