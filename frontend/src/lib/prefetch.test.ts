import { QueryClient, queryOptions } from "@tanstack/react-query";
import type { RouteObject } from "react-router";
import { describe, expect, it, vi } from "vitest";
import { createPrefetcher, matchAppPage, parseAppHref, type AppRouteHandle } from "./prefetch";

function setup() {
  const homeLazy = vi.fn(async () => ({ Component: () => null }));
  const runLazy = vi.fn(async () => ({ Component: () => null }));
  const notFoundLazy = vi.fn(async () => ({ Component: () => null }));
  const runQueryFn = vi.fn(async () => ({ id: "r1" }));
  const runHandle: AppRouteHandle = {
    prefetch: ({ params, searchParams }) => [
      queryOptions({ queryKey: ["run", params.runId, searchParams.get("tab")], queryFn: runQueryFn }),
    ],
  };
  const routes: RouteObject[] = [
    {
      path: "/",
      children: [
        { index: true, lazy: homeLazy },
        { path: "runs/:runId", lazy: runLazy, handle: runHandle },
        { path: "*", lazy: notFoundLazy },
      ],
    },
  ];
  const queryClient = new QueryClient({ defaultOptions: { queries: { staleTime: 60_000 } } });
  return { routes, queryClient, homeLazy, runLazy, notFoundLazy, runQueryFn, prefetch: createPrefetcher({ routes, queryClient }) };
}

describe("prefetch", () => {
  it("loads the page code and its declared queries once", async () => {
    const s = setup();
    await s.prefetch("/runs/r1?tab=logs");
    await s.prefetch("/runs/r1?tab=logs");
    expect(s.runLazy).toHaveBeenCalledTimes(1);
    expect(s.runQueryFn).toHaveBeenCalledTimes(1);
    expect(s.queryClient.getQueryData(["run", "r1", "logs"])).toEqual({ id: "r1" });
    expect(s.homeLazy).not.toHaveBeenCalled();
  });

  it("does nothing for unknown pages and links outside the app", async () => {
    const s = setup();
    for (const href of ["/nope/deeper", "https://example.com/runs/r1", "//example.com/runs/r1", "runs/r1"]) {
      await s.prefetch(href);
    }
    expect(s.notFoundLazy).not.toHaveBeenCalled();
    expect(s.runLazy).not.toHaveBeenCalled();
  });

  it("tries again after a failed code load", async () => {
    const s = setup();
    s.homeLazy.mockRejectedValueOnce(new TypeError("Failed to fetch dynamically imported module"));
    await s.prefetch("/");
    await s.prefetch("/");
    expect(s.homeLazy).toHaveBeenCalledTimes(2);
  });
});

describe("matchAppPage", () => {
  it("separates app pages from the catch-all", () => {
    const { routes } = setup();
    expect(matchAppPage(routes, "/")).not.toBeNull();
    expect(matchAppPage(routes, "/runs/abc?x=1")?.searchParams.get("x")).toBe("1");
    expect(matchAppPage(routes, "/login")).toBeNull();
    expect(matchAppPage(routes, "//evil.example/")).toBeNull();
  });

  it("parses only app-relative links", () => {
    expect(parseAppHref("/runs?status=failed")).toEqual({ pathname: "/runs", search: "?status=failed" });
    expect(parseAppHref("http://example.com/")).toBeNull();
    expect(parseAppHref("/\\example.com")).not.toBeNull();
  });
});
