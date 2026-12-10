// First load (ACT-51): what routePaths.ts tells the build to preload must be what the app really
// asks for straight away, or the browser loads it twice (and warns about an unused preload).
import { QueryClient } from "@tanstack/react-query";
import type { RouteObject } from "react-router";
import { describe, expect, it, vi } from "vitest";
import { loadFirstPage } from "./lib/boot";
import { sessionQuery, shellQuery } from "./lib/data";
import { runFirstLoad, type AppRouteHandle } from "./lib/prefetch";
import { PARAM_PATTERNS, routeTree, type RouteSpec } from "./routePaths";
import { pageModules, routes } from "./routes";

const SAMPLE: Record<string, string> = { runId: "run_abc-1", repoId: "12" };

interface Page {
  path: string;
  spec: RouteSpec;
  route: RouteObject;
  layoutData: string[];
}

function pages(specs: readonly RouteSpec[], objects: RouteObject[], parent = "/", layoutData: string[] = []): Page[] {
  return specs.flatMap((spec, i) => {
    const route = objects[i]!;
    expect(route.id).toBe(spec.id);
    const path =
      spec.index || spec.path === undefined
        ? parent
        : spec.path.startsWith("/")
          ? spec.path
          : `${parent.replace(/\/$/, "")}/${spec.path}`;
    if (spec.children) return pages(spec.children, route.children ?? [], path, [...layoutData, ...(spec.data ?? [])]);
    return spec.path === "*" ? [] : [{ path, spec, route, layoutData }];
  });
}

const fill = (item: string) => item.replace(/:([A-Za-z_]\w*)/g, (_, name: string) => encodeURIComponent(SAMPLE[name]!));

describe("routePaths.ts's preload lists", () => {
  const all = pages(routeTree, routes);

  it("cover every page", () => {
    expect(all.map((p) => p.path)).toEqual([
      "/", "/runs", "/runs/:runId", "/repos", "/repos/:repoId/limits", "/repos/:repoId/schedules",
      "/impact", "/tokens", "/github", "/activity", "/backup",
    ]);
    for (const page of all) expect(page.spec.page, page.path).toBeDefined();
  });

  it("list the shell's reads, which the shell makes on every page", () => {
    for (const page of all) {
      expect(page.layoutData, page.path).toEqual([sessionQuery.queryKey[1], shellQuery.queryKey[1]]);
    }
  });

  it("list exactly what each page's prefetch asks for at its plain address", () => {
    for (const page of all) {
      const params = Object.fromEntries((page.path.match(/:(\w+)/g) ?? []).map((p) => [p.slice(1), SAMPLE[p.slice(1)]!]));
      const handle = page.route.handle as AppRouteHandle | undefined;
      const queries = handle?.prefetch?.({ params, searchParams: new URLSearchParams() }) ?? [];
      const asked = queries.map((q) => {
        expect(q.queryKey[0], page.path).toBe("admin-api");
        return q.queryKey[1];
      });
      expect(asked, page.path).toEqual((page.spec.data ?? []).map(fill));
    }
  });

  it("only use parameters with a pattern, which the sample values match", () => {
    for (const [name, pattern] of Object.entries(PARAM_PATTERNS)) {
      expect(new RegExp(`^(?:${pattern})$`).test(SAMPLE[name]!), name).toBe(true);
    }
  });

  it("name page modules that routes.tsx loads lazily", async () => {
    const named = new Set(all.map((p) => p.spec.page));
    named.add("pages/NotFound");
    expect(new Set(Object.keys(pageModules))).toEqual(named);
    for (const page of all) expect(page.route.lazy, page.path).toBe(pageModules[page.spec.page as keyof typeof pageModules]);
  });
});

describe("loadFirstPage", () => {
  const firstLoadRoutes = (firstLoad: AppRouteHandle["firstLoad"]): RouteObject[] => [
    { path: "/", children: [{ path: "x/:id", handle: { firstLoad } satisfies AppRouteHandle }, { path: "*" }] },
  ];

  it("loads the session, the sidebar and the page, then the page's firstLoad, before resolving", async () => {
    const client = new QueryClient();
    const order: string[] = [];
    vi.spyOn(client, "prefetchQuery").mockImplementation(async (options) => {
      order.push(String((options as { queryKey: unknown[] }).queryKey[1]));
    });
    const prefetch = vi.fn(async (href: string) => {
      order.push(`prefetch ${href}`);
    });
    const firstLoad = vi.fn(async ({ params }: { params: Record<string, string | undefined> }) => {
      order.push(`firstLoad ${params.id}`);
    });
    await loadFirstPage({ routes: firstLoadRoutes(firstLoad), queryClient: client, prefetch, href: "/x/7?a=1" });
    expect(order).toEqual(["/session", "/shell", "prefetch /x/7?a=1", "firstLoad 7"]);
    expect(firstLoad.mock.calls[0]![0]).toMatchObject({ queryClient: client });
  });

  it("never waits longer than waitMs, and failures don't stop it", async () => {
    vi.useFakeTimers();
    try {
      const client = new QueryClient();
      vi.spyOn(client, "prefetchQuery").mockRejectedValue(new Error("down"));
      let done = false;
      const never = new Promise<void>(() => {});
      void loadFirstPage({ routes: [], queryClient: client, prefetch: () => never, href: "/", waitMs: 300 }).then(() => {
        done = true;
      });
      await vi.advanceTimersByTimeAsync(299);
      expect(done).toBe(false);
      await vi.advanceTimersByTimeAsync(1);
      expect(done).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });

  it("calls onSettled once everything has answered, even after it stopped waiting", async () => {
    vi.useFakeTimers();
    try {
      const client = new QueryClient();
      vi.spyOn(client, "prefetchQuery").mockResolvedValue(undefined);
      let finish!: () => void;
      const slow = new Promise<void>((resolve) => {
        finish = resolve;
      });
      const onSettled = vi.fn();
      let rendered = false;
      void loadFirstPage({ routes: [], queryClient: client, prefetch: () => slow, href: "/", waitMs: 300, onSettled }).then(() => {
        rendered = true;
      });
      await vi.advanceTimersByTimeAsync(300);
      expect(rendered).toBe(true);
      expect(onSettled).not.toHaveBeenCalled();
      finish();
      await vi.advanceTimersByTimeAsync(0);
      // With no arguments: main.tsx passes dropEarlyReads, whose argument is where the reads are.
      expect(onSettled).toHaveBeenCalledExactlyOnceWith();
    } finally {
      vi.useRealTimers();
    }
  });

  it("runFirstLoad does nothing for unknown pages", async () => {
    const firstLoad = vi.fn(async () => {});
    await runFirstLoad({ routes: firstLoadRoutes(firstLoad), queryClient: new QueryClient(), href: "/nope" });
    await runFirstLoad({ routes: firstLoadRoutes(firstLoad), queryClient: new QueryClient(), href: "https://x/x/1" });
    expect(firstLoad).not.toHaveBeenCalled();
  });
});
