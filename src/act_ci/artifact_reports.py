"""Test reports in a run's kept artifacts, for the failed tests summary (ACT-35 with ACT-36).

A test job often saves its JUnit XML or Playwright JSON report with ``actions/upload-artifact``
instead of printing it. When Act-CI kept the run's artifacts, the summary reads those reports
too. upload-artifact v4 stores one zip per artifact, so report files inside a kept zip are read
as well.

Everything here is careful, because jobs choose the names and contents:

- Only files named like reports (``.xml``, ``.json``, ``.jsonl``) are read, at most
  ``MAX_REPORTS`` of them, each at most ``failed_tests.MAX_REPORT_BYTES``, and at most
  ``MAX_TOTAL_BYTES`` in all. Sizes are counted while reading, never taken from the zip, and
  every byte read counts, also from a zip entry that turns out too large or damaged.
- Zip entries are read only if stored or deflated: Python unpacks bzip2 and LZMA entries
  without a size limit, so a tiny entry could fill the memory.
- A file that's missing, unreadable, a broken zip or not a report is skipped. Reading reports
  never makes the summary fail.
- ``zipfile`` reads a zip's whole central directory (the list of its entries) when it opens it,
  however many entries there are. So the end of each zip is read first, and a zip whose list is
  longer than ``MAX_ZIP_DIRECTORY_BYTES`` (or claims more than ``MAX_ZIP_DIRECTORY_ENTRIES``) is
  skipped; all zips of a run together may list at most ``MAX_TOTAL_ZIP_DIRECTORY_BYTES``.
  While ``zipfile`` opens a zip, it may read only that much plus the end records
  (``_OpenLimit``), so end records written to look small can't make it parse more.
"""

from __future__ import annotations

import logging
import zipfile
import zlib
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
_MIN_DIRECTORY_ENTRY = 46  # bytes of one central directory entry with an empty name
# What zipfile reads at the end of a zip before its central directory: the end records and a
# comment of up to 64 KB, which it may read twice.
_END_READ_BYTES = 2 * (_EOCD_SIZE + 0xFFFF) + 20 + 56 + 1024
_READ_PIECE = 1024 * 1024
_ZIP_METHODS = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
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


def _read_limited(handle: IO[bytes], limit: int, budget: list[int]) -> bytes | None:
    """Read at most ``limit`` bytes; None if there's more (the file is too large).

    Every byte read is taken from ``budget[0]``, even when the file is then dropped (too large,
    or a zip entry that fails its checksum at the end)."""
    parts: list[bytes] = []
    total = 0
    while total <= limit:
        size = min(_READ_PIECE, limit + 1 - total)
        # Counted before reading: a zip entry unpacks its last piece and only then checks its
        # checksum, so a read that fails has still done the work.
        budget[0] -= size
        piece = handle.read(size)
        budget[0] += size - len(piece)
        if not piece:
            break
        total += len(piece)
        parts.append(piece)
    if total > limit:
        return None
    return b"".join(parts)


def iter_artifact_reports(store: ArtifactStore, run_id: str) -> Iterator[ArtifactReport]:
    """Yield the run's kept report files, within the limits above. Never raises for a bad file."""
    try:
        files = store.list_files(run_id)
    except Exception as exc:  # noqa: BLE001 - the summary must still work
        logger.warning("Could not list the artifacts of %s: %s", run_id, exc)
        return
    budget = [MAX_TOTAL_BYTES]  # bytes still to read, from all files and zip entries
    directory_budget = [MAX_TOTAL_ZIP_DIRECTORY_BYTES]
    reports = 0
    zips = 0
    for kept in files:
        if reports >= MAX_REPORTS or budget[0] <= 0:
            return
        if kept.path.lower().endswith(".zip"):
            if zips >= MAX_ZIPS or kept.size_bytes > MAX_ZIP_BYTES:
                continue
            zips += 1
            for report in _zip_reports(store, kept, budget, directory_budget):
                reports += 1
                yield report
                if reports >= MAX_REPORTS or budget[0] <= 0:
                    return
            continue
        if not _is_report_name(kept.path) or kept.size_bytes > MAX_REPORT_BYTES:
            continue
        data = _read_kept(store, kept, min(budget[0], MAX_REPORT_BYTES), budget)
        if data is None:
            continue
        reports += 1
        yield ArtifactReport(
            label=f"{kept.artifact}/{kept.path}"[:MAX_LABEL_CHARS],
            file_name=kept.path,
            data=data,
        )


