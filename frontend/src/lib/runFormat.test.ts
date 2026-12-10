import { describe, expect, it } from "vitest";
import { formatBytes, formatCpus, formatSeconds, formatStepDuration, ratioWidths, statusGlyph, statusLabel, triggeredBy } from "./runFormat";

describe("run formatting matches the Jinja filters", () => {
  it("sizes", () => {
    expect(formatBytes(0)).toBe("0 B");
    expect(formatBytes(1023)).toBe("1023 B");
    expect(formatBytes(1536)).toBe("1.5 KB");
    expect(formatBytes(2 * 1024 * 1024)).toBe("2.0 MB");
    expect(formatBytes(5 * 1024 ** 4)).toBe("5120.0 GB");
  });
  it("step durations", () => {
    expect(formatStepDuration(null)).toBe("");
    expect(formatStepDuration(4.21)).toBe("4.2 s");
    expect(formatStepDuration(38.2)).toBe("38 s");
    expect(formatStepDuration(185)).toBe("3 m 05 s");
    expect(formatStepDuration(3720)).toBe("1 h 02 m");
  });
  it("seconds, CPUs, statuses, who triggered", () => {
    expect(formatSeconds(12.345)).toBe("12.3 s");
    expect(formatSeconds(null)).toBe("—");
    expect(formatCpus(2)).toBe("2");
    expect(formatCpus(1.5)).toBe("1.5");
    expect(formatCpus(0.25)).toBe("0.25");
    expect(statusLabel("timed_out")).toBe("Timed out");
    expect(statusLabel("weird_state")).toBe("Weird state");
    expect(statusGlyph("failed")).toBe("returned");
    expect(statusGlyph("nope")).toBe("open");
    expect(triggeredBy(null)).toBe("admin-ui");
    expect(triggeredBy("Agent")).toBe("agent");
    expect(ratioWidths(1, 1, 3)).toEqual({ pass: 33, fail: 33 });
    expect(ratioWidths(0, 0, 0)).toEqual({ pass: 0, fail: 0 });
  });
});
