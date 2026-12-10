import { afterEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  apiPath,
  apiRequest,
  currentCsrfToken,
  loadSession,
  probeSession,
  PROBE_MIN_INTERVAL_MS,
  resetCsrfState,
  setCsrfToken,
  type ApiDeps,
  type ApiOk,
} from "./api";
import { appBlock, isSignedOut, noteSignedOut, resetAppBlock } from "./auth";
import { buildChanged, resetBuildState } from "./build";

const json = (body: unknown, status = 200, headers: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json", ...headers } });
const apiError = (status: number, code: string, detail = code) => json({ detail, code }, status);

/**
 * A fake server: /session hands out token-1, token-2, ...; every other request is answered by
 * `answer` (called with the method, path and the X-CSRF-Token it got).
 */
function server(answer: (method: string, path: string, token: string | null) => Response | Promise<Response>) {
  let sessions = 0;
  const log: { method: string; path: string; token: string | null }[] = [];
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    const method = init?.method ?? "GET";
    const token = (init?.headers as Record<string, string> | undefined)?.["X-CSRF-Token"] ?? null;
    log.push({ method, path, token });
    if (path === "/admin/api/session") {
      sessions += 1;
      return json({ csrf_token: `token-${sessions}`, password_login: true, version: "1", build_id: null });
    }
    return answer(method, path, token);
  });
  const deps: ApiDeps = { fetch: fetch as unknown as typeof globalThis.fetch, onLoginRedirect: vi.fn(() => false) };
  return { deps, log, fetch, sessions: () => sessions };
}

afterEach(() => {
  resetCsrfState();
  resetAppBlock();
  resetBuildState(null);
});

describe("CSRF tokens on actions", () => {
  it("get a token from /session first, then reuse it; reads never send one", async () => {
    const s = server(() => json({ ok: true }));
    await apiRequest("/runs", { method: "POST", body: {} }, s.deps);
    await apiRequest("/runs/r1/cancel", { method: "POST" }, s.deps);
    await apiRequest("/repos/1", { method: "PUT", body: { a: 1 } }, s.deps);
    await apiRequest("/repos/1", { method: "DELETE" }, s.deps);
    await apiRequest("/shell", {}, s.deps);
    expect(s.log.map((r) => `${r.method} ${r.path} ${r.token}`)).toEqual([
      "GET /admin/api/session null",
      "POST /admin/api/runs token-1",
      "POST /admin/api/runs/r1/cancel token-1",
      "PUT /admin/api/repos/1 token-1",
      "DELETE /admin/api/repos/1 token-1",
      "GET /admin/api/shell null",
    ]);
  });

  it("an expired token (csrf_invalid) gets a new token and one more try", async () => {
    setCsrfToken("expired");
    const s = server((_m, _p, token) => (token === "expired" ? apiError(403, "csrf_invalid") : json({ done: token })));
    await expect(apiRequest("/runs", { method: "POST", body: { x: 1 } }, s.deps)).resolves.toEqual({ done: "token-1" });
    expect(s.log.map((r) => `${r.method} ${r.path} ${r.token}`)).toEqual([
      "POST /admin/api/runs expired",
      "GET /admin/api/session null",
      "POST /admin/api/runs token-1",
    ]);
    // The same body both times.
    const posts = s.fetch.mock.calls.filter(([, init]) => init?.method === "POST");
    expect(posts.map(([, init]) => init?.body)).toEqual(['{"x":1}', '{"x":1}']);
    expect(currentCsrfToken()).toBe("token-1");
  });

  it("never tries a third time", async () => {
    const s = server(() => apiError(403, "csrf_invalid", "Invalid or missing CSRF token"));
    const error = await apiRequest("/runs", { method: "POST" }, s.deps).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 403, code: "csrf_invalid" });
    expect(s.log.filter((r) => r.method === "POST")).toHaveLength(2);
    expect(s.sessions()).toBe(2); // the first token, then one new one
  });

  it.each([
    [403, "origin_rejected"],
    [403, "forbidden"],
    [409, "conflict"],
    [422, "invalid_request"],
    [500, "internal_error"],
    [503, "unavailable"],
  ])("never retries an action that failed with %i %s", async (status, code) => {
    setCsrfToken("token-0");
    const s = server(() => apiError(status, code));
    await expect(apiRequest("/runs", { method: "POST" }, s.deps)).rejects.toMatchObject({ status, code });
    expect(s.log).toHaveLength(1);
  });

  it("never retries a network error", async () => {
    setCsrfToken("token-0");
    const s = server(() => {
      throw new TypeError("Failed to fetch");
    });
    await expect(apiRequest("/runs", { method: "POST" }, s.deps)).rejects.toThrow("Failed to fetch");
    expect(s.log).toHaveLength(1);
  });

  it("actions failing together share one new token", async () => {
    setCsrfToken("expired");
    const s = server((_m, _p, token) => (token === "expired" ? apiError(403, "csrf_invalid") : json({ token })));
    const results = await Promise.all(
      ["/a", "/b", "/c"].map((path) => apiRequest<{ token: string }>(path, { method: "POST" }, s.deps)),
    );
    expect(results.map((r) => r.token)).toEqual(["token-1", "token-1", "token-1"]);
    expect(s.sessions()).toBe(1);
  });

  it("a token another action already replaced is used without asking /session", async () => {
    setCsrfToken("old");
    let firstDone!: () => void;
    const afterFirst = new Promise<void>((resolve) => (firstDone = resolve));
    const s = server(async (_m, path, token) => {
      if (token !== "old") return json({ path, token });
      // The second action's refusal arrives after the first action got its new token.
      if (path === "/admin/api/second") await afterFirst;
      return apiError(403, "csrf_invalid");
    });
    const first = apiRequest("/first", { method: "POST" }, s.deps);
    const second = apiRequest("/second", { method: "POST" }, s.deps);
    await expect(first).resolves.toEqual({ path: "/admin/api/first", token: "token-1" });
    firstDone();
    await expect(second).resolves.toEqual({ path: "/admin/api/second", token: "token-1" });
    expect(s.sessions()).toBe(1);
    expect(s.log.filter((r) => r.path === "/admin/api/second").map((r) => r.token)).toEqual(["old", "token-1"]);
  });

  it("a login proxy redirect while getting a token never reloads the page", async () => {
    const onLoginRedirect = vi.fn(() => true);
    const fetch = vi.fn(async () => ({ type: "opaqueredirect", headers: new Headers(), ok: false, status: 0 }) as Response);
    const error = await apiRequest("/runs", { method: "POST" }, { fetch, onLoginRedirect }).catch((e: unknown) => e);
    expect(error).toMatchObject({ code: "login_redirect" });
    expect((error as Error).message).toMatch(/wasn't saved/);
    expect(onLoginRedirect).not.toHaveBeenCalled();
  });

  it("loadSession keeps the token", async () => {
    const s = server(() => json({}));
    const session = await loadSession(s.deps);
    expect(session.csrf_token).toBe("token-1");
    expect(currentCsrfToken()).toBe("token-1");
  });
});

