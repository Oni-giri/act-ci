// Every app page, each loaded on demand (route.lazy), so the first load stays small.
// A page module exports `Component` (and later `loader` or `ErrorBoundary` if needed).
// `handle.prefetch` lists the queries to warm on hover; see lib/prefetch.ts.
//
// Paths and nesting live in routePaths.ts (plain data the build reads without running this file);
// here each route id gets its component or lazy module.

import { Outlet, type RouteObject } from "react-router";
import { AppShell } from "./components/AppShell";
import { Loading } from "./components/Loading";
import { RouteError } from "./components/RouteError";
import { activityParams, activityQuery, backupQuery, githubQuery, impactDays, impactQuery, tokensQuery } from "./lib/adminQueries";
import type { AppRouteHandle } from "./lib/prefetch";
import { repoIdParam, repoLimitsQuery, repoSchedulesQuery, reposQuery } from "./lib/repos";
import { routeTree, type RouteId, type RouteSpec } from "./routePaths";
import { runQuery, runsQuery } from "./lib/runs";

type RouteParts = Omit<RouteObject, "id" | "path" | "index" | "children" | "caseSensitive">;

const runsHandle = {
  prefetch: ({ searchParams }) => [runsQuery(searchParams.get("repo")?.trim() ?? "", searchParams.get("status")?.trim() ?? "")],
} satisfies AppRouteHandle;
// Run details only, never its logs (they load for the steps the page opens).
const runHandle = {
  prefetch: ({ params }) => (params.runId ? [runQuery(params.runId)] : []),
} satisfies AppRouteHandle;

const parts: Record<RouteId, RouteParts> = {
  // The shell's own errors replace everything; a page's show in the shell (the "pages" layout).
  root: { Component: AppShell, ErrorBoundary: RouteError, HydrateFallback: Loading },
  pages: { Component: Outlet, ErrorBoundary: RouteError },
  home: { lazy: () => import("./pages/runs/RunsPage"), handle: runsHandle },
  runs: { lazy: () => import("./pages/runs/RunsPage"), handle: runsHandle },
  run: { lazy: () => import("./pages/runs/RunPage"), handle: runHandle },
  repos: {
    lazy: () => import("./pages/repos/Repos"),
    handle: { prefetch: () => [reposQuery] } satisfies AppRouteHandle,
  },
  "repo-limits": {
    lazy: () => import("./pages/repos/RepoLimits"),
    handle: { prefetch: ({ params }) => repoQueries(params.repoId, repoLimitsQuery) } satisfies AppRouteHandle,
  },
  "repo-schedules": {
    lazy: () => import("./pages/repos/RepoSchedules"),
    handle: { prefetch: ({ params }) => repoQueries(params.repoId, repoSchedulesQuery) } satisfies AppRouteHandle,
  },
  impact: {
    lazy: () => import("./pages/admin/Impact"),
    handle: { prefetch: ({ searchParams }) => [impactQuery(impactDays(searchParams))] } satisfies AppRouteHandle,
  },
  tokens: { lazy: () => import("./pages/admin/Tokens"), handle: { prefetch: () => [tokensQuery] } satisfies AppRouteHandle },
  github: { lazy: () => import("./pages/admin/GitHub"), handle: { prefetch: () => [githubQuery] } satisfies AppRouteHandle },
  activity: {
    lazy: () => import("./pages/admin/Activity"),
    handle: {
      prefetch: ({ searchParams }) => {
        const { limit, offset } = activityParams(searchParams);
        return [activityQuery(limit, offset)];
      },
    } satisfies AppRouteHandle,
  },
  backup: { lazy: () => import("./pages/admin/Backup"), handle: { prefetch: () => [backupQuery] } satisfies AppRouteHandle },
  "not-found": { lazy: () => import("./pages/NotFound") },
};

function repoQueries<Q>(param: string | undefined, query: (repoId: string) => Q): Q[] {
  const repoId = repoIdParam(param);
  return repoId === null ? [] : [query(repoId)];
}

/** Builds React Router routes from the plain tree and the parts above. */
export function buildRoutes(specs: readonly RouteSpec[], byId: Record<string, RouteParts> = parts): RouteObject[] {
  return specs.map((spec): RouteObject => {
    const extra = byId[spec.id];
    if (!extra) throw new Error(`routes.tsx has nothing for route ${spec.id}`);
    if (spec.index) return { ...extra, id: spec.id, index: true };
    return {
      ...extra,
      id: spec.id,
      ...(spec.path === undefined ? {} : { path: spec.path }),
      ...(spec.children ? { children: buildRoutes(spec.children, byId) } : {}),
    };
  });
}

export const routes: RouteObject[] = buildRoutes(routeTree);
