// @vitest-environment jsdom
// Run details (ACT-50): what the removed Jinja run page's tests checked, now on the React page.
// Hostile text from a run shows as text, never HTML, and the resources card shows the run's slot,
// wait, limits, peaks and how they were measured. Against a fake admin API.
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
import { resetRunLogStores, type Run, type RunDetails, type RunReport } from "../../lib/runs";
import { resetToasts } from "../../lib/toasts";
import { Component as RunPage } from "./RunPage";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const HOSTILE = `<img src=x onerror="alert(1)"> <b>x</b> &amp; </pre>`;
const MB = 1024 * 1024;

function run(overrides: Partial<Run> = {}): Run {
  return {
    id: "run_a",
    repo: "api",
    ref: "main",
    commit_sha: "0123456789abcdef",
    workflow: null,
    event: "push",
    private: false,
    status: "passed",
    exit_code: 0,
    created_at: "2026-12-10T11:59:00Z",
    started_at: "2026-12-10T11:59:01Z",
    finished_at: "2026-12-10T11:59:31Z",
    duration_seconds: 30,
    partial: false,
    reused: false,
    ...overrides,
  };
}

const emptyReport = (): RunReport => ({
  failures: null,
  failures_text: "",
  artifacts: { run_id: "run_a", keeping_enabled: false, files: [], total_bytes: 0, truncated: false, note: "", download_allowed: true },
});

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

let root: Root | null = null;
let container: HTMLElement | null = null;

/** The fake API: the run's details, report and step logs (`logs`: text per step id). */
function server(data: { details: RunDetails; report?: RunReport; logs?: Record<string, string> }) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit = {}) => {
      const method = init.method ?? "GET";
      const u = new URL(url, "http://x");
      const path = u.pathname;
      if (path.endsWith("/session")) return json({ csrf_token: "t", password_login: false, version: "1", build_id: null });
      if (path.endsWith("/shell")) return json({ repos: [], counts: { runs: 0, needs_you: 0, needs_you_failed: false, repos: 0, active_tokens: 0, blocked_requests: 0 } });
      if (method !== "GET") return json({ detail: "Not Found", code: "not_found" }, 404);
      if (path.endsWith("/actions")) return json({ can_rerun_commit: false, rerun_jobs: [] });
      if (path.endsWith("/report")) return json(data.report ?? emptyReport());
      if (path.endsWith("/logs")) {
        const asked = JSON.parse(u.searchParams.get("steps") ?? "[]") as { job_id: string; step_id: string }[];
        return json({
          run_id: data.details.run.id,
          status: data.details.run.status,
          steps: asked.map((s) => {
            const text = data.logs?.[s.step_id] ?? "";
            return { ...s, found: true, deferred: false, text, reset: true, cursor: "c1", complete: true, log_chars: text.length };
          }),
        });
      }
      if (path.startsWith("/admin/api/runs/")) return json(data.details);
      return json({ detail: "Not Found", code: "not_found" }, 404);
    }),
  );
}

const routes: RouteObject[] = [{ path: "/", Component: Outlet, children: [{ path: "runs/:runId", Component: RunPage }] }];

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
  await settle(100);
  return container;
}

const settle = async (ms = 0) => {
  for (let i = 0; i < 5; i++) await act(async () => vi.advanceTimersByTimeAsync(ms / 5));
};

function button(text: string): HTMLButtonElement {
  const found = [...document.querySelectorAll("button")].find((b) => b.textContent?.trim() === text);
  if (!found) throw new Error(`no button ${text}`);
  return found;
}

