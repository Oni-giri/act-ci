import { describe, expect, it } from "vitest";
import { isRunsQuery, reportPhase, rerunCommitBody, runsHref, runsOffset, runsPollMs, type Run, type RunDetails, type RunsList } from "./runs";

const run = (over: Partial<Run> = {}): Run => ({
  id: "run_1", repo: "app", ref: "main", commit_sha: "abc123", workflow: null, event: null, private: false,
  status: "passed", exit_code: 0, created_at: "2026-01-01T00:00:00Z", started_at: null, finished_at: null,
  duration_seconds: null, partial: false, reused: false, ...over,
} as Run);

describe("runs list", () => {
  it("puts filters in the URL, leaving blanks out", () => {
    expect(runsHref("", "")).toBe("/runs");
    expect(runsHref("my repo", "attention")).toBe("/runs?repo=my+repo&status=attention");
    expect(runsHref("", "failed", 100)).toBe("/runs?status=failed&offset=100");
    expect(runsHref("", "", 0)).toBe("/runs");
  });
  it("reads the page's offset from the URL, else the first page", () => {
    const at = (query: string) => runsOffset(new URLSearchParams(query));
    expect(at("offset=200")).toBe(200);
    expect(at("")).toBe(0);
    for (const bad of ["offset=-100", "offset=1e3", "offset=abc", "offset=1.5", "offset=9999999999999999"]) expect(at(bad)).toBe(0);
  });
  it("polls every 5 s while a run is active, else every 30 s", () => {
    const list = (active: number, queued: number, runs: Run[] = []) =>
      ({ runs, queue: { draining: false, active_runs: active, queued_runs: queued, safe_to_restart: false } }) as unknown as RunsList;
    expect(runsPollMs(undefined)).toBe(30_000);
    expect(runsPollMs(list(0, 0))).toBe(30_000);
    expect(runsPollMs(list(1, 0))).toBe(5_000);
    expect(runsPollMs(list(0, 2))).toBe(5_000);
    expect(runsPollMs(list(0, 0, [run({ status: "running" })]))).toBe(5_000);
  });
});

describe("Re-run commit", () => {
  it("keeps the commit, workflow, event, private setting, group and job; no overlay", () => {
    expect(rerunCommitBody(run({ workflow: ".github/workflows/ci.yml", event: "push", private: true, group: "pr-1", job: "test" }))).toEqual({
      repo: "app", ref: "abc123", workflow: ".github/workflows/ci.yml", event: "push", private: true, group: "pr-1", job: "test",
    });
    expect(rerunCommitBody(run({ commit_sha: null, ref: "feature" })).ref).toBe("feature");
  });
  it("sends RAM or CPU only when that limit came from the request", () => {
    const resources = (ram: string, cpu: string) => ({
      sample_count: 0, measurement_source: "x", sampled: true, oom_killed: false,
      requested_ram_mb: 512, requested_cpus: 1.5, ram_limit_source: ram, cpu_limit_source: cpu,
    });
    expect(rerunCommitBody(run({ resources: resources("request", "repo") } as Partial<Run>))).toMatchObject({ ram_mb: 512 });
    expect(rerunCommitBody(run({ resources: resources("request", "repo") } as Partial<Run>))).not.toHaveProperty("cpus");
    expect(rerunCommitBody(run({ resources: resources("workflow", "request") } as Partial<Run>))).toEqual(
      expect.objectContaining({ cpus: 1.5 }),
    );
    expect(rerunCommitBody(run({ resources: resources("workflow", "request") } as Partial<Run>))).not.toHaveProperty("ram_mb");
  });
});

describe("report", () => {
  const details = (status: string, stepStatus: string) =>
    ({ run: run({ status: status as Run["status"] }), jobs: [{ job_id: "b", job_name: "B", status: stepStatus, steps: [{ status: stepStatus }] }], replacement_workflow: null, masker_tag: "m" }) as unknown as RunDetails;
  it("is fetched once a step fails, and once more when the run ends; never while all is well", () => {
    expect(reportPhase(undefined)).toBe(null);
    expect(reportPhase(details("running", "running"))).toBe(null);
    expect(reportPhase(details("running", "failed"))).toBe("failed");
    expect(reportPhase(details("failed", "failed"))).toBe("final");
    expect(reportPhase(details("passed", "passed"))).toBe("final");
  });
});

describe("refreshing after an action", () => {
  const q = (path: string) => ({ queryKey: ["admin-api", path] as const });
  it("refetches lists and run details, never the report or actions that read every log", () => {
    expect(isRunsQuery(q("/runs"))).toBe(true);
    expect(isRunsQuery(q("/runs?repo=a&status=failed"))).toBe(true);
    expect(isRunsQuery(q("/runs/run_1"))).toBe(true);
    expect(isRunsQuery(q("/runs/run_1/report"))).toBe(false);
    expect(isRunsQuery(q("/runs/run_1/actions"))).toBe(false);
    expect(isRunsQuery(q("/runsx"))).toBe(false);
    expect(isRunsQuery(q("/repos"))).toBe(false);
  });
  it("refetches reports too after clearing logs", () => {
    expect(isRunsQuery(q("/runs/run_1/report"), true)).toBe(true);
    expect(isRunsQuery(q("/runs/run_1/actions"), true)).toBe(true);
  });
});
