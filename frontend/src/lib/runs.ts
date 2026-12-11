// Data hooks for the Runs and Run details pages (ACT-47). Pages get data and actions only from
// here (rule 6). Polling follows rule 4: Runs every 5 s while a run is active, else every 30 s;
// Run details every 1.5 s while the run is active; both pause in hidden tabs.

import {
  keepPreviousData,
  queryOptions,
  useQuery,
  useQueryClient,
  type Query,
  type QueryClient,
  type QueryKey,
} from "@tanstack/react-query";
import { useEffect, useMemo, useSyncExternalStore } from "react";
import { useAction } from "./action";
import { API_BASE, apiRequest, type ApiBody, type ApiOk, type ApiSchema } from "./api";
import { isSignedOut, subscribeAuth, whenSignedIn } from "./auth";
import { getQuery, isLoginRequired, polling, whileSignedIn } from "./data";
import { stepKey, type StepKey, type StepMeta } from "./logMerge";
import { RunLogStore, type LogFetcher, type LogsResponse, type LogsSnapshot } from "./runLogs";
import { isActive } from "./runFormat";

export type RunsList = ApiSchema<"AdminRunsList">;
export type Run = ApiSchema<"AdminRun">;
export type RunDetails = ApiSchema<"AdminRunDetails">;
export type RunJob = ApiSchema<"AdminRunJob">;
export type RunStep = ApiSchema<"AdminRunStep">;
export type RunReport = ApiSchema<"AdminRunReport">;
export type RunActions = ApiSchema<"AdminRunActions">;
export type QueueStatus = ApiSchema<"QueueStatusView">;
export type LogRetention = ApiSchema<"AdminLogRetention">;
export type TriggerRun = ApiBody<"/admin/api/runs", "post">;
export type RunsFilter = RunsList["selected_status"];

// ---- Runs ----

export const RUNS_ACTIVE_POLL_MS = 5_000;
export const RUNS_IDLE_POLL_MS = 30_000;

/** A page of runs: the newest before one run, or the oldest after one. None: the first page. */
export type RunsCursor = { before: string } | { after: string } | null;

/** As long as the server takes a run id in a cursor. */
const MAX_CURSOR_CHARS = 64;

/** The filters and the page as they go in the URL and the request: blanks left out. */
export function runsSearch(repo: string, status: string, cursor: RunsCursor = null): string {
  const params = new URLSearchParams();
  if (repo) params.set("repo", repo);
  if (status) params.set("status", status);
  if (cursor && "before" in cursor) params.set("before", cursor.before);
  else if (cursor) params.set("after", cursor.after);
  const text = params.toString();
  return text ? `?${text}` : "";
}

/** The Runs page's address for these filters, from its first page unless `cursor` says. */
export function runsHref(repo: string, status: string, cursor: RunsCursor = null): string {
  return `/runs${runsSearch(repo, status, cursor)}`;
}

/** The address's page: `before` or `after` a run id, else the first page. */
export function runsCursor(params: URLSearchParams): RunsCursor {
  const at = (name: string) => {
    const raw = params.get(name)?.trim() ?? "";
    return raw && raw.length <= MAX_CURSOR_CHARS ? raw : null;
  };
  const before = at("before");
  if (before) return { before };
  const after = at("after");
  return after ? { after } : null;
}

export function runHref(runId: string): string {
  return `/runs/${encodeURIComponent(runId)}`;
}

/** True while anything can still change the list: a run is queued or running. */
export function runsAreActive(data: RunsList | undefined): boolean {
  if (!data) return false;
  return data.queue.active_runs > 0 || data.queue.queued_runs > 0 || data.runs.some((r) => isActive(r.status));
}

export function runsPollMs(data: RunsList | undefined): number {
  return runsAreActive(data) ? RUNS_ACTIVE_POLL_MS : RUNS_IDLE_POLL_MS;
}

export function runsQuery(repo: string, status: string, cursor: RunsCursor = null) {
  const path = `/runs${runsSearch(repo, status, cursor)}`;
  const base = queryOptions({
    queryKey: ["admin-api", path] as const,
    queryFn: whileSignedIn(({ signal }) => apiRequest<RunsList>(path, { signal })),
  });
  return queryOptions(polling(base, (data) => runsPollMs(data as RunsList | undefined)));
}

/**
 * One page of runs. Every page refreshes: an older page is the runs before (or after) one run,
 * so new runs never move its rows, while their status and times stay live.
 */
export function useRuns(repo: string, status: string, cursor: RunsCursor = null) {
  return useQuery({ ...runsQuery(repo, status, cursor), placeholderData: (previous) => previous });
}

