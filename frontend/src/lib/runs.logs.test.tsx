// @vitest-environment jsdom
// Live logs through the real useRunLogs: closing every step stops the loading.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "./api";
import { LOGIN_REQUIRED, isSignedOut, resetAppBlock } from "./auth";
import { stepKey, type StepKey } from "./logMerge";
import type { LogFetcher, LogsResponse, LogsSnapshot } from "./runLogs";
import { resetRunLogStores, runLogStore, useRunLogs, type RunDetails } from "./runs";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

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
});
