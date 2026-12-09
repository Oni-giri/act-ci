"""Crafted zip variants (F-02, F-03) and a damaged deflate entry not hiding later reports (N-02)."""

from __future__ import annotations

import bz2
import io
import struct
import tracemalloc
import zipfile
import zlib
from pathlib import Path

from act_ci.artifact_reports import iter_artifact_reports
from act_ci.failed_tests import build_run_failures


class _FileKept:
    def __init__(self, id_: int, name: str, path: Path) -> None:
        self.id = id_
        self.run_id = "run_z"
        self.artifact = "reports"
        self.path = name
        self.size_bytes = path.stat().st_size
        self._disk = path


class _FileStore:
    def __init__(self, items: list[_FileKept]) -> None:
        self._items = items

    def list_files(self, run_id: str) -> list[_FileKept]:
        return list(self._items)

    def open_file(self, kept: _FileKept):
        return open(kept._disk, "rb")


def _zip_with_corrupt_deflate_and_valid_report() -> bytes:
    """A zip with two entries: a_bad.xml (corrupt deflate stream) followed by b_good.xml."""
    buf = io.BytesIO()
    good_xml = (
        '<testsuite name="s" tests="1" failures="1">'
        '<testcase classname="pkg" name="test_after_bad_entry"><failure message="boom"/></testcase>'
        "</testsuite>"
    ).encode()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("a_bad.xml", b"hello world " * 50)
        z.writestr("b_good.xml", good_xml)
    raw = bytearray(buf.getvalue())
    # Corrupt the compressed payload of a_bad.xml right after its local header (30 + len("a_bad.xml"))
    offset = 30 + len("a_bad.xml")
    raw[offset : offset + 4] = b"\xff\xff\xff\xff"
    return bytes(raw)


def test_n02_corrupt_deflate_entry_raises_zlib_error_and_drops_later_reports(
    tmp_path: Path,
) -> None:
    """N-02: _zip_reports() does not catch zlib.error. A single corrupt deflated entry in a
    kept .zip artifact raises uncaught zlib.error from iter_artifact_reports() and causes
    build_run_failures()/_add_report_tests() to break out of the artifact loop, silently
    dropping all subsequent valid test reports in that zip and in later artifacts."""
    bad_zip = tmp_path / "a_reports.zip"
    bad_zip.write_bytes(_zip_with_corrupt_deflate_and_valid_report())

    later_xml = tmp_path / "z_junit.xml"
    later_xml.write_text(
        '<testsuite name="s2" tests="1" failures="1">'
        '<testcase classname="pkg" name="test_in_later_artifact"><failure message="err"/></testcase>'
        "</testsuite>"
    )

    store = _FileStore([
        _FileKept(1, "a_reports.zip", bad_zip),
        _FileKept(2, "z_junit.xml", later_xml),
    ])

    # Contract in artifact_reports.py: "Never raises for a bad file."
    reports = list(iter_artifact_reports(store, "run_z"))  # type: ignore[arg-type]
    assert [r.file_name for r in reports] == ["b_good.xml", "z_junit.xml"]

    run = {"id": "run_z", "repo_name": "app", "status": "failed", "is_private": 0}
    steps = [
        {"job_id": "test", "job_name": "Test", "step_id": "1", "step_name": "Run",
         "status": "failed", "exit_code": 1, "log_text": "failed\n"}
    ]
    res = build_run_failures(run, steps, lambda s: s, reports=iter_artifact_reports(store, "run_z"))  # type: ignore[arg-type]
    assert [t.name for t in res.failed_tests] == [
        "pkg.test_after_bad_entry",
        "pkg.test_in_later_artifact",
    ]


def test_f03_variant_local_header_bzip2_does_not_allocate_bzip2_memory() -> None:
    """Verify that Python zipfile uses the central directory compress_type (ZIP_DEFLATED), not
    the local file header's ZIP_BZIP2, so a spoofed local header cannot trigger bzip2 allocation."""
    zeros = b"\0" * (8 * 1024 * 1024)
    compressed = bz2.compress(zeros, 9)
    name = b"report.xml"
    crc = zlib.crc32(zeros[:16])
    local = struct.pack(
        "<4sHHHHHIIIHH", b"PK\x03\x04", 46, 0, zipfile.ZIP_BZIP2, 0, 0, crc,
        len(compressed), 16, len(name), 0,
    ) + name
    body = local + compressed
    entry = struct.pack(
        "<4sHHHHHHIIIHHHHHII", b"PK\x01\x02", 20, 20, 0, zipfile.ZIP_DEFLATED, 0, 0, crc,
        len(compressed), 16, len(name), 0, 0, 0, 0, 0, 0,
    ) + name
    end = struct.pack("<4sHHHHIIH", b"PK\x05\x06", 0, 0, 1, 1, len(entry), len(body), 0)
    data = body + entry + end

    class _MemKept:
        id = 1
        run_id = "r"
        artifact = "a"
        path = "x.zip"
        size_bytes = len(data)

    class _MemStore:
        def list_files(self, run_id: str):
            return [_MemKept()]

        def open_file(self, kept):
            return io.BytesIO(data)

    tracemalloc.start()
    try:
        try:
            list(iter_artifact_reports(_MemStore(), "r"))  # type: ignore[arg-type]
        except zlib.error:
            pass  # zlib.error confirms deflate (not bzip2) ran; N-02 covers uncaught zlib.error
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 1024 * 1024
