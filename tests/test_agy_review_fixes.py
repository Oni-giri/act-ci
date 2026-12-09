"""Regression tests for the external review of 0.4.0 (agy findings F-01 to F-15).

Each test is the review's probe, made smaller where it could be; each fails on 0.4.0.
"""

from __future__ import annotations

import bz2
import dataclasses
import io
import struct
import tracemalloc
import zipfile
import zlib
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from act_ci import artifact_reports
from act_ci.app import create_app
from act_ci.artifact_reports import iter_artifact_reports
from act_ci.config import load_settings
from act_ci.failed_tests import summarize_log, summarize_report


def _app(tmp_path: Path, **overrides: Any) -> Any:
    cfg = dataclasses.replace(
        load_settings(),
        data_dir=tmp_path / "data",
        enable_worker=False,
        docker_binary="nonexistent-docker-cli",
        master_key_env="agy-review-master-key-minimum-32-bytes",
        csrf_secret_env="agy-review-csrf-secret-minimum-32-bytes",
        **overrides,
    )
    return create_app(cfg)


def _new_run(db: Any, repo: dict[str, Any], **kwargs: Any) -> str:
    args: dict[str, Any] = dict(
        repo_id=repo["id"], repo_name=repo["name"], requested_ref="main", workflow_path=None,
        event_name=None, is_private=False, has_overlay=False, has_replacement_workflow=False,
        encrypted_payload="", callback_url=None, triggered_by="admin-ui",
    )
    args.update(kwargs)
    return str(db.create_run(**args)["id"])


# ---- F-01: the account-wide Git credential is masked on pages and in API answers ----


GLOBAL_PAT = "ghp_GlobalAccountGitTokenSecret_987654"


def test_global_git_credential_is_masked_in_failures_and_artifact_lists(tmp_path: Path) -> None:
    app = _app(tmp_path, artifacts_max_mb=20, artifacts_run_max_mb=10)
    svc = app.state.service
    svc.set_global_git_credential_admin(credential_type="token", credential_value=GLOBAL_PAT)
    repo = svc.create_repo_admin(
        name="service-a", git_url="https://github.com/example/service-a.git",
        credential_type="global",
    )
    run_id = _new_run(svc.db, repo)
    svc.db.upsert_step_log(
        run_id, job_id="test", job_name="Test", step_id="1", step_name="Run suite",
        status="failed", exit_code=1, append_text="test suite failed\n",
    )
    svc.db.finish_run(run_id, status="failed", exit_code=1, error_message="Workflow failed")
    report_dir = tmp_path / "uploads" / "1" / f"report-{GLOBAL_PAT}"
    report_dir.mkdir(parents=True)
    (report_dir / "junit.xml").write_text(
        '<testsuite name="s" tests="1" failures="1"><testcase classname="pkg" name="t">'
        f'<failure message="clone https://x:{GLOBAL_PAT}@github.com/ failed">{GLOBAL_PAT}'
        "</failure></testcase></testsuite>"
    )
    assert svc.artifact_store().collect(run_id, tmp_path / "uploads").files == 1
    _, viewer = svc.create_token(name="viewer", role="viewer")
    headers = {"Authorization": f"Bearer {viewer}"}
    with TestClient(app) as client:
        failures = client.get(f"/api/v1/runs/{run_id}/failures", headers=headers)
        artifacts = client.get(f"/api/v1/runs/{run_id}/artifacts", headers=headers)
    assert failures.status_code == 200 and artifacts.status_code == 200
    assert "pkg.t" in failures.text
    assert GLOBAL_PAT not in failures.text
    assert GLOBAL_PAT not in artifacts.text
    assert GLOBAL_PAT not in svc.build_global_masker().mask(GLOBAL_PAT)


# ---- F-02: zip end records can't hide a large central directory ----


class _Kept:
    def __init__(self, data: bytes) -> None:
        self.id = 1
        self.run_id = "run_x"
        self.artifact = "reports"
        self.path = "reports.zip"
        self.size_bytes = len(data)


class _Store:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def list_files(self, run_id: str) -> list[_Kept]:
        return [_Kept(self.data)]

    def open_file(self, kept: _Kept) -> io.BytesIO:
        return io.BytesIO(self.data)


def _reports(data: bytes) -> list[str]:
    return [r.file_name for r in iter_artifact_reports(_Store(data), "run_x")]  # type: ignore[arg-type]


def _zip_with_entries(count: int) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        z.writestr("junit.xml", '<testsuite><testcase name="t"><failure/></testcase></testsuite>')
        for i in range(count):
            z.writestr(f"p{i}.txt", b"")
    return buf.getvalue()


def _end_record(data: bytes) -> tuple[int, int, int, int]:
    pos = data.rfind(b"PK\x05\x06")
    _sig, _d, _ds, _de, entries, size, offset, _c = struct.unpack(
        "<4sHHHHIIH", data[pos : pos + 22]
    )
    return pos, entries, size, offset


