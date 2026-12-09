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
