// @vitest-environment jsdom
import { QueryClientProvider, useQuery } from "@tanstack/react-query";
import { act, StrictMode, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { renderToString } from "react-dom/server";
import { createMemoryRouter, Outlet, RouterProvider, type RouteObject } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../lib/api";
import { blockApp, noteSignedIn, resetAppBlock } from "../lib/auth";
import { browser } from "../lib/browser";
import { resetBuildState } from "../lib/build";
import { createQueryClient } from "../lib/queryClient";
import { RouteError } from "./RouteError";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const CHUNK_KEY = "act-ci:chunk-reload";
const chunkError = () => new TypeError("Failed to fetch dynamically imported module: /ui-assets/app/assets/Runs-AbCd1234.js");

/** A router that is already showing this error at the root, as after a failed lazy load. */
function routerWithError(error: unknown) {
  const routes: RouteObject[] = [{ id: "root", path: "/", Component: Outlet, ErrorBoundary: RouteError }];
  return createMemoryRouter(routes, { hydrationData: { errors: { root: error } } });
}

let root: Root | null = null;
let container: HTMLElement | null = null;

async function render(ui: ReactNode): Promise<HTMLElement> {
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  await act(async () => root!.render(ui));
  return container;
}

let reload: ReturnType<typeof vi.fn<() => void>>;
/** What the server says when asked which build it has (HEAD /): an upgrade, by default. */
let serverBuild: (() => Promise<Response>) = async () => new Response(null, { headers: { "X-Act-CI-Build": "build-b" } });
let online = true;

beforeEach(() => {
  window.sessionStorage.clear();
  resetBuildState("build-a");
  reload = vi.fn<() => void>();
  vi.spyOn(browser, "reload").mockImplementation(reload);
  serverBuild = async () => new Response(null, { headers: { "X-Act-CI-Build": "build-b" } });
  online = true;
  vi.stubGlobal("fetch", vi.fn(() => serverBuild()));
  vi.spyOn(navigator, "onLine", "get").mockImplementation(() => online);
});

/** Lets the build check answer and React show the outcome. */
const settle = () => act(async () => new Promise((resolve) => setTimeout(resolve, 0)));

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  root = null;
  container = null;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  resetBuildState(null);
});

