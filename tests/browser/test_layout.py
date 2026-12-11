"""Long text, narrow windows and forced colours in a real browser (ACT-51's battle test).

Long unbroken text (a repo name, a commit SHA as the ref, a path in an error message, a token
name) breaks inside its own box: it never widens the page, never runs under its neighbour, and
the controls beside it (a dialog's ×, a filter's ×, the theme choices) stay whole and clickable.
In forced colours (Windows High Contrast), marks drawn with a background stay visible.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.browser.conftest import LiveApp
from tests.browser.test_shell import _PAINTED_JS, _centre, _no_sideways_scroll, open_page, wait_js  # noqa: F401

pytestmark = pytest.mark.browser

# Underscores and hex aren't break opportunities: each of these is one long word.
LONG_REPO = "periscope_" + "averyverylongname" * 6
SHA = "5f3a9c18d4e011223344556677889900aabbccdd"
LONG_ERROR = "Error:" + "/very/long/unbroken/path/segment" * 6
LONG_TOKEN = "laptop_agent_" + "x" * 70
PHONE = {"width": 360, "height": 780}
DESKTOP = {"width": 1280, "height": 860}


def _seed(app: Any) -> dict[str, Any]:
    from act_ci.models import TriggerRunRequest
    from act_ci.ui_routes import ADMIN_PRINCIPAL

    svc, db = app.state.service, app.state.db
    repo = svc.create_repo_admin(name=LONG_REPO, git_url="https://example.invalid/long.git", credential_type="none")
    svc.create_repo_admin(name="api", git_url="https://example.invalid/api.git", credential_type="none")
    run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo=LONG_REPO, ref=SHA))
    db.finish_run(run.id, status="failed", exit_code=1, error_message=LONG_ERROR)
    svc.create_token(name=LONG_TOKEN, role="operator")
    # Feed rows whose reference is short ("#12"): the ones the phone layout squeezed.
    for action in ("backup.download", "repos.list", "runs.list"):
        db.append_audit(source="api", token_id=None, token_name="admin-ui", role=None, action=action, result="ok")
    return {"repo_id": repo["id"], "run_id": run.id}


@pytest.fixture(scope="module")
def layout_app(live_app: LiveApp) -> LiveApp:
    live_app.seeded = _seed(live_app.app)  # type: ignore[attr-defined]
    return live_app


def _open(open_page: Any, url: str, viewport: dict[str, int], **kwargs: Any) -> Any:
    page, _ = open_page(url, viewport=viewport, wait=None, **kwargs)
    page.locator("h1").first.wait_for()
    page.wait_for_timeout(150)
    return page


def _painted(page: Any, locator: Any) -> str:
    return page.evaluate(_PAINTED_JS, list(_centre(locator)))


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["360", "1280"])
def test_long_text_never_widens_the_page(layout_app: LiveApp, open_page: Any, viewport: dict[str, int]) -> None:
    s = layout_app.seeded  # type: ignore[attr-defined]
    page = _open(open_page, f"{layout_app.url}/runs", viewport)
    for path in (
        f"/runs/{s['run_id']}",
        f"/runs?repo={LONG_REPO}",
        f"/repos/{s['repo_id']}/limits",
        f"/repos/{s['repo_id']}/schedules",
        f"/repos?edit={s['repo_id']}",
        "/impact",
        "/activity?view=feed",
        "/tokens",
    ):
        page.goto(f"{layout_app.url}{path}")
        page.locator("h1").first.wait_for()
        page.wait_for_timeout(150)
        try:
            _no_sideways_scroll(page)
        except AssertionError as exc:
            raise AssertionError(f"{path}: {exc}") from None


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["360", "1280"])
def test_run_details_wrap_a_long_error_and_ref(layout_app: LiveApp, open_page: Any, viewport: dict[str, int]) -> None:
    run_id = layout_app.seeded["run_id"]  # type: ignore[attr-defined]
    page = _open(open_page, f"{layout_app.url}/runs/{run_id}", viewport)
    page.get_by_text(LONG_ERROR).wait_for()
    boxes = page.evaluate("""() => {
      const box = (e) => { const r = e.getBoundingClientRect(); return { left: r.left, right: r.right, top: r.top, bottom: r.bottom }; };
      const alert = document.querySelector('.om-alert');
      const ref = [...document.querySelectorAll('.om-prop')].find((p) => p.querySelector('.om-prop-k')?.textContent === 'Ref');
      return { alert: box(alert), error: box(alert.querySelector('strong')), rail: box(document.querySelector('.act-run-rail')),
               row: box(ref), ref: box(ref.lastElementChild), key: box(ref.firstElementChild) };
    }""")
    assert boxes["error"]["right"] <= boxes["alert"]["right"] + 0.5, boxes
    if viewport is DESKTOP:
        assert boxes["alert"]["right"] <= boxes["rail"]["left"], boxes
    assert boxes["ref"]["right"] <= boxes["row"]["right"] + 0.5, boxes
    assert boxes["ref"]["left"] >= boxes["key"]["right"], boxes
    _no_sideways_scroll(page)


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["360", "1280"])
def test_a_long_title_wraps_inside_its_dialog(layout_app: LiveApp, open_page: Any, viewport: dict[str, int]) -> None:
    page = _open(open_page, f"{layout_app.url}/tokens", viewport)
    hold = page.get_by_role("button", name=f"{LONG_TOKEN}: Hold to revoke")
    hold.scroll_into_view_if_needed()
    hold.click()
    dialog = page.get_by_role("dialog")
    dialog.wait_for()
    boxes = dialog.evaluate("""(d) => {
      const box = (e) => { const r = e.getBoundingClientRect(); return { left: r.left, right: r.right, width: r.width }; };
      return { dialog: box(d), title: box(d.querySelector('h2')), close: box(d.querySelector('button[aria-label=Close]')) };
    }""")
    assert boxes["title"]["right"] <= boxes["close"]["left"] + 0.5, boxes
    assert boxes["close"]["right"] <= boxes["dialog"]["right"], boxes
    assert boxes["close"]["width"] >= 36, boxes
    assert _painted(page, dialog.get_by_role("button", name="Close")) == "dialog:×"
    assert _painted(page, dialog.get_by_role("button", name="Cancel")) == "dialog:Cancel"
    _no_sideways_scroll(page)


def _repo_rows(page: Any, scope: str) -> list[dict[str, Any]]:
    return page.evaluate("""(scope) => [...document.querySelectorAll(scope + ' .act-proj')].map((e) => {
      const name = e.querySelector('.act-proj-name');
      const link = e.closest('a').getBoundingClientRect();
      return { text: e.textContent, square: getComputedStyle(e, '::before').width,
               cut: name.scrollWidth > name.clientWidth, ellipsis: getComputedStyle(name).textOverflow,
               right: e.getBoundingClientRect().right, linkRight: link.right };
    })""", scope)


def test_sidebar_keeps_a_long_repos_square_and_cuts_its_name(layout_app: LiveApp, open_page: Any) -> None:
    page = _open(open_page, f"{layout_app.url}/runs", DESKTOP)
    page.locator(".act-sidebar .act-proj").first.wait_for()
    rows = _repo_rows(page, ".act-sidebar")
    assert {r["text"] for r in rows} == {LONG_REPO, "api"}
    for row in rows:
        assert row["square"] == "8px", row
        assert row["right"] <= row["linkRight"], row
    long = next(r for r in rows if r["text"] == LONG_REPO)
    assert long["cut"] and long["ellipsis"] == "ellipsis", long
    # The phone menu shows the same rows.
    phone = _open(open_page, f"{layout_app.url}/runs", {"width": 390, "height": 844})
    phone.get_by_role("button", name="Menu").click()
    phone.locator(".act-sheet .act-proj").first.wait_for()
    assert all(r["square"] == "8px" for r in _repo_rows(phone, ".act-sheet"))


@pytest.mark.parametrize("viewport", [DESKTOP, {"width": 390, "height": 844}], ids=["sidebar", "menu"])
def test_theme_choices_fit_the_sidebar_foot(layout_app: LiveApp, open_page: Any, viewport: dict[str, int]) -> None:
    page = _open(open_page, f"{layout_app.url}/runs", viewport)
    if viewport is not DESKTOP:
        page.get_by_role("button", name="Menu").click()
    scope = page.locator(".act-sheet" if viewport is not DESKTOP else ".act-sidebar")
    theme = scope.locator(".act-theme")
    theme.wait_for()
    fit = theme.evaluate("""(t) => {
      const foot = t.closest('.act-sidebar-foot');
      const inner = foot.getBoundingClientRect().right - parseFloat(getComputedStyle(foot).paddingRight);
      return { overflow: t.scrollWidth - t.clientWidth, right: t.querySelector('.om-seg:last-child').getBoundingClientRect().right, inner };
    }""")
    assert fit["overflow"] <= 0 and fit["right"] <= fit["inner"] + 0.5, fit
    for name in ("Light", "Dark", "Auto"):
        choice = scope.get_by_role("radio", name=name)
        painted = page.evaluate("""([x, y]) => document.elementFromPoint(x, y)?.closest('.om-seg')?.textContent ?? ''""", list(_centre(choice)))
        assert painted == name


def test_a_long_repo_filter_chip_keeps_its_clear_button(layout_app: LiveApp, open_page: Any) -> None:
    page = _open(open_page, f"{layout_app.url}/runs?repo={LONG_REPO}", {"width": 375, "height": 812})
    clear = page.get_by_role("link", name="Clear repository filter")
    clear.wait_for()
    chip = page.locator(".om-cond").first
    x, c = clear.bounding_box(), chip.bounding_box()
    assert x is not None and c is not None
    assert x["width"] >= 30 and c["height"] <= 32, (x, c)
    assert c["x"] + c["width"] <= 375
    assert page.evaluate("""([x, y]) => document.elementFromPoint(x, y)?.closest('a')?.getAttribute('aria-label')""",
                         list(_centre(clear))) == "Clear repository filter"
    assert page.locator(".act-cond-v .act-clip").get_attribute("title") == LONG_REPO
    _no_sideways_scroll(page)


def test_activity_feed_gives_the_sentence_the_row_on_a_phone(layout_app: LiveApp, open_page: Any) -> None:
    page = _open(open_page, f"{layout_app.url}/activity?view=feed", {"width": 390, "height": 844})
    page.locator(".act-adm-feed-text").first.wait_for()
    rows = page.evaluate("""() => [...document.querySelectorAll('.act-adm-feed .om-act')].map((li) => {
      const text = li.querySelector('.act-adm-feed-text').getBoundingClientRect();
      const ref = li.querySelector('.act-adm-feed-ref').getBoundingClientRect();
      return { text: text.width, textLeft: text.left, refLeft: ref.left, row: li.clientWidth, height: li.getBoundingClientRect().height };
    })""")
    assert len(rows) >= 3
    for row in rows:
        assert row["text"] >= 0.75 * row["row"], row
        assert row["height"] < 120, row
        # The reference lines up under the sentence.
        assert abs(row["refLeft"] - row["textLeft"]) <= 1, row
    _no_sideways_scroll(page)


def test_search_labels_keep_most_of_the_row_at_320px(layout_app: LiveApp, open_page: Any) -> None:
    page = _open(open_page, f"{layout_app.url}/runs", {"width": 320, "height": 560})
    page.keyboard.press("/")
    page.locator(".om-palette").wait_for()
    rows = page.evaluate("""() => [...document.querySelectorAll('.om-palette-it')].map((it) => {
      const spans = [...it.children].filter((e) => e.tagName === 'SPAN');
      const label = spans.find((e) => e.style.flex);
      const hint = spans.find((e) => e !== label && e.textContent);
      return { label: label.textContent, labelW: label.getBoundingClientRect().width, hintW: hint ? hint.getBoundingClientRect().width : 0,
               right: it.getBoundingClientRect().right, box: it.closest('.om-palette').getBoundingClientRect().right };
    })""")
    for row in rows:
        assert row["labelW"] >= row["hintW"], row
        assert row["right"] <= row["box"], row
    _no_sideways_scroll(page)


def test_slot_lifecycle_times_go_under_their_step_on_a_phone(layout_app: LiveApp, open_page: Any) -> None:
    run_id = layout_app.seeded["run_id"]  # type: ignore[attr-defined]
    page = _open(open_page, f"{layout_app.url}/runs/{run_id}", PHONE)
    steps = page.get_by_role("list", name="Slot lifecycle")
    steps.wait_for()
    rows = steps.evaluate("""(ol) => [...ol.querySelectorAll('.om-step')].map((li) => {
      const label = [...li.children].find((e) => e.tagName === 'SPAN' && !e.matches('.om-st, .om-spin-d, .om-step-t'));
      const time = li.querySelector('.om-step-t');
      return { label: label.getBoundingClientRect().width, row: li.clientWidth,
               timeRight: time ? time.getBoundingClientRect().right : 0, rowRight: li.getBoundingClientRect().right };
    })""")
    assert rows
    for row in rows:
        assert row["label"] >= 0.75 * row["row"], row
        assert row["timeRight"] <= row["rowRight"] + 0.5, row


@pytest.mark.parametrize("viewport", [{"width": 1440, "height": 900}, {"width": 390, "height": 844}], ids=["1440", "390"])
def test_the_refused_page_fills_the_window(layout_app: LiveApp, open_page: Any, viewport: dict[str, int]) -> None:
    """The full-page message has no shell: the body still fills the window, so the canvas's
    gradients don't repeat with a seam part-way down."""
    page, watch = open_page("about:blank", viewport=viewport, wait=None)
    page.route("**/admin/api/**", lambda route: route.fulfill(
        status=403, content_type="application/json",
        body=json.dumps({"detail": "This address may not use Act-CI.", "code": "access_refused"})))
    page.goto(f"{layout_app.url}/runs")
    page.get_by_role("heading", name="Act-CI refused this connection").wait_for()
    assert page.evaluate("document.body.getBoundingClientRect().height") >= viewport["height"]
    # The refusals are what this test asks for.
    watch.errors[:] = [e for e in watch.errors if "403" not in e]


