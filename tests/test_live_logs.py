"""Live log updates send only new text, and stay masked (ACT-43).

A "browser" here does what the run page's script does: it keeps each step's text and cursor,
appends new text or replaces it on ``reset``, and sends the cursor back unchanged. After every
update its text must equal a full masked read of the same stored log (``get_run_logs``).
"""

from __future__ import annotations

import base64
import json
import random
import re
import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from act_ci import live_logs
from act_ci.db import LOG_CLEARED_PREFIX, MAX_STEP_LOG_CHARS, STEP_LOG_TRUNCATION_MARKER
from act_ci.log_cursors import LogCursorSigner, cut_piece
from act_ci.security import SecretMasker
from act_ci.ui_routes import ADMIN_PRINCIPAL

SECRET = "supersecretvalue"
STEPS_ONE = json.dumps([{"job_id": "build", "step_id": "s1", "cursor": None}])


def _add_run(
    app: FastAPI, *, secrets: dict[str, str] | None = None, status: str = "running"
) -> str:
    svc = app.state.service
    if svc.db.get_repo_by_name("app") is None:
        svc.create_repo_admin(
            name="app", git_url="https://github.com/example/app.git",
            secrets_dict=secrets or {"ONE": SECRET},
        )
    repo = svc.db.get_repo_by_name("app")
    run_id = svc.db.create_run(
        repo_id=repo["id"], repo_name="app", requested_ref="main", workflow_path=None,
        event_name=None, is_private=False, has_overlay=False, has_replacement_workflow=False,
        encrypted_payload="", callback_url=None, triggered_by="admin-ui",
    )["id"]
    _set_status(app, run_id, status)
    return run_id


def _set_status(app: FastAPI, run_id: str, status: str) -> None:
    with app.state.service.db.connection(write=True) as conn:
        conn.execute(
            "UPDATE runs SET status = ?, finished_at = ? WHERE id = ?",
            (status, None if status in ("queued", "running") else "2020-01-01T00:00:00Z", run_id),
        )


def _write(
    app: FastAPI, run_id: str, text: str, *, step: str = "s1", job: str = "build",
    status: str | None = None,
) -> None:
    app.state.service.db.upsert_step_log(
        run_id, job_id=job, job_name="Build", step_id=step, step_name=f"Step {step}",
        status=status, append_text=text,
    )


def _full_read(app: FastAPI, run_id: str, step: str = "s1", job: str = "build") -> str:
    logs = app.state.service.get_run_logs(ADMIN_PRINCIPAL, run_id)
    for j in logs.jobs:
        for s in j.steps:
            if (s.job_id, s.step_id) == (job, step):
                return s.log
    raise AssertionError("no such step")


def _logs(client: TestClient, run_id: str, steps: list[dict[str, Any]]) -> Any:
    return client.get(f"/admin/api/runs/{run_id}/logs", params={"steps": json.dumps(steps)})


class Browser:
    """The run page's script, without the page."""

    def __init__(self, client: TestClient, run_id: str) -> None:
        self.client = client
        self.run_id = run_id
        self.text: dict[tuple[str, str], str] = {}
        self.cursor: dict[tuple[str, str], str | None] = {}
        self.complete: dict[tuple[str, str], bool] = {}
        self.bodies: list[str] = []

    def poll(self, *steps: tuple[str, str]) -> list[dict[str, Any]]:
        steps = steps or (("build", "s1"),)
        resp = _logs(
            self.client,
            self.run_id,
            [{"job_id": j, "step_id": s, "cursor": self.cursor.get((j, s))} for j, s in steps],
        )
        assert resp.status_code == 200, resp.text
        assert resp.headers["cache-control"] == "no-store"
        self.bodies.append(resp.text)
        updates = resp.json()["steps"]
        for update in updates:
            key = (update["job_id"], update["step_id"])
            if update["deferred"] or not update["found"]:
                continue
            if update["reset"]:
                self.text[key] = update["text"]
            else:
                self.text[key] = self.text.get(key, "") + update["text"]
            self.cursor[key] = update["cursor"]
            self.complete[key] = update["complete"]
        return updates

    def poll_until_complete(self, *steps: tuple[str, str], limit: int = 100) -> int:
        steps = steps or (("build", "s1"),)
        for count in range(1, limit + 1):
            self.poll(*steps)
            if all(self.complete.get(key) for key in steps):
                return count
        raise AssertionError("never complete")

    def shows(self, step: str = "s1", job: str = "build") -> str:
        return self.text.get((job, step), "")


