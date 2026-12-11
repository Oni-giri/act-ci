"""Hand memory that request threads free back to the system (ACT-51).

glibc gives each thread that allocates its own heap (an arena). By default, once a large block
(a 2 MiB log, a response body) is freed, glibc raises its thresholds to that block's size: later
blocks that size come from the arena instead of their own mapping, and up to twice that size
stays at the top of each arena, free but resident. ``malloc_trim()`` never releases the top of a
thread's arena. FastAPI runs sync routes in a pool of up to 40 threads, so the admin pages' reads
left about 25 MiB resident at idle in the speed harness (``scripts/ui_bench``).

Fixing the thresholds at glibc's own starting values also turns the raising off: blocks of 128 KiB
and more get their own mapping, returned when freed, and an arena's free top is returned once it
passes 128 KiB. Other C libraries don't have this behaviour and are left alone, and so are
thresholds set in the environment.
"""

from __future__ import annotations

import ctypes
import os
import platform
from typing import Any

# From glibc's malloc.h.
M_TRIM_THRESHOLD = -1
M_MMAP_THRESHOLD = -3
THRESHOLD_BYTES = 128 * 1024

_ENV_SETTINGS = ("MALLOC_TRIM_THRESHOLD_", "MALLOC_MMAP_THRESHOLD_")
_TUNABLES = ("glibc.malloc.trim_threshold", "glibc.malloc.mmap_threshold")


def _set_in_environment() -> bool:
    tunables = os.environ.get("GLIBC_TUNABLES", "")
    return any(name in os.environ for name in _ENV_SETTINGS) or any(
        name in tunables for name in _TUNABLES
    )


def tune_malloc(libc: Any = None) -> bool:
    """Fix glibc's mmap and trim thresholds at 128 KiB. True when they were set.

    Optional tuning: it never raises, so it can never stop Act-CI from starting.
    """
    try:
        return _tune(libc)
    except Exception:  # noqa: BLE001 - e.g. libc_ver() reading an unreadable sys.executable
        return False


def _tune(libc: Any) -> bool:
    if libc is None:
        if platform.system() != "Linux" or platform.libc_ver()[0] != "glibc":
            return False
        libc = ctypes.CDLL("libc.so.6")
    if _set_in_environment():
        return False
    mmap_set = libc.mallopt(M_MMAP_THRESHOLD, THRESHOLD_BYTES) == 1
    trim_set = libc.mallopt(M_TRIM_THRESHOLD, THRESHOLD_BYTES) == 1
    return mmap_set and trim_set
