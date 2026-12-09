"""Find failed tests in step logs and test report files (ACT-35).

Act-CI can't read files inside job containers, so a run's summary comes from its step logs:
``go test -json`` lines, JUnit XML or Playwright JSON printed to the log, and the failure output
of common test runners (go test, pytest, Playwright, Jest, Vitest, cargo test).

``summarize_report(file_name, data)`` reads one report file (JUnit XML, Playwright JSON or
``go test -json`` output), for when run artifacts are kept.

Everything here reads untrusted input: sizes are limited, XML with a DTD is refused (so no entity
expansion and no external entities), and the output has a cap on tests and on text length.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Protocol
from xml.parsers import expat

from pydantic import BaseModel

# Output limits: the summary must stay small.
MAX_TESTS = 50  # failed tests listed per run (and per report)
MAX_ERROR_CHARS = 600
MAX_NAME_CHARS = 300
MAX_FILE_CHARS = 300
MAX_FAILED_STEPS = 20
MAX_EXCERPTS = 10
EXCERPT_LINES = 30
EXCERPT_CHARS = 2000

# Input limits.
MAX_REPORT_BYTES = 16 * 1024 * 1024  # one report file
MAX_STEP_SCAN_CHARS = 4 * 1024 * 1024  # one step log (they're capped at 2 MiB when stored)
MAX_RUN_SCAN_CHARS = 32 * 1024 * 1024  # all step logs of a run
MAX_TEXT_LINE_CHARS = 16 * 1024  # longer lines are skipped by the text patterns
MAX_JSON_LINE_CHARS = 1024 * 1024  # longer go test -json lines are skipped
MAX_EMBEDDED_REPORTS = 20  # reports printed to one step log
MAX_TRACKED = 10_000  # distinct tests remembered while reading one source
MAX_RAW_TEXT = 8 * 1024  # text kept per test before it's cleaned and shortened
MAX_PLAYWRIGHT_NODES = 200_000
MAX_PLAYWRIGHT_DEPTH = 64

_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]{0,512}(?:\x07|\x1b\\)|\x1b[@-_]")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_GO_FILE_RE = re.compile(r"([\w.\-/]{1,200}\.go):(\d{1,7})\b")
_FILE_EXT_RE = re.compile(r"\.(?:[cm]?[jt]sx?|py|go|rb|rs|java|kt|cs|php|swift)$")

Mask = Callable[[str], str]


@dataclass
class FailedTest:
    name: str
    file: str | None = None
    line: int | None = None
    error: str = ""
    source: str = ""  # which format it came from, e.g. "junit" or "go-test-json"


@dataclass
class TestSummary:
    """Failed tests found in one log or report. ``failed`` holds at most ``max_tests``."""

    __test__ = False  # not a pytest class

    failed: list[FailedTest] = field(default_factory=list)
    total_failed: int = 0
    formats: list[str] = field(default_factory=list)

    @property
    def truncated(self) -> bool:
        return self.total_failed > len(self.failed)


class _Collector:
    def __init__(self, max_tests: int, mask: Mask | None) -> None:
        self.max_tests = max(0, max_tests)
        self.mask = mask
        self.summary = TestSummary()
        self._keys: set[tuple[str, str | None]] = set()

    def add(self, test: FailedTest) -> None:
        # Compare full names: two long names can be the same once shortened.
        key = ((test.name or "")[:MAX_RAW_TEXT], (test.file or "")[:MAX_RAW_TEXT] or None)
        if key in self._keys:
            return
        if len(self._keys) < MAX_TRACKED:
            self._keys.add(key)
        summary = self.summary
        summary.total_failed += 1
        if test.source and test.source not in summary.formats:
            summary.formats.append(test.source)
        if len(summary.failed) < self.max_tests:
            name = _clean(test.name, MAX_NAME_CHARS, self.mask, one_line=True) or "(unnamed test)"
            file = _clean(test.file, MAX_FILE_CHARS, self.mask, one_line=True) or None
            summary.failed.append(
                FailedTest(
                    name=name,
                    file=file,
                    line=test.line if isinstance(test.line, int) and test.line > 0 else None,
                    error=_clean(test.error, MAX_ERROR_CHARS, self.mask),
                    source=test.source,
                )
            )


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text) if "\x1b" in text else text


def _clean(text: str | None, limit: int, mask: Mask | None, *, one_line: bool = False) -> str:
    if not text:
        return ""
    text = str(text)[: max(limit * 4, MAX_RAW_TEXT)]
    if mask is not None:  # before shortening, so a secret cut in half can't slip through
        text = mask(text)
    text = _CONTROL_RE.sub("", strip_ansi(text).replace("\r\n", "\n").replace("\r", "\n"))
    if one_line:
        text = " ".join(text.split())
    else:
        text = "\n".join(_dedent([ln.rstrip() for ln in text.strip("\n").split("\n")])).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def _dedent(lines: list[str]) -> list[str]:
    indents = [len(ln) - len(ln.lstrip()) for ln in lines if ln.strip()]
    cut = min(indents) if indents else 0
    return [ln[cut:] for ln in lines]


def _append_limited(parts: list[str], size: list[int], text: str) -> None:
    if size[0] >= MAX_RAW_TEXT:
        return
    text = text[: MAX_RAW_TEXT - size[0]]
    parts.append(text)
    size[0] += len(text)


# ---------------------------------------------------------------------------
# go test -json
# ---------------------------------------------------------------------------

_GO_MARKER_RE = re.compile(r"^\s*(?:=== (?:RUN|PAUSE|CONT|NAME)\b|--- (?:FAIL|PASS|SKIP):)")


def _go_name(pkg: str, test: str) -> str:
    return f"{pkg}.{test}" if pkg else test


def _go_file(error: str) -> tuple[str | None, int | None]:
    match = _GO_FILE_RE.search(error)
    if not match:
        return None, None
    return match.group(1), int(match.group(2))


def _drop_failed_parents(failed: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """``TestA`` fails when ``TestA/sub`` does; list only the subtest."""
    parents: set[tuple[str, str]] = set()
    for pkg, test in failed:
        parts = test.split("/")
        for i in range(1, len(parts)):
            parents.add((pkg, "/".join(parts[:i])))
    return [item for item in failed if item not in parents]


def _parse_go_json(lines: Iterable[str], out: _Collector) -> bool:
    outputs: dict[tuple[str, str], tuple[list[str], list[int]]] = {}
    failed: list[tuple[str, str]] = []
    failed_pkgs: list[tuple[str, str]] = []  # (package, failed build import path)
    seen = False
    for line in lines:
        stripped = line.strip()
        if not stripped.startswith("{") or '"Action"' not in stripped:
            continue
        if len(stripped) > MAX_JSON_LINE_CHARS:
            continue
        try:
            event = json.loads(stripped)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict) or not isinstance(event.get("Action"), str):
            continue
        seen = True
        action = event["Action"]
        pkg = str(event.get("Package") or event.get("ImportPath") or "")
        test = event.get("Test")
        test = str(test) if test else ""
        if action in ("output", "build-output"):
            output = event.get("Output")
            if not isinstance(output, str):
                continue
            key = (pkg, test)
            if key not in outputs:
                if len(outputs) >= MAX_TRACKED:
                    continue
                outputs[key] = ([], [0])
            parts, size = outputs[key]
            _append_limited(parts, size, output)
        elif action == "fail" and len(failed) + len(failed_pkgs) < MAX_TRACKED:
            if test:
                failed.append((pkg, test))
            else:
                failed_pkgs.append((pkg, str(event.get("FailedBuild") or "")))

    def output_of(key: tuple[str, str]) -> str:
        parts = outputs.get(key)
        return "".join(parts[0]) if parts else ""

    pkgs_with_tests = {pkg for pkg, _ in failed}
    for pkg, test in _drop_failed_parents(failed):
        error = "".join(
            ln for ln in output_of((pkg, test)).splitlines(keepends=True) if not _GO_MARKER_RE.match(ln)
        )
        file, line_no = _go_file(error)
        out.add(FailedTest(_go_name(pkg, test), file, line_no, error, "go-test-json"))
    for pkg, build in failed_pkgs:
        if pkg in pkgs_with_tests:
            continue
        error = output_of((build, "")) if build and build != pkg else ""
        error += output_of((pkg, ""))
        file, line_no = _go_file(error)
        out.add(FailedTest(pkg or "(go package)", file, line_no, error, "go-test-json"))
    return seen


# ---------------------------------------------------------------------------
# JUnit XML
# ---------------------------------------------------------------------------


class _UnsafeXml(Exception):
    pass


class _NotJunit(Exception):
    pass


def _junit_name(name: str, classname: str) -> tuple[str, str | None]:
    """Return (test name, file if the class name is a file path)."""
    if not classname or classname in name:
        return name or classname, None
    if "/" in classname or _FILE_EXT_RE.search(classname):
        return name, classname
    return f"{classname}.{name}" if name else classname, None


def _parse_junit(data: bytes | str, out: _Collector) -> bool:
    """Read JUnit XML without a DTD. Returns False if it isn't a JUnit report or is unsafe."""
    parser = expat.ParserCreate()
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)

    def refuse(*_args: Any) -> None:
        raise _UnsafeXml()

    parser.StartDoctypeDeclHandler = refuse
    parser.EntityDeclHandler = refuse
    parser.UnparsedEntityDeclHandler = refuse
    parser.ExternalEntityRefHandler = refuse

    found: list[FailedTest] = []
    state: dict[str, Any] = {"root": None, "case": None, "failure": None, "file": []}

    def start(name: str, attrs: dict[str, str]) -> None:
        if state["root"] is None:
            if name not in ("testsuites", "testsuite"):
                raise _NotJunit()
            state["root"] = name
        if name == "testsuite":
            state["file"].append(attrs.get("file") or (state["file"][-1] if state["file"] else ""))
        elif name == "testcase":
            state["case"] = {"attrs": attrs, "failures": []}
        elif name in ("failure", "error") and state["case"] is not None:
            state["failure"] = {
                "message": attrs.get("message") or "",
                "type": attrs.get("type") or "",
                "text": [],
                "size": [0],
            }

    def text(data: str) -> None:
        failure = state["failure"]
        if failure is not None:
            _append_limited(failure["text"], failure["size"], data)

    def end(name: str) -> None:
        if name == "testsuite" and state["file"]:
            state["file"].pop()
        elif name in ("failure", "error") and state["failure"] is not None:
            if state["case"] is not None and len(state["case"]["failures"]) < 5:
                state["case"]["failures"].append(state["failure"])
            state["failure"] = None
        elif name == "testcase" and state["case"] is not None:
            case, state["case"] = state["case"], None
            if case["failures"] and len(found) < MAX_TRACKED:
                attrs = case["attrs"]
                test_name, class_file = _junit_name(
                    attrs.get("name") or "", attrs.get("classname") or ""
                )
                file = attrs.get("file") or class_file or (state["file"][-1] if state["file"] else None)
                line = attrs.get("line") or ""
                first = case["failures"][0]
                body = "".join(first["text"]).strip()
                message = first["message"] or first["type"]
                error = message
                if body and body != message:
                    error = f"{message}\n{body}" if message else body
                found.append(
                    FailedTest(
                        test_name,
                        file or None,
                        int(line) if line.isdigit() and len(line) < 9 else None,
                        error,
                        "junit",
                    )
                )

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = text
    if isinstance(data, str):
        data = data.encode("utf-8", errors="replace")
    try:
        parser.Parse(data, True)
    except (_UnsafeXml, _NotJunit):
        return False
    except (expat.ExpatError, ValueError, RecursionError):
        # A cut-off report (for example a truncated log) still lists the failures before the cut.
        if state["root"] is None:
            return False
    for test in found:
        out.add(test)
    return True