describe("RouteError: a missing code file", () => {
  it("changes nothing while rendering: no storage write, no request and no reload", () => {
    const html = renderToString(<RouterProvider router={routerWithError(chunkError())} />);
    expect(html).toContain("Loading this page");
    expect(fetch).not.toHaveBeenCalled();
    expect(window.sessionStorage.getItem(CHUNK_KEY)).toBeNull();
    expect(reload).not.toHaveBeenCalled();
  });

  it("reloads once after rendering, and remembers it for this build", async () => {
    const view = await render(
      <StrictMode>
        <RouterProvider router={routerWithError(chunkError())} />
      </StrictMode>,
    );
    await settle();
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(reload).toHaveBeenCalledTimes(1); // once, even though StrictMode runs effects twice
    expect(window.sessionStorage.getItem(CHUNK_KEY)).toBe("build-a");
    expect(view.textContent).toContain("Loading the latest version");
  });

  it("shows the error instead of reloading again for the same build", async () => {
    window.sessionStorage.setItem(CHUNK_KEY, "build-a");
    const view = await render(<RouterProvider router={routerWithError(chunkError())} />);
    await settle();
    expect(reload).not.toHaveBeenCalled();
    expect(view.querySelector("[role=alert]")?.textContent).toContain("Act-CI may have been updated");
  });

  it("reloads again after another upgrade", async () => {
    window.sessionStorage.setItem(CHUNK_KEY, "build-old");
    await render(<RouterProvider router={routerWithError(chunkError())} />);
    await settle();
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("never reloads without sessionStorage", async () => {
    vi.spyOn(browser, "sessionStorage").mockReturnValue(null);
    const view = await render(<RouterProvider router={routerWithError(chunkError())} />);
    await settle();
    expect(reload).not.toHaveBeenCalled();
    expect(view.querySelector("[role=alert]")?.textContent).toContain("couldn't be loaded");
  });

  it("doesn't reload for other errors", async () => {
    const view = await render(<RouterProvider router={routerWithError(new Error("boom"))} />);
    await settle();
    expect(reload).not.toHaveBeenCalled();
    expect(fetch).not.toHaveBeenCalled();
    expect(view.querySelector("h1")?.textContent).toBe("Something went wrong");
  });
});

describe("RouteError: a code file that didn't load because of the network", () => {
  /** A page whose code fails to load `failures` times (like going offline), then loads. */
  function flakyRouter(failures: number) {
    let left = failures;
    const routes: RouteObject[] = [
      { id: "root", path: "/", Component: Outlet, ErrorBoundary: RouteError, children: [
        {
          id: "tokens",
          path: "tokens",
          lazy: async () => {
            if (left > 0) {
              left -= 1;
              throw chunkError();
            }
            return { Component: () => <h1>API tokens</h1> };
          },
        },
      ] },
    ];
    return createMemoryRouter(routes, { initialEntries: ["/tokens"] });
  }

  it("offline: stays in the app, never reloads, and offers Try again", async () => {
    online = false;
    const view = await render(<RouterProvider router={flakyRouter(1)} />);
    await settle();
    expect(reload).not.toHaveBeenCalled();
    expect(fetch).not.toHaveBeenCalled();
    expect(view.querySelector("h1")?.textContent).toBe("Can't load this page");
    expect(view.textContent).toContain("You're offline");
    expect(document.title).toBe("Can't load this page · Act-CI");
    expect(window.sessionStorage.getItem(CHUNK_KEY)).toBeNull();
    online = true;
    await act(async () => view.querySelector("button")!.click());
    await settle();
    expect(view.querySelector("h1")?.textContent).toBe("API tokens");
  });

  it("Act-CI can't be reached: the same, and the page loads by itself once back online", async () => {
    serverBuild = async () => {
      throw new TypeError("Failed to fetch");
    };
    const view = await render(<RouterProvider router={flakyRouter(1)} />);
    await settle();
    expect(reload).not.toHaveBeenCalled();
    expect(view.querySelector("h1")?.textContent).toBe("Can't load this page");
    await act(async () => window.dispatchEvent(new Event("online")));
    await settle();
    expect(view.querySelector("h1")?.textContent).toBe("API tokens");
  });

  describe("Act-CI can't be reached, but the browser stays online", () => {
    let visibility: DocumentVisibilityState = "visible";
    beforeEach(() => {
      visibility = "visible";
      vi.spyOn(document, "visibilityState", "get").mockImplementation(() => visibility);
      vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
      serverBuild = async () => {
        throw new TypeError("Failed to fetch");
      };
    });
    afterEach(() => {
      vi.useRealTimers();
    });
    const wait = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));
    const asks = () => vi.mocked(fetch).mock.calls.length;

    it("asks again less and less often, and loads the page by itself once Act-CI answers", async () => {
      const view = await render(<RouterProvider router={flakyRouter(1)} />);
      await wait(0);
      expect(view.querySelector("h1")?.textContent).toBe("Can't load this page");
      expect(asks()).toBe(1); // the build check
      await wait(2_000);
      expect(asks()).toBe(2);
      await wait(3_999);
      expect(asks()).toBe(2); // then after 4 s
      await wait(1);
      expect(asks()).toBe(3);
      serverBuild = async () => new Response(null, { headers: { "X-Act-CI-Build": "build-a" } });
      await wait(8_000);
      expect(view.querySelector("h1")?.textContent).toBe("API tokens");
      expect(reload).not.toHaveBeenCalled();
      // Loaded: no more asking.
      const after = asks();
      await wait(120_000);
      expect(asks()).toBe(after);
    });

    it("waits at most 30 s between asks", async () => {
      await render(<RouterProvider router={flakyRouter(1)} />);
      await wait(0);
      await wait(2_000 + 4_000 + 8_000 + 16_000);
      expect(asks()).toBe(5);
      await wait(30_000);
      expect(asks()).toBe(6);
      await wait(30_000);
      expect(asks()).toBe(7);
    });

    it("doesn't ask while the page is hidden, and asks as soon as it's shown", async () => {
      const view = await render(<RouterProvider router={flakyRouter(1)} />);
      await wait(0);
      visibility = "hidden";
      await act(async () => document.dispatchEvent(new Event("visibilitychange")));
      await wait(60_000);
      expect(asks()).toBe(1);
      serverBuild = async () => new Response(null, { headers: { "X-Act-CI-Build": "build-a" } });
      visibility = "visible";
      await act(async () => document.dispatchEvent(new Event("visibilitychange")));
      await wait(0);
      expect(asks()).toBe(2);
      expect(view.querySelector("h1")?.textContent).toBe("API tokens");
    });

    it("stops asking when the user leaves the error", async () => {
      await render(<RouterProvider router={flakyRouter(1)} />);
      await wait(0);
      await act(async () => root!.unmount());
      root = null;
      await wait(120_000);
      expect(asks()).toBe(1);
    });
  });

  it("the server still has this build: no reload, Try again loads the file", async () => {
    serverBuild = async () => new Response(null, { headers: { "X-Act-CI-Build": "build-a" } });
    const view = await render(<RouterProvider router={flakyRouter(1)} />);
    await settle();
    expect(reload).not.toHaveBeenCalled();
    expect(view.textContent).toContain("Part of the app didn't arrive");
    await act(async () => view.querySelector("button")!.click());
    await settle();
    expect(view.querySelector("h1")?.textContent).toBe("API tokens");
  });

  it("still offline after Try again: the same message, still no reload", async () => {
    online = false;
    const view = await render(<RouterProvider router={flakyRouter(2)} />);
    await settle();
    await act(async () => view.querySelector("button")!.click());
    await settle();
    expect(view.querySelector("h1")?.textContent).toBe("Can't load this page");
    expect(reload).not.toHaveBeenCalled();
  });
});