const rail = () => document.querySelector<HTMLElement>('aside[aria-label="Run properties"]')!;
const usage = () => rail().querySelector<HTMLElement>('[aria-label="Resource usage"]');
/** A property row's value, by its label. */
function prop(scope: HTMLElement, key: string): string | undefined {
  const row = [...scope.querySelectorAll(".om-prop")].find((p) => p.querySelector(".om-prop-k")?.textContent === key);
  return row?.lastElementChild?.textContent ?? undefined;
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "requestAnimationFrame", "cancelAnimationFrame", "Date"] });
  vi.setSystemTime(new Date("2026-12-10T12:00:00Z"));
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  root = null;
  container = null;
  resetRunLogStores();
  resetToasts();
  resetCsrfState();
  resetAppBlock();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("Run details: hostile text", () => {
  const hostileRun = (): RunDetails => ({
    run: run({
      status: "failed",
      exit_code: 1,
      ref: `feature/${HOSTILE}`,
      workflow: `.github/workflows/${HOSTILE}.yml`,
      error_message: `Run failed: ${HOSTILE}`,
    }),
    jobs: [
      {
        job_id: "build",
        job_name: `Build ${HOSTILE}`,
        status: "failed",
        steps: [
          {
            job_id: "build",
            job_name: `Build ${HOSTILE}`,
            step_id: "1",
            seq: 1,
            step_name: `Test ${HOSTILE}`,
            stage: "Main",
            status: "failed",
            exit_code: 1,
            started_at: "2026-12-10T11:59:02Z",
            finished_at: "2026-12-10T11:59:30Z",
            duration_seconds: 28,
            log_chars: 100,
          },
        ],
      },
    ],
    replacement_workflow: null,
    masker_tag: "m",
  });
  const hostileReport = (): RunReport => ({
    failures: {
      run_id: "run_a",
      repo: "api",
      status: "failed",
      private: false,
      failed_tests: [
        { job_id: "build", job: "Build", step: "Test", name: `test_${HOSTILE}`, error: `AssertionError: ${HOSTILE}`, source: "junit" },
      ],
      failed_tests_total: 1,
      truncated: false,
      formats: ["junit"],
      failed_steps: [],
      incomplete: false,
    },
    failures_text: `FAILED test_${HOSTILE}\n  AssertionError: ${HOSTILE}`,
    artifacts: {
      run_id: "run_a",
      keeping_enabled: true,
      files: [{ id: 1, artifact: `report ${HOSTILE}`, path: `out/${HOSTILE}.xml`, size_bytes: 2048, download_url: "/runs/run_a/artifacts/1" }],
      total_bytes: 2048,
      truncated: false,
      note: "",
      download_allowed: true,
      kept_at: "2026-12-10T11:59:31Z",
    },
  });
  const LOG = `line one\nlog ${HOSTILE}\n`;

  const noMarkup = (view: HTMLElement) => {
    expect(view.querySelectorAll("img")).toHaveLength(0);
    expect(view.querySelectorAll("b")).toHaveLength(0);
    expect(document.querySelectorAll("img, b")).toHaveLength(0);
  };

  it("shows job, step, workflow, branch, failures, artifacts and log text literally, never as HTML", async () => {
    server({ details: hostileRun(), report: hostileReport(), logs: { "1": LOG } });
    const view = await render("/runs/run_a");
    const text = view.textContent ?? "";
    expect(text).toContain(`Build ${HOSTILE}`); // job name
    expect(text).toContain(`Test ${HOSTILE}`); // step name
    expect(text).toContain(`.github/workflows/${HOSTILE}.yml`); // workflow
    expect(text).toContain(`feature/${HOSTILE}`); // branch
    expect(text).toContain(`Run failed: ${HOSTILE}`); // the run's error
    expect(text).toContain(`FAILED test_${HOSTILE}`); // failed test name
    expect(text).toContain(`AssertionError: ${HOSTILE}`); // failure message
    expect(text).toContain(`report ${HOSTILE}`); // artifact name
    expect(text).toContain(`out/${HOSTILE}.xml`); // artifact file
    expect(text).toContain(`log ${HOSTILE}`); // the open failed step's log
    expect(rail().textContent).toContain(`.github/workflows/${HOSTILE}.yml`);
    expect(document.querySelector("h1")!.textContent).toContain(`@ feature/${HOSTILE}`);
    // The download link's name is text too.
    expect(view.querySelector('a[download]')!.getAttribute("aria-label")).toBe(`Download out/${HOSTILE}.xml`);
    noMarkup(view);
  });

  it("Plain output shows the log text literally too", async () => {
    server({ details: hostileRun(), report: hostileReport(), logs: { "1": LOG } });
    const view = await render("/runs/run_a");
    await act(async () => button("Plain output").click());
    await settle(100);
    const log = document.querySelector('[aria-labelledby="run-raw-t"]') as HTMLElement;
    expect(log.textContent).toContain(`log ${HOSTILE}`);
    noMarkup(view);
  });
});