# ---------------------------------------------------------------------------
# Playwright JSON report
# ---------------------------------------------------------------------------


def _parse_playwright(report: Any, out: _Collector) -> bool:
    if not isinstance(report, dict) or not isinstance(report.get("suites"), list):
        return False
    visited = 0
    stack: list[tuple[Any, tuple[str, ...], int]] = [(s, (), 0) for s in reversed(report["suites"])]
    while stack and visited < MAX_PLAYWRIGHT_NODES:
        suite, titles, depth = stack.pop()
        visited += 1
        if not isinstance(suite, dict):
            continue
        title = suite.get("title")
        # The top suite of each file is named after the file; it's in ``file`` already.
        if isinstance(title, str) and title and title != suite.get("file"):
            titles = titles + (title,)
        for spec in suite.get("specs") or ():
            visited += 1
            if not isinstance(spec, dict):
                continue
            for test in spec.get("tests") or ():
                visited += 1
                if not isinstance(test, dict) or test.get("status") != "unexpected":
                    continue
                name = " › ".join(titles + (str(spec.get("title") or ""),))
                project = test.get("projectName")
                if isinstance(project, str) and project:
                    name = f"[{project}] {name}"
                line = spec.get("line")
                out.add(
                    FailedTest(
                        name,
                        str(spec.get("file") or suite.get("file") or "") or None,
                        line if isinstance(line, int) else None,
                        _playwright_error(test.get("results")),
                        "playwright-json",
                    )
                )
        children = suite.get("suites")
        if isinstance(children, list) and depth < MAX_PLAYWRIGHT_DEPTH:
            stack.extend((child, titles, depth + 1) for child in reversed(children))
    for err in report.get("errors") or ():
        if isinstance(err, dict):
            out.add(FailedTest("(Playwright error)", None, None, str(err.get("message") or ""), "playwright-json"))
    return True


