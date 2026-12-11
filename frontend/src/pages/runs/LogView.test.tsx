// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import * as ansi from "../../lib/ansi";
import { contentTop, LINE_PX, LogView, MAX_SPACE_PX, MAX_STYLED_CHARS, scrollTopFor, spaceHeight, VIRTUAL_LINES } from "./LogView";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

// Counts how often lines are parsed for colours (the module's own behaviour is kept).
vi.mock("../../lib/ansi", async (original) => {
  const real = await original<typeof import("../../lib/ansi")>();
  return { ...real, ansiSegments: vi.fn(real.ansiSegments) };
});

let root: Root | null = null;
let host: HTMLElement | null = null;

afterEach(() => {
  act(() => root?.unmount());
  host?.remove();
  root = null;
  host = null;
});

async function render(lines: string[], textHref?: string) {
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  const text = lines.join("\n");
  await act(async () => {
    root!.render(<LogView lines={lines} text={() => text} chars={text.length} label="Log of Build / Test" textHref={textHref} />);
  });
  return host;
}

async function type(input: HTMLInputElement, value: string) {
  await act(async () => {
    const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
    set.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  // The search starts after a short pause and runs in slices.
  await act(async () => {
    await new Promise((r) => setTimeout(r, 400));
  });
}

async function key(input: HTMLInputElement, init: KeyboardEventInit) {
  await act(async () => {
    input.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, ...init }));
  });
}

const bigLog = () => Array.from({ length: VIRTUAL_LINES + 3_000 }, (_, i) => (i % 1_000 === 7 ? `line ${i} ERROR <b>bold</b>` : `line ${i} ok`));

describe("LogView: Find in log", () => {
  it("announces the count when the term or the match shown changes, not when new lines arrive", async () => {
    const lines = bigLog();
    const el = await render(lines);
    const input = el.querySelector<HTMLInputElement>('input[type="search"]')!;
    const live = () => [...el.querySelectorAll('[role="status"]')].map((n) => n.textContent).filter(Boolean);
    const shown = () => el.querySelector(".act-log-find-status")!.textContent;
    await type(input, "error");
    expect(shown()).toBe("1 of 5");
    expect(live()).toEqual(["1 of 5"]);
    // A running step gets another matching line: the count shown changes, nothing is announced.
    const more = [...lines, "late ERROR"];
    await act(async () => {
      root!.render(<LogView lines={more} text={() => more.join("\n")} chars={more.join("\n").length} label="Log of Build / Test" />);
    });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 400));
    });
    expect(shown()).toBe("1 of 6");
    expect(el.querySelector(".act-log-find-status")!.getAttribute("role")).toBe(null);
    expect(live()).toEqual(["1 of 5"]);
    await key(input, { key: "Enter" });
    expect(live()).toEqual(["2 of 6"]);
  });

  it("counts matches in every line, not only those rendered, and Enter or Shift+Enter moves between them", async () => {
    const el = await render(bigLog(), "/admin/api/runs/run_1/log.txt?job_id=build&step_id=2");
    expect(el.querySelectorAll(".act-log-line").length).toBeLessThan(200);
    const input = el.querySelector<HTMLInputElement>('input[type="search"]')!;
    expect(el.querySelector(`label[for="${input.id}"]`)!.textContent).toBe("Find in log");
    const status = () => el.querySelector(".act-log-find-status")!;

    await type(input, "error");
    expect(status().textContent).toBe("1 of 5");
    // The match shown is highlighted, as text: the log's "<b>" is never markup.
    const now = el.querySelector(".act-log-now")!;
    expect(now.textContent).toBe("line 7 ERROR <b>bold</b>");
    expect(now.querySelector("mark")!.textContent).toBe("ERROR");
    expect(now.querySelector("b")).toBe(null);

    await key(input, { key: "Enter" });
    expect(status().textContent).toBe("2 of 5");
    await key(input, { key: "Enter", shiftKey: true });
    await key(input, { key: "Enter", shiftKey: true });
    expect(status().textContent).toBe("5 of 5");

    await type(input, "no such text");
    expect(status().textContent).toBe("No matches");
    expect(el.querySelector(".act-log-now")).toBe(null);
    await key(input, { key: "Escape" });
    expect(input.value).toBe("");
    expect(status().textContent).toBe("");
  });

  it("links the same log as text for the browser's own find, opened in a new tab", async () => {
    const el = await render(bigLog(), "/admin/api/runs/run_1/log.txt");
    const link = [...el.querySelectorAll("a")].find((a) => a.textContent === "Open as text")!;
    expect(link.getAttribute("href")).toBe("/admin/api/runs/run_1/log.txt");
    expect(link.getAttribute("target")).toBe("_blank");
    expect(link.getAttribute("rel")).toBe("noopener");
  });

  it("short logs stay one <pre>, which the browser's own find sees", async () => {
    const el = await render(["one", "two"], "/x");
    expect(el.querySelector("pre")!.textContent).toBe("one\ntwo");
    expect(el.querySelector('input[type="search"]')).toBe(null);
  });
});

