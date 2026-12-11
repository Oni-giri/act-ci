// @vitest-environment jsdom
// Runs and Run details (ACT-47): every action keeps the focus while it runs and after, and a
// button that goes hands the focus to its section's heading. Against a fake admin API.
import { QueryClientProvider } from "@tanstack/react-query";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { createMemoryRouter, Outlet, RouterProvider, type RouteObject } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resetCsrfState } from "../../lib/api";
import { resetAppBlock } from "../../lib/auth";
import { LinkProvider } from "../../lib/links";
import { AppRoutesProvider } from "../../lib/nav";
import { createQueryClient } from "../../lib/queryClient";
import { createRouterLink } from "../../lib/routerLink";
import type { Run, RunDetails, RunsList } from "../../lib/runs";
import { resetToasts, toastItems } from "../../lib/toasts";
import { Component as RunPage } from "./RunPage";
import { Component as RunsPage } from "./RunsPage";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function run(overrides: Partial<Run> = {}): Run {
  return {
    id: "run_a",
    repo: "api",
    ref: "main",
    commit_sha: "0123456789abcdef",
    workflow: null,
    event: "push",
    private: false,
    status: "running",
    exit_code: null,
    created_at: "2026-12-10T11:59:00Z",
    started_at: "2026-12-10T11:59:01Z",
    finished_at: null,
    duration_seconds: null,
    partial: false,
    reused: false,
    ...overrides,
  };
}

function list(runs: Run[], queue: Partial<RunsList["queue"]> = {}): RunsList {
  return {
    runs,
    repos: ["api"],
    selected_repo: "",
    selected_status: "",
    tab_counts: { queued: 0, running: 1, passed: 0, failed: 0, cancelled: 0, timed_out: 0 },
    tab_total: runs.length,
    total: runs.length,
    offset: 0,
    limit: 100,
    attention_count: 0,
    attention_has_failed: false,
    step_summaries: {},
    queue: { draining: false, active_runs: 1, queued_runs: 0, safe_to_restart: false, ...queue },
  };
}

const details = (r: Run): RunDetails => ({ run: r, jobs: [], replacement_workflow: null, masker_tag: "m" });

const RETENTION = {
  total: { runs: 4, bytes: 4096 },
  choices: [
    { days: 30, runs: 2, bytes: 2048 },
    { days: 7, runs: 4, bytes: 4096 },
  ],
  default_days: 30,
};

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

type Handler = (url: string, method: string) => Response | Promise<Response> | undefined;
let calls: { method: string; url: string; body: unknown }[];
let root: Root | null = null;
let container: HTMLElement | null = null;

/** The fake API: `answer` first, then the page's data. */
function server(answer: Handler, data: { runs?: () => RunsList; run?: () => RunDetails; actions?: unknown } = {}) {
  calls = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit & { body?: string } = {}) => {
      const method = init.method ?? "GET";
      calls.push({ method, url, body: init.body ? JSON.parse(init.body) : undefined });
      const own = await answer(url, method);
      if (own) return own;
      const path = new URL(url, "http://x").pathname;
      if (path.endsWith("/session")) return json({ csrf_token: "t", password_login: false, version: "1", build_id: null });
      if (path.endsWith("/shell")) return json({ repos: [], counts: { runs: 0, needs_you: 0, needs_you_failed: false, repos: 0, active_tokens: 0, blocked_requests: 0 } });
      if (method !== "GET") return json({ detail: "Not Found", code: "not_found" }, 404);
      if (path === "/admin/api/runs") return json((data.runs ?? (() => list([run()])))());
      if (path === "/admin/api/log-retention") return json(RETENTION);
      if (path.endsWith("/actions")) return json(data.actions ?? { can_rerun_commit: false, rerun_jobs: [] });
      if (path.endsWith("/report"))
        return json({ failures: null, failures_text: "", artifacts: { run_id: "run_a", keeping_enabled: false, files: [] } });
      if (path.endsWith("/logs")) return json({ steps: [] });
      if (path.startsWith("/admin/api/runs/")) return json((data.run ?? (() => details(run())))());
      return json({ detail: "Not Found", code: "not_found" }, 404);
    }),
  );
}

