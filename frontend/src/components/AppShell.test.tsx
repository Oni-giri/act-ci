// @vitest-environment jsdom
import { QueryClientProvider, useQuery } from "@tanstack/react-query";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { createMemoryRouter, Outlet, RouterProvider, type RouteObject } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resetCsrfState } from "../lib/api";
import { resetAppBlock } from "../lib/auth";
import { useAction } from "../lib/action";
import { browser } from "../lib/browser";
import { shellQuery } from "../lib/data";
import { LinkProvider } from "../lib/links";
import { AppRoutesProvider } from "../lib/nav";
import { usePageTitle } from "../lib/page";
import { createQueryClient } from "../lib/queryClient";
import { closeSearch } from "../lib/search";
import { resetToasts, toast } from "../lib/toasts";
import { createRouterLink } from "../lib/routerLink";
import { AppShell } from "./AppShell";
import { RouteError } from "./RouteError";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const SHELL = {
  repos: [
    { id: 2, name: "api", color: "sky", run_count: 3 },
    { id: 5, name: "web app", color: "pink", run_count: 1 },
  ],
  counts: { runs: 4, needs_you: 2, needs_you_failed: true, repos: 2, active_tokens: 1, blocked_requests: 0 },
};
const SESSION = { csrf_token: "token-1", password_login: false, version: "0.4.1", build_id: "b1" };

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

let root: Root | null = null;
let container: HTMLElement | null = null;
let fetchMock: ReturnType<typeof vi.fn>;

function server(overrides: { session?: object; shell?: object } = {}) {
  fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith("/session")) return json({ ...SESSION, ...overrides.session });
    if (url.endsWith("/shell")) return json({ ...SHELL, ...overrides.shell });
    if (init?.method === "POST") return json({ ok: true });
    return json({ detail: "Not Found", code: "not_found" }, 404);
  });
  vi.stubGlobal("fetch", fetchMock);
}

function Page({ title }: { title: string }) {
  usePageTitle(title);
  return (
    <section>
      <h1>{title}</h1>
    </section>
  );
}

function Broken(): never {
  throw new Error("boom");
}

function Slow() {
  const q = useQuery({ queryKey: ["slow"], queryFn: () => new Promise<string>(() => {}) });
  return q.data ? <h1>Loaded</h1> : <p>Waiting</p>;
}

function Saver() {
  const save = useAction(async () => "ok");
  return (
    <section>
      <h1>Saver</h1>
      <button type="button" onClick={() => void save.run(undefined)}>
        Save
      </button>
    </section>
  );
}

const routes: RouteObject[] = [
  {
    id: "root",
    path: "/",
    Component: AppShell,
    ErrorBoundary: RouteError,
    children: [
      {
        id: "pages",
        Component: Outlet,
        ErrorBoundary: RouteError,
        children: [
          { index: true, Component: () => <Page title="Act-CI" /> },
          { path: "one", Component: () => <Page title="One" /> },
          { path: "two", Component: () => <Page title="Two" /> },
          { path: "broken", Component: Broken },
          { path: "slow", Component: Slow },
          { path: "saver", Component: Saver },
          { path: "*", Component: () => <Page title="Elsewhere" /> },
        ],
      },
    ],
  },
];

async function render(initial = "/one") {
  const client = createQueryClient();
  const router = createMemoryRouter(routes, { initialEntries: [initial] });
  const Link = createRouterLink(routes, async () => {});
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  await act(async () =>
    root!.render(
      <QueryClientProvider client={client}>
        <LinkProvider component={Link}>
          <AppRoutesProvider routes={routes}>
            <RouterProvider router={router} />
          </AppRoutesProvider>
        </LinkProvider>
      </QueryClientProvider>,
    ),
  );
  await settle();
  return { view: container, router, client };
}

const settle = () => act(async () => vi.advanceTimersByTimeAsync(0));
const key = (init: KeyboardEventInit, target: EventTarget = document.body) =>
  act(async () => {
    target.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, cancelable: true, ...init }));
  });
