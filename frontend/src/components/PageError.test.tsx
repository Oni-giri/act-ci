// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it } from "vitest";
import { ApiError } from "../lib/api";
import { RefreshNote } from "./PageError";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function note(error: Error): string {
  const host = document.createElement("div");
  const root = createRoot(host);
  act(() => root.render(<RefreshNote error={error} />));
  const text = host.textContent ?? "";
  act(() => root.unmount());
  return text;
}

describe("RefreshNote", () => {
  it("says it'll try again only when it will", () => {
    expect(note(new ApiError(503, "busy", "error"))).toContain("it'll try again");
    expect(note(new ApiError(404, "Request failed (404)", null))).toContain("it'll try again");
    // Act-CI said it doesn't exist (a deleted run): polling stopped.
    const gone = note(new ApiError(404, "Run 'run_x' not found", "not_found"));
    expect(gone).toBe("Couldn't refresh: not found. Showing what was loaded before; it stopped updating.");
  });
});
