"""Fixes from the security review of the admin API foundation (ACT-46): checks before any body
is read, a body size cap, error sanitising, the CSRF cookie, the runs index and route coverage."""

from __future__ import annotations

import pytest

from act_ci.security import CsrfSigner


# ---- The CSRF cookie ----


@pytest.mark.parametrize(
    "sid", ["0x" + "a" * 30, "-" + "a" * 31, "a_" * 16, "+" + "1" * 31, " " + "a" * 31,
            "a" * 31 + " ", "A" * 32, "a" * 31 + "\n", "a" * 33],
)
def test_only_lowercase_hex_session_ids_are_valid(sid: str) -> None:
    assert not CsrfSigner.is_valid_session_id(sid)


def test_new_session_ids_are_valid() -> None:
    assert CsrfSigner.is_valid_session_id(CsrfSigner.generate_session_id())
    assert CsrfSigner.is_valid_session_id("0123456789abcdef" * 2)