/** Cached run lists and run details; with `everything`, reports and actions too. */
export function isRunsQuery(query: Pick<Query, "queryKey">, everything = false): boolean {
  const path = query.queryKey[1];
  if (query.queryKey[0] !== "admin-api" || typeof path !== "string") return false;
  if (path === "/runs" || path.startsWith("/runs?")) return true;
  if (!path.startsWith("/runs/")) return false;
  // Reports and actions read every log or step; they're fetched by run phase, not after actions.
  return everything || !path.slice("/runs/".length).includes("/");
}

/** Refetched in the background: an action is done when the server answers, not after this. */
function refreshRuns(client: QueryClient, everything = false): void {
  void client.invalidateQueries({ predicate: (query) => isRunsQuery(query, everything) });
}

async function send<T>(path: string, method: "POST" | "PUT", body?: unknown): Promise<T> {
  return apiRequest<T>(path, { method, ...(body === undefined ? {} : { body }) });
}

/**
 * A runs action (lib/action.ts): after it, whatever the outcome, the cached run lists and run
 * details refetch in the background (with `everything`, reports and actions too), so the action is
 * done when the server answers, not after those refetches.
 */
function useRunsAction<V, R>(
  post: (variables: V) => Promise<R>,
  options: { everything?: boolean; refresh?: readonly QueryKey[]; onDone?: (result: R, client: QueryClient) => void } = {},
) {
  const { everything = false, refresh = [], onDone } = options;
  const client = useQueryClient();
  return useAction<V, R>(
    async (variables) => {
      try {
        return await post(variables);
      } finally {
        refreshRuns(client, everything);
      }
    },
    onDone && ((result, _variables, c) => onDone(result, c)),
    refresh,
  );
}

const isRunsList = (query: Pick<Query, "queryKey">) => isRunsQuery(query) && !String(query.queryKey[1]).startsWith("/runs/");

/**
 * The server's answer, shown at once in the cached lists and details (the refetch then catches
 * up), so a button whose action is done goes away rather than offering it again until then.
 */
function cacheRun(client: QueryClient, run: Run): void {
  client.setQueriesData<RunsList>({ predicate: isRunsList }, (list) =>
    list ? { ...list, runs: list.runs.map((r) => (r.id === run.id ? { ...r, ...run } : r)) } : list,
  );
  client.setQueryData<RunDetails>(["admin-api", `/runs/${encodeURIComponent(run.id)}`], (details) =>
    details ? { ...details, run: { ...details.run, ...run } } : details,
  );
}

function cacheQueue(client: QueryClient, queue: QueueStatus): void {
  client.setQueriesData<RunsList>({ predicate: isRunsList }, (list) => (list ? { ...list, queue: { ...list.queue, ...queue } } : list));
}

const runPath = (runId: string, action: string) => `/runs/${encodeURIComponent(runId)}/${action}`;

/** Run workflow (and Re-run commit). */
export function useTriggerRun() {
  return useRunsAction((body: TriggerRun) => send<ApiOk<"/admin/api/runs", "post">>("/runs", "POST", body));
}

/** Stop a run. The answer says whether it stopped already or is stopping. */
export function useCancelRun() {
  return useRunsAction((runId: string) => send<Run>(runPath(runId, "cancel"), "POST"), { onDone: (run, client) => cacheRun(client, run) });
}

/** A reused run's Run again: the same commit and settings, never reusing a result. */
export function useRunAgain() {
  return useRunsAction((runId: string) => send<Run>(runPath(runId, "run-again"), "POST"));
}

export function useRerunFailed() {
  return useRunsAction((runId: string) =>
    send<ApiOk<"/admin/api/runs/{run_id}/rerun-failed", "post">>(runPath(runId, "rerun-failed"), "POST"),
  );
}

export function useSetDrain() {
  return useRunsAction((draining: boolean) => send<QueueStatus>("/queue/drain", "PUT", { draining }), {
    onDone: (queue, client) => cacheQueue(client, queue),
  });
}

export const logRetentionQuery = getQuery("/admin/api/log-retention");

/** Stored log sizes, loaded when the Clear old logs dialog opens (never polled). */
export function useLogRetention(enabled: boolean) {
  return useQuery({ ...logRetentionQuery, enabled, staleTime: 0 });
}

export function useClearLogs() {
  // Clearing logs changes failed tests and artifacts too.
  return useRunsAction(
    (days: number) => send<ApiOk<"/admin/api/log-retention/clear", "post">>("/log-retention/clear", "POST", { days }),
    { everything: true, refresh: [logRetentionQuery.queryKey] },
  );
}

// ---- Run details ----

