// The live logs of one run (rule 1): which steps to ask for, one request at a time, and the
// merged text of each. Pages read it through useRunLogs (lib/runs.ts).
//
// - Only the steps the page shows are asked for (open steps, or all of them for Plain output),
//   and only when their text may have changed (logMerge.needsLoad). Never prefetched.
// - One request for all of them (at most MAX_STEPS_PER_REQUEST each); a step the server cut
//   short is asked for again straight away. Never two requests for the same run at once: a
//   change while one is out is handled when it's back.
// - Late answers (to a cursor the step no longer has) change nothing.
// - Each round works from the latest input, so a step closed meanwhile isn't asked for again.
// - A failed request is tried again later (longer each time, up to 30 s), never while the tab
//   is hidden; updates in between only note the new input, so the wait holds. Signed out isn't
//   a failure: the fetcher waits for sign-in (lib/runs.ts), and `resume` cuts a wait short then.
// - Steps still incomplete after MAX_ROUNDS go on after a short pause, so a finished run's logs
//   don't stay partial.
// - Only while shown: once the page stops showing the logs (its last subscriber goes, a tick
//   later so a remount keeps them), the request out is aborted and nothing more is sent, retries
//   included. The next `sync` goes on from the text already loaded.

import { pollDelay } from "./data";
import {
  applyLogUpdate,
  emptyStepLog,
  needsLoad,
  stepKey,
  type Asked,
  type StepKey,
  type StepLog,
  type StepLogUpdate,
  type StepMeta,
} from "./logMerge";

/** The server's limit (live_logs.MAX_LOG_STEPS_PER_REQUEST). */
export const MAX_STEPS_PER_REQUEST = 20;
/** Rounds of "continue where the server stopped" in one go, so a broken answer can't loop. */
const MAX_ROUNDS = 50;
const RETRY_MS = 1_500;

export interface LogsResponse {
  run_id: string;
  status: string;
  steps: StepLogUpdate[];
}

export type LogFetcher = (
  runId: string,
  steps: { job_id: string; step_id: string; cursor: string | null }[],
  signal: AbortSignal,
) => Promise<LogsResponse>;

export interface SyncInput {
  /** The steps to show, as the latest run details describe them. */
  steps: readonly StepMeta[];
  maskerTag: string;
  runEnded: boolean;
}

export interface LogsSnapshot {
  logs: ReadonlyMap<StepKey, StepLog>;
  /** Steps being asked for right now. */
  loading: ReadonlySet<StepKey>;
  /** The last request failed (cleared by the next that works). */
  error: unknown;
}

export interface StoreEnv {
  setTimeout: (fn: () => void, ms: number) => unknown;
  clearTimeout: (handle: unknown) => void;
  hidden: () => boolean;
  onVisible: (fn: () => void) => () => void;
}

const browserEnv: StoreEnv = {
  setTimeout: (fn, ms) => setTimeout(fn, ms),
  clearTimeout: (h) => clearTimeout(h as ReturnType<typeof setTimeout>),
  hidden: () => typeof document !== "undefined" && document.visibilityState === "hidden",
  onVisible: (fn) => {
    const listener = () => {
      if (document.visibilityState === "visible") fn();
    };
    document.addEventListener("visibilitychange", listener);
    return () => document.removeEventListener("visibilitychange", listener);
  },
};

export class RunLogStore {
  private snapshot: LogsSnapshot = { logs: new Map(), loading: new Set(), error: null };
  private readonly listeners = new Set<() => void>();
  private latest: SyncInput | null = null;
  private running = false;
  private dirty = false;
  private failures = 0;
  private retryTimer: unknown = null;
  private stopVisible: (() => void) | null = null;
  private readonly controller = new AbortController();
  /** Shown by a page (or about to be): `sync` sets it, the last subscriber going clears it. */
  private wanted = false;
  private releaseTimer: unknown = null;
  /** The request out now, aborted when the logs stop being shown. */
  private request: AbortController | null = null;
  private loading: Promise<void> = Promise.resolve();
  /** Requests sent, for tests and measurements. */
  requests = 0;

