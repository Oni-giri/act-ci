// After an upgrade, the next navigation loads the whole page, whatever starts it: a link, Back or
// Forward, or code calling router.navigate. RouterLink also catches link clicks before React
// Router starts loading anything.

import type { DataRouter, Location } from "react-router";
import { browser } from "./browser";
import { buildChanged } from "./build";

export interface BuildWatchDeps {
  changed: () => boolean;
  /** Load this app URL (already including the basename) as a whole new page. */
  fullLoad: (href: string) => void;
}

const defaults: BuildWatchDeps = {
  changed: buildChanged,
  fullLoad: (href) => browser.fullLoad(href),
};

/**
 * Watches the router. When a navigation starts (or finishes without loading anything) and the
 * server has a different build from this tab, loads its target as a full page, once.
 * Returns a function that stops watching.
 */
export function reloadOnNewBuild(
  router: Pick<DataRouter, "subscribe" | "state" | "createHref">,
  deps: BuildWatchDeps = defaults,
): () => void {
  let shown = router.state.location.key;
  let done = false;
  return router.subscribe((state) => {
    if (done) return;
    const pending: Location | undefined = state.navigation.state === "idle" ? undefined : state.navigation.location;
    const committed = state.location.key === shown ? undefined : state.location;
    shown = state.location.key;
    const target = pending ?? committed;
    if (!target || !deps.changed()) return;
    done = true;
    deps.fullLoad(router.createHref(target));
  });
}
