"""Runs and Run details after the battle tests (ACT-51): the runs list reaches every run its tabs
and the sidebar count, Plain output follows a live run, every log has Copy log (which says so)
and Open as text, and terminal colours show as colours with no escape codes. In a real browser
against Act-CI started in-process.
"""

from __future__ import annotations

import re
from typing import Any, Iterator

import pytest

from tests.browser.conftest import start_live_app
from tests.browser.test_runs import Seeded, _lines, _poll, _step, _toggle, expect, open_page  # noqa: F401
from tests.browser.test_shell import PHONE, _no_sideways_scroll, grant_clipboard
from tests.browser.test_tables import _CHECK_JS

pytestmark = pytest.mark.browser

E = "\x1b"
PAGED = 230
WIDTHS = (360, 390, 768, 1024, 1280, 1440, 1920)


@pytest.fixture(scope="module")
def site(browser_name: str) -> Iterator[Seeded]:
    with start_live_app() as live:
        s = Seeded(live)
        s.svc.create_repo_admin(name="alpha", git_url="https://example.invalid/alpha.git",
                                credential_type="none")
        s.svc.create_repo_admin(name="beta", git_url="https://example.invalid/beta.git",
                                credential_type="none")
        for _ in range(PAGED):
            s.db.finish_run(s.trigger(ref="main"), status="passed", exit_code=0)
        colours = s.trigger("beta", ref="colours")
        s.step(colours, "build", "1", "Short", "passed",
               f"{E}[32m✓{E}[0m step 5012481 finished in 105 ms\n{E}[1;31mFAIL{E}[0m tests {E}]0;t{E}\\done\n")
        s.step(colours, "build", "2", "Long", "passed",
               "".join(f"{E}[36mline {i:05d}{E}[0m of the output\n" for i in range(3_000)))
        s.db.finish_run(colours, status="passed", exit_code=0)
        s.ids["colours"] = colours
        yield s


def _rows(page: Any) -> int:
    return page.locator("table.act-runs-table tbody tr").count()


def _newest(site: Seeded, n: int) -> str:
    """The id of the n-th newest run: the last on its page of the runs list."""
    with site.db.connection() as conn:
        return conn.execute("SELECT id FROM runs ORDER BY created_at DESC, rowid DESC LIMIT 1 OFFSET ?",
                            (n - 1,)).fetchone()[0]


def _visible_and_clickable(page: Any, locator: Any) -> None:
    """Fully in the window, and the element a click there reaches."""
    assert locator.evaluate("""el => {
      el.scrollIntoView({ block: 'center', inline: 'nearest' });
      const r = el.getBoundingClientRect();
      if (r.width === 0 || r.left < 0 || r.top < 0 || r.right > innerWidth || r.bottom > innerHeight) return false;
      const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
      return hit === el || el.contains(hit);
    }"""), locator.inner_text()


def test_the_runs_list_pages_through_every_run_the_tabs_and_sidebar_count(site: Seeded, open_page: Any) -> None:
    page, _ = open_page(f"{site.url}/runs", wait="Workflow runs")
    page.locator("table.act-runs-table tbody tr").first.wait_for()
    with site.db.connection() as conn:
        total = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    assert total > 200
    tabs = page.get_by_role("navigation", name="Filter runs by status")
    assert re.search(rf"All\D*{total}\b", tabs.inner_text().replace(",", "")), tabs.inner_text()
    sidebar = page.get_by_role("navigation", name="Main").get_by_role("link", name=re.compile("^Runs"))
    assert str(total) in sidebar.inner_text().replace(",", "")
    assert _rows(page) == 100
    pager = page.get_by_role("navigation", name="Runs pages")
    expect(pager.get_by_role("status")).to_have_text(f"Showing 1–100 of {total} runs")
    assert pager.get_by_role("link", name="Newer").count() == 0
    pager.get_by_role("link", name="Older").click()
    page.wait_for_url(f"**/runs?before={_newest(site, 100)}")
    expect(pager.get_by_role("status")).to_have_text(f"Showing 101–200 of {total} runs")
    pager.get_by_role("link", name="Older").click()
    expect(pager.get_by_role("status")).to_have_text(f"Showing 201–{total} of {total} runs")
    assert _rows(page) == total - 200
    # The last page: Older went, and the focus stays in the pager.
    assert pager.get_by_role("link", name="Older").count() == 0
    assert page.evaluate("document.activeElement.closest('nav[aria-label=\"Runs pages\"]') !== null")
    page.go_back()
    expect(pager.get_by_role("status")).to_have_text(f"Showing 101–200 of {total} runs")
    # A filter starts from its first page.
    page.goto(f"{site.url}/runs?before={site.ids['colours']}&repo=beta")
    page.get_by_text("Nothing this far back: 1 run matches").wait_for()
    page.get_by_role("navigation", name="Runs pages").get_by_role("link", name="Newer").click()
    page.wait_for_url(re.compile(r"/runs\?repo=beta$"))
    expect(page.locator("table.act-runs-table tbody tr")).to_have_count(1)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_pager_fits_and_its_links_can_be_clicked_at_every_width(site: Seeded, open_page: Any, scheme: str) -> None:
    page, _ = open_page(f"{site.url}/runs?before={_newest(site, 100)}", scheme=scheme, wait="Workflow runs")
    pager = page.get_by_role("navigation", name="Runs pages")
    expect(pager.get_by_role("status")).to_have_text(re.compile("^Showing 101–200"))
    for width in WIDTHS:
        page.set_viewport_size({"width": width, "height": 800})
        page.wait_for_timeout(50)
        _no_sideways_scroll(page)
        for name in ("Newer", "Older"):
            _visible_and_clickable(page, pager.get_by_role("link", name=name))
        # Below the table.
        assert pager.evaluate("n => n.getBoundingClientRect().top >= document.querySelector('table.act-runs-table').getBoundingClientRect().bottom - 1")
        # And the table keeps the table pattern's promises (cards on a phone, whole controls).
        assert page.evaluate(_CHECK_JS) == [], width