describe("signed out (401) and refused (403)", () => {
  it("401 login_required signs the tab out softly, forgets the token, and sends no more reads", async () => {
    setCsrfToken("token-0");
    const s = server(() => apiError(401, "login_required", "Admin login required"));
    await expect(apiRequest("/shell", {}, s.deps)).rejects.toMatchObject({ status: 401, code: "login_required" });
    expect(isSignedOut()).toBe(true);
    expect(appBlock()).toBeNull(); // not the full-page message: the page and its data stay
    expect(currentCsrfToken()).toBeNull();
    const before = s.log.length;
    await expect(apiRequest("/shell", {}, s.deps)).rejects.toMatchObject({ status: 401, code: "login_required" });
    await expect(apiRequest("/runs/r1", {}, s.deps)).rejects.toMatchObject({ code: "login_required" });
    expect(s.log.length).toBe(before);
  });

  it("an action's 401 fails with login_required, without blocking the app or a retry", async () => {
    setCsrfToken("token-0");
    const s = server(() => apiError(401, "login_required"));
    const error = await apiRequest("/runs", { method: "POST" }, s.deps).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 401, code: "login_required" });
    expect(s.log).toHaveLength(1);
    expect(appBlock()).toBeNull();
  });

  it("an action's token request (/session) failing with 401 is the action's error, without blocking", async () => {
    const fetch = vi.fn(async () => apiError(401, "login_required"));
    const deps: ApiDeps = { fetch: fetch as unknown as typeof globalThis.fetch, onLoginRedirect: vi.fn(() => true) };
    await expect(apiRequest("/runs", { method: "POST" }, deps)).rejects.toMatchObject({ status: 401, code: "login_required" });
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(appBlock()).toBeNull();
    expect(deps.onLoginRedirect).not.toHaveBeenCalled();
  });

  it("actions still reach the server while signed out, and one that works signs the tab back in", async () => {
    noteSignedOut();
    const s = server(() => json({ ok: true }));
    await expect(apiRequest("/runs", { method: "POST" }, s.deps)).resolves.toEqual({ ok: true });
    expect(s.log.map((r) => `${r.method} ${r.path}`)).toEqual(["GET /admin/api/session", "POST /admin/api/runs"]);
    expect(isSignedOut()).toBe(false);
  });

  it("the probe reaches /session while signed out, and leaves that state when it works", async () => {
    let signedIn = false;
    const s = server(() => json({}));
    const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) =>
      signedIn ? s.fetch(input, init) : apiError(401, "login_required"),
    );
    const deps: ApiDeps = { ...s.deps, fetch: fetch as unknown as typeof globalThis.fetch };
    noteSignedOut();
    await expect(probeSession({ now: 0 }, deps)).resolves.toBe(false);
    expect(isSignedOut()).toBe(true);
    signedIn = true;
    await expect(probeSession({ now: 10_000 }, deps)).resolves.toBe(true);
    expect(isSignedOut()).toBe(false);
    expect(currentCsrfToken()).toBe("token-1");
    expect(fetch.mock.calls.map(([url]) => String(url))).toEqual(["/admin/api/session", "/admin/api/session"]);
  });

  it("probes that come together (focus and visibilitychange) share one request", async () => {
    noteSignedOut();
    const s = server(() => json({}));
    const both = await Promise.all([probeSession({ now: 0 }, s.deps), probeSession({ now: 1 }, s.deps)]);
    expect(both).toEqual([true, true]);
    await probeSession({ now: PROBE_MIN_INTERVAL_MS - 1 }, s.deps); // just after: no request
    expect(s.sessions()).toBe(1);
    noteSignedOut();
    await probeSession({ now: PROBE_MIN_INTERVAL_MS - 1, force: true }, s.deps); // "Try again"
    await probeSession({ now: 3 * PROBE_MIN_INTERVAL_MS }, s.deps);
    expect(s.sessions()).toBe(3);
  });

  it("a probe never reloads the page for a login proxy's redirect", async () => {
    noteSignedOut();
    const onLoginRedirect = vi.fn(() => true);
    const fetch = vi.fn(async () => ({ type: "opaqueredirect", headers: new Headers(), ok: false, status: 0 }) as Response);
    await expect(probeSession({ now: 0 }, { fetch, onLoginRedirect })).resolves.toBe(false);
    expect(onLoginRedirect).not.toHaveBeenCalled();
    expect(isSignedOut()).toBe(true);
  });

  it("403 access_refused blocks the app with the server's message, and only the probe gets through", async () => {
    let refused = true;
    const s = server(() => apiError(403, "access_refused", "Set ACT_CI_ADMIN_PASSWORD"));
    await expect(apiRequest("/shell", {}, s.deps)).rejects.toMatchObject({ status: 403, code: "access_refused" });
    expect(appBlock()).toEqual({ code: "access_refused", message: "Set ACT_CI_ADMIN_PASSWORD" });
    const before = s.log.length;
    await expect(apiRequest("/runs", { method: "POST" }, s.deps)).rejects.toMatchObject({ code: "access_refused" });
    await expect(apiRequest("/shell", {}, s.deps)).rejects.toMatchObject({ code: "access_refused" });
    expect(s.log.length).toBe(before);
    const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) =>
      refused ? apiError(403, "access_refused") : s.fetch(input, init),
    );
    const deps: ApiDeps = { ...s.deps, fetch: fetch as unknown as typeof globalThis.fetch };
    await expect(probeSession({ now: 0 }, deps)).resolves.toBe(false);
    expect(appBlock()?.code).toBe("access_refused");
    refused = false;
    await expect(probeSession({ now: 10_000 }, deps)).resolves.toBe(true);
    expect(appBlock()).toBeNull();
  });

  it("other errors don't sign out or block", async () => {
    for (const [status, code] of [[403, "bearer_rejected"], [404, "not_found"], [401, "other"], [500, "internal_error"]] as const) {
      const s = server(() => apiError(status, code));
      await apiRequest("/shell", {}, s.deps).catch(() => undefined);
    }
    expect(appBlock()).toBeNull();
    expect(isSignedOut()).toBe(false);
  });
});