describe("RouteError: a login redirect", () => {
  it("shows a full-page 'sign in again' error with a reload button", async () => {
    const error = new ApiError(0, "Reload the page to sign in again.", "login_redirect");
    const view = await render(<RouterProvider router={routerWithError(error)} />);
    expect(view.querySelector("h1")?.textContent).toBe("Sign in again");
    expect(view.textContent).toContain("Reload the page to sign in again.");
    expect(reload).not.toHaveBeenCalled();
    await act(async () => view.querySelector("button")!.click());
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("replaces the whole app when a page's query hits it", async () => {
    function Page() {
      const query = useQuery({
        queryKey: ["shell"],
        queryFn: async () => {
          throw new ApiError(0, "Reload the page to sign in again.", "login_redirect");
        },
      });
      return <h1>{query.isPending ? "Loading" : "Page"}</h1>;
    }
    function Shell() {
      return (
        <div>
          <nav>Sidebar</nav>
          <Outlet />
        </div>
      );
    }
    const router = createMemoryRouter([
      { id: "root", path: "/", Component: Shell, ErrorBoundary: RouteError, children: [{ index: true, Component: Page }] },
    ]);
    const view = await render(
      <QueryClientProvider client={createQueryClient()}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    await vi.waitFor(() => expect(view.querySelector("h1")?.textContent).toBe("Sign in again"));
    expect(view.textContent).not.toContain("Sidebar");
  });
});

describe("RouteError: after signing in again", () => {
  afterEach(() => resetAppBlock());

  it("leaves the error and shows the page again", async () => {
    const routes: RouteObject[] = [
      {
        id: "root",
        path: "/",
        Component: () => <h1>The page</h1>,
        ErrorBoundary: RouteError,
      },
    ];
    const router = createMemoryRouter(routes, {
      hydrationData: { errors: { root: new ApiError(401, "Admin login required", "login_required") } },
    });
    blockApp({ code: "login_required", message: "Admin login required" });
    const view = await render(
      <QueryClientProvider client={createQueryClient()}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    expect(view.querySelector("h1")?.textContent).toBe("Sign in again");
    await act(async () => noteSignedIn());
    await act(async () => new Promise((resolve) => setTimeout(resolve, 0)));
    expect(view.querySelector("h1")?.textContent).toBe("The page");
  });
});

describe("RouteError: the tab title names what's shown (rule 5)", () => {
  beforeEach(() => {
    document.title = "Runs · Act-CI";
  });
  afterEach(() => resetAppBlock());

  it("while reloading for a missing code file", async () => {
    await render(<RouterProvider router={routerWithError(chunkError())} />);
    await settle();
    expect(reload).toHaveBeenCalledTimes(1);
    expect(document.title).toBe("Loading… · Act-CI");
  });

  it("for an error, a login redirect, and a missing file it won't reload for", async () => {
    await render(<RouterProvider router={routerWithError(new Error("boom"))} />);
    expect(document.title).toBe("Something went wrong · Act-CI");
    await act(async () => root!.unmount());
    root = null;
    document.title = "Runs · Act-CI";
    await render(<RouterProvider router={routerWithError(new ApiError(0, "Sign in.", "login_redirect"))} />);
    expect(document.title).toBe("Sign in again · Act-CI");
    await act(async () => root!.unmount());
    root = null;
    window.sessionStorage.setItem(CHUNK_KEY, "build-a");
    await render(<RouterProvider router={routerWithError(chunkError())} />);
    await settle();
    expect(document.title).toBe("Something went wrong · Act-CI");
  });

  it("for the full-page messages: signed out, and access refused", async () => {
    blockApp({ code: "login_required", message: "Admin login required" });
    await render(
      <QueryClientProvider client={createQueryClient()}>
        <RouterProvider router={routerWithError(new ApiError(401, "Admin login required", "login_required"))} />
      </QueryClientProvider>,
    );
    expect(document.title).toBe("Sign in again · Act-CI");
    await act(async () => blockApp({ code: "access_refused", message: "Set a password first." }));
    expect(document.title).toBe("Access refused · Act-CI");
  });
});
