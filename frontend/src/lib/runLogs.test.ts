import { describe, expect, it } from "vitest";
import { stepKey, type StepMeta } from "./logMerge";
import { MAX_STEPS_PER_REQUEST, RunLogStore, type LogFetcher, type LogsResponse, type StoreEnv } from "./runLogs";

/** A fake server: each step's full text, cut at the cursor (the offset, as a string). */
function server(texts: Record<string, string>, cap = Infinity) {
  const calls: { job_id: string; step_id: string; cursor: string | null }[][] = [];
  const signals: AbortSignal[] = [];
  let release: (() => void) | null = null;
  let hold = false;
  const fetcher: LogFetcher = async (_runId, steps, signal) => {
    calls.push(steps);
    signals.push(signal);
    const seen = { ...texts };
    if (hold) {
      await new Promise<void>((resolve, reject) => {
        release = resolve;
        signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
      });
    }
    const out: LogsResponse = { run_id: "run_1", status: "running", steps: [] };
    for (const s of steps) {
      const full = seen[`${s.job_id}/${s.step_id}`];
      if (full === undefined) {
        out.steps.push({ ...s, found: false, deferred: false, text: "", reset: true, cursor: null, complete: true, log_chars: 0 });
        continue;
      }
      const from = s.cursor === null ? 0 : Number(s.cursor);
      const to = Math.min(full.length, from + cap);
      out.steps.push({
        job_id: s.job_id, step_id: s.step_id, found: true, deferred: false,
        text: full.slice(from, to), reset: s.cursor === null, cursor: String(to),
        complete: to === full.length, log_chars: full.length,
      });
    }
    return out;
  };
  return {
    fetcher, calls, signals, texts,
    hold() { hold = true; },
    release() { hold = false; release?.(); },
    /** Answers the request held now, and holds the next. */
    releaseOne() { const r = release; release = null; r?.(); },
  };
}

const env: StoreEnv = { setTimeout: () => 0, clearTimeout: () => {}, hidden: () => false, onVisible: () => () => {} };
const meta = (stepId: string, logChars: number, status = "running"): StepMeta => ({ jobId: "build", stepId, status, logChars });
const tick = () => new Promise((r) => setTimeout(r, 0));

