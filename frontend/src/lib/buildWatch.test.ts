import { createMemoryRouter, type RouteObject } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { browser } from "./browser";
import { noteServerBuild, resetBuildState } from "./build";
import { reloadOnNewBuild, type BuildWatchDeps } from "./buildWatch";

const Page = () => null;

function setup() {
  // "/lazy/:id" loads its code on demand, like the app's pages; "/sync" needs nothing loaded.
  const lazy = vi.fn(async () => ({ Component: Page }));
  const routes: RouteObject[] = [
    {
      path: "/",
      Component: Page,
      children: [
        { index: true, Component: Page },
        { path: "sync", Component: Page },
        { path: "lazy/:id", lazy },
      ],
    },
  ];
  const router = createMemoryRouter(routes, { initialEntries: ["/"] });
  const deps = {
    changed: vi.fn(() => serverChanged),
    assign: vi.fn<(href: string) => void>(),
    replace: vi.fn<(href: string) => void>(),
    reload: vi.fn<() => void>(),
  } satisfies BuildWatchDeps;
  const stop = reloadOnNewBuild(router, deps);
  return { router, deps, lazy, stop };
}

let serverChanged = false;

afterEach(() => {
  serverChanged = false;
  resetBuildState(null);
  vi.restoreAllMocks();
});

describe("reloadOnNewBuild", () => {
  it("leaves navigation alone while the build is the same", async () => {
    const { router, deps, lazy } = setup();
    await router.navigate("/lazy/1");
    await router.navigate("/sync");
    await router.navigate(-1);
    await vi.waitFor(() => expect(router.state.location.pathname).toBe("/lazy/1"));
    expect(lazy).toHaveBeenCalledOnce();
    expect(deps.assign).not.toHaveBeenCalled();
    expect(deps.reload).not.toHaveBeenCalled();
  });

  it("blocks router.navigate after an upgrade and loads the target instead", async () => {
    const { router, deps, lazy } = setup();
    const before = router.state.location;
    serverChanged = true;
    await router.navigate("/lazy/7?tab=logs#step-3");
    expect(deps.assign).toHaveBeenCalledExactlyOnceWith("/lazy/7?tab=logs#step-3");
    // React Router did nothing: no history entry, no code loaded, still on the old page.
    expect(router.state.location).toBe(before);
    expect(router.state.navigation.state).toBe("idle");
    expect(lazy).not.toHaveBeenCalled();
  });

  it("keeps a replace a replace", async () => {
    const { router, deps } = setup();
    serverChanged = true;
    await router.navigate("/sync", { replace: true });
    expect(deps.replace).toHaveBeenCalledExactlyOnceWith("/sync");
    expect(deps.assign).not.toHaveBeenCalled();
    expect(router.state.location.pathname).toBe("/");
  });

  it("reloads on Back and Forward, without blocking (which would rewind history)", async () => {
    const { router, deps } = setup();
    await router.navigate("/lazy/1");
    await router.navigate("/sync");
    serverChanged = true;
    await router.navigate(-1);
    expect(deps.reload).toHaveBeenCalledOnce();
    expect(deps.assign).not.toHaveBeenCalled();
    expect(deps.replace).not.toHaveBeenCalled();
  });

  it("starts one full load, then blocks everything else", async () => {
    const { router, deps, lazy } = setup();
    serverChanged = true;
    await router.navigate("/sync");
    await router.navigate("/lazy/2");
    await router.navigate("/lazy/3", { replace: true });
    expect(deps.assign).toHaveBeenCalledExactlyOnceWith("/sync");
    expect(deps.replace).not.toHaveBeenCalled();
    expect(lazy).not.toHaveBeenCalled();
    expect(router.state.location.pathname).toBe("/");
  });

  it("stops when asked", async () => {
    const { router, deps, stop } = setup();
    stop();
    serverChanged = true;
    await router.navigate("/sync");
    expect(deps.changed).not.toHaveBeenCalled();
    expect(router.state.location.pathname).toBe("/sync");
  });

  it("uses the server's X-Act-CI-Build and the browser by default", async () => {
    const router = createMemoryRouter([{ path: "/", Component: Page, children: [{ path: "sync", Component: Page }] }]);
    const assign = vi.spyOn(browser, "assign").mockImplementation(() => undefined);
    reloadOnNewBuild(router);
    resetBuildState("build-a");
    noteServerBuild("build-a");
    await router.navigate("/sync");
    expect(assign).not.toHaveBeenCalled();
    noteServerBuild("build-b");
    await router.navigate("/");
    expect(assign).toHaveBeenCalledExactlyOnceWith("/");
    expect(router.state.location.pathname).toBe("/sync");
  });
});
