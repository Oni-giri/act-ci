// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeAll, describe, expect, it } from "vitest";
import { NewTokenElsewhere } from "../components/NewToken";
import type { CreatedToken } from "./admin";
import { doneWithNewToken, forgetNewTokens, showNewTokenElsewhere } from "./newToken";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const made = (id: number, name: string): CreatedToken =>
  ({ token: { id, name, role: "viewer" }, value: `actci_${name}` }) as unknown as CreatedToken;

// As in the app: the Tokens page, where tokens are made, has already loaded the dialog.
beforeAll(async () => {
  await import("../pages/admin/NewTokenDialog");
});

/** Shows a token, and lets the dialog (already loaded) render. */
const show = (created: CreatedToken) =>
  act(async () => {
    showNewTokenElsewhere(created);
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

let root: Root | null = null;
let container: HTMLElement | null = null;

async function host(): Promise<void> {
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  await act(async () => root!.render(<NewTokenElsewhere />));
}

const shown = () => document.getElementById("new-token-value")?.textContent ?? null;

afterEach(async () => {
  await act(async () => forgetNewTokens());
  if (root) await act(async () => root!.unmount());
  container?.remove();
  root = container = null;
});

describe("tokens created after leaving the API tokens page", () => {
  it("each shows in turn, oldest first: none replaces another", async () => {
    await host();
    expect(shown()).toBeNull();
    await show(made(1, "first"));
    await show(made(2, "second"));
    expect(shown()).toBe("actci_first");
    await act(async () => doneWithNewToken());
    expect(shown()).toBe("actci_second");
    await act(async () => doneWithNewToken());
    expect(shown()).toBeNull();
  });

  it("leaving the page forgets them all", async () => {
    await host();
    await show(made(1, "first"));
    await show(made(2, "second"));
    await act(async () => window.dispatchEvent(new Event("pagehide")));
    expect(shown()).toBeNull();
    await act(async () => doneWithNewToken());
    expect(shown()).toBeNull();
  });
});