export const RUN_POLL_MS = 1_500;

export function runQuery(runId: string) {
  const base = polling(getQuery("/admin/api/runs/{run_id}", { run_id: runId }), RUN_POLL_MS);
  return queryOptions({
    ...base,
    // Polled only while the run is active; a finished run doesn't change.
    refetchInterval: (query: Query<RunDetails, Error, RunDetails, readonly unknown[]>) =>
      query.state.data && !isActive(query.state.data.run.status) ? false : base.refetchInterval(query),
  });
}

export function useRun(runId: string) {
  return useQuery(runQuery(runId));
}

/** When the report is worth fetching: once a step failed, and once more when the run ends. */
export function reportPhase(details: RunDetails | undefined): "final" | "failed" | null {
  if (!details) return null;
  if (!isActive(details.run.status)) return "final";
  return details.jobs.some((j) => j.steps.some((s) => s.status === "failed")) ? "failed" : null;
}

/** Failed tests and artifacts: it reads every log, so it's fetched once per phase, never polled. */
export function runReportQuery(runId: string, details: RunDetails | undefined) {
  const phase = reportPhase(details);
  const path = `/runs/${encodeURIComponent(runId)}/report`;
  return queryOptions({
    queryKey: ["admin-api", path, phase] as const,
    queryFn: whileSignedIn<RunReport>(({ signal }) => apiRequest<RunReport>(path, { signal })),
    enabled: phase !== null,
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    placeholderData: keepPreviousData,
  });
}

export function useRunReport(runId: string, details: RunDetails | undefined) {
  return useQuery(runReportQuery(runId, details));
}

/** Re-run commit and Rerun failed jobs: fetched once, and again when the run ends. */
export function runActionsQuery(runId: string, details: RunDetails | undefined) {
  const ended = details ? !isActive(details.run.status) : null;
  const path = `/runs/${encodeURIComponent(runId)}/actions`;
  return queryOptions({
    queryKey: ["admin-api", path, ended] as const,
    queryFn: whileSignedIn<RunActions>(({ signal }) => apiRequest<RunActions>(path, { signal })),
    enabled: ended !== null,
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    placeholderData: keepPreviousData,
  });
}

export function useRunActions(runId: string, details: RunDetails | undefined) {
  return useQuery(runActionsQuery(runId, details));
}

/** Failed, running and last steps start open. */
export function defaultOpen(status: string, isLast: boolean): boolean {
  return status === "failed" || status === "running" || isLast;
}

/** The open steps: each step's default, unless the user chose (`chosen`). */
export function openSteps(details: RunDetails | undefined, chosen: ReadonlyMap<StepKey, boolean>): Set<StepKey> {
  const open = new Set<StepKey>();
  for (const job of details?.jobs ?? []) {
    job.steps.forEach((step, i) => {
      const key = stepKey(step.job_id, step.step_id);
      if (chosen.get(key) ?? defaultOpen(step.status, i === job.steps.length - 1)) open.add(key);
    });
  }
  return open;
}

/**
 * First load of Run details (lib/boot.ts), once its details are in the cache: start what the page
 * asks for as soon as it shows (the report, the actions, and the logs of the steps open by
 * default) and resolve when they're done, so the first render shows them. The page's own hooks
 * then find them loaded and send nothing more.
 */
export async function loadRunPage(client: QueryClient, runId: string): Promise<void> {
  const details = client.getQueryData<RunDetails>(runQuery(runId).queryKey);
  if (!details) return;
  const work: Promise<unknown>[] = [];
  const report = runReportQuery(runId, details);
  if (report.enabled) work.push(client.prefetchQuery(report));
  work.push(client.prefetchQuery(runActionsQuery(runId, details)));
  const open = openSteps(details, new Map());
  const store = runLogStore(client, runId);
  store.sync({
    steps: stepMetas(details, (key) => open.has(key)),
    maskerTag: details.masker_tag,
    runEnded: !isActive(details.run.status),
  });
  work.push(store.settled());
  await Promise.all(work);
}

/**
 * The body of Re-run commit: the commit (or ref), workflow, event,
 * private setting, group and job; RAM or CPU only when that limit came from the request. Never
 * the overlay or replacement workflow.
 */
export function rerunCommitBody(run: Run): TriggerRun {
  const res = run.resources;
  const body: TriggerRun = { repo: run.repo, ref: run.commit_sha || run.ref, private: run.private };
  if (run.workflow) body.workflow = run.workflow;
  if (run.event) body.event = run.event;
  if (run.group) body.group = run.group;
  if (run.job) body.job = run.job;
  if (res && res.ram_limit_source === "request" && res.requested_ram_mb != null) body.ram_mb = res.requested_ram_mb;
  if (res && res.cpu_limit_source === "request" && res.requested_cpus != null) body.cpus = res.requested_cpus;
  return body;
}