describe("Run details: resources", () => {
  it("a sampled run: pending slot, queue wait, limits and their sources, sampled peak, OOM note and per-container peaks", async () => {
    server({
      details: {
        run: run({
          queue_seconds: 4.5,
          duration_seconds: 30,
          resources: {
            slot_id: null,
            sample_count: 12,
            measurement_source: "docker_stats",
            sampled: true,
            oom_killed: true,
            peak_ram_bytes: 300 * MB,
            sampled_peak_ram_bytes: 300 * MB,
            peak_cpu_percent: 87.25,
            cpu_seconds: 12,
            requested_ram_mb: 512,
            requested_cpus: 1.5,
            ram_limit_source: "request",
            cpu_limit_source: "repo default",
            containers: [
              { name: "act-build-job", image: "catthehacker/ubuntu:act-22.04", peak_ram_bytes: 64 * MB, peak_cpu_percent: 12.34 },
              { name: "postgres-svc", image: "postgres:16", peak_ram_bytes: 2 * 1024 * MB, peak_cpu_percent: 3 },
            ],
          },
        }),
        jobs: [],
        replacement_workflow: null,
        masker_tag: "m",
      },
    });
    await render("/runs/run_a");
    const timing = rail().querySelector(".om-stat")!;
    expect(timing.textContent).toContain("30.0 s");
    expect(timing.textContent).toContain("Run time on pending slot. Queue wait: 4.5 s.");

    const res = usage()!;
    expect(res.querySelector(".om-mark")!.textContent).toBe("Sampled");
    expect(prop(res, "Limits")).toBe("512 MB / 1.5 CPU (RAM: request, CPU: repo default)");
    expect(prop(res, "Peak RAM (sampled)")).toBe("300.0 MB");
    expect(prop(res, "Peak RAM incl. cache")).toBeUndefined();
    expect(prop(res, "Peak CPU (sampled)")).toBe("87.3%");
    expect(prop(res, "CPU time (sampled)")).toBe("12.0 s");
    expect(res.textContent).toContain("Sampled via sidecar Docker API (12 samples) · OOM killed");

    const table = document.querySelector<HTMLElement>('section[aria-label="Peak RAM per container"]')!;
    expect(table.querySelector("h2")!.textContent).toBe("Peak RAM per container");
    expect(table.querySelector(".om-mark")!.textContent).toBe("Sampled");
    const rows = [...table.querySelectorAll("tbody tr")].map((tr) => [...tr.querySelectorAll("td")].map((td) => td.textContent));
    expect(rows).toEqual([
      ["act-build-job", "catthehacker/ubuntu:act-22.04", "64.0 MB", "12.3%"],
      ["postgres-svc", "postgres:16", "2.0 GB", "3.0%"],
    ]);
  });

  it("a cgroup v2 run: its slot, one limit source, the sampled peak and the peak incl. cache, no OOM note", async () => {
    server({
      details: {
        run: run({
          queue_seconds: 0.4,
          resources: {
            slot_id: "slot-2",
            sample_count: 5,
            measurement_source: "cgroup_v2",
            sampled: false,
            oom_killed: false,
            peak_ram_bytes: 1536 * MB,
            sampled_peak_ram_bytes: 700 * MB,
            peak_cpu_percent: 50,
            cpu_seconds: 40.5,
            requested_ram_mb: 2048,
            requested_cpus: 2,
            ram_limit_source: "repo default",
            cpu_limit_source: "repo default",
            containers: [],
          },
        }),
        jobs: [],
        replacement_workflow: null,
        masker_tag: "m",
      },
    });
    await render("/runs/run_a");
    expect(rail().querySelector(".om-stat")!.textContent).toContain("Run time on slot-2. Queue wait: 0.4 s.");
    const res = usage()!;
    expect(res.querySelector(".om-mark")!.textContent).toBe("Measured (cgroup v2)");
    expect(prop(res, "Limits")).toBe("2048 MB / 2 CPU (repo default)");
    expect(prop(res, "Peak RAM (sampled)")).toBe("700.0 MB");
    expect(prop(res, "Peak RAM incl. cache")).toBe("1.5 GB");
    expect(prop(res, "CPU time")).toBe("40.5 s");
    expect(res.textContent).toContain("Whole-run cgroup v2 total across jobs, services, and builds.");
    expect(res.textContent).not.toContain("OOM killed");
    // No containers: no per-container table.
    expect(document.querySelector('section[aria-label="Peak RAM per container"]')).toBeNull();
  });

  it("a cgroup v2 run killed for memory says so", async () => {
    server({
      details: {
        run: run({
          status: "failed",
          exit_code: 137,
          resources: { slot_id: "slot-1", sample_count: 0, measurement_source: "cgroup_v2", sampled: false, oom_killed: true, peak_ram_bytes: 512 * MB },
        }),
        jobs: [],
        replacement_workflow: null,
        masker_tag: "m",
      },
    });
    await render("/runs/run_a");
    const res = usage()!;
    expect(res.textContent).toContain("Whole-run cgroup v2 total across jobs, services, and builds · OOM killed.");
    expect(prop(res, "Limits")).toBeUndefined();
    expect(prop(res, "Peak RAM (sampled)")).toBe("—");
    expect(prop(res, "Peak RAM incl. cache")).toBe("512.0 MB");
  });
});

