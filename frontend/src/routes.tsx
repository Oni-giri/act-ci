// Every app page, each loaded on demand (route.lazy), so the first load stays small.
// A page module exports `Component` (and later `loader` or `ErrorBoundary` if needed).
// `handle.prefetch` lists the queries to warm on hover; see lib/prefetch.ts.
//
// Paths and nesting live in routePaths.ts (plain data the build reads without running this file);
// here each route id gets its component or lazy module.

import { Outlet, type LazyRouteFunction, type RouteObject } from "react-router";
import { AppShell } from "./components/AppShell";
import { Loading } from "./components/Loading";
import { RouteError } from "./components/RouteError";
import { activityParams, activityQuery, backupQuery, githubQuery, impactDays, impactQuery, tokensQuery } from "./lib/adminQueries";
import type { AppRouteHandle } from "./lib/prefetch";
import { repoIdParam, repoLimitsQuery, repoSchedulesQuery, reposQuery } from "./lib/repos";
import { routeTree, type PageModule, type RouteId, type RouteSpec } from "./routePaths";
import { loadRunPage, runQuery, runsCursor, runsQuery } from "./lib/runs";

type RouteParts = Omit<RouteObject, "id" | "path" | "index" | "children" | "caseSensitive" | "lazy">;

// Each page module named in routePaths.ts, loaded on demand. The key is the import's path, so the
// build can tell the server which files each page needs (routes.test.ts checks they agree).
export const pageModules: Record<PageModule, LazyRouteFunction<RouteObject>> = {
  "pages/runs/RunsPage": () => import("./pages/runs/RunsPage"),
  "pages/runs/RunPage": () => import("./pages/runs/RunPage"),
  "pages/repos/Repos": () => import("./pages/repos/Repos"),
  "pages/repos/RepoLimits": () => import("./pages/repos/RepoLimits"),
  "pages/repos/RepoSchedules": () => import("./pages/repos/RepoSchedules"),
  "pages/admin/Impact": () => import("./pages/admin/Impact"),
  "pages/admin/Tokens": () => import("./pages/admin/Tokens"),
  "pages/admin/GitHub": () => import("./pages/admin/GitHub"),
  "pages/admin/Activity": () => import("./pages/admin/Activity"),
  "pages/admin/Backup": () => import("./pages/admin/Backup"),
  "pages/NotFound": () => import("./pages/NotFound"),
};

const runsHandle = {
  prefetch: ({ searchParams }) => [
    runsQuery(searchParams.get("repo")?.trim() ?? "", searchParams.get("status")?.trim() ?? "", runsCursor(searchParams)),
  ],
} satisfies AppRouteHandle;
// Run details only, never its logs (they load for the steps the page opens).
const runHandle = {
  prefetch: ({ params }) => (params.runId ? [runQuery(params.runId)] : []),
  // Opened directly: the logs of the steps open by default, the report and the actions too.
  firstLoad: async ({ params, queryClient }) => {
    if (params.runId) await loadRunPage(queryClient, params.runId);
  },
} satisfies AppRouteHandle;

const parts: Record<RouteId, RouteParts> = {
  // The shell's own errors replace everything; a page's show in the shell (the "pages" layout).
  root: { Component: AppShell, ErrorBoundary: RouteError, HydrateFallback: Loading },
  pages: { Component: Outlet, ErrorBoundary: RouteError },
  home: { handle: runsHandle },
  runs: { handle: runsHandle },
  run: { handle: runHandle },
  repos: {
    handle: { prefetch: () => [reposQuery] } satisfies AppRouteHandle,
  },
  "repo-limits": {
    handle: { prefetch: ({ params }) => repoQueries(params.repoId, repoLimitsQuery) } satisfies AppRouteHandle,
  },
  "repo-schedules": {
    handle: { prefetch: ({ params }) => repoQueries(params.repoId, repoSchedulesQuery) } satisfies AppRouteHandle,
  },
  impact: {
    handle: { prefetch: ({ searchParams }) => [impactQuery(impactDays(searchParams))] } satisfies AppRouteHandle,
  },
  tokens: { handle: { prefetch: () => [tokensQuery] } satisfies AppRouteHandle },
  github: { handle: { prefetch: () => [githubQuery] } satisfies AppRouteHandle },
  activity: {
    handle: {
      prefetch: ({ searchParams }) => {
        const { limit, offset } = activityParams(searchParams);
        return [activityQuery(limit, offset)];
      },
    } satisfies AppRouteHandle,
  },
  backup: { handle: { prefetch: () => [backupQuery] } satisfies AppRouteHandle },
  "not-found": {},
};

function repoQueries<Q>(param: string | undefined, query: (repoId: string) => Q): Q[] {
  const repoId = repoIdParam(param);
  return repoId === null ? [] : [query(repoId)];
}

/** Builds React Router routes from the plain tree and the parts above. */
export function buildRoutes(
  specs: readonly RouteSpec[],
  byId: Record<string, RouteParts> = parts,
  modules: Record<string, LazyRouteFunction<RouteObject>> = pageModules,
): RouteObject[] {
  return specs.map((spec): RouteObject => {
    const own = byId[spec.id];
    if (!own) throw new Error(`routes.tsx has nothing for route ${spec.id}`);
    const lazy = spec.page === undefined ? undefined : modules[spec.page];
    if (spec.page !== undefined && !lazy) throw new Error(`routes.tsx doesn't load ${spec.page}`);
    const extra = lazy ? { ...own, lazy } : own;
    if (spec.index) return { ...extra, id: spec.id, index: true };
    return {
      ...extra,
      id: spec.id,
      ...(spec.path === undefined ? {} : { path: spec.path }),
      ...(spec.children ? { children: buildRoutes(spec.children, byId, modules) } : {}),
    };
  });
}

export const routes: RouteObject[] = buildRoutes(routeTree);