def test_forced_colours_keep_marks_drawn_with_a_background(layout_app: LiveApp, browser: Any) -> None:
    """Bars, the selected tab and choice, and the current page stay visible when the system's
    colours replace the page's. (WebKit doesn't force colours; there it checks nothing new.)"""
    context = browser.new_context(viewport=DESKTOP, forced_colors="active")
    try:
        page = context.new_page()
        page.goto(f"{layout_app.url}/activity")
        page.locator(".om-ratio > span").first.wait_for()
        found = page.evaluate("""() => {
          const bg = (e, pe) => getComputedStyle(e, pe || null).backgroundColor;
          const card = bg(document.querySelector('.om-card'));
          return {
            forced: matchMedia('(forced-colors: active)').matches,
            card,
            bars: [...document.querySelectorAll('.om-ratio > span')].map((e) => bg(e)),
            seg: bg(document.querySelector('.om-seg-on')),
            nav: getComputedStyle(document.querySelector('.om-nav-on')).outlineStyle,
          };
        }""")
        assert found["forced"]
        for colour in found["bars"] + [found["seg"]]:
            assert colour != found["card"] and colour not in ("transparent", "rgba(0, 0, 0, 0)"), found
        assert found["nav"] == "solid", found
        page.goto(f"{layout_app.url}/runs")
        tab = page.locator(".om-stab-on")
        tab.wait_for()
        underline = tab.evaluate("(e) => getComputedStyle(e, '::after').backgroundColor")
        assert underline != found["card"] and underline != "rgba(0, 0, 0, 0)", underline
    finally:
        context.close()