def test_zip64_record_without_sentinels_cant_hide_the_directory_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(artifact_reports, "MAX_ZIP_DIRECTORY_ENTRIES", 10)
    monkeypatch.setattr(artifact_reports, "MAX_ZIP_DIRECTORY_BYTES", 500)
    raw = _zip_with_entries(25)
    assert _reports(raw) == []  # too large, read honestly
    pos, entries, size, offset = _end_record(raw)
    # A zip64 end record with the real directory, and a normal end record that claims a tiny
    # one without the 0xFFFF / 0xFFFFFFFF markers. zipfile still uses the zip64 record.
    zip64 = struct.pack(
        "<4sQHHIIQQQQ", b"PK\x06\x06", 44, 45, 45, 0, 0, entries, entries, size, offset
    )
    locator = struct.pack("<4sIQI", b"PK\x06\x07", 0, pos, 1)
    small = struct.pack("<4sHHHHIIH", b"PK\x05\x06", 0, 0, 1, 1, 50, 0xFFFFFFFF, 0)
    crafted = raw[:pos] + zip64 + locator + small
    with zipfile.ZipFile(io.BytesIO(crafted)) as z:
        assert len(z.infolist()) == 26
    assert _reports(crafted) == []


def test_end_record_with_too_few_entries_cant_hide_a_long_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(artifact_reports, "MAX_ZIP_DIRECTORY_ENTRIES", 10)
    raw = _zip_with_entries(25)
    pos, _entries, size, offset = _end_record(raw)
    spoofed = raw[:pos] + struct.pack("<4sHHHHIIH", b"PK\x05\x06", 0, 0, 1, 1, size, offset, 0)
    with zipfile.ZipFile(io.BytesIO(spoofed)) as z:
        assert len(z.infolist()) == 26  # zipfile reads by size, not by count
    assert _reports(spoofed) == []


def test_directory_larger_than_the_end_record_says_isnt_parsed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whatever the end records say, zipfile may only read what was checked (plus the end
    records and a comment: about 130 KB)."""
    monkeypatch.setattr(artifact_reports, "MAX_ZIP_DIRECTORY_BYTES", 500)
    raw = _zip_with_entries(4000)  # a 220 KB directory
    monkeypatch.setattr(artifact_reports, "zip_directory_size", lambda handle: (1, 50))
    assert _reports(raw) == []
    assert _reports(_zip_with_entries(2)) == ["junit.xml"]


# ---- F-03: zip entries are unpacked within the run's byte budget ----


def _raw_zip(method: int, compressed: bytes, claimed_size: int, crc: int, count: int = 1) -> bytes:
    name = b"report.xml"
    version = 46 if method == zipfile.ZIP_BZIP2 else 20
    local = struct.pack(
        "<4sHHHHHIIIHH", b"PK\x03\x04", version, 0, method, 0, 0, crc,
        len(compressed), claimed_size, len(name), 0,
    ) + name
    body = local + compressed
    entry = struct.pack(
        "<4sHHHHHHIIIHHHHHII", b"PK\x01\x02", version, version, 0, method, 0, 0, crc,
        len(compressed), claimed_size, len(name), 0, 0, 0, 0, 0, 0,
    ) + name
    directory = entry * count  # every entry points at the same data
    end = struct.pack(
        "<4sHHHHIIH", b"PK\x05\x06", 0, 0, count, count, len(directory), len(body), 0
    )
    return body + directory + end


def test_bzip2_entries_arent_unpacked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(artifact_reports, "MAX_REPORT_BYTES", 4096)
    monkeypatch.setattr(artifact_reports, "MAX_TOTAL_BYTES", 8192)
    zeros = b"\0" * (8 * 1024 * 1024)
    compressed = bz2.compress(zeros, 9)
    assert len(compressed) < 256
    data = _raw_zip(zipfile.ZIP_BZIP2, compressed, 16, zlib.crc32(zeros[:16]))
    tracemalloc.start()
    try:
        _reports(data)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 1024 * 1024, f"peak {peak // 1024} KB"


def test_entries_that_fail_their_checksum_still_use_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limit, total = 32 * 1024, 64 * 1024
    monkeypatch.setattr(artifact_reports, "MAX_REPORT_BYTES", limit)
    monkeypatch.setattr(artifact_reports, "MAX_TOTAL_BYTES", total)
    payload = b"A" * limit
    deflate = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
    compressed = deflate.compress(payload) + deflate.flush()
    bad_crc = zlib.crc32(payload) ^ 0xFFFFFFFF
    data = _raw_zip(zipfile.ZIP_DEFLATED, compressed, limit, bad_crc, count=20)
    unpacked = 0
    real_crc32 = zlib.crc32

    def counting_crc32(chunk: bytes, value: int = 0) -> int:
        nonlocal unpacked
        unpacked += len(chunk)
        return real_crc32(chunk, value)

    monkeypatch.setattr(artifact_reports.zipfile, "crc32", counting_crc32)
    with pytest.warns(UserWarning):  # zipfile warns about overlapping entries
        assert _reports(data) == []
    assert unpacked <= total + limit, unpacked


def test_deflated_and_stored_reports_are_still_read() -> None:
    xml = '<testsuite><testcase name="t"><failure/></testcase></testsuite>'
    for method in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", method) as z:
            z.writestr("junit.xml", xml)
        assert _reports(buf.getvalue()) == ["junit.xml"]


# ---- F-14: JUnit XML printed to a log, with a testsuite inside a testsuite ----


NESTED_JUNIT = """\
<testsuite name="outer" tests="2" failures="2">
  <testsuite name="inner" tests="1" failures="1">
    <testcase classname="pkg.Inner" name="test_inner_fail"><failure message="a"/></testcase>
  </testsuite>
  <testsuite name="empty"/>
  <testcase classname="pkg.Outer" name="test_outer_fail"><failure message="b"/></testcase>
