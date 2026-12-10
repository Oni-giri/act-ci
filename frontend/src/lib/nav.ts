// The app's navigation, in one place: the sidebar, the phone menu and search all show these, in
// the same order as the server's pages (templates/base.html). Pages not yet in the React app are
// plain links to the server's pages; RouterLink (and useGo) send app pages through the router.

import { createContext, createElement, useCallback, useContext, type ReactNode } from "react";
import { useNavigate, type RouteObject } from "react-router";
import { browser } from "./browser";
import { matchAppPage } from "./prefetch";

export type NavKey = "runs" | "attention" | "repos" | "impact" | "tokens" | "github" | "activity" | "backup";

export interface NavEntry {
  key: NavKey;
  label: string;
  /** Shorter, for the phone's bottom bar. */
  short: string;
  href: string;
  /** What search shows for it. */
  search: string;
  group: "main" | "workspace";
}

export const NAV: readonly NavEntry[] = [
  { key: "runs", label: "Runs", short: "Runs", href: "/runs", search: "Open workflow runs", group: "main" },
  {
    key: "attention",
    label: "Needs you",
    short: "Needs you",
    href: "/runs?status=attention",
    search: "Open runs needing you",
    group: "main",
  },
  { key: "repos", label: "Repositories", short: "Repos", href: "/repos", search: "Manage repositories", group: "main" },
  { key: "impact", label: "Impact", short: "Impact", href: "/impact", search: "See queue, capacity and cost", group: "main" },
  { key: "tokens", label: "API tokens", short: "Tokens", href: "/tokens", search: "Manage API tokens", group: "workspace" },
  { key: "github", label: "GitHub", short: "GitHub", href: "/github", search: "Set up GitHub", group: "workspace" },
  {
    key: "activity",
    label: "Activity log",
    short: "Activity",
    href: "/activity",
    search: "Inspect the activity log",
    group: "workspace",
  },
  { key: "backup", label: "Backup", short: "Backup", href: "/backup", search: "Back up Act-CI", group: "workspace" },
];

/** The runs of one repo. */
export function repoRunsHref(name: string): string {
  return `/runs?repo=${encodeURIComponent(name)}`;
}

/** Which sidebar item the address belongs to, as on the server's pages. */
export function activeNav(pathname: string, search: string): NavKey | null {
  const params = new URLSearchParams(search);
  const first = pathname.split("/")[1] ?? "";
  if (first === "runs") return params.get("status") === "attention" ? "attention" : "runs";
  if (first === "repos") return "repos";
  const entry = NAV.find((n) => n.href === `/${first}`);
  return entry ? entry.key : null;
}

/** The repo a runs list is filtered by, for the sidebar's repo links. */
export function activeRepo(pathname: string, search: string): string | null {
  if (pathname !== "/runs") return null;
  return new URLSearchParams(search).get("repo");
}

/**
 * Goes to an address from code (search, a message's action): through the router for app pages,
 * else a full load of the server's page.
 */
export function useGo(): (href: string) => void {
  const routes = useContext(RoutesContext);
  const navigate = useNavigate();
  return useCallback(
    (href: string) => {
      if (routes && matchAppPage(routes, href)) void navigate(href);
      else browser.assign(href);
    },
    [navigate, routes],
  );
}

const RoutesContext = createContext<RouteObject[] | null>(null);

/** Gives useGo the app's routes (main.tsx). Without it, useGo always loads the whole page. */
export function AppRoutesProvider({ routes, children }: { routes: RouteObject[]; children: ReactNode }) {
  return createElement(RoutesContext.Provider, { value: routes }, children);
}
