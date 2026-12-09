"""Test reports in a run's kept artifacts, for the failed tests summary (ACT-35 with ACT-36).

A test job often saves its JUnit XML or Playwright JSON report with ``actions/upload-artifact``
instead of printing it. When Act-CI kept the run's artifacts, the summary reads those reports
too. upload-artifact v4 stores one zip per artifact, so report files inside a kept zip are read
as well.

Everything here is careful, because jobs choose the names and contents:

- Only files named like reports (``.xml``, ``.json``, ``.jsonl``) are read, at most
  ``MAX_REPORTS`` of them, each at most ``failed_tests.MAX_REPORT_BYTES``, and at most
  ``MAX_TOTAL_BYTES`` in all. Sizes are counted while reading, never taken from the zip.
- A file that's missing, unreadable, a broken zip or not a report is skipped. Reading reports
  never makes the summary fail.
- ``zipfile`` reads a zip's whole central directory (the list of its entries) when it opens it,
  however many entries there are. So the end of each zip is read first, and a zip whose list is
  longer than ``MAX_ZIP_DIRECTORY_BYTES`` (or claims more than ``MAX_ZIP_DIRECTORY_ENTRIES``) is
  skipped; all zips of a run together may list at most ``MAX_TOTAL_ZIP_DIRECTORY_BYTES``.
"""

from __future__ import annotations

import logging
import zipfile
from dataclasses import dataclass
from typing import IO, Iterator

from act_ci.artifacts import ArtifactStore, KeptFile
from act_ci.failed_tests import MAX_REPORT_BYTES

logger = logging.getLogger("act_ci.artifact_reports")

REPORT_SUFFIXES = (".xml", ".json", ".jsonl")
MAX_REPORTS = 20  # report files read per run
MAX_TOTAL_BYTES = 64 * 1024 * 1024  # bytes read per run, from all reports
MAX_ZIP_BYTES = 512 * 1024 * 1024  # larger kept zips aren't opened
MAX_ZIP_ENTRIES = 2000  # entries looked at in one zip
MAX_ZIPS = 20  # kept zips opened per run
MAX_LABEL_CHARS = 300
# The central directory zipfile reads in full when it opens a zip: one entry takes at least 46
# bytes plus its name, so 1 MiB is about 2,000 entries with long names.
MAX_ZIP_DIRECTORY_BYTES = 1024 * 1024
MAX_ZIP_DIRECTORY_ENTRIES = 20_000
MAX_TOTAL_ZIP_DIRECTORY_BYTES = 4 * 1024 * 1024  # all zips of one run
_EOCD = b"PK\x05\x06"
_EOCD_SIZE = 22
_ZIP64_LOCATOR = b"PK\x06\x07"
_ZIP64_EOCD = b"PK\x06\x06"


@dataclass
class ArtifactReport:
    """One report file: where it came from (``artifact/path``, or ``artifact/zip!/member``),
    its file name, and its bytes."""

    label: str
    file_name: str
    data: bytes


def _is_report_name(name: str) -> bool:
    return name.lower().endswith(REPORT_SUFFIXES)


def _read_limited(handle: IO[bytes], limit: int) -> bytes | None:
    """Read at most ``limit`` bytes; None if there's more (the file is too large)."""
    data = handle.read(limit + 1)
    if len(data) > limit:
        return None
    return data


def iter_artifact_reports(store: ArtifactStore, run_id: str) -> Iterator[ArtifactReport]:
    """Yield the run's kept report files, within the limits above. Never raises for a bad file."""
    try:
        files = store.list_files(run_id)
    except Exception as exc:  # noqa: BLE001 - the summary must still work
        logger.warning("Could not list the artifacts of %s: %s", run_id, exc)
        return
    budget = MAX_TOTAL_BYTES
    directory_budget = [MAX_TOTAL_ZIP_DIRECTORY_BYTES]
    reports = 0
    zips = 0
    for kept in files:
        if reports >= MAX_REPORTS or budget <= 0:
            return
        if kept.path.lower().endswith(".zip"):
            if zips >= MAX_ZIPS or kept.size_bytes > MAX_ZIP_BYTES:
                continue
            zips += 1
            for report in _zip_reports(
                store, kept, min(budget, MAX_REPORT_BYTES), directory_budget
            ):
                budget -= len(report.data)
                reports += 1
                yield report
                if reports >= MAX_REPORTS or budget <= 0:
                    return
            continue
        if not _is_report_name(kept.path) or kept.size_bytes > MAX_REPORT_BYTES:
            continue
        data = _read_kept(store, kept, min(budget, MAX_REPORT_BYTES))
        if data is None:
            continue
        budget -= len(data)
        reports += 1
        yield ArtifactReport(
            label=f"{kept.artifact}/{kept.path}"[:MAX_LABEL_CHARS],
            file_name=kept.path,
            data=data,
        )


