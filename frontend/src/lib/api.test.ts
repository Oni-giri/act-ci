import { afterEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  apiRequest,
  LOGIN_RELOAD_INTERVAL_MS,
  LOGIN_RELOAD_KEY,
  NOT_JSON,
  reloadForLoginRedirect,
  resetCsrfState,
  setCsrfToken,
  type ApiDeps,
} from "./api";
import { resetAppBlock } from "./auth";
import { browser } from "./browser";
import { buildChanged, resetBuildState } from "./build";
import { isLoginRedirect } from "./data";
import { createQueryClient } from "./queryClient";

function memoryStorage() {
  const values = new Map<string, string>();
  return {
    values,
    getItem: (k: string) => values.get(k) ?? null,
    setItem: (k: string, v: string) => void values.set(k, v),
  };
}

const opaqueRedirect = () => ({ type: "opaqueredirect", headers: new Headers(), ok: false, status: 0 }) as Response;

function deps(response: Response | (() => Response)): ApiDeps & { fetch: ReturnType<typeof vi.fn> } {
  return {
    fetch: vi.fn(async () => (typeof response === "function" ? response() : response)),
    onLoginRedirect: vi.fn(),
  };
}

const json = (body: unknown, init: ResponseInit = {}) =>
  new Response(JSON.stringify(body), { headers: { "Content-Type": "application/json", ...init.headers }, status: init.status ?? 200 });

afterEach(() => {
  resetBuildState(null);
  resetCsrfState();
  resetAppBlock();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("apiRequest", () => {
  it("sends same-origin requests that never follow redirects", async () => {
    const d = deps(json({ ok: true }));
    await expect(apiRequest("/session", {}, d)).resolves.toEqual({ ok: true });
    const [url, init] = d.fetch.mock.calls[0]!;
    expect(url).toBe("/admin/api/session");
    expect(init).toMatchObject({ method: "GET", credentials: "same-origin", redirect: "manual", cache: "no-store" });
  });

  it("sends JSON bodies", async () => {
    setCsrfToken("token-1");
    const d = deps(new Response(null, { status: 204 }));
    await expect(apiRequest("/runs", { method: "POST", body: { repo: "a" } }, d)).resolves.toBeUndefined();
    const init = d.fetch.mock.calls[0]![1] as RequestInit;
    expect(init.body).toBe('{"repo":"a"}');
    expect((init.headers as Record<string, string>)["Content-Type"]).toBe("application/json");
    expect((init.headers as Record<string, string>)["X-CSRF-Token"]).toBe("token-1");
  });

  it("turns error bodies into ApiError with the server's code", async () => {
    const d = deps(json({ detail: "Admin login required", code: "login_required" }, { status: 401 }));
    const error = await apiRequest("/shell", {}, d).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 401, code: "login_required", message: "Admin login required" });
  });

  it("keeps a generic message when the error isn't JSON", async () => {
    const d = deps(new Response("<html>", { status: 502 }));
    await expect(apiRequest("/shell", {}, d)).rejects.toMatchObject({ status: 502, code: null });
  });

  it("turns a 200 that isn't JSON (a proxy's web page) into a plain-words ApiError", async () => {
    const d = deps(new Response("<html><body>Proxy Login</body></html>", { status: 200, headers: { "Content-Type": "text/html" } }));
    const error = await apiRequest("/tokens", {}, d).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 200, code: NOT_JSON });
    expect((error as Error).message).not.toMatch(/JSON|Unexpected token|SyntaxError/);
    expect((error as Error).message).toMatch(/web page/);
  });

  it("the same for WebKit's parse error (a DOMException), but a broken connection stays a network error", async () => {
    const webkit = new Response("<html>", { status: 200, headers: { "Content-Type": "text/html" } });
    vi.spyOn(webkit, "json").mockRejectedValue(new DOMException("The string did not match the expected pattern.", "SyntaxError"));
    await expect(apiRequest("/tokens", {}, deps(webkit))).rejects.toMatchObject({ code: NOT_JSON });
    const broken = new Response("{", { status: 200, headers: { "Content-Type": "application/json" } });
    vi.spyOn(broken, "json").mockRejectedValue(new TypeError("Load failed"));
    await expect(apiRequest("/tokens", {}, deps(broken))).rejects.toBeInstanceOf(TypeError);
  });

  it("says plainly when a 200 answer is cut off or unreadable", async () => {
    const d = deps(new Response('{"runs": [', { status: 200, headers: { "Content-Type": "application/json" } }));
    const error = await apiRequest("/runs", {}, d).catch((e: unknown) => e);
    expect(error).toMatchObject({ status: 200, code: NOT_JSON });
    expect((error as Error).message).not.toMatch(/JSON|Unexpected|SyntaxError/);
  });

  it("reloads the page when a login proxy redirects", async () => {
    const d = deps(opaqueRedirect());
    await expect(apiRequest("/shell", {}, d)).rejects.toMatchObject({ status: 0, code: "login_redirect" });
    expect(d.onLoginRedirect).toHaveBeenCalledOnce();
  });

  it("notices a new server build", async () => {
    resetBuildState("aaa");
    await apiRequest("/shell", {}, deps(json({}, { headers: { "X-Act-CI-Build": "aaa" } })));
    expect(buildChanged()).toBe(false);
    await apiRequest("/shell", {}, deps(json({}, { headers: { "X-Act-CI-Build": "bbb" } })));
    expect(buildChanged()).toBe(true);
  });

  it("refuses paths that could leave /admin/api", async () => {
    for (const path of ["runs", "//evil.example/x"]) {
      await expect(apiRequest(path, {}, deps(json({})))).rejects.toThrow();
    }
  });
});