class Page:
    """The run page's log loading, with the React app's rule for which steps to load
    (``needsLoad`` in frontend/src/lib/logMerge.ts): it polls run details, then loads only steps
    never loaded or incomplete, that changed status or length, were masked with other secrets, or
    weren't read since the run ended, in requests of at most 20 steps."""

    def __init__(self, client: TestClient, run_id: str) -> None:
        self.client = client
        self.run_id = run_id
        self.masker_tag: str | None = None
        self.steps: dict[tuple[str, str], dict[str, Any]] = {}
        self.requests: list[list[tuple[str, str]]] = []

    @staticmethod
    def _new() -> dict[str, Any]:
        return {
            "text": "", "cursor": None, "complete": False, "log_chars": None, "status": None,
            "fetched_status": None, "final_done": False, "masker_tag": None,
            "server_log_chars": None, "loaded": False,
        }

    def _to_load(self, ended: bool) -> list[tuple[str, str]]:
        return [
            key for key, st in self.steps.items()
            if not st["loaded"] or (
                not st["complete"]
                or st["status"] != st["fetched_status"]
                or st["server_log_chars"] != st["log_chars"]
                or st["masker_tag"] != self.masker_tag
                or (ended and not st["final_done"])
            )
        ]

    def tick(self) -> list[tuple[str, str]]:
        """One poll. Returns the steps it asked for."""
        data = self.client.get(f"/admin/api/runs/{self.run_id}").json()
        self.masker_tag = data["masker_tag"]
        ended = data["run"]["status"] not in ("queued", "running")
        for job in data["jobs"]:
            for step in job["steps"]:
                st = self.steps.setdefault((job["job_id"], step["step_id"]), self._new())
                st["status"] = step["status"]
                st["server_log_chars"] = step["log_chars"]
        asked_for: list[tuple[str, str]] = []
        pending = self._to_load(ended)
        for _ in range(20):
            if not pending:
                break
            batch, pending = pending[:20], pending[20:]
            sent = {key: (self.steps[key]["cursor"], self.steps[key]["status"]) for key in batch}
            self.requests.append(batch)
            asked_for += batch
            resp = _logs(self.client, self.run_id, [
                {"job_id": j, "step_id": s, "cursor": sent[(j, s)][0]} for j, s in batch
            ])
            assert resp.status_code == 200, resp.text
            again = []
            for update in resp.json()["steps"]:
                key = (update["job_id"], update["step_id"])
                st = self.steps[key]
                if update["deferred"]:
                    st["complete"] = False
                    again.append(key)
                    continue
                if update["found"]:
                    st["text"] = update["text"] if update["reset"] else st["text"] + update["text"]
                    st["cursor"] = update["cursor"]
                    st["complete"] = update["complete"]
                    if update["log_chars"] is not None:
                        st["log_chars"] = update["log_chars"]
                else:
                    st.update(text="", cursor=None, complete=True,
                              log_chars=st["server_log_chars"])
                st.update(fetched_status=sent[key][1], masker_tag=self.masker_tag, loaded=True)
                if ended:
                    st["final_done"] = True
                if not st["complete"]:
                    again.append(key)
            pending = again + pending
        return asked_for

    def shows(self, step: str = "s1", job: str = "build") -> str:
        return self.steps[(job, step)]["text"]


def _check_split(client: TestClient, secrets: dict[str, str], output: str, hidden: list[str]) -> None:
    """Write ``output`` in two updates split at every position, polling after each."""
    for cut in range(len(output) + 1):
        run_id = _add_run(client.app, secrets=secrets)
        browser = Browser(client, run_id)
        for piece in (output[:cut], output[cut:]):
            _write(client.app, run_id, piece)
            browser.poll()
            assert browser.complete[("build", "s1")]
            assert browser.shows() == _full_read(client.app, run_id), cut
        final = browser.shows()
        for value in hidden:
            assert value not in final, (cut, value)
        # The final response never holds a secret either.
        for value in hidden:
            assert value not in browser.bodies[-1], (cut, value)


# ---- Masking ----


def test_a_secret_split_at_every_position_stays_masked(client: TestClient) -> None:
    _check_split(client, {"ONE": SECRET}, f"token={SECRET} done\nnext line\n", [SECRET])


def test_a_secret_split_at_every_position_from_the_first_cursor(client: TestClient) -> None:
    """The first request (no cursor) gives exactly the masked text so far; the next one,
    with the cursor it gave, continues it, wherever the secret was split."""
    output = f"before\ntoken={SECRET} done\n"
    for cut in range(len(output) + 1):
        run_id = _add_run(client.app)
        _write(client.app, run_id, output[:cut])
        browser = Browser(client, run_id)
        first = browser.poll()[0]
        assert first["reset"] is True and first["complete"] is True, cut
        assert browser.shows() == _full_read(client.app, run_id), cut
        assert SECRET not in browser.bodies[-1], cut
        _write(client.app, run_id, output[cut:])
        browser.poll()
        assert browser.shows() == _full_read(client.app, run_id) == "before\ntoken=*** done\n"
        assert SECRET not in browser.bodies[-1], cut


def test_multi_line_secrets(client: TestClient) -> None:
    multi = "first-secret-line\nsecond-secret-line"
    _check_split(
        client, {"KEY": multi}, f"key:\n{multi}\nend\n",
        ["first-secret-line", "second-secret-line"],
    )


def test_overlapping_secrets(client: TestClient) -> None:
    one, two = "abcdefgh12345", "12345xyzzy"
    # Both secrets are masked even where they overlap (ACT-53).
    _check_split(client, {"ONE": one, "TWO": two}, f"x={one}xyzzy y={two}\n", [one, two, "xyzzy"])


