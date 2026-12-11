"""ACT-51: glibc hands back memory that request threads free (see ``act_ci.malloc_tuning``)."""

from __future__ import annotations

import os
import platform
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from act_ci import app as app_module
from act_ci import malloc_tuning
from act_ci.malloc_tuning import M_MMAP_THRESHOLD, M_TRIM_THRESHOLD, THRESHOLD_BYTES, tune_malloc

SRC = Path(__file__).resolve().parents[1] / "src"
IS_GLIBC = platform.system() == "Linux" and platform.libc_ver()[0] == "glibc"


class FakeLibc:
    def __init__(self, result: int = 1) -> None:
        self.calls: list[tuple[int, int]] = []
        self.result = result

    def mallopt(self, param: int, value: int) -> int:
        self.calls.append((param, value))
        return self.result


@pytest.fixture(autouse=True)
def no_malloc_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("MALLOC_TRIM_THRESHOLD_", "MALLOC_MMAP_THRESHOLD_", "GLIBC_TUNABLES"):
        monkeypatch.delenv(name, raising=False)


def test_fixes_both_thresholds_at_128_kib() -> None:
    libc = FakeLibc()
    assert tune_malloc(libc) is True
    assert libc.calls == [(M_MMAP_THRESHOLD, THRESHOLD_BYTES), (M_TRIM_THRESHOLD, THRESHOLD_BYTES)]
    assert (M_TRIM_THRESHOLD, M_MMAP_THRESHOLD, THRESHOLD_BYTES) == (-1, -3, 128 * 1024)


def test_reports_a_refused_setting() -> None:
    libc = FakeLibc(result=0)
    assert tune_malloc(libc) is False
    assert len(libc.calls) == 2


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MALLOC_TRIM_THRESHOLD_", "1048576"),
        ("MALLOC_MMAP_THRESHOLD_", "65536"),
        ("GLIBC_TUNABLES", "glibc.malloc.trim_threshold=1048576"),
        ("GLIBC_TUNABLES", "glibc.malloc.arena_max=2:glibc.malloc.mmap_threshold=65536"),
    ],
)
def test_keeps_thresholds_set_in_the_environment(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    libc = FakeLibc()
    assert tune_malloc(libc) is False
    assert libc.calls == []


def test_other_tunables_dont_stop_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLIBC_TUNABLES", "glibc.malloc.arena_max=2")
    assert tune_malloc(FakeLibc()) is True


def test_leaves_other_c_libraries_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(malloc_tuning.platform, "libc_ver", lambda: ("", ""))
    assert tune_malloc() is False
    monkeypatch.setattr(malloc_tuning.platform, "system", lambda: "Darwin")
    assert tune_malloc() is False


def test_create_app_tunes_before_anything_else(
    monkeypatch: pytest.MonkeyPatch, test_settings
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(app_module, "tune_malloc", lambda: calls.append("tune"))
    monkeypatch.setattr(
        app_module, "validate_published_host_auth", lambda cfg: calls.append("validate")
    )
    app_module.create_app(test_settings)
    assert calls[:2] == ["tune", "validate"]


# A worker thread frees an 8 MiB block (glibc then raises its thresholds when they aren't fixed),
# then 4 blocks of 3 MiB. Untuned, the 12 MiB stay at the top of the thread's arena, which
# malloc_trim() doesn't release.
PROBE = textwrap.dedent(
    """
    import ctypes, sys, threading
    from act_ci.malloc_tuning import tune_malloc

    libc = ctypes.CDLL("libc.so.6")
    if sys.argv[1] == "tuned":
        assert tune_malloc()

    def rss_kib():
        with open("/proc/self/status") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])

    def work():
        big = b"x" * (8 << 20)
        del big
        blocks = [b"y" * (3 << 20) for _ in range(4)]
        del blocks

    libc.malloc_trim(0)
    before = rss_kib()
    thread = threading.Thread(target=work)
    thread.start()
    thread.join()
    libc.malloc_trim(0)
    print(rss_kib() - before)
    """
)


def _kept_kib(mode: str) -> int:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MALLOC_", "GLIBC_TUNABLES"))}
    env["PYTHONPATH"] = str(SRC)
    out = subprocess.run(
        [sys.executable, "-c", PROBE, mode], env=env, capture_output=True, text=True, check=True,
        timeout=60,
    )
    return int(out.stdout.strip())


@pytest.mark.skipif(not IS_GLIBC, reason="glibc only")
def test_memory_freed_by_a_worker_thread_goes_back_to_the_system() -> None:
    assert _kept_kib("tuned") < 2 * 1024
    # The probe does show the problem without the fix.
    assert _kept_kib("untuned") > 8 * 1024


def test_a_libc_that_cannot_be_loaded_or_called_never_stops_startup(monkeypatch) -> None:
    import ctypes
    import platform

    from act_ci import malloc_tuning

    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(platform, "libc_ver", lambda *a, **k: ("glibc", "2.39"))

    def no_libc(*args, **kwargs):
        raise OSError("libc.so.6: cannot open shared object file")

    monkeypatch.setattr(ctypes, "CDLL", no_libc)
    assert malloc_tuning.tune_malloc() is False

    class NoMallopt:
        pass

    for name in malloc_tuning._ENV_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("GLIBC_TUNABLES", raising=False)
    assert malloc_tuning.tune_malloc(NoMallopt()) is False


@pytest.mark.parametrize("error", [FileNotFoundError("no python binary"), ValueError("bad")])
def test_a_failing_libc_check_never_stops_startup(monkeypatch, error: Exception) -> None:
    """On musl, libc_ver() scans sys.executable; an unreadable one must not stop create_app."""

    def broken(*args, **kwargs):
        raise error

    monkeypatch.setattr(malloc_tuning.platform, "system", lambda: "Linux")
    monkeypatch.setattr(malloc_tuning.platform, "libc_ver", broken)
    assert tune_malloc() is False


def test_a_missing_python_binary_on_musl_never_stops_startup(monkeypatch) -> None:
    """The reviewer's case for real: no CS_GNU_LIBC_VERSION, and sys.executable is gone."""
    monkeypatch.setattr(malloc_tuning.platform, "system", lambda: "Linux")

    def no_confstr(name):
        raise ValueError("unrecognized configuration name")

    monkeypatch.setattr(os, "confstr", no_confstr)
    monkeypatch.setattr(sys, "executable", "/nonexistent/python3")
    assert tune_malloc() is False