describe("login redirects never loop", () => {
  it("reloads at most once every 30 seconds per tab", () => {
    const storage = memoryStorage();
    const reload = vi.fn();
    const t0 = 1_800_000_000_000;
    expect(reloadForLoginRedirect(storage, reload, t0)).toBe(true);
    expect(storage.values.get(LOGIN_RELOAD_KEY)).toBe(String(t0));
    expect(reloadForLoginRedirect(storage, reload, t0 + 1)).toBe(false);
    expect(reloadForLoginRedirect(storage, reload, t0 + LOGIN_RELOAD_INTERVAL_MS - 1)).toBe(false);
    expect(reload).toHaveBeenCalledTimes(1);
    expect(reloadForLoginRedirect(storage, reload, t0 + LOGIN_RELOAD_INTERVAL_MS)).toBe(true);
    expect(reload).toHaveBeenCalledTimes(2);
  });

  it("isn't fooled by a clock set back, and can't loop then either", () => {
    const storage = memoryStorage();
    const reload = vi.fn();
    const t0 = 1_800_000_000_000;
    expect(reloadForLoginRedirect(storage, reload, t0)).toBe(true);
    expect(reloadForLoginRedirect(storage, reload, t0 - 1000)).toBe(false);
    expect(reloadForLoginRedirect(storage, reload, t0 - 3_600_000)).toBe(true);
    expect(reloadForLoginRedirect(storage, reload, t0 - 3_600_000 + 5)).toBe(false);
    expect(reload).toHaveBeenCalledTimes(2);
  });

  it("never reloads without storage, because it couldn't stop a loop", () => {
    const reload = vi.fn();
    expect(reloadForLoginRedirect(null, reload)).toBe(false);
    const denied = { getItem: () => { throw new Error("denied"); }, setItem: () => undefined };
    expect(reloadForLoginRedirect(denied, reload)).toBe(false);
    const full = { getItem: () => null, setItem: () => { throw new Error("QuotaExceededError"); } };
    expect(reloadForLoginRedirect(full, reload)).toBe(false);
    expect(reload).not.toHaveBeenCalled();
  });

  it("in the browser: a redirect on every request reloads once, then only reports the error", async () => {
    const storage = memoryStorage();
    vi.spyOn(browser, "sessionStorage").mockReturnValue(storage as unknown as Storage);
    const reload = vi.spyOn(browser, "reload").mockImplementation(() => undefined);
    vi.stubGlobal("fetch", vi.fn(async () => opaqueRedirect()));
    vi.useFakeTimers({ now: 1_800_000_000_000 });

    const errors: unknown[] = [];
    for (let i = 0; i < 5; i++) errors.push(await apiRequest("/shell").catch((e: unknown) => e));
    expect(reload).toHaveBeenCalledTimes(1);
    for (const error of errors) {
      expect(error).toBeInstanceOf(ApiError);
      expect(error).toMatchObject({ status: 0, code: "login_redirect" });
      expect(isLoginRedirect(error)).toBe(true);
    }
    expect((errors[0] as Error).message).toMatch(/Reloading/);
    expect((errors[1] as Error).message).toMatch(/Reload the page to sign in again/);

    vi.advanceTimersByTime(LOGIN_RELOAD_INTERVAL_MS);
    await apiRequest("/shell").catch(() => undefined);
    expect(reload).toHaveBeenCalledTimes(2);
  });

  it("in the browser: without sessionStorage it never reloads", async () => {
    vi.spyOn(browser, "sessionStorage").mockReturnValue(null);
    const reload = vi.spyOn(browser, "reload").mockImplementation(() => undefined);
    vi.stubGlobal("fetch", vi.fn(async () => opaqueRedirect()));
    for (let i = 0; i < 3; i++) {
      await expect(apiRequest("/shell")).rejects.toMatchObject({ code: "login_redirect" });
    }
    expect(reload).not.toHaveBeenCalled();
  });

  it("queries throw it to the full-page error, and nothing else", () => {
    const options = createQueryClient().getDefaultOptions();
    const decide = options.queries?.throwOnError as (error: unknown, query?: unknown) => boolean;
    expect(typeof decide).toBe("function");
    expect(decide(new ApiError(0, "x", "login_redirect"), undefined)).toBe(true);
    expect(decide(new ApiError(401, "x", "login_required"), undefined)).toBe(false);
    expect(decide(new ApiError(0, "Network error"), undefined)).toBe(false);
    expect(decide(new Error("boom"), undefined)).toBe(false);
  });

  it("actions never replace the page: their errors stay with the form", () => {
    const options = createQueryClient().getDefaultOptions();
    expect(options.mutations?.throwOnError ?? false).toBe(false);
  });

  it("an action never reloads by itself, so what the user typed isn't lost", async () => {
    const storage = memoryStorage();
    vi.spyOn(browser, "sessionStorage").mockReturnValue(storage as unknown as Storage);
    const reload = vi.spyOn(browser, "reload").mockImplementation(() => undefined);
    vi.stubGlobal("fetch", vi.fn(async () => opaqueRedirect()));
    for (const method of ["POST", "PUT", "DELETE"] as const) {
      const error = await apiRequest("/runs", { method, body: { a: 1 } }).catch((e: unknown) => e);
      expect(error).toMatchObject({ status: 0, code: "login_redirect" });
      expect((error as Error).message).toMatch(/wasn't saved/);
    }
    expect(reload).not.toHaveBeenCalled();
    expect(storage.values.size).toBe(0);
    // A GET in the same tab still reloads (once).
    await apiRequest("/shell").catch(() => undefined);
    expect(reload).toHaveBeenCalledOnce();
  });
});