def test_url_encoded_and_base64_secrets(client: TestClient) -> None:
    secret = "p@ss w/rd:42!"
    url = "p%40ss%20w%2Frd%3A42%21"
    b64 = base64.b64encode(secret.encode()).decode()
    assert SecretMasker([secret]).mask(f"{url} {b64}") == "*** ***"
    _check_split(client, {"PW": secret}, f"u={url}\nb={b64}\n", [url, b64])


def test_a_secret_added_mid_run_changes_the_masker(client: TestClient) -> None:
    later = "added-after-start"
    run_id = _add_run(client.app)
    browser = Browser(client, run_id)
    _write(client.app, run_id, f"a={later}\n")
    browser.poll()
    # Not a secret yet: a full read shows it too.
    assert browser.shows() == _full_read(client.app, run_id) == f"a={later}\n"
    assert browser.complete[("build", "s1")]

    svc = client.app.state.service
    repo = svc.db.get_repo_by_name("app")
    svc.update_repo_admin(
        repo["id"], name="app", git_url=repo["git_url"], credential_type="none",
        secrets_updates={"LATER": later},
    )
    # Nothing new was written, and the cursor is complete: the new masker still re-reads it.
    updates = browser.poll()
    assert updates[0]["reset"] is True
    assert browser.shows() == _full_read(client.app, run_id) == "a=***\n"
    assert later not in browser.bodies[-1]
    # And then it's unchanged again.
    assert browser.poll()[0]["text"] == ""


def test_the_page_loads_finished_steps_again_when_a_secret_is_added(client: TestClient) -> None:
    later = "added-after-start"
    run_id = _add_run(client.app)
    _write(client.app, run_id, f"a={later}\n", step="s0", status="passed")
    _write(client.app, run_id, "working\n")
    for i in range(45):
        _write(client.app, run_id, f"done {i} {later}\n", step=f"p{i:02d}", status="passed")
    page = Page(client, run_id)
    # The first poll loads every step, 20 at a time; then nothing while nothing changes.
    assert sorted(page.tick()) == sorted(page.steps)
    assert [len(batch) for batch in page.requests] == [20, 20, 7]
    assert page.shows("s0") == f"a={later}\n"
    assert page.tick() == []
    assert page.tick() == []

    svc = client.app.state.service
    repo = svc.db.get_repo_by_name("app")
    svc.update_repo_admin(
        repo["id"], name="app", git_url=repo["git_url"], credential_type="none",
        secrets_updates={"LATER": later},
    )
    # The run details' masker tag changed: every step is loaded again, 20 at a time.
    asked = page.tick()
    assert sorted(asked) == sorted(page.steps)
    assert [len(batch) for batch in page.requests[-3:]] == [20, 20, 7]
    for job, step in page.steps:
        assert page.shows(step, job) == _full_read(client.app, run_id, step, job), step
        assert later not in page.shows(step, job)
    assert page.shows("s0") == "a=***\n"
    # Then nothing again.
    assert page.tick() == []


def test_the_page_stops_loading_after_the_run_ends(client: TestClient) -> None:
    run_id = _add_run(client.app)
    _write(client.app, run_id, "working\n")
    _write(client.app, run_id, "done\n", step="s0", status="passed")
    page = Page(client, run_id)
    assert sorted(page.tick()) == [("build", "s0"), ("build", "s1")]
    assert page.tick() == []
    # The run ends with a step still marked running (cancelled, or the runner stopped).
    _write(client.app, run_id, "late\n")
    _set_status(client.app, run_id, "cancelled")
    assert sorted(page.tick()) == [("build", "s0"), ("build", "s1")]
    assert page.shows() == _full_read(client.app, run_id) == "working\nlate\n"
    # Every step once more, then nothing: the page stops polling.
    assert page.tick() == []


def test_the_masker_tag_is_the_one_inside_every_cursor(client: TestClient) -> None:
    run_id = _add_run(client.app)
    _write(client.app, run_id, "hello\n")
    tag = client.get(f"/admin/api/runs/{run_id}").json()["masker_tag"]
    resp = _logs(client, run_id, [{"job_id": "build", "step_id": "s1", "cursor": None}])
    signer: LogCursorSigner = client.app.state.log_cursors
    cursor = resp.json()["steps"][0]["cursor"]
    parsed = signer.verify(cursor, run_id=run_id, job_id="build", step_id="s1")
    assert parsed is not None and parsed.masker_tag.hex() == tag
    masker = client.app.state.service.build_masker_for_repo(
        client.app.state.service.db.get_repo_by_name("app")
    )
    assert tag != masker.fingerprint() and masker.fingerprint() not in resp.text


