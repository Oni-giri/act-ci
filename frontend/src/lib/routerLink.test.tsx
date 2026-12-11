// @vitest-environment jsdom
import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { createMemoryRouter, Outlet, RouterProvider, useLocation, type RouteObject } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { browser } from "./browser";
import { resetBuildState } from "./build";
import { AppLink, LinkProvider } from "./links";
import { createRouterLink } from "./routerLink";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function Where() {
  return <output>{useLocation().pathname}</output>;
}

const appRoutes: RouteObject[] = [
  {
    path: "/",
    Component: () => (
      <>
        <Outlet />
        <Where />
      </>
    ),
    children: [
      { index: true, Component: () => <p>home</p> },
      { path: "runs/:runId", Component: () => <p>run</p> },
      { path: "*", Component: () => <p>not found</p> },
    ],
  },
];

let root: Root | null = null;
let container: HTMLElement | null = null;
let prefetch: ReturnType<typeof vi.fn<(href: string) => Promise<void>>>;
let assign: ReturnType<typeof vi.fn<(href: string) => void>>;

/** Renders links inside the app's router, with RouterLink as the link component. */
async function renderLinks(links: ReactNode) {
  const RouterLink = createRouterLink(appRoutes, prefetch);
  const router = createMemoryRouter([
    {
      path: "/",
      Component: () => (
        <LinkProvider component={RouterLink}>
          {links}
          <Outlet />
        </LinkProvider>
      ),
      children: appRoutes[0]!.children,
    },
  ]);
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  await act(async () => root!.render(<RouterProvider router={router} />));
  return { router, view: container };
}

function link(view: HTMLElement, name: string): HTMLAnchorElement {
  const found = [...view.querySelectorAll("a")].find((a) => a.textContent === name);
  if (!found) throw new Error(`no link ${name}`);
  return found;
}

const hover = (el: Element) => act(async () => void el.dispatchEvent(new MouseEvent("mouseover", { bubbles: true, relatedTarget: document.body })));
const touch = (el: Element) => act(async () => void el.dispatchEvent(new Event("touchstart", { bubbles: true })));
const focus = (el: HTMLElement) => act(async () => el.focus());
const click = (el: Element, init: MouseEventInit = {}) =>
  act(async () => void el.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0, ...init })));

beforeEach(() => {
  prefetch = vi.fn(async () => undefined);
  assign = vi.fn();
  vi.spyOn(browser, "assign").mockImplementation(assign);
  resetBuildState("build-a");
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  root = null;
  container = null;
  vi.restoreAllMocks();
  resetBuildState(null);
});

describe("RouterLink, app pages", () => {
  it("navigates inside the app without a full load", async () => {
    const { router, view } = await renderLinks(<AppLink href="/runs/42">Run 42</AppLink>);
    expect(link(view, "Run 42").getAttribute("href")).toBe("/runs/42");
    await click(link(view, "Run 42"));
    expect(router.state.location.pathname).toBe("/runs/42");
    expect(assign).not.toHaveBeenCalled();
  });

  it("preloads on hover, focus and touch, and still calls the caller's handlers", async () => {
    const onMouseEnter = vi.fn();
    const onFocus = vi.fn();
    const onTouchStart = vi.fn();
    const { view } = await renderLinks(
      <AppLink href="/runs/42" onMouseEnter={onMouseEnter} onFocus={onFocus} onTouchStart={onTouchStart}>
        Run 42
      </AppLink>,
    );
    const a = link(view, "Run 42");
    await hover(a);
    await focus(a);
    await touch(a);
    expect(onMouseEnter).toHaveBeenCalledOnce();
    expect(onFocus).toHaveBeenCalledOnce();
    expect(onTouchStart).toHaveBeenCalledOnce();
    expect(prefetch.mock.calls).toEqual([["/runs/42"], ["/runs/42"], ["/runs/42"]]);
  });

  it("loads the whole page after an upgrade, for a plain left click only", async () => {
    const { router, view } = await renderLinks(<AppLink href="/runs/42">Run 42</AppLink>);
    resetBuildState("build-a", "build-b");
    // The browser opens those in a new tab; jsdom can't, so stop it after the link's handler.
    const newTab = (e: Event) => e.preventDefault();
    window.addEventListener("click", newTab);
    await click(link(view, "Run 42"), { ctrlKey: true });
    await click(link(view, "Run 42"), { button: 1 });
    window.removeEventListener("click", newTab);
    expect(assign).not.toHaveBeenCalled();
    await click(link(view, "Run 42"));
    expect(assign).toHaveBeenCalledExactlyOnceWith("/runs/42");
    expect(router.state.location.pathname).toBe("/");
  });

  it("leaves a click the caller cancelled alone", async () => {
    const { router, view } = await renderLinks(
      <AppLink href="/runs/42" onClick={(e) => e.preventDefault()}>
        Run 42
      </AppLink>,
    );
    resetBuildState("build-a", "build-b");
    await click(link(view, "Run 42"));
    expect(assign).not.toHaveBeenCalled();
    expect(router.state.location.pathname).toBe("/");
  });
});