def _playwright_error(results: Any) -> str:
    if not isinstance(results, list):
        return ""
    for result in reversed(results):
        if not isinstance(result, dict):
            continue
        error = result.get("error")
        if not isinstance(error, dict):
            errors = result.get("errors")
            error = errors[0] if isinstance(errors, list) and errors else None
        if isinstance(error, dict):
            message = error.get("message") or error.get("value") or ""
            if message:
                return str(message)
        if result.get("status") in ("timedOut", "interrupted"):
            return f"Test {result['status']}"
    return ""


# ---------------------------------------------------------------------------
# Report files
# ---------------------------------------------------------------------------


def summarize_report(
    file_name: str,
    data: bytes,
    *,
    mask: Mask | None = None,
    max_tests: int = MAX_TESTS,
) -> TestSummary | None:
    """Summarize one test report file: JUnit XML, Playwright JSON or ``go test -json`` output.

    Returns None when the file isn't a report this module reads, is larger than
    ``MAX_REPORT_BYTES``, or is unsafe (XML with a DTD). Pass ``mask`` (the run's secret masker)
    so secrets are masked before text is shortened.
    """
    if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_REPORT_BYTES:
        return None
    out = _Collector(max_tests, mask)
    head = bytes(data[:4096]).lstrip(b"\xef\xbb\xbf \t\r\n")
    lower_name = (file_name or "").lower()
    is_xml = head.startswith(b"<") or lower_name.endswith(".xml")
    if is_xml and mask is None:
        return out.summary if _parse_junit(bytes(data), out) else None
    text = bytes(data).decode("utf-8", errors="replace")
    if mask is not None:
        text = mask(text)  # the whole file, so no secret is cut in half
    if is_xml:
        return out.summary if _parse_junit(text, out) else None
    if head.startswith(b"{"):
        report: Any = None
        try:
            report = json.loads(text)
        except (ValueError, RecursionError):
            pass
        if report is not None:
            return out.summary if _parse_playwright(report, out) else None
    # Not one JSON document: maybe go test -json output, one event per line.
    if '"Action"' in text and _parse_go_json(text.splitlines(), out):
        return out.summary
    return None