describe("LogView: Copy log and Open as text", () => {
  const E = "\x1b";
  async function copyWith(writeText: (text: string) => Promise<void>, lines: string[]) {
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    const el = await render(lines, "/admin/api/runs/run_1/log.txt");
    const button = [...el.querySelectorAll("button")].find((b) => b.textContent === "Copy log")!;
    await act(async () => button.click());
    return { el, button };
  }
  const announced = (el: HTMLElement) => [...el.querySelectorAll('[role="status"]')].map((n) => n.textContent).filter(Boolean);

  it("short logs have them too, with the line count", async () => {
    const el = await render(["one", "two", ""], "/admin/api/runs/run_1/log.txt");
    const bar = el.querySelector(".act-log-bar")!;
    expect(bar.querySelector(".om-hint")!.textContent).toBe("2 lines");
    expect([...bar.querySelectorAll("a, button")].map((n) => n.textContent)).toEqual(["Open as text", "Copy log"]);
  });

  it("counts one line as one", async () => {
    expect((await render(["one"])).querySelector(".act-log-bar .om-hint")!.textContent).toBe("1 line");
  });

  it("says Copied on the button and to screen readers, then goes back; copies the text without escape codes", async () => {
    const copied: string[] = [];
    const { el, button } = await copyWith(async (t) => void copied.push(t), [`${E}[32m✓${E}[0m step`, "next"]);
    expect(copied).toEqual(["✓ step\nnext"]);
    expect(button.textContent).toBe("Copied");
    expect(announced(el)).toEqual(["Log copied"]);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 2_100));
    });
    expect(button.textContent).toBe("Copy log");
    expect(announced(el)).toEqual([]);
  });

  it("says when it couldn't copy", async () => {
    const { el, button } = await copyWith(() => Promise.reject(new Error("denied")), bigLog());
    expect(button.textContent).toBe("Couldn't copy");
    expect(announced(el)).toEqual(["Couldn't copy the log"]);
  });
});

describe("LogView: terminal colours", () => {
  const E = "\x1b";
  it("shows colours as classes in short logs, and no escape codes", async () => {
    const el = await render([`${E}[32m✓${E}[0m step 5012481 finished`, `${E}[1;31mFAIL${E}[0m ${E}]0;title${E}\\x`]);
    const pre = el.querySelector("pre")!;
    expect(pre.textContent).toBe("✓ step 5012481 finished\nFAIL x");
    expect(pre.textContent).not.toContain(E);
    expect(pre.querySelector(".act-ansi-f2")!.textContent).toBe("✓");
    expect(pre.querySelector(".act-ansi-f1.act-ansi-b")!.textContent).toBe("FAIL");
    expect(pre.querySelector("[style]")).toBe(null);
  });

  it("in long logs too, where Find in log finds the text between the codes and marks it", async () => {
    const lines = bigLog().map((l, i) => (i === 2_500 ? `${E}[32m✓${E}[0m step ${E}[1mdone${E}[0m` : l));
    const el = await render(lines);
    const input = el.querySelector<HTMLInputElement>('input[type="search"]')!;
    await type(input, "✓ step done");
    expect(el.querySelector(".act-log-find-status")!.textContent).toBe("1 of 1");
    const now = el.querySelector(".act-log-now")!;
    expect(now.textContent).toBe("✓ step done");
    expect([...now.querySelectorAll("mark")].map((m) => m.textContent).join("")).toBe("✓ step done");
    expect(now.querySelector(".act-ansi-f2")!.textContent).toBe("✓");
    expect(now.querySelector(".act-ansi-b")!.textContent).toBe("done");
  });
});

describe("LogView: logs taller than a browser's largest box", () => {
  it("keeps the scroll space under the cap and maps scroll positions to lines across the whole log", () => {
    // Firefox can't make a box taller than about 17.9M px: 1,040,040 lines are 18.7M px.
    const count = 1_040_040;
    const height = 600;
    expect(spaceHeight(count)).toBe(MAX_SPACE_PX);
    expect(MAX_SPACE_PX).toBeLessThan(17_000_000);
    expect(contentTop(0, height, count)).toBe(0);
    // Scrolled to the end: the last lines fill the view.
    expect(contentTop(MAX_SPACE_PX - height, height, count)).toBeCloseTo(count * LINE_PX - height, 3);
    // Every line can be reached, and the mapping goes both ways.
    const line = 1_040_000;
    const top = scrollTopFor(line * LINE_PX, height, count);
    expect(top).toBeLessThanOrEqual(MAX_SPACE_PX - height);
    expect(contentTop(top, height, count)).toBeCloseTo(line * LINE_PX, 3);
  });

  it("changes nothing for logs that fit", () => {
    expect(spaceHeight(10_000)).toBe(10_000 * LINE_PX);
    expect(contentTop(1234, 600, 10_000)).toBe(1234);
    expect(scrollTopFor(1234, 600, 10_000)).toBe(1234);
  });
});

describe("LogView: rendering long logs", () => {
  it("parses a coloured line once, not again when the log re-renders around it", async () => {
    const E = "\x1b";
    const lines = Array.from({ length: VIRTUAL_LINES + 500 }, (_, i) => `${E}[36mline ${i}${E}[0m`);
    await render(lines);
    const parse = vi.mocked(ansi.ansiSegments);
    parse.mockClear();
    const more = [...lines, `${E}[31mnew${E}[0m`];
    await act(async () => {
      root!.render(<LogView lines={more} text={() => more.join("\n")} chars={more.join("\n").length} label="Log of Build / Test" />);
    });
    // Only rows whose line changed are parsed again (none of those in view here).
    expect(parse.mock.calls.length).toBeLessThanOrEqual(1);
  });

  it("shows a very long coloured line without colours, and without its codes", async () => {
    const E = "\x1b";
    const long = `${E}[32mok${E}[0m `.repeat(MAX_STYLED_CHARS / 4);
    const lines = [long, ...Array.from({ length: VIRTUAL_LINES + 10 }, (_, i) => `line ${i}`)];
    const el = await render(lines);
    const first = el.querySelector(".act-log-line")!;
    expect(first.textContent).toBe("ok ".repeat(MAX_STYLED_CHARS / 4));
    expect(first.querySelector("span")).toBe(null);
  });
});