describe("the build header", () => {
  it("is noted from error answers too, so an old tab loads the new app", async () => {
    resetBuildState("old-build");
    const s = server(() => json({ detail: "Not Found", code: "not_found" }, 404, { "X-Act-CI-Build": "new-build" }));
    await apiRequest("/nope", {}, s.deps).catch(() => undefined);
    expect(buildChanged()).toBe(true);
  });

  it("is noted from a csrf_invalid answer that gets retried", async () => {
    resetBuildState("old-build");
    setCsrfToken("expired");
    const s = server((_m, _p, token) =>
      token === "expired" ? json({ detail: "x", code: "csrf_invalid" }, 403, { "X-Act-CI-Build": "new-build" }) : json({}),
    );
    await apiRequest("/runs", { method: "POST" }, s.deps);
    expect(buildChanged()).toBe(true);
  });
});

describe("typed paths", () => {
  it("fills and encodes a template's placeholders", () => {
    expect(apiPath("/admin/api/shell")).toBe("/shell");
    expect(apiPath("/admin/api/runs/{run_id}/report", { run_id: "run/1 ?#" })).toBe("/runs/run%2F1%20%3F%23/report");
    expect(() => apiPath("/admin/api/runs/{run_id}", { run_id: "" })).toThrow(/run_id/);
  });

  it("types responses from the generated schema", () => {
    // Compile-time checks; the values only keep the linter quiet.
    const shell: ApiOk<"/admin/api/shell"> = { repos: [], counts: { runs: 0, needs_you: 0, needs_you_failed: false, repos: 0, active_tokens: 0, blocked_requests: 0 } };
    // @ts-expect-error: a colour the server never sends
    const bad: ApiOk<"/admin/api/shell">["repos"][number]["color"] = "green";
    expect([shell.repos, bad]).toHaveLength(2);
  });
});
