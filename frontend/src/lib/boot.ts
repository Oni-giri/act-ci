// The first load (ACT-51): before the first render, load what the opened page shows (its code,
// its data, the session and the sidebar) together, so the page appears complete in one render
// instead of after a chain of requests. The server's index.html already asked the browser to
// preload the same files and /admin/api reads (src/act_ci/spa.py), so these usually answer at
// once; each request is sent once either way.
//
// Never waits longer than FIRST_RENDER_WAIT_MS: on a slow server the shell shows its loading
// states as before.

import type { QueryClient } from "@tanstack/react-query";
import type { RouteObject } from "react-router";
import { sessionQuery, shellQuery } from "./data";
import { runFirstLoad, type Prefetch } from "./prefetch";

/** The longest the first render waits for the page's code and data. */
export const FIRST_RENDER_WAIT_MS = 300;

export interface FirstLoadOptions {
  routes: RouteObject[];
  queryClient: QueryClient;
  /** The page's code and data (lib/prefetch.ts), the same as a link's prefetch. */
  prefetch: Prefetch;
  /** The address opened: path and query. */
  href: string;
  waitMs?: number;
  /** Called once everything the first load started has answered (or failed), however long it took. */
  onSettled?: () => void;
}

/**
 * Starts loading the opened page (its route's prefetch, then its firstLoad), the session and the
 * sidebar, and resolves once all are done
 * (failed ones included: the page shows their errors as usual) or after `waitMs`.
 */
export function loadFirstPage({ routes, queryClient, prefetch, href, waitMs = FIRST_RENDER_WAIT_MS, onSettled }: FirstLoadOptions): Promise<void> {
  const work = Promise.allSettled([
    queryClient.prefetchQuery(sessionQuery),
    queryClient.prefetchQuery(shellQuery),
    prefetch(href).then(() => runFirstLoad({ routes, queryClient, href })),
  ]);
  if (onSettled) void work.then(() => onSettled());
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<void>((resolve) => {
    timer = setTimeout(resolve, waitMs);
  });
  return Promise.race([work.then(() => undefined), timeout]).finally(() => clearTimeout(timer));
}
