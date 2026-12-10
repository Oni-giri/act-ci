import { afterEach, describe, expect, it, vi } from "vitest";
import { buildChanged, isChunkLoadError, noteServerBuild, reloadOnceForMissingChunk, resetBuildState } from "./build";

function memoryStorage() {
  const values = new Map<string, string>();
  return { getItem: (k: string) => values.get(k) ?? null, setItem: (k: string, v: string) => void values.set(k, v) };
}

afterEach(() => resetBuildState(null));

describe("build changes", () => {
  it("only reports a change when both builds are known and differ", () => {
    resetBuildState(null);
    noteServerBuild("x");
    expect(buildChanged()).toBe(false);
    resetBuildState("a");
    expect(buildChanged()).toBe(false);
    noteServerBuild(null);
    expect(buildChanged()).toBe(false);
    noteServerBuild("a");
    expect(buildChanged()).toBe(false);
    noteServerBuild("b");
    expect(buildChanged()).toBe(true);
  });
});

describe("missing code files", () => {
  it("recognises browsers' dynamic import errors", () => {
    expect(isChunkLoadError(new TypeError("Failed to fetch dynamically imported module: /x.js"))).toBe(true);
    expect(isChunkLoadError(new TypeError("Importing a module script failed."))).toBe(true);
    expect(isChunkLoadError(new TypeError("error loading dynamically imported module"))).toBe(true);
    expect(isChunkLoadError(new Error("boom"))).toBe(false);
    expect(isChunkLoadError("Failed to fetch dynamically imported module")).toBe(false);
  });

  it("reloads once per build, never in a loop", () => {
    const storage = memoryStorage();
    const reload = vi.fn();
    resetBuildState("a");
    expect(reloadOnceForMissingChunk(storage, reload)).toBe(true);
    expect(reloadOnceForMissingChunk(storage, reload)).toBe(false);
    resetBuildState("b");
    expect(reloadOnceForMissingChunk(storage, reload)).toBe(true);
    expect(reload).toHaveBeenCalledTimes(2);
  });

  it("doesn't reload without storage, because it couldn't stop a loop", () => {
    const reload = vi.fn();
    expect(reloadOnceForMissingChunk(null, reload)).toBe(false);
    const broken = { getItem: () => { throw new Error("denied"); }, setItem: () => undefined };
    expect(reloadOnceForMissingChunk(broken, reload)).toBe(false);
    expect(reload).not.toHaveBeenCalled();
  });
});