// ---- Live logs ----

/** "Open as text": one step's whole log, or the run's combined log, as text/plain. */
export function runLogTextHref(runId: string, step?: { jobId: string; stepId: string }): string {
  const base = `${API_BASE}/runs/${encodeURIComponent(runId)}/log.txt`;
  return step ? `${base}?${new URLSearchParams({ job_id: step.jobId, step_id: step.stepId }).toString()}` : base;
}

const fetchLogs: LogFetcher = (runId, steps, signal) =>
  apiRequest<LogsResponse>(
    `/runs/${encodeURIComponent(runId)}/logs?steps=${encodeURIComponent(JSON.stringify(steps))}`,
    { signal },
  );

/**
 * Signed out isn't a failure (no note, no backoff): the request waits, with nothing sent, until
 * signed in again, then goes at once. A 401 that signs the tab out while it's sent waits too.
 */
export function waitForSignIn(fetcher: LogFetcher): LogFetcher {
  return async (runId, steps, signal) => {
    for (;;) {
      if (isSignedOut()) await whenSignedIn(signal);
      try {
        return await fetcher(runId, steps, signal);
      } catch (error) {
        if (signal.aborted || !isLoginRequired(error) || !isSignedOut()) throw error;
      }
    }
  };
}

/** Recently shown runs' logs, so going back to a run shows them at once. */
const STORES_KEPT = 4;
const stores = new Map<string, RunLogStore>();
const watchedClients = new WeakSet<QueryClient>();
let watchingAuth = false;

export function runLogStore(client: QueryClient, runId: string, fetcher: LogFetcher = fetchLogs): RunLogStore {
  if (!watchedClients.has(client)) {
    watchedClients.add(client);
    // Logs go with the run's details: on sign-out, refusal, or when it leaves the cache.
    client.getQueryCache().subscribe((event) => {
      if (event.type !== "removed") return;
      const path = event.query.queryKey[1];
      for (const [id, store] of stores) {
        if (path === `/runs/${encodeURIComponent(id)}`) {
          store.dispose();
          stores.delete(id);
        }
      }
    });
  }
  if (!watchingAuth) {
    watchingAuth = true;
    // Signed in again: retries waiting from an earlier failure go at once.
    subscribeAuth(() => {
      if (isSignedOut()) return;
      for (const store of stores.values()) store.resume();
    });
  }
  let store = stores.get(runId);
  if (store) {
    stores.delete(runId);
    stores.set(runId, store);
    return store;
  }
  store = new RunLogStore(runId, waitForSignIn(fetcher));
  stores.set(runId, store);
  while (stores.size > STORES_KEPT) {
    const [oldest, old] = stores.entries().next().value as [string, RunLogStore];
    old.dispose();
    stores.delete(oldest);
  }
  return store;
}

/** For tests. */
export function resetRunLogStores(): void {
  for (const store of stores.values()) store.dispose();
  stores.clear();
}

/** The steps a page shows, as the logs store needs them. */
export function stepMetas(details: RunDetails, shown: (key: StepKey) => boolean): StepMeta[] {
  const out: StepMeta[] = [];
  for (const job of details.jobs) {
    for (const step of job.steps) {
      if (shown(stepKey(step.job_id, step.step_id))) {
        out.push({ jobId: step.job_id, stepId: step.step_id, status: step.status, logChars: step.log_chars });
      }
    }
  }
  return out;
}

/**
 * The logs of the steps shown (`shown`: open steps, or every step for Plain output). Loads only
 * what may have changed, after each run details update and when a step is opened.
 */
export function useRunLogs(runId: string, details: RunDetails | undefined, shown: ReadonlySet<StepKey> | "all"): LogsSnapshot {
  const client = useQueryClient();
  const store = useMemo(() => runLogStore(client, runId), [client, runId]);
  const snapshot = useSyncExternalStore(store.subscribe, store.getSnapshot, store.getSnapshot);
  const shownKey = shown === "all" ? "all" : [...shown].sort().join("\n");
  useEffect(() => {
    if (!details) return;
    // Always, even with no step shown: the store then stops loading the steps just closed.
    const metas = stepMetas(details, (key) => shown === "all" || shown.has(key));
    store.sync({ steps: metas, maskerTag: details.masker_tag, runEnded: !isActive(details.run.status) });
    // `shown` is compared by its contents (shownKey).
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [store, details, shownKey]);
  return snapshot;
}