const routes: RouteObject[] = [
  {
    path: "/",
    Component: Outlet,
    children: [
      { path: "runs", Component: RunsPage },
      { path: "runs/:runId", Component: RunPage },
    ],
  },
];

async function render(initial: string) {
  const client = createQueryClient();
  const router = createMemoryRouter(routes, { initialEntries: [initial] });
  const Link = createRouterLink(routes, async () => {});
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  await act(async () =>
    root!.render(
      <QueryClientProvider client={client}>
        <LinkProvider component={Link}>
          <AppRoutesProvider routes={routes}>
            <RouterProvider router={router} />
          </AppRoutesProvider>
        </LinkProvider>
      </QueryClientProvider>,
    ),
  );
  // Run details asks for its report and actions once it knows the run's phase.
  await settle(100);
  return { view: container, router };
}

const settle = async (ms = 0) => {
  for (let i = 0; i < 5; i++) await act(async () => vi.advanceTimersByTimeAsync(ms / 5));
};
/** useFocusAfterRemoval moves the focus on the next animation frame. */
const frame = () => settle(50);

const active = () => document.activeElement as HTMLElement;

function button(text: string): HTMLButtonElement {
  const found = [...document.querySelectorAll("button")].find((b) => b.textContent?.trim() === text || b.getAttribute("aria-label") === text);
  if (!found) throw new Error(`no button ${text}`);
  return found;
}
const maybeButton = (text: string) => [...document.querySelectorAll("button")].find((b) => b.textContent?.trim() === text);

/** Off while an action runs: aria-disabled, never disabled (a disabled button loses the focus). */
const isOff = (el: HTMLButtonElement) => el.getAttribute("aria-disabled") === "true" && !el.disabled;

async function press(el: HTMLElement) {
  el.focus();
  await act(async () => el.click());
  await settle();
}

async function hold(el: HTMLElement) {
  el.focus();
  await act(async () => el.dispatchEvent(new KeyboardEvent("keydown", { key: " ", bubbles: true })));
  await settle(1300);
}

/** A request that waits until the test answers it. */
function later() {
  let answer: (r: Response) => void = () => {};
  const promise = new Promise<Response>((r) => (answer = r));
  return { promise, answer: (r: Response) => act(async () => answer(r)) };
}