# ---------------------------------------------------------------------------
# Reports printed to a log
# ---------------------------------------------------------------------------

_JUNIT_START_RE = re.compile(r"<(testsuites|testsuite)[\s>/]")
_PLAYWRIGHT_START_RE = re.compile(r'(?m)^[ \t]*\{[ \t]*\r?\n[ \t]*"config"[ \t]*:')


def _embedded_junit(text: str, out: _Collector) -> bool:
    found = False
    pos = 0
    for _ in range(MAX_EMBEDDED_REPORTS):
        match = _JUNIT_START_RE.search(text, pos)
        if not match:
            break
        start = match.start()
        closing = f"</{match.group(1)}>"
        end = text.find(closing, start)
        end = len(text) if end < 0 else end + len(closing)
        end = min(end, start + MAX_REPORT_BYTES)
        if _parse_junit(text[start:end], out):
            found = True
        pos = max(end, match.end())
    return found


def _embedded_playwright(text: str, out: _Collector) -> bool:
    found = False
    decoder = json.JSONDecoder()
    for count, match in enumerate(_PLAYWRIGHT_START_RE.finditer(text)):
        if count >= MAX_EMBEDDED_REPORTS:
            break
        start = text.index("{", match.start())
        try:
            report, _ = decoder.raw_decode(text[start : start + MAX_REPORT_BYTES])
        except (ValueError, RecursionError):
            continue
        if _parse_playwright(report, out):
            found = True
    return found


# ---------------------------------------------------------------------------
# Test runner output in a log
# ---------------------------------------------------------------------------


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


