import { describe, expect, it } from "vitest";
import {
  appendLines,
  applyLogUpdate,
  emptyStepLog,
  needsLoad,
  plainLines,
  plainOutput,
  stepKey,
  visibleLineCount,
  type Asked,
  type StepLog,
  type StepLogUpdate,
} from "./logMerge";

const asked = (over: Partial<Asked> = {}): Asked => ({
  cursor: null,
  status: "running",
  maskerTag: "m1",
  serverLogChars: 0,
  runEnded: false,
  ...over,
});

const update = (over: Partial<StepLogUpdate> = {}): StepLogUpdate => ({
  job_id: "build",
  step_id: "s1",
  found: true,
  deferred: false,
  text: "",
  reset: false,
  cursor: "c1",
  complete: true,
  log_chars: 6,
  ...over,
});

function load(text: string, over: Partial<StepLogUpdate> = {}): StepLog {
  return applyLogUpdate(emptyStepLog("build", "s1"), update({ text, reset: true, ...over }), asked());
}

describe("stepKey", () => {
  it("can't be confused by ids holding the separator", () => {
    expect(stepKey("a,b", "c")).not.toBe(stepKey("a", "b,c"));
  });
});

describe("appendLines", () => {
  it("continues the unfinished last line and reuses earlier lines", () => {
    const first = appendLines([""], "one\ntw");
    expect(first).toEqual(["one", "tw"]);
    const next = appendLines(first, "o\nthree\n");
    expect(next).toEqual(["one", "two", "three", ""]);
    expect(next[0]).toBe(first[0]);
    expect(visibleLineCount(next)).toBe(3);
  });
});

describe("applyLogUpdate", () => {
  it("appends new text, keeps earlier pieces, and takes the new cursor", () => {
    const a = load("hello\n");
    expect(a.text).toBe("hello\n");
    expect(a.loaded && a.complete).toBe(true);
    const b = applyLogUpdate(a, update({ text: "world\n", cursor: "c2", log_chars: 12 }), asked({ cursor: "c1" }));
    expect(b.text).toBe("hello\nworld\n");
    expect(b.pieces).toEqual(["hello\n", "world\n"]);
    expect(b.pieces[0]).toBe(a.pieces[0]);
    expect(b.resets).toBe(a.resets);
    expect(b.cursor).toBe("c2");
    expect(b.logChars).toBe(12);
  });

  it("replaces the text on reset (cleared logs, masking changed), never appends", () => {
    const a = load("token=supersecretvalue\n");
    const b = applyLogUpdate(a, update({ text: "token=***\n", reset: true, cursor: "c2" }), asked({ cursor: "c1" }));
    expect(b.text).toBe("token=***\n");
    expect(b.pieces).toEqual(["token=***\n"]);
    expect(b.resets).toBe(a.resets + 1);
  });

  it("ignores a late answer to a cursor the step no longer has", () => {
    const a = load("x");
    const late = applyLogUpdate(a, update({ text: "stale", cursor: "old" }), asked({ cursor: "something-else" }));
    expect(late).toBe(a);
  });

  it("an unchanged answer keeps the text and notes what it was read with", () => {
    const a = load("x");
    const b = applyLogUpdate(a, update({ text: "", cursor: "c1" }), asked({ cursor: "c1", status: "passed", runEnded: true }));
    expect(b.text).toBe("x");
    expect(b.fetchedStatus).toBe("passed");
    expect(b.finalDone).toBe(true);
  });

  it("a deferred answer changes nothing but asks again", () => {
    const a = load("x");
    const b = applyLogUpdate(a, update({ deferred: true, cursor: "c1", complete: false, log_chars: null }), asked({ cursor: "c1", status: "passed" }));
    expect(b.text).toBe("x");
    expect(b.complete).toBe(false);
    expect(b.fetchedStatus).toBe("running");
  });

  it("a step that's gone shows nothing and isn't asked for again", () => {
    const a = load("x");
    const b = applyLogUpdate(a, update({ found: false, cursor: null, text: "" }), asked({ cursor: "c1", serverLogChars: 0 }));
    expect(b.text).toBe("");
    expect(b.found).toBe(false);
    expect(needsLoad(b, { jobId: "build", stepId: "s1", status: "running", logChars: 0 }, "m1", false)).toBe(false);
  });
});

