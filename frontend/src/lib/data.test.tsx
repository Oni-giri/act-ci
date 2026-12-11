// @vitest-environment jsdom
import {
  focusManager,
  QueryClient,
  QueryClientProvider,
  QueryObserver,
  queryOptions,
  useMutation,
  useQuery,
} from "@tanstack/react-query";
import { act, useState } from "react";
import { createRoot, type Root } from "react-dom/client";
import { createMemoryRouter, RouterProvider } from "react-router";
import { afterEach, beforeEach, describe, expect, expectTypeOf, it, vi } from "vitest";
import { ActionError } from "../components/ActionError";
import { AppShell } from "../components/AppShell";
import { ApiError, apiRequest, currentCsrfToken, loadSession, probeSession, resetCsrfState, setCsrfToken } from "./api";
import { appBlock, authState, blockApp, isSigningOut, noteSignedOut, resetAppBlock, signedInWaiterCount } from "./auth";
import { browser } from "./browser";
import {
  apiQuery,
  getQuery,
  MAX_POLL_BACKOFF_MS,
  pollDelay,
  pollFailureCount,
  pollFailureEntries,
  polling,
  refreshError,
  sessionQuery,
  shellQuery,
  SHELL_POLL_MS,
  useRefreshError,
  useSession,
  useShell,
  type AppSession,
  type Shell,
} from "./data";
import { startSignOut, useSignOut } from "./signOut";
import { resetToasts, toastItems } from "./toasts";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const SHELL = {
  repos: [{ id: 1, name: "api", color: "sky", run_count: 3 }],
  counts: { runs: 3, needs_you: 1, needs_you_failed: true, repos: 1, active_tokens: 2, blocked_requests: 0 },
};
const SESSION = { csrf_token: "token-1", password_login: true, version: "0.4.1", build_id: "b1" };

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

function testClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 5_000 } } });
}

let root: Root | null = null;
let container: HTMLElement | null = null;