_GO_FAIL_RE = re.compile(r"^(\s*)--- FAIL: (\S+) \(\d+(?:\.\d+)?s\)")
_GO_RUN_RE = re.compile(r"^\s*=== (?:RUN|CONT|NAME)\s+(\S+)")
_GO_PKG_RE = re.compile(r"^(?:FAIL|ok)\s+(\S+)\s")


def _text_go(lines: list[str], out: _Collector) -> None:
    pending: list[tuple[str, str]] = []  # (test, error) not yet given a package
    run_output: dict[str, tuple[list[str], list[int]]] = {}
    current: str | None = None
    results: list[tuple[str, str, str]] = []

    def flush(pkg: str) -> None:
        names = _drop_failed_parents([(pkg, t) for t, _ in pending])
        keep = set(names)
        results.extend((pkg, t, e) for t, e in pending if (pkg, t) in keep)
        pending.clear()

    for i, line in enumerate(lines):
        match = _GO_FAIL_RE.match(line)
        if match:
            indent = len(match.group(1))
            body: list[str] = []
            for nxt in lines[i + 1 : i + 60]:
                if not nxt.strip() or _indent(nxt) <= indent or nxt.lstrip().startswith("--- "):
                    break
                body.append(nxt)
            name = match.group(2)
            if not body and name in run_output:
                body = ["".join(run_output[name][0])]
            if len(pending) < MAX_TRACKED:
                pending.append((name, "\n".join(body)))
            current = None
            continue
        match = _GO_RUN_RE.match(line)
        if match:
            current = match.group(1)
            continue
        match = _GO_PKG_RE.match(line)
        if match:
            flush(match.group(1))
            current = None
            continue
        if current is not None and len(run_output) < MAX_TRACKED and line.strip():
            parts = run_output.setdefault(current, ([], [0]))
            _append_limited(parts[0], parts[1], line + "\n")
    flush("")
    for pkg, test, error in results:
        file, line_no = _go_file(error)
        out.add(FailedTest(_go_name(pkg, test), file, line_no, error, "go-test"))


def _text_pytest(lines: list[str], out: _Collector) -> None:
    # No regular expressions on whole lines here or below where a line can be long: string
    # methods stay linear on hostile output.
    for line in lines:
        if line.startswith("FAILED "):
            rest = line[7:]
        elif line.startswith("ERROR "):
            rest = line[6:]
        else:
            continue
        node_id, _, message = rest.rstrip().partition(" - ")
        file, _, name = node_id.partition("::")
        if not file.endswith(".py") or not file or file[0].isspace():
            continue
        out.add(FailedTest(name or node_id, file, None, message, "pytest"))


_PW_HEADER_RE = re.compile(
    r"^\s*\d+\) (?:\[(?P<project>[^\]]{1,200})\] › )?(?P<file>[^\s:]{1,300}):(?P<line>\d{1,7}):\d{1,7} › (?P<title>.+)$"
)
_PW_SUMMARY_RE = re.compile(r"^\s*\d+ (failed|flaky|passed|skipped|did not run|interrupted)\b")
_PW_SUMMARY_ITEM_RE = re.compile(
    r"^\s+(?:\[(?P<project>[^\]]{1,200})\] › )?(?P<file>[^\s:]{1,300}):(?P<line>\d{1,7}):\d{1,7} › (?P<title>.+)$"
)


def _pw_title(match: re.Match[str]) -> str:
    return match.group("title").rstrip(" \t─")


def _text_playwright(lines: list[str], out: _Collector) -> None:
    headers: list[tuple[int, re.Match[str]]] = []
    failed_keys: set[tuple[str | None, str, str]] = set()
    has_summary = False
    section: str | None = None
    for i, line in enumerate(lines):
        if "›" not in line and not _PW_SUMMARY_RE.match(line):
            section = None if not line.strip() else section
            continue
        summary = _PW_SUMMARY_RE.match(line)
        if summary:
            section = summary.group(1)
            has_summary = has_summary or section == "failed"
            continue
        header = _PW_HEADER_RE.match(line)
        if header and len(headers) < MAX_TRACKED:
            headers.append((i, header))
            section = None
            continue
        item = _PW_SUMMARY_ITEM_RE.match(line)
        if item and section == "failed" and len(failed_keys) < MAX_TRACKED:
            failed_keys.add((item.group("project"), item.group("file"), _pw_title(item)))
    for n, (i, header) in enumerate(headers):
        key = (header.group("project"), header.group("file"), _pw_title(header))
        if has_summary and key not in failed_keys:
            continue  # flaky: passed on retry
        stop = headers[n + 1][0] if n + 1 < len(headers) else len(lines)
        body: list[str] = []
        for nxt in lines[i + 1 : min(stop, i + 40)]:
            if _PW_SUMMARY_RE.match(nxt):
                break
            body.append(nxt)
        name = _pw_title(header).strip()
        if header.group("project"):
            name = f"[{header.group('project')}] {name}"
        out.add(
            FailedTest(name, header.group("file"), int(header.group("line")), "\n".join(body).strip("\n"), "playwright")
        )