def _box_state(box: Any) -> dict[str, float]:
    return box.evaluate("el => ({ top: el.scrollTop, bottom: el.scrollHeight - el.clientHeight })")


def test_plain_output_follows_a_live_run_until_you_scroll_up(site: Seeded, open_page: Any) -> None:
    run_id = site.trigger(ref="live-plain")
    site.set_running(run_id)
    site.step(run_id, "build", "1", "Tail", "running", _lines("tail", 2_500))
    page, _ = open_page(f"{site.url}/runs/{run_id}", wait=re.compile("^alpha"))
    page.get_by_role("radio", name="Plain output").click()
    box = page.get_by_role("region", name="Combined plain-text log").get_by_role("region", name="Combined plain-text log")
    box.locator(".act-log-line").first.wait_for()
    _poll(lambda: abs(_box_state(box)["top"] - _box_state(box)["bottom"]) <= 2)
    for n in range(2):
        site.step(run_id, "build", "1", "Tail", "running", f"appended {n}\n")
        box.get_by_text(f"appended {n}").wait_for(timeout=10_000)
        _poll(lambda: abs(_box_state(box)["top"] - _box_state(box)["bottom"]) <= 2)
    # Scrolled up: new output doesn't move it.
    box.evaluate("el => { el.scrollTop = 1000; }")
    page.wait_for_timeout(200)
    site.step(run_id, "build", "1", "Tail", "running", "appended later\n")
    _poll(lambda: page.evaluate("""() => [...document.querySelectorAll('.act-log-bar .om-hint')]
        .some((n) => n.textContent.replace(/\\D/g, '').startsWith('2504'))"""), timeout=10)
    assert abs(_box_state(box)["top"] - 1000) <= 2
    site.db.finish_run(run_id, status="cancelled")


def test_short_logs_have_copy_log_which_says_copied_and_open_as_text(site: Seeded, open_page: Any) -> None:
    page, _ = open_page(f"{site.url}/runs/{site.ids['colours']}", wait=re.compile("^beta"))
    grant_clipboard(page.context)
    _toggle(page, "1").click()
    step = _step(page, "1")
    step.locator("pre").get_by_text("finished in 105 ms").wait_for()
    assert step.get_by_role("link", name="Open as text").get_attribute("target") == "_blank"
    copy = step.get_by_role("button", name="Copy log")
    _visible_and_clickable(page, copy)
    copy.click()
    expect(step.get_by_role("button", name="Copied")).to_be_visible()
    expect(step.get_by_role("status").filter(has_text="Log copied")).to_have_count(1)
    copied = page.evaluate("navigator.clipboard.readText()")
    assert copied == "✓ step 5012481 finished in 105 ms\nFAIL tests done\n"
    expect(step.get_by_role("button", name="Copy log")).to_be_visible(timeout=4_000)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_terminal_colours_show_as_colours_without_escape_codes(site: Seeded, open_page: Any, scheme: str) -> None:
    page, _ = open_page(f"{site.url}/runs/{site.ids['colours']}", scheme=scheme, wait=re.compile("^beta"))
    _toggle(page, "1").click()  # The last step starts open.
    short = _step(page, "1").locator("pre")
    short.get_by_text("finished in 105 ms").wait_for()
    assert short.inner_text().strip() == "✓ step 5012481 finished in 105 ms\nFAIL tests done"
    green = short.locator(".act-ansi-f2")
    plain_colour = short.evaluate("el => getComputedStyle(el).color")
    assert green.evaluate("el => getComputedStyle(el).color") != plain_colour
    assert short.locator(".act-ansi-b").evaluate("el => getComputedStyle(el).fontWeight") == "700"
    long = _step(page, "2").get_by_role("region", name="Log of Build / Long")
    long.locator(".act-log-line").first.wait_for()
    assert E not in long.inner_text()
    assert long.locator(".act-ansi-f6").first.inner_text() == "line 00000"
    # Find in log finds the text between the codes.
    find = _step(page, "2").get_by_role("searchbox", name="Find in log")
    find.fill("line 02999 of")
    expect(_step(page, "2").locator(".act-log-find-status")).to_have_text("1 of 1")
    assert long.locator(".act-log-now mark").first.inner_text().startswith("line 02999")
    _no_sideways_scroll(page)
    page.set_viewport_size(PHONE)
    _no_sideways_scroll(page)
    _visible_and_clickable(page, _step(page, "1").get_by_role("button", name="Copy log"))
    _visible_and_clickable(page, _step(page, "1").get_by_role("link", name="Open as text"))
