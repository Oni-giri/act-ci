// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it } from "vitest";
import { LogView, VIRTUAL_LINES } from "./LogView";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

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
  it("counts matches in every line, not only those rendered, and Enter or Shift+Enter moves between them", async () => {
    const el = await render(bigLog(), "/admin/api/runs/run_1/log.txt?job_id=build&step_id=2");
    expect(el.querySelectorAll(".act-log-line").length).toBeLessThan(200);
    const input = el.querySelector<HTMLInputElement>('input[type="search"]')!;
    expect(el.querySelector(`label[for="${input.id}"]`)!.textContent).toBe("Find in log");
    const status = () => el.querySelector(`[id="${input.id}-status"]`)!;
    expect(status().getAttribute("role")).toBe("status");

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