_JEST_TEST_RE = re.compile(r"^\s*● (.+)$")
_JEST_STOP_RE = re.compile(r"^\s*(?:●|(?:FAIL|PASS)\s+\S|Test Suites:|Tests:|Summary of all failing tests)")
_VITEST_RE = re.compile(r"^\s*FAIL\s+(\S+)\s+>\s+(.+)$")
_VITEST_STOP_RE = re.compile(r"^\s*(?:FAIL\s|⎯|Test Files\s)")


def _line_in(error: str, file: str | None) -> int | None:
    """The line of ``file`` named in a stack trace, like ``(src/a.test.js:4:21)``."""
    if not file:
        return None
    match = re.search(re.escape(file) + r":(\d{1,7}):\d", error)
    return int(match.group(1)) if match else None


def _text_jest(lines: list[str], out: _Collector) -> None:
    file: str | None = None
    for i, line in enumerate(lines):
        if "FAIL" not in line and "●" not in line:
            continue
        match = _VITEST_RE.match(line)
        if match:
            body = []
            for nxt in lines[i + 1 : i + 40]:
                if _VITEST_STOP_RE.match(nxt):
                    break
                body.append(nxt)
            error = "\n".join(body).strip("\n")
            name = match.group(2).strip()
            out.add(FailedTest(name, match.group(1), _line_in(error, match.group(1)), error, "vitest"))
            continue
        parts = line.split(None, 2)
        if len(parts) >= 2 and parts[0] == "FAIL" and (len(parts) == 2 or parts[2].startswith("(")):
            file = parts[1]  # Jest: "FAIL src/sum.test.js (1.2 s)"
            continue
        match = _JEST_TEST_RE.match(line)
        title = match.group(1).strip() if match else ""
        if title and title not in ("Console", "Summary of all failing tests"):
            body = []
            for nxt in lines[i + 1 : i + 40]:
                if _JEST_STOP_RE.match(nxt):
                    break
                body.append(nxt)
            error = "\n".join(body).strip("\n")
            out.add(FailedTest(title, file, _line_in(error, file), error, "jest"))


_CARGO_RE = re.compile(r"^---- (\S+) stdout ----\s*$")
_CARGO_PANIC_RE = re.compile(r"panicked at ([^\s:]{1,300}):(\d{1,7}):\d{1,7}")


def _text_cargo(lines: list[str], out: _Collector) -> None:
    for i, line in enumerate(lines):
        if not line.startswith("---- "):
            continue
        match = _CARGO_RE.match(line)
        if not match:
            continue
        body = []
        for nxt in lines[i + 1 : i + 40]:
            if nxt.startswith("---- ") or nxt.strip() in ("failures:", "successes:"):
                break
            body.append(nxt)
        error = "\n".join(body).strip("\n")
        panic = _CARGO_PANIC_RE.search(error)
        out.add(
            FailedTest(
                match.group(1),
                panic.group(1) if panic else None,
                int(panic.group(2)) if panic else None,
                error,
                "cargo",
            )
        )


def summarize_log(
    text: str, *, mask: Mask | None = None, max_tests: int = MAX_TESTS
) -> TestSummary:
    """Find failed tests in one step's log text.

    Reports printed to the log (``go test -json`` lines, JUnit XML, Playwright JSON) come first;
    test runner output is read only when the log has no such report.
    """
    out = _Collector(max_tests, mask)
    text = strip_ansi(text[:MAX_STEP_SCAN_CHARS])
    lines = text.splitlines()
    structured = False
    if '"Action"' in text:
        structured = _parse_go_json(lines, out) or structured
    if "<testsuite" in text:
        structured = _embedded_junit(text, out) or structured
    if '"config"' in text:
        structured = _embedded_playwright(text, out) or structured
    if not structured:
        short = [ln if len(ln) <= MAX_TEXT_LINE_CHARS else "" for ln in lines]
        if "--- FAIL: " in text:
            _text_go(short, out)
        if "FAILED " in text or "ERROR " in text:
            _text_pytest(short, out)
        if "›" in text:
            _text_playwright(short, out)
        if "●" in text or "FAIL " in text:
            _text_jest(short, out)
        if "---- " in text:
            _text_cargo(short, out)
    return out.summary


