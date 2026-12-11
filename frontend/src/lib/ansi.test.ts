import { describe, expect, it } from "vitest";
import { ansiSegments, hasEscapes, markSegments, pieceSegments, stripAnsi } from "./ansi";

const E = "\x1b";

describe("stripAnsi", () => {
  it("drops every escape sequence and keeps the text", () => {
    expect(stripAnsi(`${E}[32m✓${E}[0m step 5012481 finished in 105 ms`)).toBe("✓ step 5012481 finished in 105 ms");
    expect(stripAnsi(`${E}[1;38;5;196mred${E}[m ${E}[2K${E}[1Gline`)).toBe("red line");
    expect(stripAnsi(`${E}]0;title${E}\\after ${E}]8;;http://x${E}\\link${E}]8;;${E}\\ ${E}(Bend`)).toBe("after link end");
    expect(stripAnsi(`${E}=${E}>${E}7saved${E}8`)).toBe("saved");
    expect(stripAnsi("no codes")).toBe("no codes");
  });
  it("drops a lone ESC", () => {
    expect(stripAnsi(`a${E}`)).toBe("a");
    expect(hasEscapes("plain")).toBe(false);
  });
});

describe("ansiSegments", () => {
  it("turns the basic SGR colours, bold and reset into classes", () => {
    expect(ansiSegments(`${E}[32m✓${E}[0m step`)).toEqual([
      { text: "✓", cls: "act-ansi-f2" },
      { text: " step", cls: "" },
    ]);
    expect(ansiSegments(`${E}[1;31mFAIL${E}[22m x${E}[39m y`)).toEqual([
      { text: "FAIL", cls: "act-ansi-f1 act-ansi-b" },
      { text: " x", cls: "act-ansi-f1" },
      { text: " y", cls: "" },
    ]);
    expect(ansiSegments(`${E}[91;44mhi${E}[m`)).toEqual([{ text: "hi", cls: "act-ansi-f9 act-ansi-g4" }]);
    expect(ansiSegments(`${E}[2;3;4mx`)).toEqual([{ text: "x", cls: "act-ansi-d act-ansi-i act-ansi-u" }]);
  });
  it("maps 256-colour codes below 16 and ignores the others and true colour", () => {
    expect(ansiSegments(`${E}[38;5;10ma${E}[38;5;200mb${E}[38;2;1;2;3;1mc`)).toEqual([
      { text: "ab", cls: "act-ansi-f10" },
      { text: "c", cls: "act-ansi-f10 act-ansi-b" },
    ]);
  });
  it("reads colon sub-parameters as one parameter, and skips underline colours", () => {
    expect(ansiSegments(`${E}[38:2::255:0:1mX`)).toEqual([{ text: "X", cls: "" }]);
    expect(ansiSegments(`${E}[1m${E}[38:2::255:0:0mX`)).toEqual([{ text: "X", cls: "act-ansi-b" }]);
    expect(ansiSegments(`${E}[38:5:10mX`)).toEqual([{ text: "X", cls: "act-ansi-f10" }]);
    expect(ansiSegments(`${E}[48:5:4mX`)).toEqual([{ text: "X", cls: "act-ansi-g4" }]);
    expect(ansiSegments(`${E}[4:3mX`)).toEqual([{ text: "X", cls: "act-ansi-u" }]);
    expect(ansiSegments(`${E}[4m${E}[4:0mX`)).toEqual([{ text: "X", cls: "" }]);
    expect(ansiSegments(`${E}[1;58;2;255;0;0mX`)).toEqual([{ text: "X", cls: "act-ansi-b" }]);
    expect(ansiSegments(`${E}[1;58;5;9;3mX`)).toEqual([{ text: "X", cls: "act-ansi-b act-ansi-i" }]);
    expect(ansiSegments(`${E}[1;59mX`)).toEqual([{ text: "X", cls: "act-ansi-b" }]);
  });
  it("ends a style at the line's end", () => {
    expect(ansiSegments(`${E}[31mred\nplain`)).toEqual([
      { text: "red", cls: "act-ansi-f1" },
      { text: "\nplain", cls: "" },
    ]);
  });
  it("gives text without codes as one plain segment", () => {
    expect(ansiSegments("just text")).toEqual([{ text: "just text", cls: "" }]);
    expect(ansiSegments("")).toEqual([]);
  });
});

describe("pieceSegments", () => {
  it("finishes a sequence cut between pieces, and keeps a style within a line", () => {
    const pieces = [`a ${E}[3`, `2mgreen`, ` still${E}[0m b\nc`];
    const out = pieceSegments(pieces);
    expect(out[0]).toEqual([{ text: "a ", cls: "" }]);
    expect(out[1]).toEqual([{ text: "green", cls: "act-ansi-f2" }]);
    expect(out[2]).toEqual([
      { text: " still", cls: "act-ansi-f2" },
      { text: " b\nc", cls: "" },
    ]);
    // The same text as one piece reads the same.
    expect(out.flat().map((s) => s.text).join("")).toBe(stripAnsi(pieces.join("")));
  });
  it("leaves earlier pieces' segments alone as pieces arrive", () => {
    const a = pieceSegments([`${E}[31mx`, "y"]);
    const b = pieceSegments([`${E}[31mx`, "y", "z\n"]);
    expect(b[0]).toEqual(a[0]);
  });
});

describe("markSegments", () => {
  it("marks matches across style changes", () => {
    const segs = ansiSegments(`${E}[32m✓${E}[0m step 5`);
    expect(markSegments(segs, [[0, 3]])).toEqual([
      { text: "✓", cls: "act-ansi-f2", hit: true },
      { text: " s", cls: "", hit: true },
      { text: "tep 5", cls: "", hit: false },
    ]);
  });
});