describe("RunLogStore", () => {
  it("loads shown steps in one request, then only what changed, and nothing when idle", async () => {
    const s = server({ "build/a": "one\n", "build/b": "two\n" });
    const store = new RunLogStore("run_1", s.fetcher, env);
    store.sync({ steps: [meta("a", 4), meta("b", 4)], maskerTag: "m", runEnded: false });
    await tick();
    expect(s.calls).toHaveLength(1);
    expect(s.calls[0]!.map((c) => c.step_id)).toEqual(["a", "b"]);
    expect(store.getSnapshot().logs.get(stepKey("build", "a"))!.text).toBe("one\n");

    // Nothing changed: no request at all.
    store.sync({ steps: [meta("a", 4), meta("b", 4)], maskerTag: "m", runEnded: false });
    await tick();
    expect(s.calls).toHaveLength(1);

    // 1 KB more in step a: only a is asked for, from its cursor, and gets only the new text.
    s.texts["build/a"] = "one\n" + "x".repeat(1024);
    store.sync({ steps: [meta("a", 1028), meta("b", 4)], maskerTag: "m", runEnded: false });
    await tick();
    expect(s.calls[1]).toEqual([{ job_id: "build", step_id: "a", cursor: "4" }]);
    expect(store.getSnapshot().logs.get(stepKey("build", "a"))!.text).toHaveLength(1028);

    // The run ended: every shown step once more (late output), then never again.
    store.sync({ steps: [meta("a", 1028, "passed"), meta("b", 4, "passed")], maskerTag: "m", runEnded: true });
    await tick();
    store.sync({ steps: [meta("a", 1028, "passed"), meta("b", 4, "passed")], maskerTag: "m", runEnded: true });
    await tick();
    expect(s.calls).toHaveLength(3);
  });

  it("never sends two requests at once, and catches up after", async () => {
    const s = server({ "build/a": "one\n" });
    const store = new RunLogStore("run_1", s.fetcher, env);
    s.hold();
    store.sync({ steps: [meta("a", 4)], maskerTag: "m", runEnded: false });
    await tick();
    s.texts["build/a"] = "one\ntwo\n";
    store.sync({ steps: [meta("a", 8)], maskerTag: "m", runEnded: false });
    store.sync({ steps: [meta("a", 8)], maskerTag: "m", runEnded: false });
    await tick();
    expect(s.calls).toHaveLength(1);
    s.release();
    await tick();
    await tick();
    expect(s.calls).toHaveLength(2);
    expect(store.getSnapshot().logs.get(stepKey("build", "a"))!.text).toBe("one\ntwo\n");
  });

  it("continues a step the server cut short, and asks for at most 20 steps a request", async () => {
    const texts: Record<string, string> = {};
    for (let i = 0; i < 25; i++) texts[`build/s${i}`] = `step ${i}\n`;
    texts["build/big"] = "y".repeat(25);
    const s = server(texts, 10);
    const store = new RunLogStore("run_1", s.fetcher, env);
    const metas = [meta("big", 25), ...Array.from({ length: 25 }, (_, i) => meta(`s${i}`, texts[`build/s${i}`]!.length))];
    store.sync({ steps: metas, maskerTag: "m", runEnded: false });
    for (let i = 0; i < 10; i++) await tick();
    expect(s.calls.every((c) => c.length <= MAX_STEPS_PER_REQUEST)).toBe(true);
    expect(store.getSnapshot().logs.get(stepKey("build", "big"))!.text).toBe("y".repeat(25));
    for (let i = 0; i < 25; i++) expect(store.getSnapshot().logs.get(stepKey("build", `s${i}`))!.text).toBe(`step ${i}\n`);
  });

  it("drops answers after dispose and sends nothing more", async () => {
    const s = server({ "build/a": "one\n" });
    const store = new RunLogStore("run_1", s.fetcher, env);
    s.hold();
    store.sync({ steps: [meta("a", 4)], maskerTag: "m", runEnded: false });
    await tick();
    store.dispose();
    s.release();
    await tick();
    expect(store.getSnapshot().logs.size).toBe(0);
    store.sync({ steps: [meta("a", 4)], maskerTag: "m", runEnded: false });
    await tick();
    expect(s.calls).toHaveLength(1);
  });

  it("retries a failed request later, never while hidden", async () => {
    let fail = true;
    let calls = 0;
    const timers: (() => void)[] = [];
    let hidden = true;
    let visible: (() => void) | null = null;
    const store = new RunLogStore("run_1", async () => {
      calls += 1;
      if (fail) throw new Error("down");
      return { run_id: "run_1", status: "passed", steps: [{ job_id: "build", step_id: "a", found: true, deferred: false, text: "ok", reset: true, cursor: "2", complete: true, log_chars: 2 }] };
    }, {
      setTimeout: (fn) => { timers.push(fn); return timers.length; },
      clearTimeout: () => {},
      hidden: () => hidden,
      onVisible: (fn) => { visible = fn; return () => { visible = null; }; },
    });
    store.sync({ steps: [meta("a", 2, "passed")], maskerTag: "m", runEnded: true });
    await tick();
    expect(calls).toBe(1);
    expect(store.getSnapshot().error).toBeInstanceOf(Error);
    timers.shift()!();
    await tick();
    expect(calls).toBe(1);
    fail = false;
    hidden = false;
    visible!();
    await tick();
    expect(calls).toBe(2);
    expect(store.getSnapshot().error).toBe(null);
    expect(store.getSnapshot().logs.get(stepKey("build", "a"))!.text).toBe("ok");
  });

  it("stops asking for steps closed while their logs load", async () => {
    const texts: Record<string, string> = {};
    for (let i = 0; i < 30; i++) texts[`build/s${i}`] = `step ${i}\n`;
    const s = server(texts);
    const store = new RunLogStore("run_1", s.fetcher, env);
    const metas = Array.from({ length: 30 }, (_, i) => meta(`s${i}`, texts[`build/s${i}`]!.length));
    s.hold();
    store.sync({ steps: metas, maskerTag: "m", runEnded: false });
    await tick();
    expect(s.calls).toHaveLength(1);
    // Back to Grouped steps with only s0 open, while the first 20 are being read.
    store.sync({ steps: [metas[0]!], maskerTag: "m", runEnded: false });
    s.release();
    for (let i = 0; i < 5; i++) await tick();
    expect(s.calls).toHaveLength(1);
    expect(store.getSnapshot().logs.has(stepKey("build", "s25"))).toBe(false);
  });

  function failingStore() {
    let calls = 0;
    let fail = true;
    const timers: { fn: () => void; ms: number }[] = [];
    const store = new RunLogStore("run_1", async () => {
      calls += 1;
      if (fail) throw new Error("down");
      return { run_id: "run_1", status: "running", steps: [{ job_id: "build", step_id: "a", found: true, deferred: false, text: "ok", reset: true, cursor: "2", complete: true, log_chars: 2 }] };
    }, {
      setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; },
      clearTimeout: () => {},
      hidden: () => false,
      onVisible: () => () => {},
    });
    return { store, timers, calls: () => calls, recover: () => { fail = false; } };
  }

  it("keeps waiting before a retry when run details update meanwhile", async () => {
    const f = failingStore();
    f.store.sync({ steps: [meta("a", 2)], maskerTag: "m", runEnded: false });
    await tick();
    expect(f.calls()).toBe(1);
    // Run details polled every 1.5 s with more output: no extra request before the timer.
    for (let i = 3; i < 8; i++) {
      f.store.sync({ steps: [meta("a", i)], maskerTag: "m", runEnded: false });
      await tick();
    }
    expect(f.calls()).toBe(1);
    expect(f.timers).toHaveLength(1);
    f.timers.shift()!.fn();
    await tick();
    expect(f.calls()).toBe(2);
    // The second failure waits longer than the first.
    expect(f.timers[0]!.ms).toBeGreaterThan(1_500);
  });

  it("drops the failure note when the failed step is closed", async () => {
    const f = failingStore();
    f.store.sync({ steps: [meta("a", 2)], maskerTag: "m", runEnded: false });
    await tick();
    expect(f.store.getSnapshot().error).toBeInstanceOf(Error);
    // Closed while waiting to retry: the retry sends nothing and the note goes.
    f.store.sync({ steps: [], maskerTag: "m", runEnded: false });
    f.timers.shift()!.fn();
    await tick();
    expect(f.calls()).toBe(1);
    expect(f.store.getSnapshot().error).toBe(null);
  });

  it("finishes a log longer than one go after a short pause", async () => {
    const s = server({ "build/a": "z".repeat(60) }, 1);
    const timers: (() => void)[] = [];
    const store = new RunLogStore("run_1", s.fetcher, { ...env, setTimeout: (fn) => { timers.push(fn); return 1; } });
    store.sync({ steps: [meta("a", 60, "passed")], maskerTag: "m", runEnded: true });
    for (let i = 0; i < 120; i++) await tick();
    expect(s.calls).toHaveLength(50);
    expect(timers).toHaveLength(1);
    timers.shift()!();
    for (let i = 0; i < 40; i++) await tick();
    expect(store.getSnapshot().logs.get(stepKey("build", "a"))!.text).toBe("z".repeat(60));
  });

  /** Timers run by hand, as the browser would after the given delay. */
  function manualTimers() {
    let next = 1;
    const timers = new Map<number, { fn: () => void; ms: number }>();
    const env: StoreEnv = {
      setTimeout: (fn, ms) => { timers.set(next, { fn, ms }); return next++; },
      clearTimeout: (h) => { timers.delete(h as number); },
      hidden: () => false,
      onVisible: () => () => {},
    };
    // Shortest delay first, as the browser runs them.
    const run = (atMost = Infinity) => {
      for (const [id, t] of [...timers].sort((a, b) => a[1].ms - b[1].ms)) {
        if (!timers.has(id)) continue;
        if (t.ms > atMost) continue;
        timers.delete(id);
        t.fn();
      }
    };
    return { env, timers, run };
  }

  it("stops a long load and aborts its request once nobody shows the logs, then goes on from its cursors", async () => {
    const s = server({ "build/a": "z".repeat(40) }, 1);
    const t = manualTimers();
    const store = new RunLogStore("run_1", s.fetcher, t.env);
    const unsubscribe = store.subscribe(() => {});
    s.hold();
    store.sync({ steps: [meta("a", 40, "passed")], maskerTag: "m", runEnded: true });
    for (let i = 0; i < 5; i++) {
      await tick();
      s.releaseOne();
    }
    await tick();
    const sent = s.calls.length;
    expect(sent).toBe(6);
    // The page goes: the request out now is aborted, and no more are sent.
    unsubscribe();
    t.run(0);
    await tick();
    expect(s.signals.at(-1)!.aborted).toBe(true);
    for (let i = 0; i < 20; i++) await tick();
    t.run();
    for (let i = 0; i < 5; i++) await tick();
    expect(s.calls.length).toBe(sent);
    expect(store.getSnapshot().error).toBe(null);
    // Shown again: it continues from the text it has, not from the start.
    const had = store.getSnapshot().logs.get(stepKey("build", "a"))!.text.length;
    expect(had).toBeGreaterThan(0);
    s.release();
    store.subscribe(() => {});
    store.sync({ steps: [meta("a", 40, "passed")], maskerTag: "m", runEnded: true });
    await tick();
    expect(s.calls[sent]![0]!.cursor).toBe(String(had));
    for (let i = 0; i < 120; i++) await tick();
    expect(store.getSnapshot().logs.get(stepKey("build", "a"))!.text).toBe("z".repeat(40));
  });

  it("sends no retry once nobody shows the logs", async () => {
    let calls = 0;
    const t = manualTimers();
    const store = new RunLogStore("run_1", async () => {
      calls += 1;
      throw new Error("down");
    }, t.env);
    const unsubscribe = store.subscribe(() => {});
    store.sync({ steps: [meta("a", 2)], maskerTag: "m", runEnded: false });
    await tick();
    expect(calls).toBe(1);
    expect(t.timers.size).toBe(1);
    unsubscribe();
    // The release tick, then every retry the store could have planned.
    for (let i = 0; i < 5; i++) {
      t.run();
      await tick();
    }
    expect(calls).toBe(1);
    expect(t.timers.size).toBe(0);
    store.resume();
    await tick();
    expect(calls).toBe(1);
  });

  it("keeps loading through a remount in the same tick", async () => {
    const s = server({ "build/a": "one\n" });
    const t = manualTimers();
    const store = new RunLogStore("run_1", s.fetcher, t.env);
    const first = store.subscribe(() => {});
    s.hold();
    store.sync({ steps: [meta("a", 4)], maskerTag: "m", runEnded: false });
    await tick();
    first();
    store.subscribe(() => {});
    t.run(0);
    s.release();
    await tick();
    await tick();
    expect(s.signals[0]!.aborted).toBe(false);
    expect(store.getSnapshot().logs.get(stepKey("build", "a"))!.text).toBe("one\n");
  });
});
