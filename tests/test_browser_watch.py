"""The browser tests' console check (``tests/browser/test_shell.Watch``), without a browser: a
load the browser cancelled because the page was left is the browser's, not the app's."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from tests.browser.test_shell import Watch

ORIGIN = "http://127.0.0.1:5000"
FONT = f"{ORIGIN}/ui-assets/omakase/fonts/jetbrains-mono-latin-wght-normal.woff2?v=0.3.0"
# Firefox's text for a font load cancelled by leaving the page (NS_BINDING_ABORTED, 0x804B0002).
ABORTED_FONT = (
    '[JavaScript Error: "downloadable font: download failed (font-family: "JetBrains Mono" '
    f'style:normal weight:100..800 width:100 src index:0): status=2152398850 source: {FONT}"]'
)


class FakePage:
    def __init__(self) -> None:
        self.handlers: dict[str, Any] = {}
        self.url = f"{ORIGIN}/activity"
        self.main_frame = object()

    def on(self, event: str, handler: Any) -> None:
        self.handlers[event] = handler

    def add_init_script(self, script: str) -> None:
        pass

    def evaluate(self, script: str) -> Any:
        return []

    def load(self) -> None:
        self.handlers["request"](SimpleNamespace(is_navigation_request=lambda: True, frame=self.main_frame, url=self.url))

    def console(self, text: str) -> None:
        self.handlers["console"](SimpleNamespace(type="error", text=text, location={"url": ""}))


def test_a_font_cancelled_by_leaving_the_page_is_not_an_error() -> None:
    page = FakePage()
    watch = Watch(page)
    page.load()
    page.console(ABORTED_FONT)
    page.load()  # the test went to another page while the font loaded
    watch.check()


def test_a_font_cancelled_without_leaving_the_page_is_still_an_error() -> None:
    page = FakePage()
    watch = Watch(page)
    page.load()
    page.console(ABORTED_FONT)
    with pytest.raises(AssertionError):
        watch.check()


def test_other_font_failures_are_still_errors() -> None:
    page = FakePage()
    watch = Watch(page)
    page.load()
    page.console(ABORTED_FONT.replace("status=2152398850", "status=2152398868"))  # a reset
    page.load()
    with pytest.raises(AssertionError):
        watch.check()