async function render(ui: React.ReactNode) {
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  await act(async () => root!.render(ui));
  return container;
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"] });
  focusManager.setFocused(true);
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  root = null;
  container?.remove();
  container = null;
  focusManager.setFocused(undefined);
  resetCsrfState();
  resetAppBlock();
  resetToasts();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("pollDelay", () => {
  it("doubles after each failure in a row, up to 30 seconds", () => {
    expect(pollDelay(1_500, 0)).toBe(1_500);
    expect([1, 2, 3, 4, 5, 6].map((n) => pollDelay(1_500, n))).toEqual([3_000, 6_000, 12_000, 24_000, 30_000, 30_000]);
    expect(pollDelay(5_000, 1000)).toBe(MAX_POLL_BACKOFF_MS);
    // A slow poll never gets faster because of errors.
    expect(pollDelay(60_000, 3)).toBe(60_000);
    expect(SHELL_POLL_MS).toBe(30_000);
  });
});

describe("polling", () => {
  function observe(queryFn: () => Promise<unknown>, every = 1_000) {
    const client = testClient();
    client.mount(); // listens to the tab's visibility, as QueryClientProvider does
    const options = polling(queryOptions({ queryKey: ["poll", every], queryFn }), every);
    const observer = new QueryObserver(client, options);
    const stop = observer.subscribe(() => undefined);
    const unsubscribe = () => {
      stop();
      client.unmount();
    };
    return { client, observer, unsubscribe };
  }

  it("refreshes every interval while the tab is visible", async () => {
    const fn = vi.fn(async () => "ok");
    const { unsubscribe } = observe(fn);
    await vi.advanceTimersByTimeAsync(0);
    expect(fn).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(3_000);
    expect(fn).toHaveBeenCalledTimes(4);
    unsubscribe();
  });

  it("stops for an answer that won't change (not found), and goes on after other failures", async () => {
    const gone = vi.fn(async () => {
      throw new ApiError(404, "Run 'run_x' not found", "not_found");
    });
    const first = observe(gone);
    await vi.advanceTimersByTimeAsync(60_000);
    // No polling of a deleted or unknown run (retries are for 5xx and network errors only).
    expect(gone).toHaveBeenCalledTimes(1);
    first.unsubscribe();
    // A proxy's plain-text 404 (no Act-CI error code), as while Act-CI restarts: keeps trying.
    const proxy = vi.fn(async () => {
      throw new ApiError(404, "Request failed (404)", null);
    });
    const third = observe(proxy, 2_000);
    await vi.advanceTimersByTimeAsync(120_000);
    expect(proxy.mock.calls.length).toBeGreaterThan(3);
    third.unsubscribe();
    const down = vi.fn(async () => {
      throw new ApiError(503, "busy", "error");
    });
    const second = observe(down, 3_000);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(down.mock.calls.length).toBeGreaterThan(3);
    second.unsubscribe();
  });

  it("pauses while the tab is hidden and refreshes as soon as it's visible again", async () => {
    const fn = vi.fn(async () => "ok");
    const { unsubscribe } = observe(fn);
    await vi.advanceTimersByTimeAsync(0);
    focusManager.setFocused(false);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(fn).toHaveBeenCalledTimes(1);
    focusManager.setFocused(true);
    await vi.advanceTimersByTimeAsync(0);
    // Even when the data isn't stale yet: polled data is refreshed on return.
    expect(fn).toHaveBeenCalledTimes(2);
    unsubscribe();
  });

  it("waits longer after each error, up to 30 s, and back to normal after a success", async () => {
    let failing = true;
    const calls: number[] = [];
    const fn = vi.fn(async () => {
      calls.push(Date.now());
      if (failing) throw new Error("down");
      return "ok";
    });
    const { observer, unsubscribe } = observe(fn, 1_000);
    await vi.advanceTimersByTimeAsync(0);
    await vi.advanceTimersByTimeAsync(100_000);
    const gaps = calls.slice(1).map((t, i) => t - calls[i]!);
    expect(gaps.slice(0, 6)).toEqual([2_000, 4_000, 8_000, 16_000, 30_000, 30_000]);
    expect(pollFailureCount(observer.options.queryKey)).toBeGreaterThan(5);
    failing = false;
    const failed = calls.length;
    await vi.advanceTimersByTimeAsync(30_000);
    expect(calls.length).toBeGreaterThan(failed); // the next poll came within 30 s, and worked
    const before = calls.length;
    await vi.advanceTimersByTimeAsync(3_000);
    expect(calls.length).toBe(before + 3); // every second again
    expect(pollFailureCount(observer.options.queryKey)).toBe(0);
    unsubscribe();
  });

  it("keeps showing the cached data when a refresh fails", async () => {
    let failing = false;
    const fn = vi.fn(async () => {
      if (failing) throw new Error("down");
      return { n: 1 };
    });
    const { observer, unsubscribe } = observe(fn);
    await vi.advanceTimersByTimeAsync(0);
    failing = true;
    await vi.advanceTimersByTimeAsync(2_000);
    const result = observer.getCurrentResult();
    expect(result.data).toEqual({ n: 1 });
    expect(result.isRefetchError).toBe(true);
    expect(refreshError(result)?.message).toBe("down");
    failing = false;
    await vi.advanceTimersByTimeAsync(30_000);
    expect(refreshError(observer.getCurrentResult())).toBeNull();
    unsubscribe();
  });

  it("forgets a query's failures when the query leaves the cache", async () => {
    const client = testClient();
    const failing = (key: string) =>
      polling(
        queryOptions({
          queryKey: ["gone", key],
          queryFn: async (): Promise<string> => {
            throw new Error("down");
          },
          gcTime: 1_000,
        }),
        1_000,
      );
    const start = pollFailureEntries();
    await client.fetchQuery(failing("a")).catch(() => undefined);
    await client.fetchQuery(failing("b")).catch(() => undefined);
    expect(pollFailureCount(["gone", "a"])).toBe(1);
    expect(pollFailureEntries()).toBe(start + 2);
    client.removeQueries({ queryKey: ["gone", "a"] });
    expect(pollFailureCount(["gone", "a"])).toBe(0);
    expect(pollFailureEntries()).toBe(start + 1);
    // Garbage collection of an unused query too.
    await vi.advanceTimersByTimeAsync(1_000);
    expect(client.getQueryCache().find({ queryKey: ["gone", "b"] })).toBeUndefined();
    expect(pollFailureEntries()).toBe(start);
  });

  it("doesn't count a cancelled fetch as a failure", async () => {
    const client = testClient();
    const options = polling(
      queryOptions({
        queryKey: ["slow"],
        queryFn: ({ signal }) =>
          new Promise<string>((_resolve, reject) => signal.addEventListener("abort", () => reject(new DOMException("x", "AbortError")))),
      }),
      1_000,
    );
    const fetching = client.fetchQuery(options).catch(() => undefined);
    await vi.advanceTimersByTimeAsync(0);
    await client.cancelQueries({ queryKey: ["slow"] });
    await fetching;
    expect(pollFailureCount(["slow"])).toBe(0);
  });
});

describe("session and shell queries", () => {
  it("are typed from the generated schema", () => {
    expectTypeOf<ReturnType<typeof useShell>["data"]>().toEqualTypeOf<Shell | undefined>();
    expectTypeOf<ReturnType<typeof useSession>["data"]>().toEqualTypeOf<AppSession | undefined>();
    expectTypeOf<AppSession>().not.toHaveProperty("csrf_token");
    expectTypeOf<Shell["repos"][number]["color"]>().toEqualTypeOf<"sky" | "pink" | "amber">();
  });

  it("useSession keeps the CSRF token out of the query cache", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => json(SESSION)));
    const client = testClient();
    const data = await client.fetchQuery(sessionQuery);
    expect(data).toEqual({ password_login: true, version: "0.4.1", build_id: "b1" });
    expect(JSON.stringify(client.getQueryCache().getAll().map((q) => q.state.data))).not.toContain("token-1");
    expect(currentCsrfToken()).toBe("token-1");
    expect(sessionQuery.staleTime).toBe(Infinity);
  });

  it("the shell polls every 30 s and is typed from the schema", async () => {
    const fetch = vi.fn(async (_url: string) => json(SHELL));
    vi.stubGlobal("fetch", fetch);
    expect(shellQuery.queryKey).toEqual(["admin-api", "/shell"]);
    const client = testClient();
    const observer = new QueryObserver(client, shellQuery);
    const unsubscribe = observer.subscribe(() => undefined);
    await vi.advanceTimersByTimeAsync(0);
    const counts = observer.getCurrentResult().data?.counts;
    expect(counts?.needs_you).toBe(1);
    await vi.advanceTimersByTimeAsync(SHELL_POLL_MS * 2);
    expect(fetch).toHaveBeenCalledTimes(3);
    expect(fetch.mock.calls[0]![0]).toBe("/admin/api/shell");
    unsubscribe();
  });

  it("pages read them through hooks", async () => {
    vi.stubGlobal("fetch", vi.fn(async (url: string) => json(url.endsWith("/session") ? SESSION : SHELL)));
    function Sidebar() {
      const shell = useShell();
      const session = useSession();
      return (
        <p>
          {shell.data?.repos.map((r) => `${r.name}:${r.run_count}`).join(",")} {shell.data?.counts.needs_you}{" "}
          {session.data?.password_login ? "sign-out" : ""}
        </p>
      );
    }
    const view = await render(
      <QueryClientProvider client={testClient()}>
        <Sidebar />
      </QueryClientProvider>,
    );
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(view.textContent).toBe("api:3 1 sign-out");
  });
});