</testsuite>
"""


def test_printed_junit_with_nested_testsuites_keeps_every_failure() -> None:
    expected = ["pkg.Inner.test_inner_fail", "pkg.Outer.test_outer_fail"]
    report = summarize_report("junit.xml", NESTED_JUNIT.encode())
    assert report is not None and [t.name for t in report.failed] == expected
    log = summarize_log("cat junit.xml\n" + NESTED_JUNIT + "done\n" + NESTED_JUNIT)
    assert [t.name for t in log.failed] == expected


def test_printed_junit_end_search_stays_linear() -> None:
    # Many start tags without an end: each is looked at once.
    text = "<testsuite " * 200_000 + ">"
    import time

    started = time.perf_counter()
    summarize_log(text)
    assert time.perf_counter() - started < 2.0


# ---- F-09: a file that's too large for the run doesn't delete older runs' artifacts ----


def test_dropped_gzip_upload_doesnt_evict_older_runs(tmp_path: Path) -> None:
    import gzip

    from act_ci.artifacts import ArtifactStore
    from act_ci.db import Database

    mib = 1024 * 1024
    db = Database(tmp_path / "act_ci.db")
    repo = db.create_repo(
        name="app", git_url="https://github.com/example/app.git", credential_type="none",
        encrypted_credential="", default_image="img", timeout_seconds=600,
        encrypted_secrets="", secret_keys_json="[]",
    )
    store = ArtifactStore(
        tmp_path / "artifacts", db, total_max_bytes=4 * mib, run_max_bytes=2 * mib, keep_days=7
    )

    def finished_run() -> str:
        run_id = _new_run(db, repo)
        db.finish_run(run_id, status="passed", exit_code=0)
        return run_id

    older = [finished_run(), finished_run()]
    for i, run_id in enumerate(older):
        f = tmp_path / f"src{i}" / "1" / "report" / "trace.bin"
        f.parent.mkdir(parents=True)
        f.write_bytes(b"x" * (3 * mib // 2))
        assert store.collect(run_id, tmp_path / f"src{i}").files == 1
    # A small v3 upload that unpacks to more than the run may keep.
    newest = finished_run()
    bomb = tmp_path / "src3" / "1" / "bomb" / "big.txt.gz__"
    bomb.parent.mkdir(parents=True)
    bomb.write_bytes(gzip.compress(b"0" * (5 * mib // 2), 9))
    result = store.collect(newest, tmp_path / "src3")
    assert result.files == 0 and result.truncated
    assert result.evicted_runs == []
    assert [len(store.list_files(r)) for r in older] == [1, 1]
    # A plain file that's too large for the run doesn't either.
    big = tmp_path / "src4" / "1" / "big" / "big.bin"
    big.parent.mkdir(parents=True)
    big.write_bytes(b"y" * (5 * mib // 2))
    result = store.collect(finished_run(), tmp_path / "src4")
    assert result.files == 0 and result.evicted_runs == []
    # One that fits the run still makes room, oldest run first.
    fits = tmp_path / "src5" / "1" / "ok" / "ok.txt.gz__"
    fits.parent.mkdir(parents=True)
    fits.write_bytes(gzip.compress(b"z" * (3 * mib // 2), 9))
    result = store.collect(finished_run(), tmp_path / "src5")
    assert result.files == 1 and result.evicted_runs == [older[0]]
    assert store.total_bytes() <= 4 * mib


# ---- F-10: in Compose, act's artifact server only listens on loopback ----


@pytest.mark.asyncio
@pytest.mark.parametrize("compose", [True, False])
async def test_artifact_server_stays_on_loopback_without_the_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compose: bool
) -> None:
    import json

    from act_ci import runner as runner_module
    from tests.test_dep_cache import MAIN, _cache_worker, _fake_clone, _run

    monkeypatch.delenv("ACT_CI_ARTIFACT_SERVER", raising=False)
    record = tmp_path / "act-call.json"
    stub = tmp_path / "stub_act.py"
    stub.write_text(
        "#!/usr/bin/env python3\nimport json, sys\n"
        f"if '-C' in sys.argv:\n    open({str(record)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
    )
    stub.chmod(0o755)
    cache_dir = tmp_path / "actci-cache"
    cache_dir.mkdir()
    settings = dataclasses.replace(
        load_settings(), data_dir=tmp_path / "data", enable_worker=False,
        master_key_env="agy-review-master-key-minimum-32-bytes",
        csrf_secret_env="agy-review-csrf-secret-minimum-32-bytes",
    )
    # No slot-0-artifacts.address: the artifacts profile isn't running.
    worker, svc = _cache_worker(
        settings, address=None, cache_dir=cache_dir if compose else None, cache_max_mb=0,
        artifacts_max_mb=50, act_binary=str(stub),
    )

    async def no_firewall_change(*_args: Any, **_kwargs: Any) -> bool:
        return True

    monkeypatch.setattr(runner_module, "apply_allowed_networks", no_firewall_change)
    monkeypatch.setattr(worker, "_clone_and_checkout", _fake_clone(MAIN))
    try:
        assert (await _run(worker, svc)).status == "passed"
    finally:
        await worker.stop()
    argv = json.loads(record.read_text())
    assert "--artifact-server-path" in argv
    if compose:
        assert argv[argv.index("--artifact-server-addr") + 1] == "127.0.0.1"
    else:
        assert "--artifact-server-addr" not in argv  # act chooses, as before


# ---- F-07: rerunning failed jobs of a run whose commit was also a fork pull request's ----


@pytest.mark.asyncio
@pytest.mark.parametrize("at_branch_head", [True, False])
async def test_rerun_of_a_known_fork_commit_is_checked_by_the_runner(
    tmp_path: Path, at_branch_head: bool
) -> None:
    from act_ci import github_store
    from act_ci.models import Principal, TriggerRunRequest
    from tests.conftest import init_local_git_fixture
    from tests.github_fakes import FakeGitHub, make_app
    from tests.test_github_fork_approval import _commit
    from tests.test_review3_fixes import _stub_act, _wait_finished

    admin = Principal(role="admin", token_id=None, token_name="admin-ui", source="admin")
    repo_dir = tmp_path / "origin"
    head = init_local_git_fixture(repo_dir, {".github/workflows/ci.yml": "jobs: {}\n"})
    if not at_branch_head:
        _commit(repo_dir, {"later.txt": "x"})  # the fork commit is no branch's head
    stub, out = _stub_act(tmp_path)
    app = make_app(tmp_path, FakeGitHub(), act_binary=str(stub), enable_worker=True)
    svc, db = app.state.service, app.state.db
    repo = svc.create_repo_admin(
        name="app", git_url=str(repo_dir), secrets_dict={"TOKEN": "TRUSTED_SECRET_1"}
    )
    # A branch run of the commit failed in job "lint"; later Act-CI sees the same commit as
    # the head of a fork pull request (fast-forward merged, or pushed to a fork as well).
    original = svc.trigger_run(admin, TriggerRunRequest(repo="app", ref="main")).id
    db.set_run_commit_sha(original, head)
    db.upsert_step_log(
        original, job_id="lint", job_name="Lint", step_id="1", step_name="ruff",
        status="failed", exit_code=1, append_text="lint failed\n",
    )
    db.finish_run(original, status="failed", exit_code=1)
    github_store.add_pr_commit(
        db, repo_id=repo["id"], pr_number=9, head_sha=head, head_ref="fix", base_ref="main",
        head_repo="stranger/app", is_fork=True, state="closed", source="poll",
    )
    response = svc.rerun_failed_jobs(admin, original)
    assert response.jobs == ["lint"]
    await app.state.worker.start()
    try:
        row = await _wait_finished(app, response.runs[0].id)
    finally:
        await app.state.worker.stop()
    assert row["commit_sha"] == head
    if at_branch_head:
        assert row["status"] == "passed", row
        assert out.exists()
    else:
        assert row["status"] == "failed"
        assert "fork pull request" in row["error_message"]
        assert not out.exists(), "act must not start"


# ---- F-08: every failed job's rerun is queued in one transaction ----


def test_concurrent_rerun_cant_slip_in_between_two_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from act_ci.models import ValidationApiError
    from act_ci.ui_routes import ADMIN_PRINCIPAL

    app = _app(tmp_path)
    svc, db = app.state.service, app.state.db
    repo = svc.create_repo_admin(
        name="app", git_url="https://github.com/example/app.git", credential_type="none"
    )
    original = _new_run(db, repo)
    db.set_run_commit_sha(original, "a" * 40)
    for i, job in enumerate(("unit", "e2e")):
        db.upsert_step_log(
            original, job_id=job, job_name=job, step_id=str(i), step_name="test",
            status="failed", exit_code=1, append_text="fail\n",
        )
    db.finish_run(original, status="failed", exit_code=1)

    second: dict[str, Any] = {}

    def second_caller(first_rerun: str) -> None:
        # Someone cancels the first job's rerun and clicks the button again.
        try:
            db.request_cancel_run(first_rerun)
            second["runs"] = svc.rerun_failed_jobs(ADMIN_PRINCIPAL, original).runs
        except ValidationApiError as exc:
            second["error"] = exc.detail

    real_create = db.create_run_and_cancel_outdated
    thread: threading.Thread | None = None

    def create_then_let_another_caller_in(*args: Any, **kwargs: Any) -> Any:
        nonlocal thread
        row, replaced = real_create(*args, **kwargs)
        if thread is None:
            thread = threading.Thread(target=second_caller, args=(row["id"],))
            thread.start()
            thread.join(timeout=0.5)  # it can't get in while the first caller is queueing
        return row, replaced

    monkeypatch.setattr(db, "create_run_and_cancel_outdated", create_then_let_another_caller_in)
    first = svc.rerun_failed_jobs(ADMIN_PRINCIPAL, original)
    assert thread is not None
    thread.join(timeout=10)
    assert len(first.runs) == 2
    assert "already being rerun" in second.get("error", ""), second
    active = [
        r for r in db.list_reruns_of(original) if r["status"] in ("queued", "running")
    ]
    assert sorted(r["job_filter"] for r in active) == ["e2e"]


def test_rerun_that_fails_part_way_queues_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from act_ci.ui_routes import ADMIN_PRINCIPAL

    app = _app(tmp_path)
    svc, db = app.state.service, app.state.db
    repo = svc.create_repo_admin(
        name="app", git_url="https://github.com/example/app.git", credential_type="none"
    )
    original = _new_run(db, repo)
    db.set_run_commit_sha(original, "a" * 40)
    for i, job in enumerate(("unit", "e2e")):
        db.upsert_step_log(
            original, job_id=job, job_name=job, step_id=str(i), step_name="test",
            status="failed", exit_code=1, append_text="fail\n",
        )
    db.finish_run(original, status="failed", exit_code=1)
    real_create = db.create_run_and_cancel_outdated

    def fail_on_second_job(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("job_filter") == "e2e":
            raise RuntimeError("disk I/O error")
        return real_create(*args, **kwargs)

    monkeypatch.setattr(db, "create_run_and_cancel_outdated", fail_on_second_job)
    with pytest.raises(RuntimeError):
        svc.rerun_failed_jobs(ADMIN_PRINCIPAL, original)
    assert db.list_reruns_of(original) == []
    monkeypatch.setattr(db, "create_run_and_cancel_outdated", real_create)
    assert len(svc.rerun_failed_jobs(ADMIN_PRINCIPAL, original).runs) == 2


# ---- F-06: a rerun of a pull request run reports like the pull request run ----


class _StatusRecorder:
    def __init__(self) -> None:
        self.posted: list[tuple[str, str, str]] = []

    async def create_commit_status(
        self, owner_repo: Any, sha: str, token: str, *, state: str, context: str,
        description: str, target_url: str | None = None,
    ) -> None:
        self.posted.append((sha, state, context))


@pytest.mark.asyncio
@pytest.mark.parametrize("pull_request", [True, False])
async def test_rerun_statuses_use_the_original_runs_context(
    tmp_path: Path, pull_request: bool
) -> None:
    from act_ci.github import PullRequestHead
    from act_ci.models import TriggerRunRequest
    from act_ci.ui_routes import ADMIN_PRINCIPAL

    sha = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2"
    app = _app(tmp_path)
    svc, gh = app.state.service, app.state.github
    recorder = _StatusRecorder()
    gh.client = recorder
    repo = svc.create_repo_admin(
        name="app", git_url="https://github.com/example/app.git", credential_type="none"
    )
    gh.save_tokens_admin(status_token="ghs_StatusTokenForTests12345")
    gh.set_repo_options_admin(repo["id"], pr_auto_run=True, post_statuses=True)
    if pull_request:
        head = PullRequestHead(
            number=12, head_sha=sha, head_ref="feat/x", base_ref="main",
            head_repo="example/app", base_repo="example/app", head_repo_id=1, base_repo_id=1,
        )
        assert gh.record_pr_head(repo, head, source="webhook") == "started"
        original = svc.db.list_runs(repo_name="app")[0]["id"]
    else:
        original = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", ref="main")).id
    svc.db.set_run_commit_sha(original, sha)
    svc.db.upsert_step_log(
        original, job_id="unit", job_name="Unit", step_id="1", step_name="pytest",
        status="failed", exit_code=1, append_text="FAILED\n",
    )
    svc.db.finish_run(original, status="failed", exit_code=1)
    await gh.publish_statuses_once()
    recorder.posted.clear()
    # The rerun of a rerun reports like the first run too.
    rerun = svc.rerun_failed_jobs(ADMIN_PRINCIPAL, original).runs[0].id
    await gh.publish_statuses_once()
    svc.db.set_run_commit_sha(rerun, sha)
    svc.db.upsert_step_log(
        rerun, job_id="unit", job_name="Unit", step_id="1", step_name="pytest",
        status="failed", exit_code=1, append_text="FAILED\n",
    )
    svc.db.finish_run(rerun, status="failed", exit_code=1)
    await gh.publish_statuses_once()
    again = svc.rerun_failed_jobs(ADMIN_PRINCIPAL, rerun).runs[0].id
    svc.db.set_run_commit_sha(again, sha)
    svc.db.finish_run(again, status="passed", exit_code=0)
    await gh.publish_statuses_once()
    context = "act-ci/pr/all/unit" if pull_request else "act-ci/all/unit"
    assert recorder.posted == [
        (sha, "pending", context), (sha, "failure", context), (sha, "success", context)
    ]


# ---- F-04, F-05, F-15: restoring and downloading backups ----


def _backup_of_a_server(tmp_path: Path) -> tuple[Path, Path]:
    from act_ci import backup
    from tests.test_backup_restore import KEY, _app_with_secrets, _close

    source = tmp_path / "source"
    _close(_app_with_secrets(source))
    archive, _ = backup.write_backup_file(source, tmp_path / "backup.tar.gz", env_key=KEY)
    return source, archive


def test_restore_moves_an_old_write_ahead_log_aside_when_the_database_is_gone(
    tmp_path: Path,
) -> None:
    import sqlite3

    from act_ci import backup
    from act_ci.db import Database
    from tests.test_backup_restore import KEY

    source, archive = _backup_of_a_server(tmp_path)
    # Writes after the backup sit in the write-ahead log; then the database file is lost.
    live = sqlite3.connect(source / "act_ci.db")
    live.execute("PRAGMA journal_mode=WAL")
    live.execute("PRAGMA wal_autocheckpoint=0")
    live.execute("DELETE FROM repos")
    live.commit()
    wal = source / "act_ci.db-wal"
    assert wal.stat().st_size > 0
    stale = wal.read_bytes()
    (source / "act_ci.db").unlink()
    live.close()  # SQLite can't checkpoint into the missing file
    if not wal.exists():
        wal.write_bytes(stale)
    result = backup.restore_backup(archive, source, env_key=KEY)
    assert result["previous_database"] is None
    assert not wal.exists() and not (source / "act_ci.db-shm").exists()
    assert list(source.glob("act_ci.db.before-restore-*-wal"))
    assert [r["name"] for r in Database(source / "act_ci.db").list_repos()] == ["app"]


def test_restores_in_the_same_second_keep_every_old_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timezone

    from act_ci import backup
    from tests.test_backup_restore import KEY

    source, archive = _backup_of_a_server(tmp_path)
    monkeypatch.setattr(backup, "_utc_now", lambda: datetime(2026, 1, 2, tzinfo=timezone.utc))
    first = backup.restore_backup(archive, source, env_key=KEY)["previous_database"]
    second = backup.restore_backup(archive, source, env_key=KEY)["previous_database"]
    assert first and second and first != second
    assert Path(first).exists() and Path(second).exists()


def test_unsigned_database_is_refused_before_it_is_copied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import tarfile

    from act_ci import backup
    from tests.test_backup_restore import KEY

    source, good = _backup_of_a_server(tmp_path)
    written: list[str] = []
    real_ensure = backup._ensure_free_space

    def watch(work: Path, size: int) -> None:
        written.append(str(size))
        real_ensure(work, size)

    monkeypatch.setattr(backup, "_ensure_free_space", watch)
    payload = b"\0" * (1024 * 1024)
    manifest = json.dumps({
        "format": backup.FORMAT, "format_version": backup.FORMAT_VERSION,
        "database": backup.DB_NAME, "database_bytes": len(payload), "database_sha256": "0" * 64,
    }).encode()

    def archive(path: Path, entries: list[tuple[str, bytes]], **tar_args: Any) -> Path:
        with tarfile.open(path, "w:gz", **tar_args) as tar:
            for name, data in entries:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return path

    cases = {
        "database first": archive(
            tmp_path / "a.tar.gz",
            [(backup.DB_NAME, payload), (backup.MANIFEST_NAME, manifest)],
        ),
        "unsigned manifest first": archive(
            tmp_path / "b.tar.gz",
            [(backup.MANIFEST_NAME, manifest), (backup.DB_NAME, payload)],
        ),
        "global pax header": archive(
            tmp_path / "c.tar.gz",
            [(backup.MANIFEST_NAME, manifest)],
            format=tarfile.PAX_FORMAT, pax_headers={"comment": "x" * 1000},
        ),
    }
    for name, path in cases.items():
        with pytest.raises(backup.BackupError):
            backup.restore_backup(path, source, env_key=KEY)
        assert written == [], name
    # A signed backup whose database isn't the size its manifest says is refused too.
    with tarfile.open(good, "r:gz") as tar:
        signed = tar.extractfile(backup.MANIFEST_NAME).read()  # type: ignore[union-attr]
    longer = archive(
        tmp_path / "d.tar.gz", [(backup.MANIFEST_NAME, signed), (backup.DB_NAME, payload)]
    )
    with pytest.raises(backup.BackupError, match="damaged"):
        backup.restore_backup(longer, source, env_key=KEY)
    assert written == []
    backup.restore_backup(good, source, env_key=KEY)
    assert len(written) == 1


def test_backup_gate_frees_itself_when_stale_and_old_downloads_cant_free_new_ones() -> None:
    import time

    from act_ci.backup import BackupGate

    gate = BackupGate(stale_seconds=0.05)
    stuck = gate.try_start()
    assert stuck and gate.busy
    time.sleep(0.08)
    assert not gate.busy  # the page's button works again when a new download would
    current = gate.try_start()
    assert current and current != stuck
    gate.finish(stuck)  # the stuck download ends at last
    assert gate.busy and gate.try_start() is None
    gate.finish(current)
    assert not gate.busy


# ---- F-11: the runner image build counts in the run's cgroup v2 numbers ----


class _FakeCgroupCtl:
    def __init__(self) -> None:
        self.peak_bytes = 0
        self.oom_kills = 0
        self.events: list[str] = []

    async def reset(self) -> tuple[int, int]:
        self.events.append("reset")
        self.peak_bytes = self.oom_kills = 0
        return 0, 0

    async def configure(self, *, ram_mb: int, cpus: float) -> None:
        self.events.append(f"configure:{ram_mb}")

    async def stats(self) -> Any:
        from act_ci.cgroup_ctl import CgroupStats

        self.events.append("stats")
        return CgroupStats(
            memory_current_bytes=0, memory_peak_bytes=self.peak_bytes,
            oom_events=self.oom_kills, oom_kill_count=self.oom_kills, cpu_usage_usec=500_000,
            memory_max=str(2048 * 1024 * 1024), memory_swap_max="0", cpu_max="200000 100000",
        )

    async def kill(self) -> None:
        self.events.append("kill")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["built", "fallback_after_oom", "build_fails_run"])
async def test_runner_image_build_is_inside_the_runs_cgroup_numbers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    from act_ci import runner as runner_module
    from act_ci.models import TriggerRunRequest
    from act_ci.runner_build import RunnerBuildError
    from act_ci.ui_routes import ADMIN_PRINCIPAL
    from tests.test_dep_cache import MAIN

    mib = 1024 * 1024
    ctl_dir = tmp_path / "ctl-0"
    ctl_dir.mkdir()
    app = _app(
        tmp_path, docker_hosts=("unix:///tmp/fake-dind-0.sock",), cgroup_ctl_dirs=(ctl_dir,),
        ram_budget_mb=4096, cpu_budget=4.0, default_run_ram_mb=2048, default_run_cpus=2.0,
        check_live_host_ram=False, metrics_sample_interval_seconds=0.0,
    )
    svc, worker = app.state.service, app.state.worker
    repo = svc.create_repo_admin(
        name="app", git_url="https://github.com/example/app.git", credential_type="none"
    )
    svc.set_runner_build_admin(repo["id"], "fail" if case == "build_fails_run" else "fallback")
    ctl = _FakeCgroupCtl()
    monkeypatch.setattr(type(worker.slots[0].slot), "cgroup_ctl", property(lambda _s: ctl))

    async def ok(*_args: Any, **_kwargs: Any) -> Any:
        return True

    monkeypatch.setattr(worker, "_cleanup_slot_daemon_containers", ok)
    monkeypatch.setattr(runner_module, "apply_allowed_networks", ok)
    monkeypatch.setattr(worker, "_record_image_use", ok)

    async def clone(**kwargs: Any) -> str:
        ws: Path = kwargs["workspace_dir"]
        (ws / ".git" / "info").mkdir(parents=True, exist_ok=True)
        (ws / ".act-ci").mkdir(parents=True, exist_ok=True)
        (ws / ".act-ci" / "runner.Dockerfile").write_text("FROM scratch\n")
        return MAIN

    async def build(**_kwargs: Any) -> str:
        ctl.events.append("build")
        ctl.peak_bytes = 1536 * mib
        if case != "built":
            ctl.oom_kills = 1 if case == "fallback_after_oom" else 0
            raise RunnerBuildError("docker build failed with exit code 137")
        return "act-ci-runner/1:deadbeef"

    async def act(**_kwargs: Any) -> int:
        ctl.events.append("act")
        ctl.peak_bytes = max(ctl.peak_bytes, 256 * mib)  # memory.peak keeps the build's
        return 0

    monkeypatch.setattr(worker, "_clone_and_checkout", clone)
    monkeypatch.setattr(worker, "_build_runner_image", build)
    monkeypatch.setattr(worker, "_invoke_act", act)
    run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", ref="main"))
    claimed = svc.db.claim_next_run(
        healthy_slots=["slot-0"], ram_budget_mb=4096, cpu_budget=4.0, default_run_ram_mb=2048,
        default_run_cpus=2.0, max_skip_wait_seconds=900,
    )
    assert claimed is not None
    await worker.execute_claimed_run(claimed)
    status = svc.get_run_status(ADMIN_PRINCIPAL, run.id)
    assert status.resources is not None
    assert status.resources.peak_ram_bytes == 1536 * mib
    assert ctl.events[:4] == ["reset", "configure:2048", "build", "stats"]
    if case == "build_fails_run":
        assert status.status == "failed" and "act" not in ctl.events
    else:
        # In fallback mode a build killed for memory doesn't fail the jobs that ran after it.
        assert status.status == "passed", status
        assert ctl.events[4:6] == ["act", "stats"]
        assert not status.resources.oom_killed


# ---- F-12: build output is masked before it's cut ----


def test_build_log_masks_a_secret_across_the_cut() -> None:
    from act_ci import runner_build
    from act_ci.security import SecretMasker

    secret = "sk_live_SuperSecretBuildToken_123456"
    mask = SecretMasker([secret]).mask
    # Across the end of what the log keeps.
    logged: list[str] = []
    log = runner_build.BuildLog(logged.append, mask)
    log.feed("x" * (runner_build.MAX_LOG_CHARS - 12) + secret + "\n")
    log.flush()
    assert secret[:12] not in "".join(logged)
    # Across the point where a very long line without line breaks is split.
    logged.clear()
    log = runner_build.BuildLog(logged.append, mask)
    for piece in ("y" * (64 * 1024 - 10) + secret[:10], secret[10:] + "y" * 100 + "\n"):
        log.feed(piece)
    log.flush()
    text = "".join(logged)
    assert secret[:10] not in text and secret[10:] not in text
    assert text == "y" * (64 * 1024 - 10) + "***" + "y" * 100 + "\n"


# ---- F-13: a file name that isn't UTF-8 in .act-ci doesn't crash the run ----


@pytest.mark.asyncio
async def test_non_utf8_file_name_falls_back_with_a_readable_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import os

    from act_ci import runner as runner_module
    from act_ci.models import TriggerRunRequest
    from act_ci.security import SecretMasker
    from act_ci.ui_routes import ADMIN_PRINCIPAL

    monkeypatch.setattr(runner_module.shutil, "which", lambda _cmd: "/fake/docker-not-run")
    app = _app(tmp_path)
    svc, worker = app.state.service, app.state.worker
    repo = svc.create_repo_admin(
        name="app", git_url="https://github.com/example/app.git", credential_type="none"
    )
    svc.set_runner_build_admin(repo["id"], "fallback")
    ws = tmp_path / "ws"
    (ws / ".act-ci").mkdir(parents=True)
    (ws / ".act-ci" / "runner.Dockerfile").write_text("FROM scratch\n")
    os.symlink(b"target", os.fsencode(ws / ".act-ci") + b"/bad-\xff-link")
    run_tmp = tmp_path / "run-tmp"
    run_tmp.mkdir()
    run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", ref="main"))
    chosen = await worker._runner_image_for_run(
        run_id=run.id, repo_row=svc.db.get_repo_by_id(repo["id"]), slot_state=worker.slots[0],
        workspace_dir=ws, run_tmp_dir=run_tmp, masker=SecretMasker([]),
        deadline=asyncio.get_running_loop().time() + 60, untrusted=False, ram_mb=None, cpus=None,
    )
    assert chosen is None  # the default runner image, with a warning
    text = "".join(str(s.get("log_text") or "") for s in svc.db.list_run_steps(run.id))
    assert "bad-\\xff-link is a symbolic link" in text
    assert "WARNING: jobs use the repository's default runner image" in text