const sent = (method: string, suffix: string) => calls.filter((c) => c.method === method && c.url.endsWith(suffix));
const toasts = () => toastItems().map((t) => `${t.kind}: ${t.message}`);

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "requestAnimationFrame", "cancelAnimationFrame", "Date"] });
  vi.setSystemTime(new Date("2026-12-10T12:00:00Z"));
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  root = null;
  container = null;
  resetToasts();
  resetCsrfState();
  resetAppBlock();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("Runs: pages", () => {
  const many = (n: number, from = 0) => Array.from({ length: n }, (_, i) => run({ id: `run_${from + i}`, status: "passed", duration_seconds: 1 }));
  const pager = () => document.querySelector<HTMLElement>('nav[aria-label="Runs pages"]');
  const link = (text: string) => [...(pager()?.querySelectorAll("a") ?? [])].find((a) => a.textContent === text);

  it("says which runs it shows and links Older and Newer from its own runs, below the table", async () => {
    server(() => undefined, {
      runs: () => ({ ...list(many(100, 200)), selected_status: "passed", total: 1234, tab_total: 2000, offset: 200 }),
    });
    await render("/runs?status=passed&before=run_199");
    expect(sent("GET", "/admin/api/runs?status=passed&before=run_199")).toHaveLength(1);
    const nav = pager()!;
    expect(nav.querySelector('[role="status"]')!.textContent).toBe(`Showing 201–300 of ${(1234).toLocaleString()} runs`);
    expect(link("Newer")!.getAttribute("href")).toBe("/runs?status=passed&after=run_200");
    expect(link("Older")!.getAttribute("href")).toBe("/runs?status=passed&before=run_299");
    // Below the table, above the keyboard hints.
    const table = document.querySelector("table.act-runs-table")!;
    expect(table.compareDocumentPosition(nav) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(nav.nextElementSibling?.className).toBe("act-runs-foot");
  });

  it("has no pager when every run fits on one page; Newer within a page of the top goes to the first page", async () => {
    server(() => undefined, { runs: () => list(many(3)) });
    await render("/runs");
    expect(pager()).toBeNull();
    await act(async () => root!.unmount());
    root = null;
    container?.remove();
    server(() => undefined, { runs: () => ({ ...list(many(20, 100)), total: 120, offset: 100 }) });
    await render("/runs?before=run_99");
    expect(pager()!.querySelector('[role="status"]')!.textContent).toBe("Showing 101–120 of 120 runs");
    expect(link("Older")).toBeUndefined();
    expect(link("Newer")!.getAttribute("href")).toBe("/runs");
  });

  it("an older page refreshes too: its runs stay put, their status follows", async () => {
    let status: Run["status"] = "running";
    server(() => undefined, {
      runs: () => ({ ...list([run({ id: "run_150", status }), ...many(99, 151)]), total: 300, offset: 150 }),
    });
    await render("/runs?before=run_149");
    const row = () => document.querySelector("table.act-runs-table tbody tr")!.textContent;
    expect(row()).toContain("Running");
    status = "passed";
    await settle(6_000);
    expect(sent("GET", "/admin/api/runs?before=run_149").length).toBeGreaterThan(1);
    expect(row()).toContain("Passed");
    expect(row()).toContain("run_150");
  });

  it("past the last run, says so and links back", async () => {
    server(() => undefined, { runs: () => ({ ...list([]), total: 120, offset: 120 }) });
    await render("/runs?before=run_x");
    expect(pager()!.querySelector('[role="status"]')!.textContent).toBe("Nothing this far back: 120 runs match");
    expect(link("Newer")!.getAttribute("href")).toBe("/runs");
    expect(document.querySelector(".om-empty")).toBeNull();
  });
});

describe("Runs: a running run's time", () => {
  it("counts up each second, and shows the duration once it has one", async () => {
    let current = run({ started_at: "2026-12-10T11:58:55Z" });
    server(() => undefined, { runs: () => list([current]) });
    await render("/runs");
    const cell = () => document.querySelector(".act-started .act-line-2")!.textContent;
    expect(cell()).toBe("1 m 05 s");
    await settle(3_000);
    expect(cell()).toBe("1 m 08 s");
    current = run({ status: "passed", duration_seconds: 70.4, finished_at: "2026-12-10T12:00:05Z" });
    await settle(5_000);
    expect(cell()).toBe("70.4 s");
  });
});

describe("Runs: row clicks", () => {
  it("Ctrl/Cmd-click opens a new tab even when the click selected the cell; a plain click with text selected does nothing", async () => {
    server(() => undefined, { runs: () => list([run()]) });
    const { router } = await render("/runs");
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    const cell = document.querySelector<HTMLTableRowElement>("tr.act-row-link")!.cells[3]!;
    // Firefox's Ctrl-click selects the table cell before the click arrives.
    const selection = vi.spyOn(window, "getSelection").mockReturnValue({ toString: () => "cell text" } as Selection);
    for (const mod of [{ ctrlKey: true }, { metaKey: true }]) {
      await act(async () => cell.dispatchEvent(new MouseEvent("click", { bubbles: true, ...mod })));
    }
    expect(open.mock.calls).toEqual([["/runs/run_a", "_blank", "noopener"], ["/runs/run_a", "_blank", "noopener"]]);
    await act(async () => cell.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    await act(async () => cell.dispatchEvent(new MouseEvent("click", { bubbles: true, shiftKey: true })));
    expect(open).toHaveBeenCalledTimes(2);
    expect(router.state.location.pathname).toBe("/runs");
    selection.mockRestore();
    open.mockRestore();
  });
});

describe("Runs: Stop run", () => {
  it("keeps the focus while stopping, then its row's run link takes it when the run ends", async () => {
    const stop = later();
    let stopped = false;
    server(
      (url, method) => (method === "POST" && url.endsWith("/runs/run_a/cancel") ? stop.promise : undefined),
      { runs: () => list([run(stopped ? { status: "cancelled" } : {})]) },
    );
    await render("/runs");
    const btn = button("Stop run run_a");
    await press(btn);
    expect(btn.textContent).toBe("Stopping…");
    expect(isOff(btn)).toBe(true);
    expect(active()).toBe(btn);
    expect(toasts()).toEqual(["pending: Stopping run run_a…"]);
    await press(btn); // ignored while it stops
    expect(sent("POST", "/cancel")).toHaveLength(1);
    stopped = true;
    await stop.answer(json(run({ status: "cancelled" })));
    await settle();
    await frame();
    expect(btn.isConnected).toBe(false);
    // The row stays (cancelled now): the focus stays in it, not at the top of the page.
    expect(active().tagName).toBe("A");
    expect(active().textContent).toBe("run_a");
    expect(toasts()).toEqual(["success: Run run_a stopped"]);
    // No run left to stop: no empty actions column either.
    expect(document.querySelectorAll("th.act-c-act, td.act-c-act")).toHaveLength(0);
  });

  it("keeps the focus on the button after a failure", async () => {
    server((url, method) =>
      method === "POST" && url.endsWith("/cancel") ? json({ detail: "The run already finished", code: "conflict" }, 409) : undefined,
    );
    await render("/runs");
    const btn = button("Stop run run_a");
    const lists = () => calls.filter((c) => c.method === "GET" && new URL(c.url, "http://x").pathname === "/admin/api/runs").length;
    const before = lists();
    await press(btn);
    expect(active()).toBe(btn);
    expect(isOff(btn)).toBe(false);
    expect(toasts()).toEqual(["error: The run already finished"]);
    // A failed action may still have changed something: the list is fetched again.
    expect(lists()).toBe(before + 1);
  });

  it("goes as soon as the server says the run stopped, without waiting for the list's refetch", async () => {
    let stopped = false;
    server((url, method) => {
      if (method === "POST" && url.endsWith("/cancel")) {
        stopped = true;
        return json(run({ status: "cancelled" }));
      }
      // The refetch after it never answers.
      if (stopped && method === "GET" && new URL(url, "http://x").pathname === "/admin/api/runs") return new Promise<Response>(() => {});
      return undefined;
    });
    await render("/runs");
    const btn = button("Stop run run_a");
    await press(btn);
    await frame();
    expect(btn.isConnected).toBe(false);
    expect(active().textContent).toBe("run_a");
    expect(document.body.textContent).toContain("Cancelled");
  });

  it("when the row leaves the list, the next row's Stop button takes the focus, else the previous row's", async () => {
    const gone = new Set<string>();
    server(
      (url, method) => {
        const id = /\/runs\/(run_\w+)\/cancel$/.exec(url)?.[1];
        if (method === "POST" && id) {
          gone.add(id);
          return json(run({ id, status: "cancelled" }));
        }
        return undefined;
      },
      { runs: () => list(["run_a", "run_b", "run_c"].filter((id) => !gone.has(id)).map((id) => run({ id, status: "queued" }))) },
    );
    await render("/runs?status=queued");
    await press(button("Stop run run_a"));
    await settle();
    await frame();
    expect(active().getAttribute("aria-label")).toBe("Stop run run_b");
    await press(button("Stop run run_c"));
    await settle();
    await frame();
    expect(active().getAttribute("aria-label")).toBe("Stop run run_b");
    await press(button("Stop run run_b"));
    await settle();
    await frame();
    expect(active().id).toBe("runs-title");
  });

  it("when the stopped run's row leaves only with the list's next refresh, the focus moves on from its link", async () => {
    let stopped = false;
    const refetch = later();
    server((url, method) => {
      if (method === "POST" && url.endsWith("/runs/run_a/cancel")) {
        stopped = true;
        return json(run({ id: "run_a", status: "cancelled" }));
      }
      if (stopped && method === "GET" && new URL(url, "http://x").pathname === "/admin/api/runs") return refetch.promise;
      return undefined;
    }, { runs: () => list(["run_a", "run_b"].map((id) => run({ id, status: "queued" }))) });
    await render("/runs?status=queued");
    await press(button("Stop run run_a"));
    await frame();
    // Cancelled, but still listed until the refresh: its run link has the focus.
    expect(active().textContent).toBe("run_a");
    await refetch.answer(json(list([run({ id: "run_b", status: "queued" })])));
    await settle();
    await frame();
    expect(active().getAttribute("aria-label")).toBe("Stop run run_b");
  });

  it("settles its toast even when the row went before the answer", async () => {
    const stop = later();
    let gone = false;
    server((url, method) => (method === "POST" && url.endsWith("/cancel") ? stop.promise : undefined), {
      runs: () => list(gone ? [] : [run()]),
    });
    await render("/runs");
    const btn = button("Stop run run_a");
    await press(btn);
    gone = true;
    await settle(5_000); // the list's next poll no longer has it
    await frame();
    expect(btn.isConnected).toBe(false);
    expect(active().id).toBe("runs-title");
    await stop.answer(json(run({ status: "running" })));
    await settle();
    expect(toasts()).toEqual(["success: Stop requested: run run_a stops in a moment"]);
  });
});

describe("Runs: drain", () => {
  it("Drain keeps the focus while it runs, then the Draining card's heading takes it", async () => {
    const drain = later();
    let draining = false;
    server((url, method) => (method === "PUT" && url.endsWith("/queue/drain") ? drain.promise : undefined), {
      runs: () => list([run()], { draining }),
    });
    await render("/runs");
    const btn = button("Drain");
    await press(btn);
    expect(btn.textContent).toBe("Draining…");
    expect(isOff(btn)).toBe(true);
    expect(active()).toBe(btn);
    draining = true;
    await drain.answer(json({ draining: true, active_runs: 1, queued_runs: 0, safe_to_restart: false }));
    await settle();
    await frame();
    expect(btn.isConnected).toBe(false);
    expect(active().id).toBe("drain-title");
    expect(active().textContent).toBe("Draining");
  });

  it("Stop draining keeps the focus while it runs, then the page's heading takes it", async () => {
    const undrain = later();
    let draining = true;
    server((url, method) => (method === "PUT" && url.endsWith("/queue/drain") ? undrain.promise : undefined), {
      runs: () => list([run()], { draining }),
    });
    await render("/runs");
    const btn = button("Stop draining");
    await press(btn);
    expect(btn.textContent).toBe("Stopping…");
    expect(isOff(btn)).toBe(true);
    expect(active()).toBe(btn);
    draining = false;
    await undrain.answer(json({ draining: false, active_runs: 1, queued_runs: 0, safe_to_restart: false }));
    await settle();
    await frame();
    expect(btn.isConnected).toBe(false);
    expect(active().id).toBe("runs-title");
    expect(sent("PUT", "/queue/drain").map((c) => c.body)).toEqual([{ draining: false }]);
  });
});

describe("Runs: Clear old logs", () => {
  it("the hold button keeps the focus while clearing; then the dialog closes back to its opener", async () => {
    const clear = later();
    server((url, method) => (method === "POST" && url.endsWith("/log-retention/clear") ? clear.promise : undefined));
    await render("/runs");
    const opener = button("Clear old logs");
    await press(opener);
    const btn = button("Hold to clear logs");
    await hold(btn);
    expect(sent("POST", "/log-retention/clear").map((c) => c.body)).toEqual([{ days: 30 }]);
    expect(btn.textContent).toBe("Clearing logs…");
    expect(isOff(btn)).toBe(true);
    expect(isOff(button("Cancel"))).toBe(true);
    expect(active()).toBe(btn);
    await act(async () => btn.dispatchEvent(new KeyboardEvent("keyup", { key: " ", bubbles: true })));
    await hold(btn); // ignored while clearing
    expect(sent("POST", "/log-retention/clear")).toHaveLength(1);
    await clear.answer(json({ runs: 2, bytes: 2048, days: 30, message: "Cleared logs of 2 runs" }));
    await settle();
    await frame();
    expect(maybeButton("Hold to clear logs")).toBeUndefined();
    // The dialog gives the focus back to its opener (jsdom has no layout, so the browser test checks that).
    expect(toasts()).toEqual(["success: Cleared logs of 2 runs"]);
  });

  it("a failed clear keeps the focus on the hold button and shows why", async () => {
    server((url, method) =>
      method === "POST" && url.endsWith("/log-retention/clear") ? json({ detail: "The disk is busy", code: "conflict" }, 409) : undefined,
    );
    await render("/runs");
    await press(button("Clear old logs"));
    const btn = button("Hold to clear logs");
    await hold(btn);
    await settle();
    expect(active()).toBe(btn);
    expect(isOff(btn)).toBe(false);
    expect(document.body.textContent).toContain("The disk is busy");
  });
});

describe("Runs: Run workflow", () => {
  it("r opens it, and Queue run keeps the focus while queueing and after a failure", async () => {
    const queue = later();
    server((url, method) => (method === "POST" && url.endsWith("/admin/api/runs") ? queue.promise : undefined));
    await render("/runs");
    await act(async () => window.dispatchEvent(new KeyboardEvent("keydown", { key: "r", bubbles: true, cancelable: true })));
    await settle();
    const btn = button("Queue run");
    await press(btn);
    expect(btn.textContent).toBe("Queueing…");
    expect(isOff(btn)).toBe(true);
    expect(isOff(button("Cancel"))).toBe(true);
    expect(active()).toBe(btn);
    // Neither a press nor Enter in a field (the browser clicks the submit button) submits it again.
    let submits = 0;
    btn.form!.addEventListener("submit", () => submits++);
    await act(async () => btn.click());
    expect(submits).toBe(0);
    await act(async () => btn.form!.requestSubmit(btn));
    expect(sent("POST", "/admin/api/runs")).toHaveLength(1);
    await queue.answer(json({ detail: "Drain mode is on", code: "conflict" }, 409));
    await settle();
    expect(active()).toBe(btn);
    expect(isOff(btn)).toBe(false);
    expect(btn.textContent).toBe("Queue run");
    expect(document.body.textContent).toContain("Drain mode is on");
  });
});

describe("Runs: Run workflow keeps what was typed", () => {
  it("after a failed try, closing and reopening keeps it; after a success it starts afresh", async () => {
    let fail = true;
    server((url, method) =>
      method === "POST" && url.endsWith("/admin/api/runs")
        ? fail
          ? json({ detail: "Drain mode is on", code: "conflict" }, 409)
          : json({ run: run({ id: "run_new", status: "queued" }), merged_into_existing: false })
        : undefined,
    );
    const { router } = await render("/runs");
    const ref = () => document.getElementById("trig-ref") as HTMLInputElement;
    const typeRef = async (value: string) => {
      await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(ref(), value);
        ref().dispatchEvent(new Event("input", { bubbles: true }));
      });
    };
    await press(button("Run workflow"));
    await typeRef("feature-x");
    await press(button("Queue run"));
    expect(document.body.textContent).toContain("Drain mode is on");
    await press(button("Cancel"));
    await settle();
    await press(button("Run workflow"));
    expect(ref().value).toBe("feature-x");
    expect(document.body.textContent).not.toContain("Drain mode is on");
    fail = false;
    await press(button("Queue run"));
    await settle(100);
    expect(router.state.location.pathname).toBe("/runs/run_new");
    expect(toasts()).toContain("success: Run run_new queued");
    await act(async () => void router.navigate("/runs"));
    await settle(100);
    await press(button("Run workflow"));
    expect(ref().value).toBe("HEAD");
  });
});