def failure_excerpt(
    text: str, *, mask: Mask | None = None, max_lines: int = EXCERPT_LINES, max_chars: int = EXCERPT_CHARS
) -> str:
    """The last lines of a step log, where the error usually is."""
    tail = text[-max(max_chars * 8, 64 * 1024) :]
    if mask is not None:
        tail = mask(tail)
    tail = _CONTROL_RE.sub("", strip_ansi(tail).replace("\r\n", "\n").replace("\r", "\n"))
    lines = [ln.rstrip() for ln in tail.rstrip().split("\n")]
    excerpt = "\n".join(lines[-max_lines:])
    if len(excerpt) > max_chars:
        excerpt = "…" + excerpt[-(max_chars - 1) :]
    return excerpt


# ---------------------------------------------------------------------------
# Run summary
# ---------------------------------------------------------------------------


class FailedTestView(BaseModel):
    job_id: str
    job: str
    step: str
    name: str
    file: str | None = None
    line: int | None = None
    error: str = ""
    source: str = ""
    artifact: str | None = None  # set when read from a kept report file, not a step log


class ReportFile(Protocol):
    """A report file from the run's kept artifacts (see ``artifact_reports``)."""

    label: str
    file_name: str
    data: bytes


class FailedStepView(BaseModel):
    job_id: str
    job: str
    step_id: str
    step: str
    status: str
    exit_code: int | None = None
    failed_tests: int = 0
    excerpt: str | None = None


class RunFailuresResponse(BaseModel):
    run_id: str
    repo: str
    status: str
    private: bool
    failed_tests: list[FailedTestView]
    failed_tests_total: int
    truncated: bool
    formats: list[str]
    failed_steps: list[FailedStepView]


def _is_job_summary_step(step: dict[str, Any]) -> bool:
    return str(step.get("step_id") or "").endswith("__job__")


def build_run_failures(
    run: dict[str, Any],
    steps: list[dict[str, Any]],
    mask: Mask,
    *,
    reports: Iterable[ReportFile] | None = None,
) -> RunFailuresResponse:
    """Summarize a run's failed tests from its step logs (``Database.list_run_steps`` rows).

    ``reports`` are test report files kept from the run's artifacts. They're read only when a
    step failed, after the logs, and a report that can't be read is skipped.
    """
    failed_steps = [s for s in steps if s.get("status") == "failed"]
    tests: list[FailedTestView] = []
    total = 0
    formats: list[str] = []
    found_per_step: dict[int, int] = {}
    jobs_with_tests: set[str] = set()
    masked: dict[int, str] = {}

    def masked_log(step: dict[str, Any]) -> str:
        if id(step) not in masked:
            masked[id(step)] = mask(step.get("log_text") or "")
        return masked[id(step)]

    if failed_steps:
        budget = MAX_RUN_SCAN_CHARS
        # Failed steps first; a later step may print a report, e.g. with ``if: failure()``.
        ordered = failed_steps + [s for s in steps if s.get("status") != "failed"]
        seen: set[tuple[str, str, str | None]] = set()
        for step in ordered:
            if not step.get("log_text") or budget <= 0:
                continue
            # Mask the whole log before cutting it, so no secret is cut in half.
            log = masked_log(step)[: min(budget, MAX_STEP_SCAN_CHARS)]
            budget -= len(log)
            summary = summarize_log(log, mask=mask, max_tests=MAX_TESTS)
            job = mask(step.get("job_name") or "")
            step_name = mask(step.get("step_name") or "")
            found = 0
            for test in summary.failed:
                key = (step.get("job_id") or "", test.name, test.file)
                if key in seen:
                    continue
                seen.add(key)
                found += 1
                if len(tests) < MAX_TESTS:
                    tests.append(
                        FailedTestView(
                            job_id=str(step.get("job_id") or ""),
                            job=job,
                            step=step_name,
                            name=test.name,
                            file=test.file,
                            line=test.line,
                            error=test.error,
                            source=test.source,
                        )
                    )
            found += max(0, summary.total_failed - len(summary.failed))
            total += found
            found_per_step[id(step)] = found
            if found:
                jobs_with_tests.add(str(step.get("job_id") or ""))
            for fmt in summary.formats:
                if fmt not in formats:
                    formats.append(fmt)

        if reports is not None:
            total += _add_report_tests(reports, mask, tests, formats)

    jobs_with_failed_steps = {
        s.get("job_id") for s in failed_steps if not _is_job_summary_step(s)
    }
    step_views: list[FailedStepView] = []
    excerpts = 0
    for step in failed_steps:
        if _is_job_summary_step(step) and step.get("job_id") in jobs_with_failed_steps:
            continue  # the job failed because of a step listed here
        if len(step_views) >= MAX_FAILED_STEPS:
            break
        found = found_per_step.get(id(step), 0)
        excerpt = None
        job_found = str(step.get("job_id") or "") in jobs_with_tests
        if not found and not job_found and excerpts < MAX_EXCERPTS:
            excerpt = failure_excerpt(masked_log(step)) or None
            excerpts += 1 if excerpt else 0
        step_views.append(
            FailedStepView(
                job_id=str(step.get("job_id") or ""),
                job=mask(step.get("job_name") or ""),
                step_id=str(step.get("step_id") or ""),
                step=mask(step.get("step_name") or ""),
                status=str(step.get("status") or ""),
                exit_code=step.get("exit_code"),
                failed_tests=found,
                excerpt=excerpt,
            )
        )
    return RunFailuresResponse(
        run_id=run["id"],
        repo=run["repo_name"],
        status=run["status"],
        private=bool(run.get("is_private")),
        failed_tests=tests,
        failed_tests_total=total,
        truncated=total > len(tests),
        formats=formats,
        failed_steps=step_views,
    )


