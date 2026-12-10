"""Browser measures with Python Playwright and Chromium. Imported only when a browser measure runs.

Timing happens inside the page: an init script, added to every document, records when the
current URL's ready check first passes (``readyAt``) and the next animation frame after that
(``paintAt``), as ``performance.timeOrigin + performance.now()``. Clicks are made from page
JavaScript, which records the click time on the same clock, so Playwright's own overhead isn't
counted.
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from playwright.sync_api import Browser, BrowserContext, Page as PwPage, sync_playwright

from .pages import Page

VIEWPORT = {"width": 1440, "height": 1000}
HOST_RULES = "MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"

INIT_SCRIPT = """
(() => {
  const SPECS = __SPECS__;
  const now = () => performance.timeOrigin + performance.now();
  const T0 = "__uiBenchT0";
  const st = { url: null, readyAt: null, paintAt: null, bfcache: false };
  window.__uiBench = st;
  const isReady = (spec) => {
    // The whole document must be parsed: a server-rendered page streams in, and a selector
    // can match before the rest of the page (for example a 2 MiB log) has arrived.
    if (document.readyState === "loading") return false;
    for (const sel of spec.selectors) if (!document.querySelector(sel)) return false;
    for (const [sel, text] of spec.texts) {
      const el = document.querySelector(sel);
      if (!el || !el.textContent.includes(text)) return false;
    }
    return true;
  };
  const check = () => {
    const url = location.pathname + location.search;
    if (url !== st.url) { st.url = url; st.readyAt = null; st.paintAt = null; }
    if (st.readyAt !== null) return;
    const spec = SPECS[url];
    if (!spec || !isReady(spec)) return;
    st.readyAt = now();
    requestAnimationFrame(() => { if (st.url === url && st.paintAt === null) st.paintAt = now(); });
  };
  new MutationObserver(check).observe(document, { childList: true, subtree: true, characterData: true });
  document.addEventListener("readystatechange", check);
  for (const m of ["pushState", "replaceState"]) {
    const orig = history[m];
    history[m] = function (...args) { const r = orig.apply(this, args); check(); return r; };
  }
  window.addEventListener("popstate", () => setTimeout(check, 0));
  window.addEventListener("pageshow", (e) => {
    if (e.persisted) { st.url = null; st.bfcache = true; check(); }
  });
  // Actions run in a new task, so the page.evaluate() that starts them returns before any
  // navigation. The action time goes to sessionStorage, which the next page in this tab keeps.
  const act = (fn) => {
    sessionStorage.removeItem(T0);
    setTimeout(() => { sessionStorage.setItem(T0, String(now())); fn(); }, 0);
  };
  window.__uiBenchClick = (sel) => {
    const el = document.querySelector(sel);
    if (!el) throw new Error("link not found: " + sel);
    act(() => el.click());
  };
  window.__uiBenchBack = () => act(() => history.back());
  check();
})();
"""

NAV_TIMING = """() => {
  const n = performance.getEntriesByType("navigation")[0];
  const fcp = performance.getEntriesByName("first-contentful-paint")[0];
  const res = performance.getEntriesByType("resource");
  return {
    ttfb_ms: n.responseStart,
    dcl_ms: n.domContentLoadedEventEnd,
    load_ms: n.loadEventEnd,
    fcp_ms: fcp ? fcp.startTime : null,
    transfer_bytes: n.transferSize + res.reduce((a, r) => a + r.transferSize, 0),
    decoded_bytes: n.decodedBodySize + res.reduce((a, r) => a + r.decodedBodySize, 0),
    html_bytes: n.decodedBodySize,
    requests: 1 + res.length,
  };
}"""

WAIT_READY = """(u) => { const s = window.__uiBench; return !!(s && s.url === u && s.paintAt !== null); }"""


def since_action(st: dict[str, Any]) -> dict[str, float]:
    """Times from the click (or Back) to content and paint."""
    if not st.get("t0"):
        raise RuntimeError("the action time wasn't recorded")
    return {"ready_ms": st["readyAt"] - st["t0"], "paint_ms": st["paintAt"] - st["t0"]}


class Bench:
    def __init__(self, base_url: str, pages: list[Page], *, timeout_ms: int = 30_000,
                 settle_ms: int = 50) -> None:
        self.base_url = base_url
        self.pages = {p.name: p for p in pages}
        self.timeout_ms = timeout_ms
        self.settle_ms = settle_ms
        specs = {p.url: p.ready_spec() for p in pages}
        self.init_script = INIT_SCRIPT.replace("__SPECS__", json.dumps(specs))
        self._pw = sync_playwright().start()
        # Only 127.0.0.1 resolves: nothing leaves the machine (the Jinja CSS imports Google
        # Fonts), and results don't depend on the network. Done in the browser's resolver, so
        # requests aren't slowed by Playwright routing.
        self.browser: Browser = self._pw.chromium.launch(
            args=[f"--host-resolver-rules={HOST_RULES}"]
        )
        self.browser_version = self.browser.version
        self.blocked_hosts: set[str] = set()

    def close(self) -> None:
        self.browser.close()
        self._pw.stop()

    # ---- helpers ----

    def new_context(self) -> BrowserContext:
        ctx = self.browser.new_context(viewport=VIEWPORT)
        ctx.add_init_script(self.init_script)
        ctx.set_default_timeout(self.timeout_ms)
        return ctx

    def _path(self, url: str) -> str:
        parts = urlsplit(url)
        return parts.path + (f"?{parts.query}" if parts.query else "")

    def wait_ready(self, page: PwPage, target: Page) -> dict[str, Any]:
        """Wait until ``target`` is ready in ``page``; returns the page's timing state."""
        page.wait_for_url(lambda u: self._path(u) == target.url, wait_until="commit")
        deadline = time.monotonic() + self.timeout_ms / 1000
        while True:
            try:
                page.wait_for_function(WAIT_READY, arg=target.url, polling="raf")
                return page.evaluate(
                    "() => ({ ...window.__uiBench, t0: Number(sessionStorage.getItem('__uiBenchT0')) })"
                )
            except Exception as exc:  # noqa: BLE001 - a navigation may replace the context once
                if "context was destroyed" not in str(exc) or time.monotonic() > deadline:
                    raise

    def open(self, page: PwPage, target: Page) -> dict[str, Any]:
        page.goto(self.base_url + target.url, wait_until="commit")
        st = self.wait_ready(page, target)
        page.wait_for_load_state("load")
        return st

    def click(self, page: PwPage, selector: str) -> None:
        page.wait_for_timeout(self.settle_ms)
        page.evaluate("(sel) => window.__uiBenchClick(sel)", selector)

    def go(self, page: PwPage, target: Page) -> dict[str, Any]:
        """Click the link to ``target`` on the current page; returns times relative to the click."""
        self.click(page, target.link)
        st = self.wait_ready(page, target)
        page.wait_for_load_state("load")
        return since_action(st)

    def _repeat(self, n: int, warmup: int, fn: Callable[[], dict[str, Any]]) -> list[dict[str, Any]]:
        samples = []
        for i in range(warmup + n):
            sample = fn()
            if i >= warmup:
                samples.append(sample)
        return samples

    # ---- measures ----

    def first_load(self, target: Page, n: int, warmup: int) -> list[dict[str, Any]]:
        """A new browser profile per load (empty cache), straight to the page."""

        def once() -> dict[str, Any]:
            ctx = self.new_context()
            try:
                page = ctx.new_page()
                blocked: list[str] = []
                page.on("requestfailed", lambda r: blocked.append(r.url)
                        if not r.url.startswith(self.base_url) else None)
                st = self.open(page, target)
                origin = page.evaluate("() => performance.timeOrigin")
                timing = page.evaluate(NAV_TIMING)
                for url in blocked:
                    self.blocked_hosts.add(urlsplit(url).hostname or url)
                return {"ready_ms": st["readyAt"] - origin, "paint_ms": st["paintAt"] - origin,
                        **timing, "blocked_requests": len(blocked)}
            finally:
                ctx.close()

        return self._repeat(n, warmup, once)

    def navigate(self, target: Page, n: int, warmup: int) -> list[dict[str, Any]]:
        """A new browser profile per sample: load the ``via`` page, then click to the target."""
        via = self.pages[target.via]

        def once() -> dict[str, Any]:
            ctx = self.new_context()
            try:
                page = ctx.new_page()
                self.open(page, via)
                return self.go(page, target)
            finally:
                ctx.close()

        return self._repeat(n, warmup, once)

    def revisit(self, target: Page, n: int, warmup: int) -> list[dict[str, Any]]:
        """One profile: target -> via -> click back to the target (already visited)."""
        via = self.pages[target.via]
        ctx = self.new_context()
        try:
            page = ctx.new_page()
            self.open(page, via)
            self.go(page, target)

            def once() -> dict[str, Any]:
                self.go(page, via)
                return self.go(page, target)

            return self._repeat(n, warmup, once)
        finally:
            ctx.close()

    def back(self, target: Page, n: int, warmup: int) -> list[dict[str, Any]]:
        """One profile: on the target, click to ``via``, then press Back."""
        via = self.pages[target.via]
        ctx = self.new_context()
        try:
            page = ctx.new_page()
            self.open(page, via)
            self.go(page, target)

            def once() -> dict[str, Any]:
                self.go(page, via)
                page.wait_for_timeout(self.settle_ms)
                page.evaluate("() => window.__uiBenchBack()")
                st = self.wait_ready(page, target)
                page.wait_for_load_state("load")
                return {**since_action(st), "bfcache": bool(st.get("bfcache"))}

            return self._repeat(n, warmup, once)
        finally:
            ctx.close()

    def live(self, target: Page, polls: int, warmup: int, timing: Any, interval_hint: float = 1.5,
             ) -> list[dict[str, Any]]:
        """Open the page and let it poll; returns one sample per live-update request."""
        ctx = self.new_context()
        try:
            page = ctx.new_page()
            self.open(page, target)
            since = timing.now()
            wanted = polls + warmup
            deadline = time.monotonic() + wanted * interval_hint * 3 + 15
            while True:
                found = timing.matching(target.poll, since)
                if len(found) >= wanted:
                    break
                if time.monotonic() > deadline:
                    raise RuntimeError(
                        f"{target.name}: saw {len(found)} live-update requests, wanted {wanted}"
                    )
                page.wait_for_timeout(250)
            return [
                {"server_ms": r.server_ms, "body_bytes": r.body_bytes, "status": r.status, "path": r.path}
                for r in found[warmup:wanted]
            ]
        finally:
            ctx.close()