describe("Run details: times and counts", () => {
  const base = { jobs: [], replacement_workflow: null, masker_tag: "m" };

  it("shows Slot lifecycle and artifact expiry times like the rest of the app, with the exact time in <time>", async () => {
    server({
      details: { ...base, run: run({ created_at: "2026-12-11T10:54:03.211525Z", started_at: "2026-12-11T10:54:04.5Z", finished_at: "2026-12-11T10:55:00.000001Z" }) },
      report: {
        ...emptyReport(),
        artifacts: {
          ...emptyReport().artifacts,
          keeping_enabled: true,
          kept_at: "2026-12-11T10:55:00Z",
          expires_at: "2026-12-18T11:44:06.696839Z",
          total_bytes: 2048,
          files: [{ id: 1, artifact: "dist", path: "a.txt", size_bytes: 2048, download_url: "/x" }],
        },
      } as RunReport,
    });
    await render("/runs/run_a");
    const slot = document.querySelector<HTMLElement>('ol[aria-label="Slot lifecycle"]')!;
    const times = [...slot.querySelectorAll("time")];
    expect(times.map((t) => t.textContent)).toEqual(["2026-12-11 10:54 UTC", "2026-12-11 10:54 UTC", "2026-12-11 10:55 UTC"]);
    expect(times[0]!.getAttribute("datetime")).toBe("2026-12-11T10:54:03.211525Z");
    expect(slot.textContent).not.toContain(".211525");
    const artifacts = document.querySelector<HTMLElement>('section[aria-label="Artifacts"]')!;
    const expiry = artifacts.querySelector(".om-card-h time")!;
    expect(expiry.textContent).toBe("2026-12-18 11:44 UTC");
    expect(expiry.getAttribute("datetime")).toBe("2026-12-18T11:44:06.696839Z");
    expect(artifacts.querySelector(".om-card-h")!.textContent).toContain("2.0 KB · deleted after 2026-12-18 11:44 UTC");
  });

  it("a running run's Timing counts up each second", async () => {
    server({ details: { ...base, run: run({ status: "running", started_at: "2026-12-10T11:59:50Z", finished_at: null, duration_seconds: null }) } });
    await render("/runs/run_a");
    const value = () => rail().querySelector(".om-stat .om-stat-v")!.textContent;
    const first = value();
    expect(first).toMatch(/^1\d s$/);
    await settle(2_000);
    expect(Number(value()!.split(" ")[0])).toBe(Number(first!.split(" ")[0]) + 2);
  });

  it("says 1 sample, not 1 samples", async () => {
    server({
      details: {
        ...base,
        run: run({
          resources: { slot_id: "slot-0", sample_count: 1, measurement_source: "docker_stats", sampled: true, oom_killed: false, peak_ram_bytes: MB },
        } as Partial<Run>),
      },
    });
    await render("/runs/run_a");
    expect(usage()!.textContent).toContain("Sampled via sidecar Docker API (1 sample);");
  });
});
