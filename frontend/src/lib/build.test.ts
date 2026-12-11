import { afterEach, describe, expect, it, vi } from "vitest";
import {
  buildChanged,
  chunkFailureCause,
  isChunkLoadError,
  noteServerBuild,
  reloadOnceForMissingChunk,
  resetBuildState,
  serverAnswers,
} from "./build";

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

describe("why a code file didn't load (chunkFailureCause)", () => {
  const answer = (build: string | null, init: Partial<Response> = {}) =>
    vi.fn(async () => ({ type: "basic", status: 200, headers: new Headers(build ? { "X-Act-CI-Build": build } : {}), ...init }) as Response);

  it("offline: the browser says so, and nothing is sent", async () => {
    resetBuildState("a");
    const fetch = answer("b");
    await expect(chunkFailureCause({ online: () => false, fetch })).resolves.toBe("offline");
    expect(fetch).not.toHaveBeenCalled();
  });

  it("offline: Act-CI can't be reached", async () => {
    resetBuildState("a");
    const fetch = vi.fn(async () => {
      throw new TypeError("Failed to fetch");
    });
    await expect(chunkFailureCause({ online: () => true, fetch })).resolves.toBe("offline");
  });

  it("asks the server which build it has, without a body, a cache or following a redirect", async () => {
    resetBuildState("a");
    const fetch = answer("a");
    await expect(chunkFailureCause({ online: () => true, fetch })).resolves.toBe("same-build");
    expect(fetch).toHaveBeenCalledWith("/", { method: "HEAD", cache: "no-store", credentials: "same-origin", redirect: "manual" });
  });

  it("a new build: the server has another one, or one was already seen", async () => {
    resetBuildState("a");
    await expect(chunkFailureCause({ online: () => true, fetch: answer("b") })).resolves.toBe("new-build");
    expect(buildChanged()).toBe(true);
    const fetch = answer("a");
    await expect(chunkFailureCause({ online: () => true, fetch })).resolves.toBe("new-build");
    expect(fetch).not.toHaveBeenCalled();
  });

  it("can't tell (a login proxy's redirect, no build header, no build of its own): a new build", async () => {
    resetBuildState("a");
    const redirect = answer(null, { type: "opaqueredirect", status: 0 });
    await expect(chunkFailureCause({ online: () => true, fetch: redirect })).resolves.toBe("new-build");
    await expect(chunkFailureCause({ online: () => true, fetch: answer(null) })).resolves.toBe("new-build");
    resetBuildState(null);
    await expect(chunkFailureCause({ online: () => true, fetch: answer("a") })).resolves.toBe("new-build");
  });
});

describe("whether Act-CI answers (serverAnswers)", () => {
  it("any answer counts, even an error page or a redirect", async () => {
    const fetch = vi.fn(async () => ({ type: "opaqueredirect", status: 0, headers: new Headers() }) as Response);
    await expect(serverAnswers({ online: () => true, fetch })).resolves.toBe(true);
    expect(fetch).toHaveBeenCalledWith("/", { method: "HEAD", cache: "no-store", credentials: "same-origin", redirect: "manual" });
  });

  it("no answer, or the browser is offline (nothing is sent)", async () => {
    const refused = vi.fn(async () => {
      throw new TypeError("Failed to fetch");
    });
    await expect(serverAnswers({ online: () => true, fetch: refused })).resolves.toBe(false);
    const fetch = vi.fn();
    await expect(serverAnswers({ online: () => false, fetch })).resolves.toBe(false);
    expect(fetch).not.toHaveBeenCalled();
  });
});