def test_the_first_load_is_exactly_the_masked_text(client: TestClient) -> None:
    """CR, a leading newline, HTML characters, NEL and NUL all arrive as stored (JSON keeps
    them all), and match a full masked read."""
    run_id = _add_run(client.app)
    exact = f"\nfirst\r\nsecond\rthird <&> \u0085 {SECRET}\n"
    _write(client.app, run_id, exact)
    _write(client.app, run_id, "a\0b\n", step="nul")
    page = Page(client, run_id)
    page.tick()
    masked = exact.replace(SECRET, "***")
    assert page.shows() == _full_read(client.app, run_id) == masked
    assert page.shows("nul") == _full_read(client.app, run_id, "nul") == "a\0b\n"
    assert all(st["complete"] and st["cursor"] for st in page.steps.values())
    # Nothing changed: nothing is loaded again, and the text stays exact.
    assert page.tick() == []
    assert page.shows() == masked


def test_random_writes_always_match_a_full_masked_read(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    secrets = {"A": SECRET, "B": "line-one-secret\nline-two-secret", "C": "sh0rt!"}
    pool = [SECRET, "line-one-secret", "line-two-secret", "sh0rt!", "é😀𝄞", "plain ", "\n", "x"]
    rng = random.Random(43)
    for case in range(12):
        monkeypatch.setattr(live_logs, "MAX_LOG_RESPONSE_BYTES", rng.choice([3, 7, 50, 10**6]))
        run_id = _add_run(client.app, secrets=secrets)
        browser = Browser(client, run_id)
        text = "".join(rng.choice(pool) for _ in range(40))
        pos = 0
        while pos < len(text):
            step = rng.randint(1, 9)
            _write(client.app, run_id, text[pos : pos + step])
            pos += step
            browser.poll()
            full = _full_read(client.app, run_id)
            # Capped: a prefix of the full read, and all of it once complete.
            assert full.startswith(browser.shows()), case
            if browser.complete[("build", "s1")]:
                assert browser.shows() == full
        browser.poll_until_complete()
        assert browser.shows() == _full_read(client.app, run_id)
        for value in (SECRET, "line-one-secret", "line-two-secret", "sh0rt!"):
            assert value not in browser.shows()


# ---- Cursors ----


def test_cursors_are_signed_and_bound_to_their_run_and_step(client: TestClient) -> None:
    run_a = _add_run(client.app)
    run_b = _add_run(client.app)
    for run_id in (run_a, run_b):
        _write(client.app, run_id, "one\n")
        _write(client.app, run_id, "two\n", step="s2")
    a = Browser(client, run_a)
    a.poll(("build", "s1"), ("build", "s2"))
    good = a.cursor[("build", "s1")]
    assert _logs(client, run_a, [{"job_id": "build", "step_id": "s1", "cursor": good}]).json()[
        "steps"
    ][0] == {
        "job_id": "build", "step_id": "s1", "found": True, "deferred": False, "text": "",
        "reset": False, "cursor": good, "complete": True, "log_chars": 4,
    }

    raw = base64.urlsafe_b64decode(good + "=" * (-len(good) % 4))
    flipped = bytes([raw[0]]) + bytes([raw[1] ^ 1]) + raw[2:]
    other_key = LogCursorSigner(b"k" * 32)
    from act_ci.log_cursors import LogCursor

    forged = other_key.sign(
        LogCursor(offset=4, prefix_tag=b"\0" * 16, log_chars=4, cleared=False, complete=True,
                  masker_tag=b"\0" * 16),
        run_id=run_a, job_id="build", step_id="s1",
    )
    bad = {
        "tampered": base64.urlsafe_b64encode(flipped).rstrip(b"=").decode(),
        "other key": forged,
        "other step": a.cursor[("build", "s2")],
        "empty": "",
        "garbage": "not a cursor",
        "too short": good[:-2],
        "non-ascii": "é" * len(good),
    }
    for name, cursor in bad.items():
        update = _logs(
            client, run_a, [{"job_id": "build", "step_id": "s1", "cursor": cursor}]
        ).json()["steps"][0]
        # Treated as no cursor: the whole text again, from the start.
        assert (update["reset"], update["text"]) == (True, "one\n"), name

    # Another run's cursor for the same job and step.
    update = _logs(client, run_b, [{"job_id": "build", "step_id": "s1", "cursor": good}]).json()
    assert (update["steps"][0]["reset"], update["steps"][0]["text"]) == (True, "one\n")


def test_nothing_sent_holds_the_raw_masker_fingerprint(client: TestClient) -> None:
    run_id = _add_run(client.app)
    _write(client.app, run_id, f"x={SECRET}\n")
    svc = client.app.state.service
    masker = svc.build_masker_for_repo(svc.db.get_repo_by_name("app"))
    fingerprint = masker.fingerprint()
    browser = Browser(client, run_id)
    browser.poll()
    browser.poll()
    details = client.get(f"/admin/api/runs/{run_id}").text
    report = client.get(f"/admin/api/runs/{run_id}/report").text
    cursors = [c for c in browser.cursor.values() if c]
    assert cursors
    for sent in (details, report, *browser.bodies):
        assert fingerprint not in sent and fingerprint.upper() not in sent
        assert SECRET not in sent
    raw_fp = bytes.fromhex(fingerprint)
    for cursor in cursors:
        decoded = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        for start in range(0, len(raw_fp) - 7):
            assert raw_fp[start : start + 8] not in decoded


def test_a_capped_step_finishes_over_several_polls(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(live_logs, "MAX_LOG_RESPONSE_BYTES", 1000)
    run_id = _add_run(client.app)
    _write(client.app, run_id, "".join(f"line {i:04d} {SECRET}\n" for i in range(300)))
    _set_status(client.app, run_id, "passed")  # log_chars won't change between polls
    browser = Browser(client, run_id)
    polls = browser.poll_until_complete()
    full = _full_read(client.app, run_id)
    assert polls == -(-len(full.encode()) // 1000)
    assert browser.shows() == full
    assert all(len(json.loads(b)["steps"][0]["text"].encode()) <= 1000 for b in browser.bodies)
    assert sum(json.loads(b)["steps"][0]["reset"] for b in browser.bodies) == 1
    assert browser.poll()[0]["text"] == ""


def test_the_byte_cap_never_splits_a_character() -> None:
    text = "a😀é𝄞\x00\r\n z"
    for budget in range(0, 12):
        pos, pieces = 0, []
        while pos < len(text):
            piece = cut_piece(text, pos, budget)
            assert piece, budget
            assert len(piece.encode()) <= max(budget, 4)
            pieces.append(piece)
            pos += len(piece)
        assert "".join(pieces) == text


@pytest.mark.parametrize("budget", [1, 3, 5, 1000])
def test_emoji_and_non_bmp_characters(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, budget: int
) -> None:
    monkeypatch.setattr(live_logs, "MAX_LOG_RESPONSE_BYTES", budget)
    run_id = _add_run(client.app)
    browser = Browser(client, run_id)
    for piece in ("😀 é ", "𝄞\x00\r\n", f"{SECRET[:3]}", f"{SECRET[3:]}✓ end"):
        _write(client.app, run_id, piece)
        browser.poll_until_complete()
        assert browser.shows() == _full_read(client.app, run_id)
    assert browser.shows() == "😀 é 𝄞\x00\r\n***✓ end"


def _clear_logs(app: FastAPI, marker: str) -> None:
    app.state.service.db.clear_run_logs_older_than("9999-01-01T00:00:00Z", marker)


@pytest.mark.parametrize("same_length", [False, True])
def test_cleared_logs_start_again(client: TestClient, same_length: bool) -> None:
    marker = f"{LOG_CLEARED_PREFIX} on 2026-12-09: logs older than 7 days were removed.]\n"
    old = "x" * len(marker) if same_length else "old output\n"
    run_id = _add_run(client.app)
    _write(client.app, run_id, old, status="passed")
    _set_status(client.app, run_id, "passed")
    browser = Browser(client, run_id)
    browser.poll()
    assert browser.complete[("build", "s1")] and browser.shows() == old
    assert browser.poll()[0]["text"] == ""  # unchanged

    _clear_logs(client.app, marker)
    assert _full_read(client.app, run_id) == marker
    updates = browser.poll()
    assert (updates[0]["reset"], updates[0]["text"]) == (True, marker)
    assert browser.shows() == marker
    assert browser.poll()[0]["text"] == ""  # and unchanged again


def test_two_mib_limit_and_late_output(client: TestClient) -> None:
    run_id = _add_run(client.app)
    browser = Browser(client, run_id)
    block = (f"{SECRET} " + "y" * 1000 + "\n") * 1024
    stored = 0
    while stored < MAX_STEP_LOG_CHARS:
        _write(client.app, run_id, block)
        stored += len(block)
        browser.poll_until_complete()
        assert browser.shows() == _full_read(client.app, run_id)
    assert browser.shows().endswith(STEP_LOG_TRUNCATION_MARKER)
    assert SECRET not in browser.shows()

    # Output after the limit isn't stored: nothing changes.
    _write(client.app, run_id, "more\n", status="passed")
    assert browser.poll()[0]["text"] == ""

    # Late output after a step finished (under the limit) still arrives.
    _write(client.app, run_id, "late line\n", step="s2", status="passed")
    browser.poll(("build", "s2"))
    _set_status(client.app, run_id, "passed")
    _write(client.app, run_id, "later still\n", step="s2")
    updates = browser.poll(("build", "s2"))
    assert (updates[0]["reset"], updates[0]["text"]) == (False, "later still\n")
    assert browser.shows("s2") == "late line\nlater still\n"


def test_one_kilobyte_of_new_output_in_a_two_mib_step_is_a_small_update(
    client: TestClient,
) -> None:
    run_id = _add_run(client.app)
    _write(client.app, run_id, ("z" * 1023 + "\n") * 2047)
    browser = Browser(client, run_id)
    browser.poll_until_complete()  # more than one response holds
    assert browser.shows() == _full_read(client.app, run_id)
    _write(client.app, run_id, "n" * 1023 + "\n")
    details = client.get(f"/admin/api/runs/{run_id}")
    browser.poll()
    assert browser.shows() == _full_read(client.app, run_id)
    assert len(browser.bodies[-1].encode()) < 10 * 1024
    assert len(details.content) < 10 * 1024


def test_steps_over_the_read_limit_wait_for_the_next_request(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(live_logs, "MAX_LOG_READ_CHARS", 10)
    run_id = _add_run(client.app)
    steps = [("build", f"s{i}") for i in range(3)]
    for _, step in steps:
        _write(client.app, run_id, f"output of {step}\n", step=step)
    browser = Browser(client, run_id)
    first = browser.poll(*steps)
    assert [u["deferred"] for u in first] == [False, True, True]
    assert [u["complete"] for u in first] == [True, False, False]
    browser.poll_until_complete(*steps)
    for _, step in steps:
        assert browser.shows(step) == f"output of {step}\n"


def test_unknown_steps_runs_and_bad_requests(client: TestClient) -> None:
    run_id = _add_run(client.app)
    _write(client.app, run_id, "x\n")
    update = _logs(client, run_id, [{"job_id": "build", "step_id": "nope", "cursor": None}])
    assert update.json()["steps"][0]["found"] is False
    for path in ("", "/report", "/logs?steps=" + json.dumps([{"job_id": "a", "step_id": "b"}])):
        resp = client.get(f"/admin/api/runs/run_missing{path}")
        assert resp.status_code == 404, path
        assert resp.json() == {"detail": "Run 'run_missing' not found", "code": "not_found"}
    too_many = [{"job_id": "b", "step_id": f"s{i}"} for i in range(21)]
    bad_params = [
        "not json", "{}", "[]", json.dumps(too_many), json.dumps([1]),
        json.dumps([{"job_id": "b"}]), json.dumps([{"job_id": "b", "step_id": ""}]),
        json.dumps([{"job_id": "b", "step_id": "s", "cursor": 5}]),
        json.dumps([{"job_id": "b", "step_id": "s"}, {"job_id": "b", "step_id": "s"}]),
        # Lone surrogates can't be stored or sent back (they gave a 500).
        json.dumps([{"job_id": "\ud800", "step_id": "s", "cursor": None}]),
        json.dumps([{"job_id": "b", "step_id": "s\udfff", "cursor": None}]),
        # Deep nesting can make the JSON parser raise RecursionError.
        "[" * 10_000 + "]" * 10_000,
        "[{" * 5_000,
    ]
    for param in bad_params:
        resp = client.get(f"/admin/api/runs/{run_id}/logs", params={"steps": param})
        assert resp.status_code == 422, param
        assert resp.json()["code"] == "invalid_request"
        assert resp.headers["cache-control"] == "no-store"


def test_deep_nesting_is_refused_before_parsing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from act_ci import admin_api

    run_id = _add_run(client.app)
    parsed: list[str] = []
    monkeypatch.setattr(
        admin_api, "json", SimpleNamespace(loads=lambda raw: parsed.append(raw) or json.loads(raw))
    )
    url = f"/admin/api/runs/{run_id}/logs"
    for raw in ("[" * 10_000 + "]" * 10_000, '[{"job_id": "b", "step_id": "s", "cursor": [[]]}]'):
        resp = client.get(url, params={"steps": raw})
        assert resp.status_code == 422 and resp.json()["code"] == "invalid_request", raw
    assert parsed == []
    # Brackets inside strings, and escaped quotes and backslashes, don't count.
    shallow = r'[{"job_id": "[[[[\"[[", "step_id": "s\\", "cursor": null}]'
    resp = client.get(url, params={"steps": shallow})
    assert resp.status_code == 200 and resp.json()["steps"][0]["job_id"] == '[[[["[['
    assert resp.json()["steps"][0]["step_id"] == "s\\"
    assert parsed == [shallow]

    def recursion(raw: str) -> Any:
        raise RecursionError

    monkeypatch.setattr(admin_api, "json", SimpleNamespace(loads=recursion))
    resp = client.get(url, params={"steps": STEPS_ONE})
    assert resp.status_code == 422 and resp.json()["code"] == "invalid_request"


# ---- Run details and report ----


def _record_sql(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    statements: list[str] = []
    db = app.state.service.db
    real = db._connect

    def connect() -> sqlite3.Connection:
        conn = real()
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(db, "_connect", connect)
    return statements


def test_polling_run_details_reads_no_log_chunks(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = _add_run(client.app)
    _write(client.app, run_id, "x" * 100_000, status="passed")
    _write(client.app, run_id, "y" * 10, step="s2", job="test")
    statements = _record_sql(client.app, monkeypatch)
    data = client.get(f"/admin/api/runs/{run_id}").json()
    assert statements and not [s for s in statements if "run_step_log_chunks" in s]
    assert data["run"]["id"] == run_id and data["run"]["status"] == "running"
    assert [(j["job_id"], j["status"]) for j in data["jobs"]] == [
        ("build", "passed"), ("test", "running"),
    ]
    step = data["jobs"][0]["steps"][0]
    assert step["log_chars"] == 100_000 and step["status"] == "passed"
    assert "log" not in step and step["step_name"] == "Step s1"


def test_an_idle_running_page_reads_no_log_chunks(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = _add_run(client.app)
    _write(client.app, run_id, "x" * 100_000)
    browser = Browser(client, run_id)
    browser.poll()
    statements = _record_sql(client.app, monkeypatch)
    client.get(f"/admin/api/runs/{run_id}")
    assert browser.poll()[0]["text"] == ""
    assert statements and not [s for s in statements if "run_step_log_chunks" in s]


def test_job_status_comes_from_step_metadata(client: TestClient) -> None:
    run_id = _add_run(client.app)
    cases = {"a": ["passed", "running"], "b": ["passed", "failed"], "c": ["skipped", "skipped"],
             "d": ["cancelled", "passed"], "e": ["passed", "passed"]}
    for job, statuses in cases.items():
        for i, status in enumerate(statuses):
            _write(client.app, run_id, "", job=job, step=f"{job}{i}", status=status)
    data = client.get(f"/admin/api/runs/{run_id}").json()
    logs = client.app.state.service.get_run_logs(ADMIN_PRINCIPAL, run_id)
    assert {j["job_id"]: j["status"] for j in data["jobs"]} == {
        j.job_id: j.status for j in logs.jobs
    } == {"a": "running", "b": "failed", "c": "skipped", "d": "cancelled", "e": "passed"}


def test_steps_carry_the_order_they_ran_in_across_jobs(client: TestClient) -> None:
    """Plain output follows the order steps started, across jobs, as the Jinja page's combined
    log did (``list_run_steps`` by ``seq``); run details group them by job, so each has its seq."""
    run_id = _add_run(client.app)
    order = [("a", "a1"), ("b", "b1"), ("a", "a2"), ("c", "c1"), ("b", "b2")]
    for job, step in order:
        _write(client.app, run_id, f"{step}\n", job=job, step=step, status="passed")
    data = client.get(f"/admin/api/runs/{run_id}").json()
    steps = [s for j in data["jobs"] for s in j["steps"]]
    assert [s["step_id"] for s in steps] == ["a1", "a2", "b1", "b2", "c1"]
    by_seq = sorted(steps, key=lambda s: s["seq"])
    assert [(s["job_id"], s["step_id"]) for s in by_seq] == order
    assert len({s["seq"] for s in steps}) == len(order)


def test_open_as_text_serves_a_step_or_the_whole_run_as_masked_plain_text(client: TestClient) -> None:
    """"Open as text" (long logs): the browser's own find and save work on it. Never HTML."""
    run_id = _add_run(client.app)
    for job, step, text in [("a", "a1", f"one {SECRET}\n"), ("b", "b1", "<script>alert(1)</script>\n"),
                            ("a", "a2", "two\n"), ("b", "b2", "")]:
        client.app.state.service.db.upsert_step_log(
            run_id, job_id=job, job_name=f"Job {job.upper()} {SECRET}", step_id=step,
            step_name=f"Step {step}", status="passed", append_text=text,
        )
    one = client.get(f"/admin/api/runs/{run_id}/log.txt", params={"job_id": "a", "step_id": "a1"})
    assert one.status_code == 200
    assert one.text == "one ***\n" == _full_read(client.app, run_id, "a1", "a")
    for resp in (one, client.get(f"/admin/api/runs/{run_id}/log.txt")):
        assert resp.headers["content-type"] == "text/plain; charset=utf-8"
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["cache-control"] == "no-store"
        assert resp.headers["content-security-policy"] == "default-src 'none'; sandbox"
    # The whole run: Plain output's text, in the order the steps ran, across jobs.
    whole = client.get(f"/admin/api/runs/{run_id}/log.txt").text
    assert whole == (
        "=== [Job A *** / Step a1] ===\none ***\n\n"
        "=== [Job B *** / Step b1] ===\n<script>alert(1)</script>\n\n"
        "=== [Job A *** / Step a2] ===\ntwo\n"
    )
    assert SECRET not in whole
    missing = client.get(f"/admin/api/runs/{run_id}/log.txt", params={"job_id": "a", "step_id": "nope"})
    assert (missing.status_code, missing.json()["code"]) == (404, "not_found")
    assert client.get("/admin/api/runs/run_missing/log.txt").status_code == 404
    half = client.get(f"/admin/api/runs/{run_id}/log.txt", params={"job_id": "a"})
    assert (half.status_code, half.json()["code"]) == (422, "invalid_request")


def test_the_whole_run_as_text_is_streamed_one_step_at_a_time(client: TestClient) -> None:
    """A run's whole log can be hundreds of MiB: it's read, masked and sent a step at a time, so
    memory stays about one step's, not the whole log twice."""
    import tracemalloc

    run_id = _add_run(client.app)
    step_text = (f"x{SECRET}" + "y" * 1000 + "\n") * 1000  # about 1 MiB each
    for i in range(8):
        _write(client.app, run_id, step_text, step=f"s{i}", status="passed")
    resp = client.get(f"/admin/api/runs/{run_id}/log.txt")
    assert resp.status_code == 200
    assert "content-length" not in resp.headers  # streamed
    assert SECRET not in resp.text and resp.text.count("=== [Build / Step s") == 8
    plan = live_logs.run_log_text(client.app.state.service, run_id)
    tracemalloc.start()
    try:
        sent = 0
        for step in plan.steps:
            sent += len(plan.piece(step))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert sent > 8 * len(step_text) * 0.9
    assert peak < 4 * len(step_text), f"peak {peak} for steps of {len(step_text)}"


def test_a_read_failing_partway_through_the_streamed_log_is_marked_and_logged(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Once the text is streaming, an error can't become a 500: the cut must show in the text
    (the browser would show a dropped stream as the whole log), and the server logs it."""
    run_id = _add_run(client.app)
    for i in range(6):
        _write(client.app, run_id, f"output of step {i}\n", step=f"s{i}", status="passed")
    real = live_logs.RunLogText.piece

    def piece(self: live_logs.RunLogText, step: dict[str, Any]) -> str:
        if step["step_id"] == "s3":
            raise sqlite3.OperationalError("disk I/O error")
        return real(self, step)

    monkeypatch.setattr(live_logs.RunLogText, "piece", piece)
    with caplog.at_level("ERROR"):
        resp = client.get(f"/admin/api/runs/{run_id}/log.txt")
    assert resp.status_code == 200
    assert resp.text.endswith("output of step 2\n\n[Act-CI: the log could not be read past this point]\n")
    assert "step 3" not in resp.text and "step 4" not in resp.text
    assert any("disk I/O error" in r.getMessage() or (r.exc_info and "disk I/O error" in str(r.exc_info[1]))
               for r in caplog.records), caplog.records


def test_a_step_whose_log_is_gone_says_so(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run's logs were cleared or deleted while the text was being sent."""
    run_id = _add_run(client.app)
    for i in range(3):
        _write(client.app, run_id, f"output of step {i}\n", step=f"s{i}", status="passed")
    db = client.app.state.service.db
    real = db.get_step_log
    monkeypatch.setattr(db, "get_step_log", lambda r, j, s: None if s == "s1" else real(r, j, s))
    text = client.get(f"/admin/api/runs/{run_id}/log.txt").text
    assert text == (
        "=== [Build / Step s0] ===\noutput of step 0\n\n"
        "=== [Build / Step s1] ===\n[Act-CI: this step's log is no longer available]\n\n"
        "=== [Build / Step s2] ===\noutput of step 2\n"
    )


def test_report_has_failures_and_artifacts(client: TestClient) -> None:
    run_id = _add_run(client.app)
    _write(client.app, run_id, f"FAILED test_x - {SECRET}\n", status="failed")
    _set_status(client.app, run_id, "failed")
    data = client.get(f"/admin/api/runs/{run_id}/report").json()
    assert data["failures"]["run_id"] == run_id
    assert data["failures_text"] and SECRET not in json.dumps(data)
    assert data["artifacts"]["run_id"] == run_id and data["artifacts"]["files"] == []
    passed = _add_run(client.app)
    _write(client.app, passed, "ok\n", status="passed")
    assert client.get(f"/admin/api/runs/{passed}/report").json()["failures"] is None


def test_replacement_workflow_is_masked(client: TestClient) -> None:
    svc = client.app.state.service
    run_id = _add_run(client.app)
    payload = svc.secret_box.encrypt_str(
        json.dumps({"overlay": {"a.txt": SECRET}, "replacement_workflow": f"env: {SECRET}\n"})
    )
    with svc.db.connection(write=True) as conn:
        conn.execute(
            "UPDATE runs SET encrypted_payload = ?, has_overlay = 1, has_replacement_workflow = 1"
            " WHERE id = ?",
            (payload, run_id),
        )
    data = client.get(f"/admin/api/runs/{run_id}").json()
    assert data["replacement_workflow"] == "env: ***\n"
    assert data["run"]["overlay_files"] == ["a.txt"]
    assert SECRET not in json.dumps(data)


def test_the_first_logs_request_gives_every_step_a_cursor(client: TestClient) -> None:
    """With no cursor, every step (an empty one too) gets its whole text and a complete cursor,
    while the run is active and after it ends; run details give each step's stored length."""
    for status in ("running", "passed"):
        run_id = _add_run(client.app)
        _write(client.app, run_id, "hello\n")
        _write(client.app, run_id, "", step="s2")
        _set_status(client.app, run_id, status)
        steps = {s["step_id"]: s for j in client.get(f"/admin/api/runs/{run_id}").json()["jobs"]
                 for s in j["steps"]}
        assert (steps["s1"]["log_chars"], steps["s2"]["log_chars"]) == (6, 0)
        resp = _logs(client, run_id, [
            {"job_id": "build", "step_id": "s1", "cursor": None},
            {"job_id": "build", "step_id": "s2", "cursor": None},
        ])
        got = {u["step_id"]: u for u in resp.json()["steps"]}
        assert (got["s1"]["text"], got["s1"]["log_chars"]) == ("hello\n", 6)
        assert (got["s2"]["text"], got["s2"]["log_chars"]) == ("", 0)
        for u in got.values():
            assert u["found"] and u["reset"] and u["complete"], status
            assert re.fullmatch(r"[A-Za-z0-9_-]+", u["cursor"]), status