describe("signed out: the page and what was typed stay", () => {
  const routers: ReturnType<typeof createMemoryRouter>[] = [];
  afterEach(() => {
    routers.length = 0;
  });

  /** A fake server whose login can end and come back. */
  function fakeServer() {
    const state = { signedIn: true, runs: 3 };
    const fetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (!state.signedIn) return json({ detail: "Admin login required", code: "login_required" }, 401);
      if (url.endsWith("/session")) return json(SESSION);
      if (init?.method === "POST") return json({ ok: true });
      if (url.includes("/runs/")) return json({ id: "run_1" });
      return json({ ...SHELL, counts: { ...SHELL.counts, runs: state.runs } });
    });
    vi.stubGlobal("fetch", fetch);
    const calls = (path: string) => fetch.mock.calls.filter(([url]) => url === `/admin/api${path}`).length;
    return { state, fetch, calls };
  }

  function Later() {
    const run = useQuery(getQuery("/admin/api/runs/{run_id}", { run_id: "run_1" }));
    return <p data-testid="later">{run.isPending ? "loading" : run.isError ? "error" : "loaded"}</p>;
  }

  function app(client: QueryClient, initialEntries = ["/runs?status=failed"]) {
    function Page() {
      const shell = useShell();
      const [later, setLater] = useState(false);
      const note = useRefreshError(shell);
      const [name, setName] = useState("");
      const save = useMutation({ mutationFn: (body: { name: string }) => apiRequest("/repos", { method: "POST", body }) });
      return (
        <form
          onSubmit={(e) => {
            e.preventDefault();
            save.mutate({ name });
          }}
        >
          <h1>Page {shell.data?.counts.runs}</h1>
          <input aria-label="Name" value={name} onChange={(e) => setName(e.target.value)} />
          <button type="submit">Save</button>
          <button type="button" onClick={() => setLater(true)}>
            More
          </button>
          {later ? <Later /> : null}
          {note ? <p data-testid="note">Couldn't refresh</p> : null}
          <ActionError error={save.error} />
        </form>
      );
    }
    const router = createMemoryRouter(
      [{ path: "/", Component: AppShell, children: [{ index: true, Component: Page }, { path: "*", Component: Page }] }],
      { initialEntries },
    );
    routers.push(router);
    return (
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    );
  }

  async function type(view: HTMLElement, text: string) {
    const input = view.querySelector<HTMLInputElement>("input[aria-label=Name]")!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, text);
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
  }

  const banner = (view: HTMLElement) =>
    [...view.querySelectorAll('[role="alert"]')].find((el) => el.textContent?.includes("stopped refreshing")) ?? null;
  const settle = () => act(async () => vi.advanceTimersByTimeAsync(0));

  /** A page showing its data, with "my-repo" typed, whose login then ends at the next poll. */
  async function signedOutByAPoll() {
    const server = fakeServer();
    const client = testClient();
    const view = await render(app(client));
    await settle();
    expect(view.querySelector("h1")?.textContent).toBe("Page 3");
    await type(view, "my-repo");
    server.state.signedIn = false;
    await act(async () => vi.advanceTimersByTimeAsync(SHELL_POLL_MS));
    return { server, client, view };
  }

  it("a 401 from a poll keeps the page, its data and what was typed, and shows a banner", async () => {
    const { client, view } = await signedOutByAPoll();
    expect(view.querySelector("h1")?.textContent).toBe("Page 3");
    expect(view.querySelector<HTMLInputElement>("input[aria-label=Name]")!.value).toBe("my-repo");
    expect(client.getQueryData(shellQuery.queryKey)).toBeDefined(); // the cache isn't cleared
    const alert = banner(view)!;
    expect(alert.textContent).toContain("Your login has ended");
    const link = alert.querySelector("a")!;
    expect(link.textContent).toBe("Sign in again");
    expect(link.getAttribute("href")).toBe("/login?next=%2Fruns%3Fstatus%3Dfailed");
    expect(link.getAttribute("target")).toBe("_blank"); // a new tab: this one keeps everything
    expect(view.querySelectorAll('[role="alert"]')).toHaveLength(1);
  });

  it("sends nothing while signed out: no polls and no probes without a reason", async () => {
    const { server, view } = await signedOutByAPoll();
    const before = server.fetch.mock.calls.length;
    await act(async () => vi.advanceTimersByTimeAsync(20 * SHELL_POLL_MS));
    expect(server.fetch.mock.calls.length).toBe(before);
    expect(banner(view)).not.toBeNull();
    // The shell poll waits (paused, one waiter, nothing piling up) instead of failing again.
    expect(signedInWaiterCount()).toBe(1);
    expect(pollFailureCount(shellQuery.queryKey)).toBe(1); // the 401 itself, then nothing more
  });

  it("prefetching a page while signed out sends nothing and keeps this page", async () => {
    const { server, client, view } = await signedOutByAPoll();
    const before = server.fetch.mock.calls.length;
    await act(async () => client.prefetchQuery(getQuery("/admin/api/runs/{run_id}", { run_id: "run_1" })));
    expect(server.fetch.mock.calls.length).toBe(before);
    expect(appBlock()).toBeNull();
    expect(view.querySelector<HTMLInputElement>("input[aria-label=Name]")!.value).toBe("my-repo");
  });

  it("a 401 from a submit keeps the form and shows the error inline, with a new-tab link", async () => {
    const server = fakeServer();
    vi.spyOn(browser, "here").mockReturnValue("/repos?edit=3");
    const view = await render(app(testClient()));
    await settle();
    await type(view, "my-repo");
    server.state.signedIn = false;
    await act(async () => view.querySelector<HTMLFormElement>("main form")!.requestSubmit());
    await settle();
    const inline = [...view.querySelectorAll('[role="alert"]')].find((el) => el.textContent?.includes("wasn't saved"))!;
    expect(inline.textContent).toContain("Your login has ended, so this wasn't saved.");
    const link = inline.querySelector("a")!;
    expect(link.getAttribute("href")).toBe("/login?next=%2Frepos%3Fedit%3D3");
    expect(link.getAttribute("target")).toBe("_blank");
    expect(view.querySelector("h1")?.textContent).toBe("Page 3");
    expect(view.querySelector<HTMLInputElement>("input[aria-label=Name]")!.value).toBe("my-repo");
    expect(appBlock()).toBeNull();
  });

  it("recovers when the tab is focused after signing in: refreshes, and the form keeps its text", async () => {
    const { server, view } = await signedOutByAPoll();
    server.state.signedIn = true;
    server.state.runs = 4;
    const sessions = server.calls("/session");
    await act(async () => window.dispatchEvent(new Event("focus")));
    await settle();
    expect(server.calls("/session")).toBe(sessions + 1);
    expect(banner(view)).toBeNull();
    expect(view.querySelector("h1")?.textContent).toBe("Page 4");
    expect(view.querySelector<HTMLInputElement>("input[aria-label=Name]")!.value).toBe("my-repo");
    // Polling again.
    const shells = server.calls("/shell");
    await act(async () => vi.advanceTimersByTimeAsync(SHELL_POLL_MS));
    expect(server.calls("/shell")).toBe(shells + 1);
  });

  it("recovers when the tab is shown again after signing in in another tab", async () => {
    const { server, view } = await signedOutByAPoll();
    const visibility = vi.spyOn(document, "visibilityState", "get");
    visibility.mockReturnValue("hidden");
    await act(async () => document.dispatchEvent(new Event("visibilitychange")));
    // Still out: hiding the tab checks nothing (1: the shell's first load).
    expect(server.calls("/session")).toBe(1);
    server.state.signedIn = true; // signed in in the other tab
    visibility.mockReturnValue("visible");
    await act(async () => document.dispatchEvent(new Event("visibilitychange")));
    await settle();
    expect(server.calls("/session")).toBe(2);
    expect(banner(view)).toBeNull();
    expect(view.querySelector<HTMLInputElement>("input[aria-label=Name]")!.value).toBe("my-repo");
  });

  it("the banner's link checks once too, and focus right after shares that check", async () => {
    const { server, view } = await signedOutByAPoll();
    await act(async () => {
      banner(view)!.querySelector("a")!.addEventListener("click", (e) => e.preventDefault());
      banner(view)!.querySelector("a")!.click();
      window.dispatchEvent(new Event("focus"));
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await settle();
    expect(server.calls("/session")).toBe(2); // the shell's first load, then one check
    expect(banner(view)).not.toBeNull();
  });

  it("a 401 on a page's first load shows the full page, and Try again gets back", async () => {
    const server = fakeServer();
    server.state.signedIn = false;
    vi.spyOn(browser, "here").mockReturnValue("/runs");
    const view = await render(app(testClient()));
    await settle();
    expect(view.querySelector("h1")?.textContent).toBe("Sign in again");
    const signIn = view.querySelector<HTMLAnchorElement>("a.om-btn")!;
    expect(signIn.getAttribute("href")).toBe("/login?next=%2Fruns");
    const tryAgain = () => [...view.querySelectorAll("button")].find((b) => b.textContent === "Try again")!;
    await act(async () => tryAgain().click());
    await settle();
    expect(view.querySelector('[role="status"]')?.textContent).toBe("You're still signed out. Sign in, then try again.");
    server.state.signedIn = true;
    await act(async () => tryAgain().click()); // straight away: a button always checks
    await settle();
    expect(view.querySelector("h1")?.textContent).toBe("Page 3");
    // The first load, two checks, then the session query itself (it had nothing to show).
    expect(server.calls("/session")).toBe(4);
  });

  it("a full-page tab recovers by itself on focus after signing in in another tab", async () => {
    const server = fakeServer();
    server.state.signedIn = false;
    const view = await render(app(testClient()));
    await settle();
    expect(view.querySelector("h1")?.textContent).toBe("Sign in again");
    const before = server.fetch.mock.calls.length;
    await act(async () => vi.advanceTimersByTimeAsync(20 * SHELL_POLL_MS));
    expect(server.fetch.mock.calls.length).toBe(before);
    server.state.signedIn = true;
    await act(async () => window.dispatchEvent(new Event("focus")));
    await settle();
    expect(view.querySelector("h1")?.textContent).toBe("Page 3");
  });

  it("the banner's link follows the page shown, and there's no couldn't-refresh note under it", async () => {
    const { view } = await signedOutByAPoll();
    expect(view.querySelector('[data-testid="note"]')).toBeNull();
    await act(async () => routers[0]!.navigate("/repos?edit=3#x"));
    expect(banner(view)!.querySelector("a")!.getAttribute("href")).toBe("/login?next=%2Frepos%3Fedit%3D3%23x");
  });

  it("a section mounted while signed out waits with the page and the banner, then loads", async () => {
    const { server, view } = await signedOutByAPoll();
    const before = server.fetch.mock.calls.length;
    const more = [...view.querySelectorAll("button")].find((b) => b.textContent === "More")!;
    await act(async () => more.click());
    await settle();
    expect(appBlock()).toBeNull();
    expect(view.querySelector("h1")?.textContent).toBe("Page 3");
    expect(view.querySelector<HTMLInputElement>("input[aria-label=Name]")!.value).toBe("my-repo");
    expect(view.querySelector('[data-testid="later"]')?.textContent).toBe("loading");
    expect(banner(view)).not.toBeNull();
    expect(server.fetch.mock.calls.length).toBe(before); // nothing sent while out
    server.state.signedIn = true;
    await act(async () => window.dispatchEvent(new Event("focus")));
    await settle();
    expect(banner(view)).toBeNull();
    expect(view.querySelector('[data-testid="later"]')?.textContent).toBe("loaded");
  });

  it("a section whose own first load gets a 401 waits with the page too", async () => {
    const server = fakeServer();
    const view = await render(app(testClient()));
    await settle();
    server.state.signedIn = false;
    const more = [...view.querySelectorAll("button")].find((b) => b.textContent === "More")!;
    await act(async () => more.click());
    await settle();
    expect(appBlock()).toBeNull();
    expect(banner(view)).not.toBeNull();
    expect(view.querySelector("h1")?.textContent).toBe("Page 3");
    expect(view.querySelector('[data-testid="later"]')?.textContent).toBe("loading");
    server.state.signedIn = true;
    await act(async () => window.dispatchEvent(new Event("focus")));
    await settle();
    expect(view.querySelector('[data-testid="later"]')?.textContent).toBe("loaded");
  });

  it("an old 401 answering after a newer /session worked doesn't sign the tab out again", async () => {
    const releases: (() => void)[] = [];
    const fetch = vi.fn(async (url: string) => {
      if (url.endsWith("/session")) return json(SESSION);
      // The shell request is slow, and its login had ended when the server read it.
      await new Promise<void>((resolve) => releases.push(resolve));
      return json({ detail: "Admin login required", code: "login_required" }, 401);
    });
    vi.stubGlobal("fetch", fetch);
    const shell = apiRequest("/shell").catch((e: unknown) => e);
    await act(async () => probeSession({ force: true }));
    expect(currentCsrfToken()).toBe("token-1");
    releases.forEach((release) => release());
    expect(await shell).toMatchObject({ status: 401 });
    expect(authState().signedOut).toBe(false);
    expect(currentCsrfToken()).toBe("token-1");
  });

  it("a page's first load answering 401 after a newer request worked doesn't block the app", async () => {
    let release!: () => void;
    const fetch = vi.fn(async (url: string) => {
      if (url.includes("/runs/")) {
        // Sent while the login had ended; answers after the user signed in again.
        await new Promise<void>((resolve) => (release = resolve));
        return json({ detail: "Admin login required", code: "login_required" }, 401);
      }
      if (url.endsWith("/session")) return json(SESSION);
      return json(SHELL);
    });
    vi.stubGlobal("fetch", fetch);
    const client = testClient();
    const observer = new QueryObserver(client, getQuery("/admin/api/runs/{run_id}", { run_id: "run_1" }));
    const unsubscribe = observer.subscribe(() => {});
    await settle();
    await act(async () => probeSession({ force: true })); // a newer request worked
    release();
    await settle();
    expect(appBlock()).toBeNull();
    expect(authState().signedOut).toBe(false);
    unsubscribe();
  });

  it("an old /session answering after a newer one never replaces its answer", async () => {
    const answers: ((r: Response) => void)[] = [];
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((resolve) => answers.push(resolve))));
    const older = loadSession().catch((e: unknown) => e);
    const newer = loadSession({ fetch: globalThis.fetch, onLoginRedirect: () => false }).catch((e: unknown) => e);
    answers[1]!(json({ ...SESSION, csrf_token: "token-new" }));
    await newer;
    answers[0]!(json({ detail: "Admin login required", code: "login_required" }, 401));
    await older;
    expect(authState().signedOut).toBe(false);
    expect(currentCsrfToken()).toBe("token-new");
    // And the other way round: a newer 401, then an old success.
    const old2 = loadSession().catch((e: unknown) => e);
    const new2 = loadSession().catch((e: unknown) => e);
    answers[3]!(json({ detail: "Admin login required", code: "login_required" }, 401));
    await new2;
    answers[2]!(json({ ...SESSION, csrf_token: "token-old" }));
    await old2;
    expect(authState().signedOut).toBe(true);
    expect(currentCsrfToken()).toBeNull();
  });

  it("403 access_refused shows the server's message instead of any page, and clears the cache", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => json({ detail: "Set a password first.", code: "access_refused" }, 403)));
    const client = testClient();
    client.setQueryData(["x"], 1);
    const view = await render(app(client));
    await settle();
    expect(view.querySelector("h1")?.textContent).toBe("Act-CI refused this connection");
    expect(view.textContent).toContain("Set a password first.");
    expect(view.querySelector('[role="alert"]')).not.toBeNull();
    expect(client.getQueryData(["x"])).toBeUndefined();
  });
});