describe("needsLoad", () => {
  const meta = { jobId: "build", stepId: "s1", status: "running", logChars: 6 };
  it("loads a step never loaded", () => {
    expect(needsLoad(undefined, meta, "m1", false)).toBe(true);
    expect(needsLoad(emptyStepLog("build", "s1"), meta, "m1", false)).toBe(true);
  });
  it("asks nothing for an unchanged step: an idle page reads no logs", () => {
    expect(needsLoad(load("hello\n"), meta, "m1", false)).toBe(false);
  });
  it("asks when the stored length, status or secrets changed, or the cursor is incomplete", () => {
    const s = load("hello\n");
    expect(needsLoad(s, { ...meta, logChars: 7 }, "m1", false)).toBe(true);
    expect(needsLoad(s, { ...meta, status: "passed" }, "m1", false)).toBe(true);
    expect(needsLoad(s, meta, "m2", false)).toBe(true);
    expect(needsLoad({ ...s, complete: false }, meta, "m1", false)).toBe(true);
  });
  it("asks once more after the run ends (late output), then never", () => {
    const s = load("hello\n");
    expect(needsLoad(s, meta, "m1", true)).toBe(true);
    const done = applyLogUpdate(s, update({ cursor: "c1" }), asked({ cursor: "c1", runEnded: true }));
    expect(needsLoad(done, meta, "m1", true)).toBe(false);
  });
});

describe("plain output", () => {
  it("heads each step with text, and lines match the text", () => {
    const jobs = [
      { job_name: "Build", steps: [{ job_id: "b", step_id: "1", step_name: "Checkout", seq: 1 }, { job_id: "b", step_id: "2", step_name: "Empty", seq: 2 }] },
      { job_name: "Test", steps: [{ job_id: "t", step_id: "1", step_name: "Run", seq: 3 }] },
    ];
    const logs = new Map([
      [stepKey("b", "1"), { ...load("one\ntwo\n"), jobId: "b", stepId: "1" }],
      [stepKey("b", "2"), { ...load(""), jobId: "b", stepId: "2" }],
      [stepKey("t", "1"), { ...load("ok"), jobId: "t", stepId: "1" }],
    ]);
    const text = plainOutput(jobs, logs);
    expect(text).toBe("=== [Build / Checkout] ===\none\ntwo\n\n=== [Test / Run] ===\nok");
    expect(plainLines(jobs, logs)).toEqual(text.split("\n"));
  });

  it("follows the order steps started across jobs, not job by job", () => {
    // Two jobs in parallel: build 1, test 1, build 2, test 2 (as run details group them by job).
    const jobs = [
      { job_name: "Build", steps: [{ job_id: "b", step_id: "1", step_name: "Compile", seq: 1 }, { job_id: "b", step_id: "2", step_name: "Package", seq: 3 }] },
      { job_name: "Test", steps: [{ job_id: "t", step_id: "1", step_name: "Unit", seq: 2 }, { job_id: "t", step_id: "2", step_name: "E2E", seq: 4 }] },
    ];
    const logs = new Map([
      [stepKey("b", "1"), { ...load("b1"), jobId: "b", stepId: "1" }],
      [stepKey("b", "2"), { ...load("b2"), jobId: "b", stepId: "2" }],
      [stepKey("t", "1"), { ...load("t1"), jobId: "t", stepId: "1" }],
      [stepKey("t", "2"), { ...load("t2"), jobId: "t", stepId: "2" }],
    ]);
    const text = plainOutput(jobs, logs);
    expect(text).toBe(
      "=== [Build / Compile] ===\nb1\n=== [Test / Unit] ===\nt1\n=== [Build / Package] ===\nb2\n=== [Test / E2E] ===\nt2",
    );
    expect(plainLines(jobs, logs)).toEqual(text.split("\n"));
  });
});