def _read_kept(store: ArtifactStore, kept: KeptFile, limit: int) -> bytes | None:
    try:
        with store.open_file(kept) as handle:
            return _read_limited(handle, limit)
    except (OSError, ValueError) as exc:
        logger.info("Skipped artifact file %s of %s: %s", kept.id, kept.run_id, exc)
        return None


def zip_directory_size(handle: IO[bytes]) -> tuple[int, int] | None:
    """(entries, central directory bytes) from a zip's end records, reading only its end.
    None if it isn't a zip that can be read this way."""
    try:
        handle.seek(0, 2)
        size = handle.tell()
        tail_len = min(size, _EOCD_SIZE + 0xFFFF + 20)  # the comment can be up to 64 KB
        handle.seek(size - tail_len)
        tail = handle.read(tail_len)
        pos = tail.rfind(_EOCD)
        if pos < 0 or len(tail) - pos < _EOCD_SIZE:
            return None
        entries = int.from_bytes(tail[pos + 10 : pos + 12], "little")
        directory = int.from_bytes(tail[pos + 12 : pos + 16], "little")
        if entries == 0xFFFF or directory == 0xFFFFFFFF:
            locator = pos - 20
            if locator < 0 or tail[locator : locator + 4] != _ZIP64_LOCATOR:
                return None
            handle.seek(int.from_bytes(tail[locator + 8 : locator + 16], "little"))
            record = handle.read(56)
            if len(record) < 56 or record[:4] != _ZIP64_EOCD:
                return None
            entries = int.from_bytes(record[32:40], "little")
            directory = int.from_bytes(record[40:48], "little")
        handle.seek(0)
        return entries, directory
    except (OSError, ValueError):
        return None


def _zip_reports(
    store: ArtifactStore, kept: KeptFile, limit: int, directory_budget: list[int]
) -> Iterator[ArtifactReport]:
    """Report files inside one kept zip (upload-artifact v4)."""
    try:
        handle = store.open_file(kept)
    except (OSError, ValueError) as exc:
        logger.info("Skipped artifact zip %s of %s: %s", kept.id, kept.run_id, exc)
        return
    with handle:
        sizes = zip_directory_size(handle)
        if sizes is None:
            return
        entries, directory = sizes
        if (
            entries > MAX_ZIP_DIRECTORY_ENTRIES
            or directory > MAX_ZIP_DIRECTORY_BYTES
            or directory > directory_budget[0]
        ):
            logger.info(
                "Skipped artifact zip %s of %s: it lists %d entries (%d bytes)",
                kept.id, kept.run_id, entries, directory,
            )
            return
        directory_budget[0] -= directory
        try:
            archive = zipfile.ZipFile(handle)
        except (zipfile.BadZipFile, OSError, ValueError, EOFError, RuntimeError):
            return
        with archive:
            try:
                entries = archive.infolist()[:MAX_ZIP_ENTRIES]
            except (OSError, ValueError, RuntimeError):
                return
            for info in entries:
                name = info.filename
                if info.is_dir() or not _is_report_name(name):
                    continue
                if info.file_size > limit:
                    continue  # what the zip says; the read below counts for real
                try:
                    with archive.open(info) as member:
                        data = _read_limited(member, limit)
                except (zipfile.BadZipFile, OSError, ValueError, EOFError, RuntimeError,
                        NotImplementedError, zipfile.LargeZipFile):
                    continue  # damaged, encrypted or an unsupported compression
                if data is None:
                    continue
                yield ArtifactReport(
                    label=f"{kept.artifact}/{kept.path}!/{name}"[:MAX_LABEL_CHARS],
                    file_name=name,
                    data=data,
                )