def _read_kept(
    store: ArtifactStore, kept: KeptFile, limit: int, budget: list[int]
) -> bytes | None:
    try:
        with store.open_file(kept) as handle:
            return _read_limited(handle, limit, budget)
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
        # The end record zipfile uses: the last 22 bytes if they're one without a comment,
        # otherwise the last one found.
        pos = len(tail) - _EOCD_SIZE
        if pos < 0 or tail[pos : pos + 4] != _EOCD or tail[-2:] != b"\0\0":
            pos = tail.rfind(_EOCD)
        if pos < 0 or len(tail) - pos < _EOCD_SIZE:
            return None
        entries = int.from_bytes(tail[pos + 10 : pos + 12], "little")
        directory = int.from_bytes(tail[pos + 12 : pos + 16], "little")
        locator = pos - 20
        has_zip64 = locator >= 0 and tail[locator : locator + 4] == _ZIP64_LOCATOR
        if entries == 0xFFFF or directory == 0xFFFFFFFF or has_zip64:
            # zipfile reads the zip64 end record whenever its locator is there, whatever the
            # other end record says, and then uses the zip64 sizes.
            if not has_zip64:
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


class _OpenLimit:
    """A kept zip file as ``zipfile`` sees it: until ``opened()``, it gives at most ``limit``
    bytes, so opening a zip can't parse a larger central directory than was checked."""

    def __init__(self, handle: IO[bytes], limit: int) -> None:
        self._handle = handle
        self._left: int | None = limit

    def opened(self) -> None:
        self._left = None

    def read(self, size: int = -1) -> bytes:
        if self._left is None:
            return self._handle.read(size)
        if size is None or size < 0 or size > self._left + 1:
            size = self._left + 1
        data = self._handle.read(size)
        self._left -= len(data)
        if self._left < 0:
            raise OSError("the zip's central directory is larger than its end records say")
        return data

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._handle.seek(offset, whence)

    def tell(self) -> int:
        return self._handle.tell()

    def seekable(self) -> bool:
        return True


def _zip_reports(
    store: ArtifactStore, kept: KeptFile, budget: list[int], directory_budget: list[int]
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
        # zipfile reads entries until it has read ``directory`` bytes, whatever the count says.
        entries = max(entries, directory // _MIN_DIRECTORY_ENTRY)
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
        limited = _OpenLimit(handle, directory + _END_READ_BYTES)
        try:
            archive = zipfile.ZipFile(limited)  # type: ignore[arg-type]
        except (zipfile.BadZipFile, OSError, ValueError, EOFError, RuntimeError):
            return
        limited.opened()
        with archive:
            try:
                entries = archive.infolist()[:MAX_ZIP_ENTRIES]
            except (OSError, ValueError, RuntimeError):
                return
            for info in entries:
                if budget[0] <= 0:
                    return
                limit = min(budget[0], MAX_REPORT_BYTES)
                name = info.filename
                if info.is_dir() or not _is_report_name(name):
                    continue
                if info.compress_type not in _ZIP_METHODS:
                    continue  # bzip2 and LZMA entries are unpacked without a size limit
                if info.file_size > limit:
                    continue  # what the zip says; the read below counts for real
                try:
                    with archive.open(info) as member:
                        data = _read_limited(member, limit, budget)
                except (zipfile.BadZipFile, OSError, ValueError, EOFError, RuntimeError,
                        NotImplementedError, zipfile.LargeZipFile, zlib.error):
                    continue  # damaged, encrypted or an unsupported compression
                if data is None:
                    continue
                yield ArtifactReport(
                    label=f"{kept.artifact}/{kept.path}!/{name}"[:MAX_LABEL_CHARS],
                    file_name=name,
                    data=data,
                )
