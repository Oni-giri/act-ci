// @vitest-environment jsdom
// Live logs through the real useRunLogs: closing every step stops the loading, and a signed-out
// tab waits for sign-in (no failure, no backoff), then loads at once.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { StepsView } from "../pages/runs/RunParts";
import { ApiError } from "./api";
import { LOGIN_REQUIRED, isSignedOut, noteSignedIn, noteSignedOut, resetAppBlock } from "./auth";
import { stepKey, type StepKey } from "./logMerge";
import type { LogFetcher, LogsResponse, LogsSnapshot } from "./runLogs";
import { resetRunLogStores, runLogStore, useRunLogs, type RunDetails } from "./runs";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const flush = () => act(async () => void (await new Promise((r) => setTimeout(r, 0))));

function details(steps: string[], logChars: number): RunDetails {
  return {
    run: { status: "passed" },
    masker_tag: "m",
    jobs: [
      {
        job_id: "build",
        job_name: "Build",
        status: "passed",
        steps: steps.map((id) => ({ job_id: "build", step_id: id, step_name: id, status: "passed", log_chars: logChars })),
      },
    ],
  } as unknown as RunDetails;
}

/** A fake /logs: each answer capped at `cap` chars; refuses reads while signed out, as apiRequest does. */
function server(full: string, cap: number, hold = false) {
  const calls: string[] = [];
  const releases: (() => void)[] = [];
  const fetcher: LogFetcher = async (_id, steps) => {
    if (isSignedOut()) throw new ApiError(401, "Admin login required", LOGIN_REQUIRED);
    calls.push(steps.map((s) => s.step_id).join(","));
    if (hold) await new Promise<void>((r) => releases.push(r));
    const out: LogsResponse = { run_id: "r1", status: "passed", steps: [] };
    for (const s of steps) {
      const from = s.cursor === null ? 0 : Number(s.cursor);
      const to = Math.min(full.length, from + cap);
      out.steps.push({
        job_id: s.job_id, step_id: s.step_id, found: true, deferred: false, text: full.slice(from, to),
        reset: s.cursor === null, cursor: String(to), complete: to === full.length, log_chars: full.length,
      });
    }
    return out;
  };
  return { fetcher, calls, releases };
}

let root: Root;
let client: QueryClient;
let snapshot: LogsSnapshot;

function mount(runDetails: () => RunDetails, shown: () => ReadonlySet<StepKey>) {
  function Probe() {
    snapshot = useRunLogs("r1", runDetails(), shown());
    return null;
  }
  root = createRoot(document.createElement("div"));
  const render = () =>
    act(async () =>
      root.render(
        <QueryClientProvider client={client}>
          <Probe />
        </QueryClientProvider>,
      ),
    );
  return render;
}

beforeEach(() => {
  client = new QueryClient();
});

afterEach(() => {
  act(() => root?.unmount());
  resetRunLogStores();
  resetAppBlock();
  vi.useRealTimers();
});

describe("useRunLogs", () => {
  it("stops loading a step once no step is shown", async () => {
    const full = "x".repeat(10_000);
    const s = server(full, 1000, true);
    runLogStore(client, "r1", s.fetcher);
    let shown: ReadonlySet<StepKey> = new Set([stepKey("build", "big")]);
    const render = mount(() => details(["big"], full.length), () => shown);
    await render();
    expect(s.calls).toHaveLength(1);
    // The user closes the step (the only open one) while its first piece is loading.
    shown = new Set();
    await render();
    for (let i = 0; i < 20 && s.releases.length; i++) {
      await act(async () => {
        s.releases.shift()!();
        await new Promise((r) => setTimeout(r, 0));
      });
    }
    expect(s.calls).toHaveLength(1);
    expect(snapshot.loading.size).toBe(0);
  });

  it("waits for sign-in with no failure, then loads open steps at once", async () => {
    const s = server("hello\n", Infinity);
    runLogStore(client, "r1", s.fetcher);
    let shown: ReadonlySet<StepKey> = new Set([stepKey("build", "a")]);
    const render = mount(() => details(["a", "b"], 6), () => shown);
    await render();
    await flush();
    expect(s.calls).toEqual(["a"]);

    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    act(() => noteSignedOut());
    // A step opened while signed out: nothing is sent, nothing failed, no retry is waiting.
    shown = new Set([stepKey("build", "a"), stepKey("build", "b")]);
    await render();
    await act(async () => void (await Promise.resolve()));
    expect(s.calls).toEqual(["a"]);
    expect(snapshot.error).toBe(null);
    expect(vi.getTimerCount()).toBe(0);

    // Signed in again: b loads at once, with no timer to wait for.
    await act(async () => noteSignedIn());
    await act(async () => void (await Promise.resolve()));
    vi.useRealTimers();
    await flush();
    expect(s.calls).toEqual(["a", "b"]);
    expect(snapshot.logs.get(stepKey("build", "b"))?.text).toBe("hello\n");
    expect(snapshot.error).toBe(null);
  });

  it("a retry waiting from an earlier failure goes at once on signing in again", async () => {
    let fail = true;
    const s = server("hello\n", Infinity);
    const fetcher: LogFetcher = (id, steps, signal) => {
      if (fail) return Promise.reject(new ApiError(500, "Boom", "server_error"));
      return s.fetcher(id, steps, signal);
    };
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    runLogStore(client, "r1", fetcher);
    const render = mount(() => details(["a"], 6), () => new Set([stepKey("build", "a")]));
    await render();
    await act(async () => void (await Promise.resolve()));
    expect(snapshot.error).not.toBe(null);
    expect(vi.getTimerCount()).toBe(1);

    fail = false;
    act(() => noteSignedOut());
    await act(async () => noteSignedIn());
    await act(async () => void (await Promise.resolve()));
    vi.useRealTimers();
    await flush();
    expect(s.calls).toEqual(["a"]);
    expect(snapshot.error).toBe(null);
  });
});

describe("StepsView", () => {
  it("shows no failure note while signed out", async () => {
    const logs: LogsSnapshot = { logs: new Map(), loading: new Set(), error: new Error("x") };
    const container = document.createElement("div");
    root = createRoot(container);
    const view = () => <StepsView details={details(["a"], 6)} open={new Set()} onToggle={() => {}} logs={logs} />;
    await act(async () => root.render(view()));
    expect(container.textContent).toContain("Couldn't load some logs");
    await act(async () => noteSignedOut());
    expect(container.textContent).not.toContain("Couldn't load some logs");
  });
});
