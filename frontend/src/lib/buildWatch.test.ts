import { createMemoryRouter, type RouteObject } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { browser } from "./browser";
import { noteServerBuild, resetBuildState } from "./build";
import { reloadOnNewBuild } from "./buildWatch";

const Page = () => null;

// "/lazy" loads its code on demand, like the app's pages; "/sync" needs nothing loaded.
const routes: RouteObject[] = [
  {
    path: "/",
    Component: Page,
    children: [
      { index: true, Component: Page },
      { path: "sync", Component: Page },
      { path: "lazy/:id", lazy: async () => ({ Component: Page }) },
    ],
  },
];

function setup(initial = "/") {
  const router = createMemoryRouter(routes, { initialEntries: [initial] });
  const fullLoad = vi.fn<(href: string) => void>();
  const stop = reloadOnNewBuild(router, { changed: () => serverChanged, fullLoad });
  return { router, fullLoad, stop };
}

let serverChanged = false;

afterEach(() => {
  serverChanged = false;
  resetBuildState(null);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("reloadOnNewBuild", () => {
  it("leaves navigation alone while the build is the same", async () => {
    const { router, fullLoad } = setup();
    await router.navigate("/lazy/1");
    await router.navigate("/sync");
    await router.navigate(-1);
    await vi.waitFor(() => expect(router.state.location.pathname).toBe("/lazy/1"));
    expect(fullLoad).not.toHaveBeenCalled();
  });

  it("loads router.navigate's target as a full page after an upgrade", async () => {
    const { router, fullLoad } = setup();
    serverChanged = true;
    void router.navigate("/lazy/7?tab=logs#step-3");
    await vi.waitFor(() => expect(fullLoad).toHaveBeenCalled());
    expect(fullLoad).toHaveBeenCalledExactlyOnceWith("/lazy/7?tab=logs#step-3");
  });

  it("also when the navigation needs nothing loaded", async () => {
    const { router, fullLoad } = setup();
    serverChanged = true;
    await router.navigate("/sync");
    expect(fullLoad).toHaveBeenCalledExactlyOnceWith("/sync");
  });

  it("catches Back and Forward", async () => {
    const { router, fullLoad } = setup();
    await router.navigate("/lazy/1");
    await router.navigate("/sync");
    serverChanged = true;
    await router.navigate(-1);
    await vi.waitFor(() => expect(fullLoad).toHaveBeenCalled());
    expect(fullLoad).toHaveBeenCalledExactlyOnceWith("/lazy/1");
  });

  it("loads once, and stops when asked", async () => {
    const first = setup();
    serverChanged = true;
    await first.router.navigate("/sync");
    await first.router.navigate("/lazy/2");
    expect(first.fullLoad).toHaveBeenCalledTimes(1);

    serverChanged = false;
    const second = setup();
    second.stop();
    serverChanged = true;
    await second.router.navigate("/sync");
    expect(second.fullLoad).not.toHaveBeenCalled();
  });

  it("uses the server's X-Act-CI-Build by default", async () => {
    const router = createMemoryRouter(routes);
    const fullLoad = vi.spyOn(browser, "fullLoad").mockImplementation(() => undefined);
    reloadOnNewBuild(router);
    resetBuildState("build-a");
    noteServerBuild("build-a");
    await router.navigate("/sync");
    expect(fullLoad).not.toHaveBeenCalled();
    noteServerBuild("build-b");
    await router.navigate("/lazy/3");
    expect(fullLoad).toHaveBeenCalledExactlyOnceWith("/lazy/3");
  });
});

describe("browser.fullLoad", () => {
  function fakeWindow(pathname: string, search = "", hash = "") {
    const location = { pathname, search, hash, reload: vi.fn(), assign: vi.fn() };
    vi.stubGlobal("window", { location });
    return location;
  }

  it("goes to a new URL with a new history entry", () => {
    const location = fakeWindow("/runs");
    browser.fullLoad("/runs/7?tab=logs");
    expect(location.assign).toHaveBeenCalledExactlyOnceWith("/runs/7?tab=logs");
    expect(location.reload).not.toHaveBeenCalled();
  });

  it("reloads when the address bar already shows the URL (Back, Forward)", () => {
    const location = fakeWindow("/runs/7", "?tab=logs", "#s3");
    browser.fullLoad("/runs/7?tab=logs#s3");
    expect(location.reload).toHaveBeenCalledOnce();
    expect(location.assign).not.toHaveBeenCalled();
  });
});
