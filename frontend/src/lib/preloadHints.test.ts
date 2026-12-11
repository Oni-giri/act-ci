// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { apiRequest, endFirstLoad, resetCsrfState, type ApiDeps } from "./api";
import { blockApp, ACCESS_REFUSED, resetAppBlock } from "./auth";
import { claimPreloadHints } from "./earlyReads";

const json = (body: unknown) => new Response(JSON.stringify(body), { headers: { "Content-Type": "application/json" } });

function deps(): ApiDeps & { fetch: ReturnType<typeof vi.fn> } {
  return { fetch: vi.fn(async () => json({ ok: true })), onLoginRedirect: vi.fn(() => false) };
}

function hintDocument(hrefs: string[]): Document {
  const doc = document.implementation.createHTMLDocument("x");
  for (const href of hrefs) {
    const link = doc.createElement("link");
    link.setAttribute("rel", "preload");
    link.setAttribute("as", "fetch");
    link.setAttribute("crossorigin", "");
    link.setAttribute("href", href);
    doc.head.append(link);
  }
  // Not a read: other preloads are left alone.
  const css = doc.createElement("link");
  css.setAttribute("rel", "preload");
  css.setAttribute("as", "style");
  css.setAttribute("href", "/ui-assets/app/assets/x.css");
  doc.head.append(css);
  return doc;
}

afterEach(() => {
  claimPreloadHints(hintDocument([]));
  resetCsrfState();
  resetAppBlock();
});

describe("Chromium's preloaded reads (index.html's <link rel=preload as=fetch>)", () => {
  it("are used up when the first load ends, so a later request never gets their old answer", async () => {
    claimPreloadHints(hintDocument(["/admin/api/runs/run_1", "/admin/api/runs/run_1/report", "/admin/api/runs/run_1/actions"]));
    const d = deps();
    await apiRequest("/runs/run_1", {}, d);
    expect(d.fetch).toHaveBeenCalledTimes(1);
    // The first load stopped at an error, so the report and actions were never asked for.
    endFirstLoad(d);
    expect(d.fetch).toHaveBeenCalledTimes(3);
    const used = d.fetch.mock.calls.slice(1).map(([url]) => url);
    expect(used).toEqual(["/admin/api/runs/run_1/report", "/admin/api/runs/run_1/actions"]);
    // Exactly the app's own request, so the browser hands it the preload (and nothing else).
    const appInit = d.fetch.mock.calls[0]![1] as RequestInit;
    for (const [, init] of d.fetch.mock.calls.slice(1)) expect(init).toEqual({ ...appInit, signal: undefined });
    // Once only.
    endFirstLoad(d);
    expect(d.fetch).toHaveBeenCalledTimes(3);
  });

  it("are used up even while access is refused, which stops every other request", async () => {
    claimPreloadHints(hintDocument(["/admin/api/session"]));
    blockApp({ code: ACCESS_REFUSED, message: "Refused" }, 1);
    const d = deps();
    endFirstLoad(d);
    expect(d.fetch).toHaveBeenCalledTimes(1);
  });

  it("count as used when the app asks for one, query string included", async () => {
    claimPreloadHints(hintDocument(["/admin/api/runs?repo=a%2Db"]));
    const d = deps();
    await apiRequest("/runs?repo=a%2Db", {}, d);
    endFirstLoad(d);
    expect(d.fetch).toHaveBeenCalledTimes(1);
  });

  it("a failed read to use up is ignored", async () => {
    claimPreloadHints(hintDocument(["/admin/api/shell"]));
    const d = deps();
    d.fetch.mockRejectedValue(new TypeError("Failed to fetch"));
    expect(() => endFirstLoad(d)).not.toThrow();
    await Promise.resolve();
  });
});