describe("Run details", () => {
  it("Stop keeps the focus while stopping; when the run ends, the run's heading takes it", async () => {
    const stop = later();
    let stopped = false;
    server((url, method) => (method === "POST" && url.endsWith("/runs/run_a/cancel") ? stop.promise : undefined), {
      run: () => details(run(stopped ? { status: "cancelled", finished_at: "2026-12-10T12:00:01Z" } : {})),
    });
    await render("/runs/run_a");
    const btn = button("Stop run");
    await press(btn);
    expect(btn.textContent).toBe("Stopping…");
    expect(isOff(btn)).toBe(true);
    expect(active()).toBe(btn);
    stopped = true;
    await stop.answer(json(run({ status: "cancelled" })));
    await settle();
    await frame();
    expect(btn.isConnected).toBe(false);
    expect(active().id).toBe("run-title");
    expect(toasts()).toEqual(["success: Run stopped"]);
  });

  it("Re-run commit keeps the focus while queueing and after a failure; Rerun failed jobs waits meanwhile", async () => {
    const queue = later();
    server((url, method) => (method === "POST" && url.endsWith("/admin/api/runs") ? queue.promise : undefined), {
      run: () => details(run({ status: "failed", finished_at: "2026-12-10T12:00:01Z", exit_code: 1 })),
      actions: { can_rerun_commit: true, rerun_jobs: ["test"] },
    });
    await render("/runs/run_a");
    const btn = button("Re-run commit");
    await press(btn);
    expect(btn.textContent).toBe("Queueing…");
    expect(isOff(btn)).toBe(true);
    expect(isOff(button("Rerun failed jobs"))).toBe(true);
    // The secondary look: a bare om-btn takes the browser's own colours (white on grey in WebKit's dark mode).
    expect(button("Rerun failed jobs").className).toBe("om-btn om-btn-g act-off");
    await press(button("Rerun failed jobs")); // ignored while the other queues
    btn.focus();
    expect(sent("POST", "/rerun-failed")).toHaveLength(0);
    await queue.answer(json({ detail: "Drain mode is on", code: "conflict" }, 409));
    await settle();
    expect(active()).toBe(btn);
    expect(isOff(btn)).toBe(false);
    expect(document.body.textContent).toContain("Drain mode is on");
  });

  it("Rerun failed jobs keeps the focus while queueing and after queueing several runs; a new try clears the old error", async () => {
    const queue = later();
    let failFirst = true;
    server(
      (url, method) => {
        if (method === "POST" && url.endsWith("/admin/api/runs")) return json({ detail: "Drain mode is on", code: "conflict" }, 409);
        if (method !== "POST" || !url.endsWith("/rerun-failed")) return undefined;
        if (failFirst) return queue.promise;
        return undefined;
      },
      {
        run: () => details(run({ status: "failed", finished_at: "2026-12-10T12:00:01Z", exit_code: 1 })),
        actions: { can_rerun_commit: true, rerun_jobs: ["test", "lint"] },
      },
    );
    await render("/runs/run_a");
    await press(button("Re-run commit"));
    expect(document.body.textContent).toContain("Drain mode is on");
    const btn = button("Rerun failed jobs");
    await press(btn);
    expect(document.body.textContent).not.toContain("Drain mode is on");
    expect(btn.textContent).toBe("Queueing…");
    expect(isOff(btn)).toBe(true);
    expect(active()).toBe(btn);
    failFirst = false;
    await queue.answer(json({ runs: [run({ id: "run_b", status: "queued" }), run({ id: "run_c", status: "queued" })] }));
    await settle();
    expect(active()).toBe(btn);
    expect(toasts()).toContain("success: Queued 2 partial runs, one per failed job");
  });

  it("Run again keeps the focus while queueing and after a failure", async () => {
    const again = later();
    server((url, method) => (method === "POST" && url.endsWith("/run-again") ? again.promise : undefined), {
      run: () => details(run({ status: "passed", reused: true, reused_from_run_id: "run_z", finished_at: "2026-12-10T12:00:01Z", exit_code: 0 })),
    });
    await render("/runs/run_a");
    const btn = button("Run again");
    await press(btn);
    expect(btn.textContent).toBe("Queueing…");
    expect(isOff(btn)).toBe(true);
    expect(active()).toBe(btn);
    await press(btn);
    expect(sent("POST", "/run-again")).toHaveLength(1);
    await again.answer(json({ detail: "Drain mode is on", code: "conflict" }, 409));
    await settle();
    expect(active()).toBe(btn);
    expect(document.body.textContent).toContain("Drain mode is on");
  });
});
