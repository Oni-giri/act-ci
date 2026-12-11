import { describe, expect, it } from "vitest";
import { scheduleProblems } from "./RepoSchedules";

const fields = (cron: string, ref = "main") => ({ cron, ref, workflow: "", event: "", enabled: true });

describe("scheduleProblems", () => {
  it("passes five fields and shortcuts, and leaves the rest to the server", () => {
    expect(scheduleProblems(fields("0 3 * * *"))).toEqual({});
    expect(scheduleProblems(fields("  @daily "))).toEqual({});
    expect(scheduleProblems(fields("99 3 * * *"))).toEqual({});
  });

  it("asks for a cron and a ref, and for five fields", () => {
    expect(scheduleProblems(fields("  ", " "))).toEqual({
      cron: "Enter a cron expression, for example 0 3 * * *",
      ref: "Enter a branch, tag or commit to run, for example main",
    });
    expect(scheduleProblems(fields("0 3 * *")).cron).toMatch(/^Use 5 fields: .*\(got 4\)/);
  });
});
