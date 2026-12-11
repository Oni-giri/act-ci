import { describe, expect, it } from "vitest";
import { findLines, findPattern, firstAtOrAfter, markPieces, stepMatch } from "./logFind";

describe("Find in log", () => {
  it("finds every line holding the term, ignoring case, with regex characters taken literally", () => {
    const lines = ["Error: boom", "ok", "an error (again)", "a.b*c", "axbbc", ""];
    expect(findLines(lines, lines.length, "error")).toEqual([0, 2]);
    expect(findLines(lines, lines.length, "a.b*c")).toEqual([3]);
    expect(findLines(lines, lines.length, "(again)")).toEqual([2]);
    expect(findLines(lines, 2, "error")).toEqual([0]);
    expect(findLines(lines, lines.length, "")).toEqual([]);
    expect(findPattern("")).toBe(null);
  });

  it("cuts a line into matches and the text between", () => {
    expect(markPieces("Error then ERROR.", "error")).toEqual([
      { text: "Error", hit: true },
      { text: " then ", hit: false },
      { text: "ERROR", hit: true },
      { text: ".", hit: false },
    ]);
    expect(markPieces("<b>x</b>", "x")).toEqual([
      { text: "<b>", hit: false },
      { text: "x", hit: true },
      { text: "</b>", hit: false },
    ]);
    expect(markPieces("nothing", "zz")).toEqual([{ text: "nothing", hit: false }]);
    expect(markPieces("", "")).toEqual([{ text: "", hit: false }]);
  });

  it("steps to the next and previous match, wrapping around", () => {
    const m = [3, 10, 42];
    expect(firstAtOrAfter(m, 0)).toBe(0);
    expect(firstAtOrAfter(m, 10)).toBe(1);
    expect(firstAtOrAfter(m, 43)).toBe(-1);
    expect(stepMatch(m, 3, false)).toBe(10);
    expect(stepMatch(m, 42, false)).toBe(3);
    expect(stepMatch(m, -1, false)).toBe(3);
    expect(stepMatch(m, 10, true)).toBe(3);
    expect(stepMatch(m, 3, true)).toBe(42);
    expect(stepMatch(m, 20, true)).toBe(10);
    expect(stepMatch([], 0, false)).toBe(-1);
  });
});