describe("RouterLink, other URLs", () => {
  it("renders a normal link that keeps every handler and attribute", async () => {
    const onClick = vi.fn((e: { preventDefault: () => void }) => e.preventDefault());
    const onMouseEnter = vi.fn();
    const onFocus = vi.fn();
    const onTouchStart = vi.fn();
    const { router, view } = await renderLinks(
      <AppLink
        href="/backup/download"
        className="om-btn"
        onClick={onClick}
        onMouseEnter={onMouseEnter}
        onFocus={onFocus}
        onTouchStart={onTouchStart}
      >
        Backup
      </AppLink>,
    );
    const a = link(view, "Backup");
    expect(a.getAttribute("href")).toBe("/backup/download");
    expect(a.className).toBe("om-btn");
    await hover(a);
    await focus(a);
    await touch(a);
    await click(a);
    expect(onMouseEnter).toHaveBeenCalledOnce();
    expect(onFocus).toHaveBeenCalledOnce();
    expect(onTouchStart).toHaveBeenCalledOnce();
    expect(onClick).toHaveBeenCalledOnce();
    // Not an app page: no preloading and no in-app navigation.
    expect(prefetch).not.toHaveBeenCalled();
    expect(router.state.location.pathname).toBe("/");
  });

  it("treats the not-found catch-all and other origins as other URLs", async () => {
    const { view } = await renderLinks(
      <>
        <AppLink href="https://example.com/x">Elsewhere</AppLink>
        <AppLink href="//example.com/x">Protocol-relative</AppLink>
        <AppLink href="/no/such/page">Unknown</AppLink>
      </>,
    );
    await hover(link(view, "Elsewhere"));
    await hover(link(view, "Protocol-relative"));
    await hover(link(view, "Unknown"));
    expect(prefetch).not.toHaveBeenCalled();
  });
});

describe("appPageTest", () => {
  it("agrees with React Router's matching for the app's routes", async () => {
    const { routes } = await import("../routes");
    const { matchAppPage } = await import("./prefetch");
    const { appPageTest } = await import("./routerLink");
    const isAppPage = appPageTest(routes);
    const hrefs = [
      "/", "/runs", "/runs/", "/RUNS", "/runs?status=failed", "/runs#x", "/runs/abc", "/runs/abc/",
      "/runs/a%2Fb", "/runs/%E0%A4%A", "/runs/abc/def", "/runs//", "/repos", "/repos/12/limits",
      "/repos/12/schedules", "/repos/x/limits", "/repos/12", "/repos/12/limits/x", "/impact?days=7",
      "/tokens", "/github", "/activity", "/backup", "/backup/", "/nope", "/admin/api/runs", "//x",
      "https://example.com/runs", "runs", "", "/ui-assets/app/x.js", "/runs/a b", "/Repos/1/Limits",
    ];
    for (const href of hrefs) {
      expect([href, isAppPage(href)]).toEqual([href, matchAppPage(routes, href) !== null]);
    }
  });

  it("follows caseSensitive, optional parameters and absolute child paths", async () => {
    const { matchAppPage } = await import("./prefetch");
    const { appPageTest } = await import("./routerLink");
    const routes: RouteObject[] = [
      {
        path: "/",
        children: [
          { path: "Exact", caseSensitive: true },
          { path: "items/:id?" },
          { path: "/abs/:x" },
          { path: "*" },
        ],
      },
    ];
    const isAppPage = appPageTest(routes);
    for (const href of ["/Exact", "/exact", "/items", "/items/3", "/items/3/4", "/abs/1", "/abs", "/zzz"]) {
      expect([href, isAppPage(href)]).toEqual([href, matchAppPage(routes, href) !== null]);
    }
  });
});
