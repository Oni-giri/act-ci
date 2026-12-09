// Every app page, each loaded on demand (route.lazy), so the first load stays small.
// A page module exports `Component` (and later `loader` or `ErrorBoundary` if needed).
// `handle.prefetch` lists the queries to warm on hover; see lib/prefetch.ts.

import type { RouteObject } from "react-router";
import { AppShell } from "./components/AppShell";
import { Loading } from "./components/Loading";
import { RouteError } from "./components/RouteError";
import type { AppRouteHandle } from "./lib/prefetch";

export const routes: RouteObject[] = [
  {
    id: "root",
    path: "/",
    Component: AppShell,
    ErrorBoundary: RouteError,
    HydrateFallback: Loading,
    children: [
      {
        id: "home",
        index: true,
        lazy: () => import("./pages/Home"),
        handle: {} satisfies AppRouteHandle,
      },
      {
        id: "not-found",
        path: "*",
        lazy: () => import("./pages/NotFound"),
      },
    ],
  },
];
