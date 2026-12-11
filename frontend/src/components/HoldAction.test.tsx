// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { HoldAction } from "./HoldAction";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let root: Root | null = null;
let container: HTMLElement | null = null;

const QUESTION = { title: "Revoke token ci-bot?", body: "It stops working at once.", action: "Revoke" };

async function render(props: { busy?: boolean; onConfirm: () => void }) {
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  await act(async () =>
    root!.render(
      <HoldAction label="Hold to revoke" busyLabel="Revoking…" busy={props.busy ?? false} onConfirm={props.onConfirm} confirm={QUESTION} />,
    ),
  );
  return container.querySelector<HTMLButtonElement>("button.om-hold")!;
}

const dialog = () => document.querySelector<HTMLElement>('[role="dialog"]');
const dialogButton = (name: string) => [...dialog()!.querySelectorAll("button")].find((b) => b.textContent === name)!;
const fire = (el: Element, event: Event) => act(async () => void el.dispatchEvent(event));
const click = (el: Element) => fire(el, new MouseEvent("click", { bubbles: true, detail: 0 }));
const advance = (ms: number) => act(async () => vi.advanceTimersByTimeAsync(ms));

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"] });
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  root = null;
  container?.remove();
  container = null;
  vi.useRealTimers();
});

describe("HoldAction", () => {
  it("asks on a plain click (a screen reader's activate), and Cancel does nothing", async () => {
    const onConfirm = vi.fn();
    const button = await render({ onConfirm });
    await click(button);
    expect(dialog()).not.toBeNull();
    // Drawn at the end of the body, not inside the button's (table) cell.
    expect(container!.contains(dialog())).toBe(false);
    expect(dialog()!.closest(".om-overlay")!.parentElement).toBe(document.body);
    expect(dialog()!.textContent).toContain("Revoke token ci-bot?");
    expect(dialog()!.textContent).toContain("It stops working at once.");
    await click(dialogButton("Cancel"));
    expect(dialog()).toBeNull();
    expect(onConfirm).not.toHaveBeenCalled();
  });

  it("runs the action once when the question is confirmed", async () => {
    const onConfirm = vi.fn();
    const button = await render({ onConfirm });
    await click(button);
    await click(dialogButton("Revoke"));
    expect(dialog()).toBeNull();
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it("a finished hold runs the action, and the click that ends it asks nothing", async () => {
    const onConfirm = vi.fn();
    const button = await render({ onConfirm });
    await fire(button, new Event("pointerdown", { bubbles: true }));
    await advance(1_300);
    expect(onConfirm).toHaveBeenCalledTimes(1);
    await fire(button, new Event("pointerup", { bubbles: true }));
    await fire(button, new MouseEvent("click", { bubbles: true, detail: 1 }));
    expect(dialog()).toBeNull();
    // By keyboard: Space held (its repeats start nothing more), then let go.
    await fire(button, new KeyboardEvent("keydown", { key: " ", bubbles: true }));
    await advance(600);
    await fire(button, new KeyboardEvent("keydown", { key: " ", bubbles: true, repeat: true }));
    await advance(700);
    expect(onConfirm).toHaveBeenCalledTimes(2);
    await fire(button, new KeyboardEvent("keydown", { key: " ", bubbles: true, repeat: true }));
    await advance(1_300);
    expect(onConfirm).toHaveBeenCalledTimes(2);
    await fire(button, new KeyboardEvent("keyup", { key: " ", bubbles: true }));
    await click(button);
    expect(dialog()).toBeNull();
    // The next plain click asks again.
    await click(button);
    expect(dialog()).not.toBeNull();
  });

  it("after a hold by Enter (no click as it's let go), the next click asks", async () => {
    const onConfirm = vi.fn();
    const button = await render({ onConfirm });
    await fire(button, new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    await advance(1_300);
    await fire(button, new KeyboardEvent("keyup", { key: "Enter", bubbles: true }));
    expect(onConfirm).toHaveBeenCalledTimes(1);
    await advance(2_000);
    await click(button);
    expect(dialog()).not.toBeNull();
  });

  it("a hold let go too soon runs nothing; the click after it asks", async () => {
    const onConfirm = vi.fn();
    const button = await render({ onConfirm });
    await fire(button, new Event("pointerdown", { bubbles: true }));
    await advance(400);
    await fire(button, new Event("pointerup", { bubbles: true }));
    await fire(button, new MouseEvent("click", { bubbles: true, detail: 1 }));
    await advance(2_000);
    expect(onConfirm).not.toHaveBeenCalled();
    expect(dialog()).not.toBeNull();
  });

  it("Space or Enter let go too soon asks", async () => {
    const onConfirm = vi.fn();
    const button = await render({ onConfirm });
    await fire(button, new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    await advance(300);
    await fire(button, new KeyboardEvent("keyup", { key: "Enter", bubbles: true }));
    expect(dialog()).not.toBeNull();
    expect(onConfirm).not.toHaveBeenCalled();
  });

  it("while its action runs, a click asks nothing", async () => {
    const onConfirm = vi.fn();
    const button = await render({ onConfirm, busy: true });
    await click(button);
    expect(dialog()).toBeNull();
    expect(onConfirm).not.toHaveBeenCalled();
  });
});
