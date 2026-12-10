"""ACT-49: the GitHub and Impact forms show the server's current values after a refresh, and
saving one form never undoes a setting changed elsewhere (another tab, another admin, the
server's own page). Its own module, so its own app: it changes settings the other tests read.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from act_ci import github_store as store
from act_ci import insights
from tests.browser.conftest import LiveApp
from tests.browser.test_shell import open_page  # noqa: F401

pytestmark = pytest.mark.browser

STALE_MS = 5_500  # a little longer than the pages' staleTime (5 s)


def _sidebar(page: Any, name: str, heading: str) -> None:
    page.get_by_role("navigation", name="Main").get_by_role("link", name=re.compile(f"^{name}")).click()
    page.get_by_role("heading", name=heading, exact=True, level=1).wait_for()


def test_forms_follow_changes_made_elsewhere_and_saves_keep_them(live_app: LiveApp, open_page: Any) -> None:
    app = live_app.app
    gh, db = app.state.github, app.state.db
    repo = app.state.service.create_repo_admin(name="fresh-repo", git_url="https://github.com/a/fresh.git",
                                               credential_type="none")
    page, watch = open_page(f"{live_app.url}/impact", wait=None)
    page.get_by_role("heading", name="Estimate settings").wait_for()
    assert page.get_by_label("GitHub rate (US dollars per minute)").input_value() == ""
    _sidebar(page, "GitHub", "GitHub")
    page.locator(".om-card-h .om-st-open", has_text="Off").wait_for()
    assert page.get_by_label("Link results to (optional)").input_value() == ""
    _sidebar(page, "API tokens", "API tokens")

    # Changed elsewhere while the pages are cached in the app.
    gh.save_webhook_admin(enabled=True, secret="another-tab-secret-0123456789")
    gh.save_tokens_admin(public_base_url="https://ci.example.com")
    insights.save_impact_settings(db, rate_per_minute=0.008, repo_ids=[repo["id"]])
    page.wait_for_timeout(STALE_MS)

    page.go_back()
    page.locator(".om-card-h .om-st-ok", has_text="On").wait_for()
    webhook = page.get_by_label("Turn the webhook on")
    base_url = page.get_by_label("Link results to (optional)")
    assert webhook.is_checked()
    assert base_url.input_value() == "https://ci.example.com"
    # Saving a token, then the webhook form, keeps the link and leaves the webhook on.
    page.get_by_label("Commit status token").fill("github_pat_freshSTATUS0123456789")
    page.get_by_role("button", name="Save GitHub tokens").click()
    page.get_by_text("GitHub settings saved").wait_for()
    page.get_by_role("button", name="Save webhook").click()
    page.get_by_text("Webhook settings saved").wait_for()
    settings = store.get_settings(db)
    assert (settings["public_base_url"], settings["webhook_enabled"]) == ("https://ci.example.com", 1)
    assert settings["encrypted_status_token"]
    assert base_url.input_value() == "https://ci.example.com" and webhook.is_checked()

    page.go_back()
    page.get_by_text("$0.008 per minute").wait_for()
    rate = page.get_by_label("GitHub rate (US dollars per minute)")
    box = page.get_by_label("fresh-repo")
    assert rate.input_value() == "0.008" and box.is_checked()
    page.get_by_role("button", name="Save settings").click()
    page.get_by_text("Settings saved", exact=True).wait_for()
    saved = insights.get_impact_settings(db)
    assert (saved["rate_per_minute"], saved["repo_ids"]) == (0.008, [repo["id"]])
    # An edit is sent; the field the user didn't touch is not.
    insights.save_impact_settings(db, rate_per_minute=0.01, repo_ids=[repo["id"]])
    box.uncheck()
    page.get_by_role("button", name="Save settings").click()
    page.wait_for_function(
        "() => !document.querySelector('input[name=repo_ids]').checked"
        " && document.querySelector('#impact-rate').value === '0.01'"
    )
    saved = insights.get_impact_settings(db)
    assert (saved["rate_per_minute"], saved["repo_ids"]) == (0.01, [])
    watch.check()