  constructor(
    readonly runId: string,
    private readonly fetcher: LogFetcher,
    private readonly env: StoreEnv = browserEnv,
  ) {}

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    this.cancelRelease();
    return () => {
      this.listeners.delete(listener);
      if (this.listeners.size > 0 || this.releaseTimer !== null || this.controller.signal.aborted) return;
      // A tick later, so a remount (or the first render after loadRunPage) keeps loading.
      this.releaseTimer = this.env.setTimeout(() => {
        this.releaseTimer = null;
        if (this.listeners.size === 0) this.release();
      }, 0);
    };
  };

  getSnapshot = (): LogsSnapshot => this.snapshot;

  /** Ask for whatever of these steps may have changed (at once, or after the request out now). */
  sync(input: SyncInput): void {
    this.latest = input;
    if (this.controller.signal.aborted) return;
    this.wanted = true;
    this.cancelRelease();
    // Waiting before a retry: the retry will use this input.
    if (this.retryTimer !== null || this.stopVisible !== null) return;
    if (this.running) {
      this.dirty = true;
      return;
    }
    this.loading = this.loop();
  }

  /** Resolves once the load under way (if any) has finished, whatever its result. */
  settled(): Promise<void> {
    return this.loading;
  }

  /** Signed in again: a retry waiting from an earlier failure goes now (not while hidden). */
  resume(): void {
    if (!this.wanted || this.retryTimer === null || this.env.hidden()) return;
    this.clearRetry();
    if (this.latest) this.sync(this.latest);
  }

  /** Stops for good: nothing more is sent, answers still out are dropped. */
  dispose(): void {
    this.controller.abort();
    this.request?.abort();
    this.clearRetry();
    this.cancelRelease();
    this.listeners.clear();
  }

  /** Nobody shows the logs any more: abort the request out, and send nothing more until `sync`. */
  private release(): void {
    this.wanted = false;
    this.dirty = false;
    this.clearRetry();
    this.request?.abort();
  }

  private cancelRelease(): void {
    if (this.releaseTimer !== null) this.env.clearTimeout(this.releaseTimer);
    this.releaseTimer = null;
  }

  private set(next: Partial<LogsSnapshot>): void {
    this.snapshot = { ...this.snapshot, ...next };
    for (const listener of [...this.listeners]) listener();
  }

  private clearRetry(): void {
    if (this.retryTimer !== null) this.env.clearTimeout(this.retryTimer);
    this.retryTimer = null;
    this.stopVisible?.();
    this.stopVisible = null;
  }

  private scheduleRetry(failures: number): void {
    this.clearRetry();
    const fire = () => {
      this.retryTimer = null;
      if (!this.wanted) return;
      if (this.env.hidden()) {
        // Paused while hidden; try again as soon as the tab is shown.
        this.stopVisible = this.env.onVisible(() => {
          this.clearRetry();
          if (this.latest) this.sync(this.latest);
        });
        return;
      }
      if (this.latest) this.sync(this.latest);
    };
    this.retryTimer = this.env.setTimeout(fire, pollDelay(RETRY_MS, failures));
  }

  private async loop(): Promise<void> {
    this.running = true;
    this.clearRetry();
    try {
      do {
        this.dirty = false;
        const result = await this.load();
        if (result === "stopped") continue;
        if (result === "failed") {
          this.failures += 1;
          if (!this.controller.signal.aborted) this.scheduleRetry(this.failures);
          return;
        }
        this.failures = 0;
        if (result === "more") {
          if (!this.controller.signal.aborted) this.scheduleRetry(0);
          return;
        }
      } while (this.dirty && this.wanted && !this.controller.signal.aborted);
    } finally {
      this.running = false;
    }
  }

  /**
   * Loads what the latest input needs: "more" when steps are left after MAX_ROUNDS, "stopped"
   * when the logs stopped being shown (or the store was disposed).
   */
  private async load(): Promise<"done" | "failed" | "more" | "stopped"> {
    // What needs loading is decided once, from the input at the start (a later change is the
    // caller's next go, through `dirty`); each round drops the steps no longer shown.
    let queue: StepKey[] | null = null;
    for (let round = 0; ; round++) {
      if (!this.wanted || this.controller.signal.aborted) return "stopped";
      const input = this.latest!;
      const metas = new Map(input.steps.map((m) => [stepKey(m.jobId, m.stepId), m]));
      queue ??= [...metas.entries()]
        .filter(([key, meta]) => needsLoad(this.snapshot.logs.get(key), meta, input.maskerTag, input.runEnded))
        .map(([key]) => key);
      const pending: StepKey[] = queue.filter((key) => metas.has(key));
      if (pending.length === 0) {
        // Nothing shown needs loading: an old failure note no longer applies.
        if (this.snapshot.error !== null) this.set({ error: null });
        return "done";
      }
      if (round >= MAX_ROUNDS) return "more";
      const batch = pending.slice(0, MAX_STEPS_PER_REQUEST);
      const asked = new Map<StepKey, Asked>();
      const query = batch.map((key) => {
        const meta = metas.get(key)!;
        const state = this.snapshot.logs.get(key);
        const cursor = state?.cursor ?? null;
        asked.set(key, {
          cursor,
          status: meta.status,
          maskerTag: input.maskerTag,
          serverLogChars: meta.logChars,
          runEnded: input.runEnded,
        });
        return { job_id: meta.jobId, step_id: meta.stepId, cursor };
      });
      this.set({ loading: new Set(batch) });
      let data: LogsResponse;
      const request = new AbortController();
      this.request = request;
      try {
        this.requests += 1;
        data = await this.fetcher(this.runId, query, request.signal);
      } catch (error) {
        if (request.signal.aborted) {
          if (!this.controller.signal.aborted) this.set({ loading: new Set() });
          return "stopped";
        }
        this.set({ loading: new Set(), error });
        return "failed";
      } finally {
        if (this.request === request) this.request = null;
      }
      if (request.signal.aborted) {
        if (!this.controller.signal.aborted) this.set({ loading: new Set() });
        return "stopped";
      }
      const logs = new Map(this.snapshot.logs);
      // Steps the server cut short (or deferred) go first next round.
      const again: StepKey[] = [];
      for (const update of data.steps ?? []) {
        const key = stepKey(update.job_id, update.step_id);
        const ask = asked.get(key);
        if (!ask) continue;
        const before = logs.get(key) ?? emptyStepLog(update.job_id, update.step_id);
        const after = applyLogUpdate(before, update, ask);
        if (after !== before || !logs.has(key)) logs.set(key, after);
        if ((after.cursor === ask.cursor && update.deferred) || !after.complete) again.push(key);
      }
      this.set({ logs, loading: new Set(), error: null });
      queue = [...again, ...pending.slice(batch.length).filter((key) => !again.includes(key))];
    }
  }
}
