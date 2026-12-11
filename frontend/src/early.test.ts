// The first-load reads script for Firefox and WebKit (src/early.ts, ACT-51) and how the app takes
// its reads (lib/earlyReads.ts, lib/api.ts).
import { afterEach, describe, expect, it, vi } from "vitest";
import { EARLY_READ_INIT, EARLY_READS_ATTRIBUTE, EARLY_READS_KEY, startEarlyReads } from "./earlyStart";
import { apiRequest, resetCsrfState, setCsrfToken, type ApiDeps } from "./lib/api";
import { isSignedOut, resetAppBlock } from "./lib/auth";
import { resetBuildState } from "./lib/build";
import { claimEarlyReads, dropEarlyReads, EARLY_READS_MAX_AGE_MS, takeEarlyRead, untilAborted } from "./lib/earlyReads";

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { headers: { "Content-Type": "application/json" }, status });

function page(reads: string | null) {
  return {
    querySelector: (selector: string) =>
      reads === null || selector !== `script[${EARLY_READS_ATTRIBUTE}]`
        ? null
        : ({ getAttribute: (name: string) => (name === EARLY_READS_ATTRIBUTE ? reads : null) } as unknown as Element),
  };
}

function appDeps(): ApiDeps & { fetch: ReturnType<typeof vi.fn> } {
  return { fetch: vi.fn(async () => json({ from: "app" })), onLoginRedirect: vi.fn(() => false) };
}

const globals = globalThis as Record<string, unknown>;

/** early.ts runs, then the app's code loads (lib/earlyReads.ts claims the reads as it loads). */
function startThenLoadApp(reads: string, fetchFn: (url: RequestInfo | URL) => Promise<Response>) {
  startEarlyReads(page(reads), globals, fetchFn as typeof fetch);
  claimEarlyReads();
}

afterEach(() => {
  dropEarlyReads();
  resetBuildState(null);
  resetCsrfState();
  resetAppBlock();
});

describe("startEarlyReads", () => {
  it("starts each listed /admin/api read once, with the app's request", () => {
    const target: Record<string, unknown> = {};
    const fetchFn = vi.fn(async () => json({}));
    startEarlyReads(page("/admin/api/session /admin/api/shell /admin/api/session"), target, fetchFn);
    expect(fetchFn.mock.calls).toEqual([
      ["/admin/api/session", EARLY_READ_INIT],
      ["/admin/api/shell", EARLY_READ_INIT],
    ]);
    expect([...(target[EARLY_READS_KEY] as Map<string, unknown>).keys()]).toEqual(["/admin/api/session", "/admin/api/shell"]);
  });

  it("never starts anything outside /admin/api", () => {
    const fetchFn = vi.fn(async () => json({}));
    startEarlyReads(page("https://evil.example/x //evil.example/x /api/v1/runs  /admin/apix"), {}, fetchFn);
    expect(fetchFn).not.toHaveBeenCalled();
  });

  it("does nothing without the attribute", () => {
    const target: Record<string, unknown> = {};
    const fetchFn = vi.fn(async () => json({}));
    startEarlyReads(page(null), target, fetchFn);
    expect(fetchFn).not.toHaveBeenCalled();
    expect((target[EARLY_READS_KEY] as Map<string, unknown>).size).toBe(0);
  });

  it("leaves no unhandled rejection when a read fails and nobody takes it", async () => {
    const unhandled = vi.fn();
    process.on("unhandledRejection", unhandled);
    try {
      startEarlyReads(page("/admin/api/session"), {}, () => Promise.reject(new TypeError("offline")));
      await new Promise((resolve) => setTimeout(resolve, 10));
      expect(unhandled).not.toHaveBeenCalled();
    } finally {
      process.off("unhandledRejection", unhandled);
    }
  });
});