describe("signing out", () => {
  it("stops every request, and clears the cache and token only as the page goes", async () => {
    const client = testClient();
    client.setQueryData(["admin-api", "/shell"], SHELL);
    setCsrfToken("token-1");
    const fetchMock = vi.fn(async () => json(SESSION));
    vi.stubGlobal("fetch", fetchMock);
    const page = new EventTarget();
    const reload = vi.fn();
    startSignOut(client, page as unknown as Window, reload);
    expect(isSigningOut()).toBe(true);
    // Nothing is sent: reads, the probe, actions.
    await expect(apiRequest("/shell")).rejects.toMatchObject({ code: "signing_out" });
    await expect(probeSession({ force: true })).resolves.toBe(false);
    await expect(apiRequest("/runs", { method: "POST", body: {} })).rejects.toMatchObject({ code: "signing_out" });
    expect(fetchMock).not.toHaveBeenCalled();
    // A request racing the logout that answers 401 or 403 changes nothing on screen.
    noteSignedOut();
    blockApp({ code: "login_required", message: "Admin login required" });
    expect(authState()).toEqual({ signedOut: false, block: null });
    // The form still holds its token until the page goes.
    expect(client.getQueryData(["admin-api", "/shell"])).toEqual(SHELL);
    expect(currentCsrfToken()).toBe("token-1");
    page.dispatchEvent(new Event("pagehide"));
    expect(client.getQueryData(["admin-api", "/shell"])).toBeUndefined();
    expect(currentCsrfToken()).toBeNull();
    page.dispatchEvent(Object.assign(new Event("pageshow"), { persisted: true }));
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("a query refreshing while signing out waits, keeping its data, and sends nothing", async () => {
    const fetchMock = vi.fn(async () => json(SHELL));
    vi.stubGlobal("fetch", fetchMock);
    const client = testClient();
    const query = apiQuery<typeof SHELL>("/shell");
    client.setQueryData(query.queryKey, SHELL);
    startSignOut(client, new EventTarget() as unknown as Window, () => {});
    void client.fetchQuery({ ...query, staleTime: 0 }).catch(() => {});
    await act(async () => vi.advanceTimersByTimeAsync(60_000));
    expect(fetchMock).not.toHaveBeenCalled();
    expect(client.getQueryState(query.queryKey)?.fetchStatus).toBe("fetching");
    expect(client.getQueryData(query.queryKey)).toEqual(SHELL);
  });

  function SignOutForm() {
    const signOut = useSignOut();
    return (
      <form method="post" action="/logout" onSubmit={(e) => void signOut.onSubmit(e)}>
        <input type="hidden" name="csrf_token" value={signOut.csrfToken ?? ""} />
        <button type="submit">Sign out</button>
      </form>
    );
  }

  it("useSignOut sends the form with a token fresh from the server, and clears as the page goes", async () => {
    setCsrfToken("token-stale");
    const fetchMock = vi.fn(async () => json({ ...SESSION, csrf_token: "token-fresh" }));
    vi.stubGlobal("fetch", fetchMock);
    const sent: string[] = [];
    vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(function (this: HTMLFormElement) {
      sent.push((this.elements.namedItem("csrf_token") as HTMLInputElement).value);
    });
    const client = testClient();
    client.setQueryData(["x"], 1);
    const view = await render(
      <QueryClientProvider client={client}>
        <SignOutForm />
      </QueryClientProvider>,
    );
    expect(view.querySelector("input")?.value).toBe("token-stale");
    await act(async () => view.querySelector("button")!.click());
    await act(async () => vi.advanceTimersByTimeAsync(0));
    // The tab's token may be older than its 12 h life: the form goes with a new one.
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(String((fetchMock.mock.calls[0] as unknown[])[0])).toContain("/admin/api/session");
    expect(sent).toEqual(["token-fresh"]);
    expect(isSigningOut()).toBe(true);
    // A second click while the page goes sends nothing more.
    await act(async () => view.querySelector("button")!.click());
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(sent).toHaveLength(1);
    await act(async () => window.dispatchEvent(new Event("pagehide")));
    expect(client.getQueryData(["x"])).toBeUndefined();
  });

  it("useSignOut goes to the login page when the login has already ended, and says so when it can't reach Act-CI", async () => {
    setCsrfToken("token-stale");
    const submit = vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(() => {});
    const assign = vi.spyOn(browser, "assign").mockImplementation(() => {});
    vi.stubGlobal("fetch", vi.fn(async () => json({ detail: "Admin login required", code: "login_required" }, 401)));
    const client = testClient();
    const view = await render(
      <QueryClientProvider client={client}>
        <SignOutForm />
      </QueryClientProvider>,
    );
    await act(async () => view.querySelector("button")!.click());
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(assign).toHaveBeenCalledWith("/login");
    expect(submit).not.toHaveBeenCalled();
    expect(isSigningOut()).toBe(false);

    assign.mockClear();
    setCsrfToken("token-stale");
    await act(async () => vi.advanceTimersByTimeAsync(0));
    vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("Failed to fetch"); }));
    await act(async () => view.querySelector("button")!.click());
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(submit).not.toHaveBeenCalled();
    expect(assign).not.toHaveBeenCalled();
    expect(isSigningOut()).toBe(false);
    expect(toastItems().map((t) => [t.kind, t.message.startsWith("Couldn't sign out.")])).toContainEqual(["error", true]);
  });
});
