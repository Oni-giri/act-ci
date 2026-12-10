// Load a page's code and data before the user clicks (rule 4): call the route's lazy() and
// TanStack's prefetchQuery for the queries the route declares in its handle. Never logs.

import type { FetchQueryOptions, QueryClient } from "@tanstack/react-query";
import { matchRoutes, type Params, type RouteObject } from "react-router";

export interface PrefetchArgs {
  params: Params;
  searchParams: URLSearchParams;
}

export interface AppRouteHandle {
  /** Queries to warm when a link to this route is hovered or focused. */
  prefetch?: (args: PrefetchArgs) => FetchQueryOptions<any, any, any, any>[];
  /**
   * First load only (lib/boot.ts), once `prefetch`'s queries are done: start the rest of what the
   * page asks for as soon as it shows (for Run details, its logs), and resolve when it's loaded.
   */
  firstLoad?: (args: PrefetchArgs & { queryClient: QueryClient }) => Promise<unknown>;
}

/** Splits an app-relative link ("/runs?status=failed") into path and query. */
export function parseAppHref(href: string): { pathname: string; search: string } | null {
  if (!href.startsWith("/") || href.startsWith("//")) return null;
  const url = new URL(href, "http://app.invalid");
  return { pathname: url.pathname, search: url.search };
}

/** The route matches for a link, or null when only the catch-all (not found) route matches. */
export function matchAppPage(routes: RouteObject[], href: string, basename = "/") {
  const parsed = parseAppHref(href);
  if (!parsed) return null;
  const matches = matchRoutes(routes, parsed.pathname, basename);
  if (!matches || matches.length === 0) return null;
  if (matches[matches.length - 1]!.route.path === "*") return null;
  return { matches, searchParams: new URLSearchParams(parsed.search) };
}

export type Prefetch = (href: string) => Promise<void>;

/** Runs the `firstLoad` of each route a link matches (after its prefetch). */
export async function runFirstLoad(options: {
  routes: RouteObject[];
  queryClient: QueryClient;
  href: string;
  basename?: string;
}): Promise<void> {
  const found = matchAppPage(options.routes, options.href, options.basename);
  if (!found) return;
  await Promise.all(
    found.matches.map(({ route, params }) =>
      (route.handle as AppRouteHandle | undefined)?.firstLoad?.({
        params,
        searchParams: found.searchParams,
        queryClient: options.queryClient,
      }),
    ),
  );
}

export function createPrefetcher(options: {
  routes: RouteObject[];
  queryClient: QueryClient;
  basename?: string;
}): Prefetch {
  const code = new WeakMap<RouteObject, Promise<unknown>>();
  return async (href) => {
    const found = matchAppPage(options.routes, href, options.basename);
    if (!found) return;
    const work: Promise<unknown>[] = [];
    for (const { route, params } of found.matches) {
      if (typeof route.lazy === "function") {
        let pending = code.get(route);
        if (!pending) {
          // A failed load is forgotten so the next hover tries again; the click reports errors.
          pending = Promise.resolve(route.lazy()).catch(() => code.delete(route));
          code.set(route, pending);
        }
        work.push(pending);
      }
      const handle = route.handle as AppRouteHandle | undefined;
      for (const query of handle?.prefetch?.({ params, searchParams: found.searchParams }) ?? []) {
        work.push(options.queryClient.prefetchQuery(query));
      }
    }
    await Promise.all(work);
  };
}