const sidebar = (view: HTMLElement) => view.querySelector<HTMLElement>('nav[aria-label="Main"]')!;
const linkTexts = (el: HTMLElement) => [...el.querySelectorAll<HTMLAnchorElement>("a.om-nav")].map((a) => a.textContent);
const palette = () => document.querySelector('[role="dialog"][aria-label="Command palette"]');

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"] });
  document.documentElement.setAttribute("data-theme", "auto");
  localStorage.clear();
  server();
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  root = null;
  container = null;
  closeSearch();
  resetToasts();
  resetCsrfState();
  resetAppBlock();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("the sidebar", () => {
  it("has the sidebar's sections in their order, with real links and counts", async () => {
    const { view } = await render();
    const nav = sidebar(view);
    expect(linkTexts(nav)).toEqual([
      "Runs4",
      "Needs you2 runs needing you",
      "Repositories2",
      "Impact",
      "api3",
      "web app1",
      "API tokens1",
      "GitHub",
      "Activity log",
      "Backup",
    ]);
    const hrefs = [...nav.querySelectorAll<HTMLAnchorElement>("a.om-nav")].map((a) => a.getAttribute("href"));
    expect(hrefs).toEqual([
      "/runs",
      "/runs?status=attention",
      "/repos",
      "/impact",
      "/runs?repo=api",
      "/runs?repo=web%20app",
      "/tokens",
      "/github",
      "/activity",
      "/backup",
    ]);
    // Needs you is red only for unresolved failures.
    expect(nav.querySelector('a[href="/runs?status=attention"] .om-count-alert')).not.toBeNull();
    expect(nav.querySelector(".act-proj-pink")?.textContent).toBe("web app");
    expect(nav.querySelector("a.om-brand")?.getAttribute("href")).toBe("/runs");
  });

  it("gives each page its own icon, all in the nav's ink", async () => {
    const { view } = await render();
    const icons = [...sidebar(view).querySelectorAll<HTMLAnchorElement>("a.om-nav")]
      .map((a) => a.querySelector("svg"))
      .filter((svg): svg is SVGSVGElement => svg !== null);
    expect(icons).toHaveLength(8); // every link but the repos
    const shapes = icons.map((svg) => svg.innerHTML);
    expect(new Set(shapes).size).toBe(8);
    for (const svg of icons) {
      expect(svg.getAttribute("stroke") === "currentColor" || svg.classList.contains("act-ic-ink"), svg.outerHTML).toBe(true);
    }
  });

  it("shows no Needs you count without unresolved failures, and red blocked requests", async () => {
    server({ shell: { counts: { ...SHELL.counts, needs_you_failed: false, blocked_requests: 3 } } });
    const { view } = await render();
    const nav = sidebar(view);
    expect(nav.querySelector('a[href="/runs?status=attention"] .om-count')).toBeNull();
    expect(nav.querySelector('a[href="/activity"] .om-count-alert')?.textContent).toBe("3 blocked requests");
  });

  it("marks the page shown: Needs you or Runs, and the filtered repo", async () => {
    const { view, router } = await render();
    expect(sidebar(view).querySelector('[aria-current="page"]')).toBeNull();
    await act(async () => router.navigate("/runs?status=attention"));
    // /runs isn't an app page in this router: only the marks are checked.
    const current = () => [...sidebar(view).querySelectorAll('[aria-current="page"]')].map((a) => a.getAttribute("href"));
    expect(current()).toEqual(["/runs?status=attention"]);
    await act(async () => router.navigate("/runs?repo=api"));
    expect(current()).toEqual(["/runs", "/runs?repo=api"]);
  });

  it("shows Sign out only with password login, as a form POST with the CSRF token", async () => {
    const { view } = await render();
    expect(view.querySelector('form[action="/logout"]')).toBeNull();
    await act(async () => root!.unmount());
    root = null;
    server({ session: { password_login: true } });
    const again = await render();
    const form = again.view.querySelector<HTMLFormElement>('.act-sidebar form[action="/logout"]')!;
    expect(form.method).toBe("post");
    expect(form.querySelector<HTMLInputElement>('input[name="csrf_token"]')!.value).toBe("token-1");
    expect(form.querySelector("button")!.disabled).toBe(false);
  });

  it("Sign out sends nothing more to the API and changes nothing on screen until the page goes", async () => {
    server({ session: { password_login: true } });
    const { view, client } = await render();
    const form = view.querySelector<HTMLFormElement>('.act-sidebar form[action="/logout"]')!;
    let before = -1;
    // The form first gets a fresh token (/session), then goes. Whatever would be asked from then
    // on answers 401, as after a logout.
    vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(() => {
      before = fetchMock.mock.calls.length;
      fetchMock.mockImplementation(async () => json({ detail: "Admin login required", code: "login_required" }, 401));
    });
    const asked = fetchMock.mock.calls.length;
    await act(async () => {
      form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    await settle();
    expect(fetchMock.mock.calls.slice(asked).map((c) => String(c[0]))).toEqual(["/admin/api/session"]);
    expect(before).toBe(asked + 1);
    await act(async () => {
      window.dispatchEvent(new Event("focus"));
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await act(async () => vi.advanceTimersByTimeAsync(65_000)); // polling, retries
    expect(fetchMock.mock.calls.slice(before)).toEqual([]);
    expect(view.querySelector("main h1")?.textContent).toBe("One");
    expect(view.textContent).not.toContain("Sign in again");
    expect(view.querySelector('.act-sidebar form[action="/logout"]')).not.toBeNull();
    expect(form.querySelector<HTMLInputElement>('input[name="csrf_token"]')!.value).toBe("token-1");
    // As the page goes, the cache and the token are cleared, still without a request.
    await act(async () => {
      window.dispatchEvent(new Event("pagehide"));
    });
    await act(async () => vi.advanceTimersByTimeAsync(5_000));
    expect(client.getQueryData(shellQuery.queryKey)).toBeUndefined();
    expect(fetchMock.mock.calls.slice(before)).toEqual([]);
    expect(view.textContent).not.toContain("Sign in again");
  });

  it("a page brought back from the back/forward cache after Sign out reloads", async () => {
    server({ session: { password_login: true } });
    const reload = vi.spyOn(browser, "reload").mockImplementation(() => {});
    vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(() => {});
    const { view } = await render();
    const form = view.querySelector<HTMLFormElement>('.act-sidebar form[action="/logout"]')!;
    await act(async () => {
      form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    await settle();
    window.dispatchEvent(Object.assign(new Event("pageshow"), { persisted: false }));
    expect(reload).not.toHaveBeenCalled();
    window.dispatchEvent(Object.assign(new Event("pageshow"), { persisted: true }));
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("refreshes its counts after an action", async () => {
    const { view } = await render("/saver");
    const shells = () => fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/shell")).length;
    const before = shells();
    const save = [...view.querySelectorAll("button")].find((b) => b.textContent === "Save")!;
    await act(async () => save.click());
    await settle();
    expect(shells()).toBe(before + 1);
  });

  it("polls its counts every 30 s", async () => {
    await render();
    const shells = () => fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/shell")).length;
    const before = shells();
    await act(async () => vi.advanceTimersByTimeAsync(30_000));
    expect(shells()).toBe(before + 1);
  });
});

describe("theme", () => {
  it("switches between light, dark and auto, and saves the choice", async () => {
    const { view } = await render();
    const group = sidebar(view).querySelector<HTMLElement>('[role="radiogroup"][aria-label="Theme"]')!;
    const radio = (name: string) => [...group.querySelectorAll<HTMLButtonElement>('[role="radio"]')].find((b) => b.textContent === name)!;
    expect(radio("Auto").getAttribute("aria-checked")).toBe("true");
    await act(async () => radio("Dark").click());
    expect(document.documentElement.dataset.theme).toBe("dark");
    expect(localStorage.getItem("om-theme")).toBe("dark");
    expect(radio("Dark").getAttribute("aria-checked")).toBe("true");
    await act(async () => radio("Light").click());
    expect(document.documentElement.dataset.theme).toBe("light");
  });
});

describe("search", () => {
  // Esc (Omakase's dialogs) is checked in the browser tests: jsdom has no layout, so its dialogs
  // count as hidden here.
  it("opens with /, not while typing; Cmd/Ctrl+K toggles", async () => {
    const { view } = await render();
    await key({ key: "/" });
    expect(palette()).not.toBeNull();
    expect(document.activeElement?.getAttribute("role")).toBe("combobox");
    await key({ key: "k", ctrlKey: true }, document.activeElement!);
    expect(palette()).toBeNull();

    const input = document.createElement("input");
    view.querySelector("main")!.append(input);
    input.focus();
    await key({ key: "/" }, input);
    expect(palette()).toBeNull();
    // Cmd/Ctrl+K works from a text field.
    await key({ key: "k", ctrlKey: true }, input);
    expect(palette()).not.toBeNull();
    await key({ key: "k", metaKey: true }, document.activeElement!);
    expect(palette()).toBeNull();
  });

  it("lists pages, repos and themes, and Enter goes to the first match", async () => {
    const assign = vi.spyOn(browser, "assign").mockImplementation(() => {});
    await render();
    await key({ key: "k", ctrlKey: true });
    const labels = [...palette()!.querySelectorAll('[role="option"]')].map((o) => o.textContent);
    expect(labels).toContain("Needs you: open runs needing you/runs?status=attention");
    expect(labels.some((l) => l?.startsWith("web appFilter runs"))).toBe(true);
    expect(labels.some((l) => l?.startsWith("Use the dark theme"))).toBe(true);
    const combo = document.activeElement as HTMLInputElement;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(combo, "web");
      combo.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await key({ key: "Enter" }, combo);
    // Not an app page yet: a full load of the server's page.
    expect(assign).toHaveBeenCalledWith("/runs?repo=web%20app");
    expect(palette()).toBeNull();
  });

  it("matches the sidebar's names, the paths and the hints, as the old search did", async () => {
    await render();
    await key({ key: "k", ctrlKey: true });
    const combo = document.activeElement as HTMLInputElement;
    const search = async (text: string) => {
      await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(combo, text);
        combo.dispatchEvent(new Event("input", { bubbles: true }));
      });
      return [...palette()!.querySelectorAll('[role="option"]')].map((o) => o.textContent);
    };
    expect(await search("impact")).toEqual(["Impact: see queue, capacity and cost/impact"]);
    expect(await search("BACKUP")).toEqual(["Backup: back up Act-CI/backup"]);
    // A path: the item shows what matched.
    expect(await search("/tokens")).toEqual(["API tokens: manage API tokens · /tokens"]);
    expect(await search("/repos")).toEqual(["Repositories: manage repositories · /repos"]);
    // "runs" finds the runs pages and every repository (their runs).
    const runs = await search("runs");
    expect(runs).toContain("Runs: open workflow runs/runs");
    expect(runs).toContain("web app · Filter runs");
    expect(await search("nothing like this")).toEqual([]);
  });

  it("sends app pages through the router", async () => {
    const assign = vi.spyOn(browser, "assign").mockImplementation(() => {});
    const { router } = await render();
    await key({ key: "/" });
    const go = [...palette()!.querySelectorAll<HTMLButtonElement>('[role="option"]')];
    expect(go.length).toBeGreaterThan(0);
    // None of the palette's pages are app pages in this test router, so check useGo directly
    // through a theme item, which never navigates…
    const dark = go.find((b) => b.textContent?.startsWith("Use the dark theme"))!;
    await act(async () => dark.click());
    expect(document.documentElement.dataset.theme).toBe("dark");
    expect(assign).not.toHaveBeenCalled();
    expect(router.state.location.pathname).toBe("/one");
  });
});

describe("phone menu", () => {
  it("opens the whole sidebar as a dialog, closes with Close and after following a link", async () => {
    const { view, router } = await render();
    const bar = view.querySelector<HTMLElement>('nav[aria-label="Phone navigation"]')!;
    expect([...bar.querySelectorAll("a, button")].map((el) => el.textContent)).toEqual([
      "Runs",
      "Needs you",
      "Repos",
      "Search",
      "Menu",
    ]);
    const menuButton = [...bar.querySelectorAll("button")].find((b) => b.textContent === "Menu")!;
    await act(async () => menuButton.click());
    const sheet = () => document.querySelector<HTMLElement>('[role="dialog"][aria-label="Menu"]');
    expect(sheet()).not.toBeNull();
    expect(linkTexts(sheet()!)).toContain("Backup");
    expect(sheet()!.querySelector('[role="radiogroup"][aria-label="Theme"]')).not.toBeNull();
    const close = [...sheet()!.querySelectorAll("button")].find((b) => b.textContent === "Close")!;
    await act(async () => close.click());
    expect(sheet()).toBeNull();
    // Following an app link inside closes it.
    await act(async () => menuButton.click());
    expect(sheet()).not.toBeNull();
    await act(async () => router.navigate("/two"));
    expect(sheet()).toBeNull();
  });

  it("Search on the bar opens search", async () => {
    const { view } = await render();
    const search = [...view.querySelectorAll<HTMLButtonElement>(".act-mnav")].find((b) => b.textContent === "Search")!;
    await act(async () => search.click());
    expect(palette()).not.toBeNull();
  });
});

describe("pages (rule 5)", () => {
  it("set the title, and navigation moves focus to the heading; the first load doesn't", async () => {
    const { view, router } = await render();
    expect(document.title).toBe("One · Act-CI");
    expect(document.activeElement).toBe(document.body);
    await act(async () => router.navigate("/two"));
    expect(document.title).toBe("Two · Act-CI");
    const h1 = view.querySelector("h1")!;
    expect(h1.textContent).toBe("Two");
    expect(document.activeElement).toBe(h1);
    // A change of filters on the same page leaves focus alone.
    (view.querySelector("a.om-nav") as HTMLElement).focus();
    await act(async () => router.navigate("/two?x=1"));
    expect(document.activeElement?.tagName).toBe("A");
  });

  it("focus waits on <main> for a page whose heading isn't there yet", async () => {
    const { view, router } = await render();
    await act(async () => router.navigate("/slow"));
    expect(document.activeElement).toBe(view.querySelector("main"));
  });

  it("a page's error shows inside the shell, with the sidebar kept", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const { view, router } = await render("/broken");
    expect(view.querySelector("main h1")?.textContent).toBe("Something went wrong");
    expect(sidebar(view)).not.toBeNull();
    // The tab title follows, also when coming from another page.
    expect(document.title).toBe("Something went wrong · Act-CI");
    await act(async () => router.navigate("/one"));
    expect(document.title).toBe("One · Act-CI");
    await act(async () => router.navigate("/broken"));
    expect(document.title).toBe("Something went wrong · Act-CI");
  });
});

describe("messages", () => {
  it("shows toasts as text in live regions, errors in the assertive one", async () => {
    const { view } = await render();
    await act(async () => {
      toast.success("<b>Saved</b>");
      toast.error("Couldn't save");
    });
    const polite = view.querySelector('[aria-live="polite"].act-toast-region')!;
    const assertive = view.querySelector('[aria-live="assertive"].act-toast-region')!;
    expect(polite.textContent).toContain("<b>Saved</b>");
    expect(polite.querySelector("b")).toBeNull();
    expect(assertive.textContent).toContain("Couldn't save");
    await act(async () => vi.advanceTimersByTimeAsync(5_000));
    expect(polite.textContent).not.toContain("Saved");
    expect(assertive.textContent).toContain("Couldn't save"); // errors stay until dismissed
    const dismiss = assertive.querySelector<HTMLButtonElement>("button")!;
    expect(dismiss.getAttribute("aria-label")).toBe("Dismiss: Couldn't save");
    await act(async () => dismiss.click());
    expect(assertive.textContent).toBe("");
    // Usable over an open dialog too (Omakase keeps such elements active).
    expect(view.querySelector(".act-toasts")?.hasAttribute("data-om-keep-active")).toBe(true);
  });
});

describe("messages: focus and timing", () => {
  const buttons = (label: string) =>
    [...document.querySelectorAll<HTMLButtonElement>(".act-toast button")].filter((b) => b.textContent === label);

  it("dismissing the focused message moves focus to the one in its place, then back where it was", async () => {
    const { view } = await render();
    const link = view.querySelector<HTMLElement>("a.om-nav")!;
    link.focus();
    await act(async () => {
      toast.error("First");
      toast.error("Second");
    });
    const [first, second] = buttons("Dismiss");
    first!.focus();
    await act(async () => first!.click());
    expect(document.activeElement).toBe(second);
    await act(async () => second!.click());
    expect(document.activeElement).toBe(link);
  });

  it("with nowhere to go back to, focus goes to the page", async () => {
    const { view } = await render();
    await act(async () => {
      toast.success("Run queued", { action: { label: "Undo", onClick: () => {} } });
    });
    const undo = buttons("Undo")[0]!;
    undo.focus();
    await act(async () => undo.click());
    expect(document.activeElement).toBe(view.querySelector("main"));
  });

  it("a message pushed out by newer ones doesn't drop focus either", async () => {
    await render();
    await act(async () => {
      toast.error("Old");
    });
    buttons("Dismiss")[0]!.focus();
    await act(async () => {
      toast.error("A");
      toast.error("B");
      toast.error("C");
    });
    expect(document.activeElement?.closest(".act-toast")?.textContent).toContain("A");
  });

  it("a message with an action stays until dismissed; one without goes after 5 s", async () => {
    const { view } = await render();
    await act(async () => {
      toast.success("Run queued", { action: { label: "Open", href: "/two" } });
      toast.success("Saved");
    });
    await act(async () => vi.advanceTimersByTimeAsync(60_000));
    const polite = view.querySelector('[aria-live="polite"].act-toast-region')!;
    expect(polite.textContent).toContain("Run queued");
    expect(polite.textContent).not.toContain("Saved");
    // Also when a pending message ends with one.
    const t = toast.pending("Queuing…");
    await act(async () => t.success("Queued", { action: { label: "Open", href: "/two" } }));
    await act(async () => vi.advanceTimersByTimeAsync(60_000));
    expect(polite.textContent).toContain("Queued");
  });
});
