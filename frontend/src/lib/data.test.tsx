// @vitest-environment jsdom
import { focusManager, QueryClient, QueryClientProvider, QueryObserver, queryOptions } from "@tanstack/react-query";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { createMemoryRouter, RouterProvider } from "react-router";
import { afterEach, beforeEach, describe, expect, expectTypeOf, it, vi } from "vitest";
import { AppShell } from "../components/AppShell";
import { currentCsrfToken, resetCsrfState, setCsrfToken } from "./api";
import { resetAppBlock } from "./auth";
import { browser } from "./browser";
import {
  MAX_POLL_BACKOFF_MS,
  pollDelay,
  pollFailureCount,
  polling,
  refreshError,
  sessionQuery,
  shellQuery,
  SHELL_POLL_MS,
  useSession,
  useShell,
  type AppSession,
  type Shell,
} from "./data";
import { clearOnSignOut, useSignOut } from "./signOut";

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

describe("signed out or refused: the whole app stops", () => {
  function app(client: QueryClient) {
    function Page() {
      const shell = useShell();
      return <h1>Page {shell.data?.counts.runs}</h1>;
    }
    const router = createMemoryRouter([{ path: "/", Component: AppShell, children: [{ index: true, Component: Page }] }]);
    return (
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    );
  }

  it("401 login_required shows Sign in again, clears the cache and stops polling", async () => {
    let signedIn = true;
    const fetch = vi.fn(async () =>
      signedIn ? json(SHELL) : json({ detail: "Admin login required", code: "login_required" }, 401),
    );
    vi.stubGlobal("fetch", fetch);
    vi.spyOn(browser, "here").mockReturnValue("/runs?status=failed");
    const client = testClient();
    const view = await render(app(client));
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(view.querySelector("h1")?.textContent).toBe("Page 3");
    signedIn = false;
    await act(async () => vi.advanceTimersByTimeAsync(SHELL_POLL_MS));
    expect(view.querySelector("h1")?.textContent).toBe("Sign in again");
    expect(view.querySelector("a")?.getAttribute("href")).toBe("/login?next=%2Fruns%3Fstatus%3Dfailed");
    expect(client.getQueryCache().getAll()).toEqual([]);
    const calls = fetch.mock.calls.length;
    await act(async () => vi.advanceTimersByTimeAsync(10 * SHELL_POLL_MS));
    expect(fetch.mock.calls.length).toBe(calls);
  });

  it("403 access_refused shows the server's message instead of any page", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => json({ detail: "Set a password first.", code: "access_refused" }, 403)));
    const client = testClient();
    const view = await render(app(client));
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(view.querySelector("h1")?.textContent).toBe("Act-CI refused this connection");
    expect(view.textContent).toContain("Set a password first.");
    expect(view.querySelector('[role="alert"]')).not.toBeNull();
  });
});

describe("signing out", () => {
  it("clears the cache and token only after the form has been read", () => {
    const client = testClient();
    client.setQueryData(["admin-api", "/shell"], SHELL);
    setCsrfToken("token-1");
    let run: (() => void) | undefined;
    clearOnSignOut(client, (fn) => (run = fn));
    expect(client.getQueryData(["admin-api", "/shell"])).toEqual(SHELL);
    expect(currentCsrfToken()).toBe("token-1");
    run!();
    expect(client.getQueryData(["admin-api", "/shell"])).toBeUndefined();
    expect(currentCsrfToken()).toBeNull();
  });

  it("useSignOut gives the form its token, and clears on submit", async () => {
    setCsrfToken("token-9");
    const client = testClient();
    client.setQueryData(["x"], 1);
    function SignOut() {
      const signOut = useSignOut();
      return (
        <form method="post" action="/logout" onSubmit={(e) => { e.preventDefault(); signOut.onSubmit(); }}>
          <input type="hidden" name="csrf_token" value={signOut.csrfToken ?? ""} />
          <button type="submit">Sign out</button>
        </form>
      );
    }
    const view = await render(
      <QueryClientProvider client={client}>
        <SignOut />
      </QueryClientProvider>,
    );
    expect(view.querySelector("input")?.value).toBe("token-9");
    await act(async () => view.querySelector("button")!.click());
    expect(view.querySelector("input")?.value).toBe("token-9"); // still there as the form leaves
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(client.getQueryData(["x"])).toBeUndefined();
  });
});
