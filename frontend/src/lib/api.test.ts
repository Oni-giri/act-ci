import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError, apiRequest, type ApiDeps } from "./api";
import { buildChanged, resetBuildState } from "./build";

function deps(response: Response | (() => Response)): ApiDeps & { fetch: ReturnType<typeof vi.fn> } {
  return {
    fetch: vi.fn(async () => (typeof response === "function" ? response() : response)),
    onLoginRedirect: vi.fn(),
  };
}

const json = (body: unknown, init: ResponseInit = {}) =>
  new Response(JSON.stringify(body), { headers: { "Content-Type": "application/json", ...init.headers }, status: init.status ?? 200 });

afterEach(() => resetBuildState(null));

describe("apiRequest", () => {
  it("sends same-origin requests that never follow redirects", async () => {
    const d = deps(json({ ok: true }));
    await expect(apiRequest("/session", {}, d)).resolves.toEqual({ ok: true });
    const [url, init] = d.fetch.mock.calls[0]!;
    expect(url).toBe("/admin/api/session");
    expect(init).toMatchObject({ method: "GET", credentials: "same-origin", redirect: "manual", cache: "no-store" });
  });

  it("sends JSON bodies", async () => {
    const d = deps(new Response(null, { status: 204 }));
    await expect(apiRequest("/runs", { method: "POST", body: { repo: "a" } }, d)).resolves.toBeUndefined();
    const init = d.fetch.mock.calls[0]![1] as RequestInit;
    expect(init.body).toBe('{"repo":"a"}');
    expect((init.headers as Record<string, string>)["Content-Type"]).toBe("application/json");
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

  it("reloads the page when a login proxy redirects", async () => {
    const redirect = { type: "opaqueredirect", headers: new Headers(), ok: false, status: 0 } as Response;
    const d = deps(redirect);
    await expect(apiRequest("/shell", {}, d)).rejects.toMatchObject({ code: "login_redirect" });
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