describe("the app takes the early reads", () => {
  it("sends the same request the app would have sent", async () => {
    const d = appDeps();
    await apiRequest("/session", {}, d);
    const [, init] = d.fetch.mock.calls[0]! as [string, RequestInit];
    const { signal, body, ...rest } = init;
    expect(body).toBeUndefined();
    expect(signal).toBeUndefined();
    expect(rest).toEqual(EARLY_READ_INIT);
  });

  it("uses each read once, instead of sending its own request", async () => {
    startThenLoadApp("/admin/api/session", async () => json({ from: "early" }));
    const d = appDeps();
    await expect(apiRequest("/session", {}, d)).resolves.toEqual({ from: "early" });
    expect(d.fetch).not.toHaveBeenCalled();
    // Taken: the next request goes to the server.
    await expect(apiRequest("/session", {}, d)).resolves.toEqual({ from: "app" });
    expect(d.fetch).toHaveBeenCalledOnce();
  });

  it("only for the exact URL", async () => {
    startThenLoadApp("/admin/api/runs?limit=5", async () => json({ from: "early" }));
    const d = appDeps();
    await expect(apiRequest("/runs?limit=50", {}, d)).resolves.toEqual({ from: "app" });
    await expect(apiRequest("/runs", {}, d)).resolves.toEqual({ from: "app" });
  });

  it("never for an action", async () => {
    startThenLoadApp("/admin/api/runs", async () => json({ from: "early" }));
    setCsrfToken("token-1");
    const d = appDeps();
    await expect(apiRequest("/runs", { method: "POST", body: {} }, d)).resolves.toEqual({ from: "app" });
  });

  it("handles its answer as its own: errors and login redirects", async () => {
    startThenLoadApp("/admin/api/shell /admin/api/session", async (url) =>
      String(url).endsWith("/shell")
        ? json({ detail: "Boom", code: "x" }, 500)
        : ({ type: "opaqueredirect", headers: new Headers(), ok: false, status: 0 }) as Response,
    );
    const d = appDeps();
    await expect(apiRequest("/shell", {}, d)).rejects.toMatchObject({ status: 500, code: "x" });
    await expect(apiRequest("/session", {}, d)).rejects.toMatchObject({ code: "login_redirect" });
    expect(d.onLoginRedirect).toHaveBeenCalledOnce();
    expect(d.fetch).not.toHaveBeenCalled();
  });

  it("is forgotten once dropped (the first load is done)", async () => {
    startThenLoadApp("/admin/api/shell", async () => json({ from: "early" }));
    expect(globals[EARLY_READS_KEY]).toBeUndefined();
    dropEarlyReads();
    await expect(apiRequest("/shell", {}, appDeps())).resolves.toEqual({ from: "app" });
  });

  it("is forgotten after EARLY_READS_MAX_AGE_MS anyway", async () => {
    vi.useFakeTimers();
    try {
      startThenLoadApp("/admin/api/shell /admin/api/session", async () => json({ from: "early" }));
      await expect(apiRequest("/session", {}, appDeps())).resolves.toEqual({ from: "early" });
      vi.advanceTimersByTime(EARLY_READS_MAX_AGE_MS - 1);
      expect(takeEarlyRead("/admin/api/shell")).toBeDefined();
      startThenLoadApp("/admin/api/shell", async () => json({ from: "early" }));
      vi.advanceTimersByTime(EARLY_READS_MAX_AGE_MS);
      expect(takeEarlyRead("/admin/api/shell")).toBeUndefined();
    } finally {
      vi.useRealTimers();
    }
  });

  it("uses the key early.ts leaves them under", () => {
    const target: Record<string, unknown> = {};
    const read = Promise.resolve(json({}));
    target[EARLY_READS_KEY] = new Map([["/admin/api/x", read]]);
    claimEarlyReads(target);
    expect(target[EARLY_READS_KEY]).toBeUndefined();
    expect(takeEarlyRead("/admin/api/x")?.response).toBe(read);
    expect(takeEarlyRead("/admin/api/x")).toBeUndefined();
  });

  it("an early read counts as sent before every app request (auth.ts tickets)", async () => {
    // The early /session answers 200 only after an app request, sent later, got 401: the tab
    // stays signed out, as when the app sent both itself in that order.
    let answer!: (response: Response) => void;
    startThenLoadApp("/admin/api/session", () => new Promise<Response>((resolve) => (answer = resolve)));
    const d: ApiDeps = {
      fetch: vi.fn(async () => json({ detail: "Admin login required", code: "login_required" }, 401)),
      onLoginRedirect: vi.fn(() => false),
    };
    await expect(apiRequest("/shell", {}, d)).rejects.toMatchObject({ status: 401 });
    expect(isSignedOut()).toBe(true);
    const session = apiRequest("/session", { probe: true }, d);
    answer(json({ csrf_token: "t" }));
    await session;
    expect(isSignedOut()).toBe(true);
    expect(d.fetch).toHaveBeenCalledOnce();
  });
});

describe("untilAborted", () => {
  it("rejects with the signal's reason, as fetch would", async () => {
    const controller = new AbortController();
    const pending = untilAborted(new Promise<Response>(() => undefined), controller.signal);
    controller.abort(new DOMException("Aborted", "AbortError"));
    await expect(pending).rejects.toMatchObject({ name: "AbortError" });
    const already = new AbortController();
    already.abort(new DOMException("Aborted", "AbortError"));
    await expect(untilAborted(Promise.resolve(json({})), already.signal)).rejects.toMatchObject({ name: "AbortError" });
  });

  it("passes the response or the error through", async () => {
    const response = json({});
    await expect(untilAborted(Promise.resolve(response), new AbortController().signal)).resolves.toBe(response);
    await expect(untilAborted(Promise.reject(new TypeError("offline")), undefined)).rejects.toThrow("offline");
  });
});