def _add_report_tests(
    reports: Iterable[ReportFile],
    mask: Mask,
    tests: list[FailedTestView],
    formats: list[str],
) -> int:
    """Add the failed tests of kept report files. Returns how many new failed tests they had.

    A test already found in a log (same name and file) isn't counted again. Never raises
    because of a report: a bad one is skipped.
    """
    known = {(t.name, t.file) for t in tests}
    added = 0
    iterator = iter(reports)
    while True:
        try:
            report = next(iterator)
        except StopIteration:
            break
        except Exception:  # noqa: BLE001 - reading artifacts must never break the summary
            break
        try:
            summary = summarize_report(report.file_name, report.data, mask=mask, max_tests=MAX_TESTS)
        except Exception:  # noqa: BLE001 - same: a report we can't read is skipped
            continue
        if summary is None:
            continue
        label = _clean(report.label, MAX_FILE_CHARS, mask, one_line=True)
        new = 0
        for test in summary.failed:
            key = (test.name, test.file)
            if key in known:
                continue
            known.add(key)
            new += 1
            if len(tests) < MAX_TESTS:
                tests.append(
                    FailedTestView(
                        job_id="",
                        job="",
                        step="",
                        name=test.name,
                        file=test.file,
                        line=test.line,
                        error=test.error,
                        source=test.source,
                        artifact=label,
                    )
                )
        new += max(0, summary.total_failed - len(summary.failed))
        added += new
        if new:
            for fmt in summary.formats:
                if fmt not in formats:
                    formats.append(fmt)
    return added


def failures_text(view: RunFailuresResponse) -> str:
    """Plain-text form of the summary, for the run page."""
    out: list[str] = []
    if view.failed_tests:
        shown = len(view.failed_tests)
        count = f"{view.failed_tests_total} failed test{'s' if view.failed_tests_total != 1 else ''}"
        out.append(count + (f" (first {shown} shown)" if view.truncated else ""))
        for test in view.failed_tests:
            where = ""
            if test.file:
                where = f" ({test.file}{f':{test.line}' if test.line else ''})"
            out.append("")
            origin = f"artifact {test.artifact}" if test.artifact else f"{test.job} / {test.step}"
            out.append(f"{origin}: {test.name}{where}")
            for line in test.error.splitlines():
                out.append(f"    {line}")
    for step in view.failed_steps:
        if step.excerpt is None:
            continue
        out.append("")
        out.append(f"{step.job} / {step.step} failed; no test results found. End of its log:")
        for line in step.excerpt.splitlines():
            out.append(f"    {line}")
    return "\n".join(out).strip("\n")

