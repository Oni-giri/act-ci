// Merging live log updates (rule 1, ACT-43's /admin/api/runs/{id}/logs) into what a step shows.
//
// The server sends each step's new text with an opaque, signed cursor. The browser keeps the
// cursor and sends it back unchanged; it never computes offsets (Python and JavaScript count some
// characters differently). When the server says `reset`, the step's text is replaced, never
// appended to: the log was cleared, or masking changed text already shown.
//
// Pure functions over immutable values, so React can tell what changed: a step's state is a new
// object only when it changed, and its `lines` array keeps the earlier lines' strings.

export type StepKey = string;

export function stepKey(jobId: string, stepId: string): StepKey {
  return JSON.stringify([jobId, stepId]);
}

export interface StepLog {
  readonly jobId: string;
  readonly stepId: string;
  /** The masked text shown. */
  readonly text: string;
  /** The text split at "\n": the last line is the unfinished one (possibly ""). */
  readonly lines: readonly string[];
  /** The text as it arrived, piece by piece since the last reset (appending never edits a piece). */
  readonly pieces: readonly string[];
  /** Bumped each time the text is replaced rather than added to. */
  readonly resets: number;
  readonly cursor: string | null;
  /** The cursor reaches the end of the stored log (as it was when read). */
  readonly complete: boolean;
  /** The stored length the cursor covers, as the server counts it. */
  readonly logChars: number | null;
  /** The step's status when its text was last read, the masker it was masked with, and whether it
   * was read after the run ended (late output can arrive until then). */
  readonly fetchedStatus: string | null;
  readonly maskerTag: string | null;
  readonly finalDone: boolean;
  /** An answer was applied at least once. */
  readonly loaded: boolean;
  /** False when the server has no such step (any more). */
  readonly found: boolean;
}

export function emptyStepLog(jobId: string, stepId: string): StepLog {
  return {
    jobId,
    stepId,
    text: "",
    lines: [""],
    pieces: [],
    resets: 0,
    cursor: null,
    complete: false,
    logChars: null,
    fetchedStatus: null,
    maskerTag: null,
    finalDone: false,
    loaded: false,
    found: true,
  };
}

/** Lines after adding `text` to `lines` (whose last line is unfinished). Earlier lines are reused. */
export function appendLines(lines: readonly string[], text: string): string[] {
  if (text === "") return lines.slice();
  const parts = text.split("\n");
  const out = lines.slice(0, -1);
  out.push((lines[lines.length - 1] ?? "") + parts[0]!);
  for (let i = 1; i < parts.length; i++) out.push(parts[i]!);
  return out;
}

/** What the page shows for a step's lines: a final newline doesn't make an empty last line. */
export function visibleLineCount(lines: readonly string[]): number {
  return lines.length > 1 && lines[lines.length - 1] === "" ? lines.length - 1 : lines.length;
}

/** One step's answer from the logs endpoint (AdminStepLog). */
export interface StepLogUpdate {
  job_id: string;
  step_id: string;
  found: boolean;
  deferred: boolean;
  text: string;
  reset: boolean;
  cursor: string | null;
  complete: boolean;
  log_chars: number | null;
}

/** What was true when a step was asked for. */
export interface Asked {
  cursor: string | null;
  status: string;
  maskerTag: string;
  /** The stored length the run details reported, used when the step isn't found. */
  serverLogChars: number;
  runEnded: boolean;
}

/**
 * The step's state after the server's answer. An answer to a cursor the step no longer has (a
 * late response) changes nothing: returns the same object.
 */
export function applyLogUpdate(state: StepLog, update: StepLogUpdate, asked: Asked): StepLog {
  if (state.cursor !== asked.cursor) return state;
  if (update.deferred) {
    // Not read this time (the response was full): ask again with the same cursor.
    return state.complete ? { ...state, complete: false } : state;
  }
  const done = {
    fetchedStatus: asked.status,
    maskerTag: asked.maskerTag,
    finalDone: state.finalDone || asked.runEnded,
    loaded: true,
  };
  if (!update.found) {
    return {
      ...state,
      ...done,
      text: "",
      lines: [""],
      pieces: [],
      resets: state.text === "" ? state.resets : state.resets + 1,
      cursor: null,
      complete: true,
      logChars: asked.serverLogChars,
      found: false,
    };
  }
  let { text, lines, pieces, resets } = state;
  if (update.reset) {
    if (update.text !== state.text) {
      text = update.text;
      lines = appendLines([""], update.text);
      pieces = update.text ? [update.text] : [];
      resets = state.resets + 1;
    }
  } else if (update.text) {
    text = state.text + update.text;
    lines = appendLines(state.lines, update.text);
    pieces = [...state.pieces, update.text];
  }
  return {
    ...state,
    ...done,
    text,
    lines,
    pieces,
    resets,
    cursor: update.cursor,
    complete: update.complete,
    logChars: update.log_chars ?? state.logChars,
    found: true,
  };
}

/** A step as the run details (polled, no logs) describe it. */
export interface StepMeta {
  jobId: string;
  stepId: string;
  status: string;
  logChars: number;
}

/**
 * Whether a shown step's text may have changed, so it should be asked for: never loaded, not
 * fully loaded, a different status or stored length than when read, masked with other secrets,
 * or not read since the run ended (late output). Otherwise nothing is asked: an idle page reads
 * no logs.
 */
export function needsLoad(state: StepLog | undefined, meta: StepMeta, maskerTag: string, runEnded: boolean): boolean {
  if (!state || !state.loaded) return true;
  return (
    !state.complete ||
    state.fetchedStatus !== meta.status ||
    (state.logChars ?? -1) !== meta.logChars ||
    state.maskerTag !== maskerTag ||
    (runEnded && !state.finalDone)
  );
}

type PlainJob = { job_name: string; steps: readonly { job_id: string; step_id: string; step_name: string; seq: number }[] };

/** Every step with its job's name, in the order the steps started across jobs (`seq`). */
function stepsInRunOrder(jobs: readonly PlainJob[]): { jobName: string; jobId: string; stepId: string; stepName: string }[] {
  const out: { jobName: string; jobId: string; stepId: string; stepName: string; seq: number }[] = [];
  for (const job of jobs) {
    for (const step of job.steps) {
      out.push({ jobName: job.job_name, jobId: step.job_id, stepId: step.step_id, stepName: step.step_name, seq: step.seq });
    }
  }
  return out.sort((a, b) => a.seq - b.seq);
}

/**
 * The combined text of Plain output: each step with text, headed, in the order the steps started
 * (parallel jobs interleave, as they ran), like the Jinja page's combined log.
 */
export function plainOutput(jobs: readonly PlainJob[], logs: ReadonlyMap<StepKey, StepLog>): string {
  const chunks: string[] = [];
  for (const step of stepsInRunOrder(jobs)) {
    const log = logs.get(stepKey(step.jobId, step.stepId));
    if (log && log.text) chunks.push(`=== [${step.jobName} / ${step.stepName}] ===\n${log.text}`);
  }
  return chunks.join("\n");
}

/**
 * Plain output's lines, the same as `plainOutput(...).split("\n")`, built from each step's lines
 * without joining megabytes of text.
 */
export function plainLines(jobs: readonly PlainJob[], logs: ReadonlyMap<StepKey, StepLog>): string[] {
  const out: string[] = [];
  for (const step of stepsInRunOrder(jobs)) {
    const log = logs.get(stepKey(step.jobId, step.stepId));
    if (!log || !log.text) continue;
    out.push(`=== [${step.jobName} / ${step.stepName}] ===`);
    for (const line of log.lines) out.push(line);
  }
  return out;
}
