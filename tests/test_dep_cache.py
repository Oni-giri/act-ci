"""Dependency cache: who can save and read, keeping runs and repositories apart, and limits."""

from __future__ import annotations

import asyncio
import dataclasses
import http.client
import ipaddress
import json
import os
import re
import socket
import sqlite3
import subprocess
import threading
import time
from collections import namedtuple
from contextlib import closing
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote, urlsplit

import pytest
from fastapi.testclient import TestClient

from act_ci import cache_proxy
from act_ci import cache_server as cache_server_module
from act_ci import runner as runner_module
from act_ci import dep_cache as dep_cache_module
from act_ci.app import create_app
from act_ci.cache_server import MAX_CONNECTIONS, MAX_JSON_BYTES, MAX_WAITING, CacheServer
from act_ci.config import Settings, load_settings, validate_scheduler_settings
from act_ci.dep_cache import (
    DEFAULT_SCOPE,
    MAX_AGE_SECONDS,
    MAX_UNUSED_SECONDS,
    MIB,
    NO_ACCESS,
    CacheAccess,
    CacheError,
    DependencyCache,
    RunCache,
    cache_access,
)
from act_ci.models import TriggerRunRequest
from act_ci.runner import ActiveRunCache, RunnerWorker
from act_ci.security import SecretMasker
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.admin_api_client import AdminApi
from tests.conftest import init_local_git_fixture

MAIN, BRANCH, TAGGED, FORK = "a" * 40, "b" * 40, "c" * 40, "d" * 40
REFS = (
    f"{MAIN}\tHEAD\n{MAIN}\trefs/heads/main\n{BRANCH}\trefs/heads/feature\n"
    f"{TAGGED}\trefs/tags/v1\n"
)
LOCAL = "127.0.0.1"
URL = "https://github.com/example/app.git"


D = DEFAULT_SCOPE
FEATURE = "refs/heads/feature"
SAVE_DEFAULT = CacheAccess((D,), D)
READ_DEFAULT = CacheAccess((D,), None)
SAVE_FEATURE = CacheAccess((FEATURE, D), FEATURE)
READ_FEATURE = CacheAccess((FEATURE, D), None)


@pytest.mark.parametrize(
    ("refs", "commit", "changed", "ref", "expected"),
    [
        (REFS, MAIN, False, "main", SAVE_DEFAULT),
        (REFS, MAIN, False, "feature", SAVE_DEFAULT),  # the ref asked for doesn't matter
        (REFS, MAIN, True, "main", READ_DEFAULT),  # overlay or replacement workflow
        (REFS, BRANCH, False, "feature", SAVE_FEATURE),
        (REFS, BRANCH, False, BRANCH, SAVE_FEATURE),
        (REFS, BRANCH, False, "main", SAVE_FEATURE),  # it can't choose the default branch
        (REFS, BRANCH, True, "feature", READ_FEATURE),
        (REFS + f"{BRANCH}\trefs/heads/other\n", BRANCH, False, "refs/heads/other",
         CacheAccess(("refs/heads/other", D), "refs/heads/other")),
        (REFS + f"{BRANCH}\trefs/heads/other\n", BRANCH, False, "v1", SAVE_FEATURE),
        (REFS, TAGGED, False, "v1", READ_DEFAULT),
        (REFS, FORK, False, "feature", NO_ACCESS),
        (REFS + f"{FORK}\trefs/pull/7/head\n", FORK, False, "refs/pull/7/head", NO_ACCESS),
        # A branch with "HEAD" in its name isn't the default branch.
        (REFS + f"{BRANCH}\trefs/heads/x/HEAD\n", BRANCH, False, "x/HEAD",
         CacheAccess(("refs/heads/x/HEAD", D), "refs/heads/x/HEAD")),
        (f"{BRANCH}\trefs/heads/HEAD\n", BRANCH, False, "HEAD",
         CacheAccess(("refs/heads/HEAD", D), "refs/heads/HEAD")),
        ("", MAIN, False, "main", NO_ACCESS),  # ls-remote failed
        ("fatal: could not read from remote\n", MAIN, False, "main", NO_ACCESS),
        (f"remote: {FORK}\tHEAD\n", FORK, False, "main", NO_ACCESS),
        ("\tHEAD\n", "", False, "main", NO_ACCESS),
        (f"{MAIN[:12]}\tHEAD\n", MAIN[:12], False, "main", NO_ACCESS),
    ],
)
def test_access_depends_only_on_the_git_servers_refs(
    refs: str, commit: str, changed: bool, ref: str, expected: CacheAccess
) -> None:
    assert cache_access(refs, commit, changed=changed, requested_ref=ref) == expected


def _git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid"]
    return subprocess.run(
        ["git", *identity, *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


async def test_access_for_each_kind_of_ref_using_real_git(
    test_settings: Settings, tmp_path: Path
) -> None:
    source = tmp_path / "source"
    commits = {"old": init_local_git_fixture(source)}

    def commit(name: str) -> None:
        _git(source, "commit", "--allow-empty", "-m", name)
        commits[name] = _git(source, "rev-parse", "HEAD")

    default = _git(source, "symbolic-ref", "--short", "HEAD")
    commit("light")
    _git(source, "tag", "light-tag")
    commit("annotated")
    _git(source, "tag", "-a", "annotated-tag", "-m", "x")
    commit("latest")
    _git(source, "checkout", "-q", "-b", "feature")
    commit("feature")
    _git(source, "checkout", "-q", "--detach")
    commit("fork")  # only in a pull request ref, like a fork's commit on GitHub
    _git(source, "update-ref", "refs/pull/7/head", commits["fork"])
    _git(source, "checkout", "-q", default)

    worker = create_app(dataclasses.replace(test_settings, cache_max_mb=10)).state.worker
    slot = worker.slots[0]

    async def access(ref: str) -> CacheAccess:
        folder = tmp_path / f"ws-{len(list(tmp_path.iterdir()))}"
        run_tmp = folder / "tmp"
        (folder / "ws").mkdir(parents=True)
        run_tmp.mkdir()
        sha = await worker._clone_and_checkout(
            run_id="run_test", git_url=str(source), requested_ref=ref, credential_type="token",
            credential="secret-token", workspace_dir=folder / "ws", run_tmp_dir=run_tmp,
            masker=SecretMasker([]), deadline=asyncio.get_running_loop().time() + 30,
            slot_state=slot,
        )
        assert [p for p in run_tmp.rglob("*") if p.is_file()] == []  # credentials are removed
        return cache_access(slot.remote_refs, sha, changed=False, requested_ref=ref)

    assert await access("HEAD") == SAVE_DEFAULT
    assert await access(default) == SAVE_DEFAULT
    assert await access(commits["latest"]) == SAVE_DEFAULT
    assert await access("feature") == SAVE_FEATURE
    assert await access("light-tag") == READ_DEFAULT
    assert await access("annotated-tag") == READ_DEFAULT
    assert await access(commits["old"]) == NO_ACCESS
    assert "refs/pull/" not in slot.remote_refs
    assert cache_access(slot.remote_refs, commits["fork"], changed=False) == NO_ACCESS


KEYS = {DependencyCache.repo_key(repo, URL) for repo in (1, 2, 3)}


@pytest.fixture
def cache(tmp_path: Path) -> DependencyCache:
    cache = DependencyCache(tmp_path / "cache", 10 * MIB)
    cache.start(KEYS)
    return cache


def _open(
    cache: DependencyCache,
    run_id: str,
    *,
    save: bool = True,
    repo: int = 1,
    url: str = URL,
    branch: str | None = None,
) -> RunCache:
    scopes = (D,) if branch is None else (f"refs/heads/{branch}", D)
    access = CacheAccess(scopes, scopes[0] if save else None)
    run = cache.open_run(repo_id=repo, git_url=url, run_id=run_id, access=access)
    assert run is not None
    return run


def _put(run: RunCache, key: str, data: bytes, version: str = "v") -> int:
    upload = run.reserve(key, version, len(data))
    with run.start_write(upload, 0, len(data)) as writer:
        writer.write(data)
    run.commit(upload, len(data))
    return upload


def _get(run: RunCache, *keys: str, version: str = "v") -> bytes | None:
    hit = run.find(list(keys), version)
    if hit is None:
        return None
    fd = run.open_entry(hit.entry)
    assert fd is not None
    with os.fdopen(fd, "rb") as file:
        return file.read()


def _save(cache: DependencyCache, run_id: str, **entries: bytes) -> None:
    run = _open(cache, run_id)
    for key, data in entries.items():
        _put(run, key, data)
    cache.close_run(run, save=True)


def _leftovers(cache: DependencyCache) -> tuple[list[str], list[str]]:
    """Files in the saved cache that aren't in the index, and any run folders."""
    with sqlite3.connect(cache.root / "index.db") as conn:
        known = {row[0] for row in conn.execute("SELECT id FROM entries")}
    entries = [p.name for p in (cache.root / "entries").iterdir() if p.name not in known]
    return entries, [p.name for p in (cache.root / "runs").iterdir()]


# ---- Saving and reading ----


def test_saved_entries_are_available_to_later_runs(cache: DependencyCache) -> None:
    _save(cache, "first", go=b"one")
    run = _open(cache, "second", save=False)
    assert _get(run, "go") == b"one"
    assert _get(run, "go", version="other") is None
    cache.close_run(run, save=True)
    assert _leftovers(cache) == ([], [])


@pytest.mark.parametrize(("can_save", "save"), [(False, True), (True, False), (False, False)])
def test_other_runs_never_change_the_saved_cache(
    cache: DependencyCache, can_save: bool, save: bool
) -> None:
    _save(cache, "trusted", go=b"good")
    run = _open(cache, "other", save=can_save)
    with pytest.raises(CacheError) as exists:
        run.reserve("GO", "v", 4)  # keys ignore upper and lower case
    assert exists.value.status == 409
    _put(run, "go-newer", b"poison")
    assert _get(run, "go-newer") == b"poison"  # later jobs in the same run can use it
    cache.close_run(run, save=save)

    check = _open(cache, "check", save=False)
    assert _get(check, "go") == b"good"
    assert _get(check, "go-newer") is None
    assert _get(check, "go-") is None
    assert _leftovers(cache)[0] == []


def test_runs_that_save_at_the_same_time_keep_each_others_entries(
    cache: DependencyCache,
) -> None:
    _save(cache, "earlier", base=b"base")
    lint, tests = _open(cache, "lint"), _open(cache, "tests")
    _put(lint, "lint", b"lint")
    _put(lint, "shared", b"first")
    _put(tests, "tests", b"tests")
    _put(tests, "SHARED", b"second")
    cache.close_run(lint, save=True)
    cache.close_run(tests, save=True)
    check = _open(cache, "check")
    assert [_get(check, key) for key in ("base", "lint", "tests", "shared")] == [
        b"base", b"lint", b"tests", b"first",
    ]
    assert _leftovers(cache)[0] == []


def test_repositories_and_git_urls_have_separate_caches(cache: DependencyCache) -> None:
    _save(cache, "one", go=b"one")
    hit = _open(cache, "same").find(["go"], "v")
    assert hit is not None
    for other in (
        _open(cache, "repo", repo=2),
        _open(cache, "url", url="https://github.com/example/new.git"),
    ):
        assert _get(other, "go") is None
        assert other.open_entry(hit.entry) is None  # even with the exact ID
        _put(other, "go", b"separate")


def test_lookup_order_matches_github(cache: DependencyCache) -> None:
    _save(cache, "a", **{"Linux-go-1": b"1"})
    _save(cache, "b", **{"Linux-go-2": b"2"})
    _save(cache, "c", **{"Linux-go": b"exact"})
    run = _open(cache, "run")
    assert _get(run, "linux-GO-1") == b"1"
    assert _get(run, "Linux-go") == b"exact"  # exact matches come first
    assert _get(run, "Linux-go-") == b"2"  # then the newest that starts with the key
    assert _get(run, "missing", "Linux-go-1") == b"1"
    assert _get(run, "go") is None
    assert _get(run, "") is None
    hit = run.find(["linux-go-1"], "v")
    assert hit is not None and hit.key == "Linux-go-1"  # so actions see an exact match


def test_unfinished_entries_are_never_used_or_saved(cache: DependencyCache) -> None:
    run = _open(cache, "run")
    upload = run.reserve("partial", "v", 4)
    with run.start_write(upload, 0, 4) as writer:
        writer.write(b"ab")
    with pytest.raises(CacheError):
        run.commit(upload, 2)
    assert _get(run, "partial") is None
    assert run.open_entry(f"run-{upload}") is None
    _put(run, "done", b"done")
    cache.close_run(run, save=True)
    check = _open(cache, "check")
    assert (_get(check, "partial"), _get(check, "done")) == (None, b"done")


def test_nothing_can_be_used_after_the_run_is_closed(cache: DependencyCache) -> None:
    run = _open(cache, "run")
    upload = _put(run, "go", b"one")
    cache.close_run(run, save=False)
    for action in (
        lambda: run.find(["go"], "v"),
        lambda: run.reserve("new", "v", 1),
        lambda: run.start_write(upload, 0, 1),
        lambda: run.commit(upload, 1),
        lambda: run.open_entry(f"run-{upload}"),
    ):
        with pytest.raises(CacheError):
            action()


# ---- Parts ----


def test_parts_can_arrive_in_any_order_and_be_retried(cache: DependencyCache) -> None:
    run = _open(cache, "run")
    upload = run.reserve("go", "v", 6)
    with run.start_write(upload, 3, 6) as writer:
        writer.write(b"def")
    with pytest.raises(CacheError):
        run.commit(upload, 6)  # the first part is missing
    with run.start_write(upload, 0, 3) as writer:
        writer.write(b"x")  # this attempt fails
    with run.start_write(upload, 0, 3) as writer:
        writer.write(b"abX")
    with run.start_write(upload, 0, 3) as writer:
        with pytest.raises(CacheError):
            run.start_write(upload, 0, 3)  # the same part is still uploading
        with pytest.raises(CacheError):
            run.commit(upload, 6)
        writer.write(b"abc")
        with pytest.raises(CacheError):
            writer.write(b"d")  # can't write past the end of its range
    for start, end in ((0, 6), (2, 4), (-1, 2), (4, 4)):
        with pytest.raises(CacheError):
            run.start_write(upload, start, end)
    for size in (5, 7, 0):
        with pytest.raises(CacheError):
            run.commit(upload, size)
    run.commit(upload, 6)
    with pytest.raises(CacheError):
        run.start_write(upload, 0, 3)
    assert _get(run, "go") == b"abcdef"


def test_an_entry_cannot_be_finished_while_it_could_still_change(
    cache: DependencyCache,
) -> None:
    run = _open(cache, "run")
    upload = run.reserve("go", "v", None)
    with run.start_write(upload, 0, 3) as writer:
        writer.write(b"abc")
    with run.start_write(upload, 3, 6) as writer:
        with pytest.raises(CacheError):
            run.commit(upload, 3)  # these bytes are complete, but more are being added
        assert _get(run, "go") is None
        writer.write(b"de")  # this part isn't finished, so it must not be kept
    run.commit(upload, 3)
    assert _get(run, "go") == b"abc"


def test_a_refused_retry_keeps_the_part_already_uploaded(
    cache: DependencyCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _open(cache, "run")
    upload = run.reserve("go", "v", 6)
    for start, data in ((0, b"abc"), (3, b"def")):
        with run.start_write(upload, start, start + 3) as writer:
            writer.write(data)
    _set_free_space(monkeypatch, [0])
    with pytest.raises(CacheError, match="disk space"):
        run.start_write(upload, 0, 3)
    monkeypatch.undo()
    run.commit(upload, 6)
    assert _get(run, "go") == b"abcdef"


# ---- Branches ----


def test_branches_save_their_own_entries_and_read_the_default_branchs(
    cache: DependencyCache,
) -> None:
    _save(cache, "main", go=b"main")
    feature = _open(cache, "feature", branch="feature")
    assert _get(feature, "go") == b"main"
    _put(feature, "GO", b"feature")  # the same key can be saved again on a branch
    _put(feature, "extra", b"feature")
    assert _get(feature, "go") == b"feature"
    cache.close_run(feature, save=True)

    again = _open(cache, "again", branch="feature", save=False)
    assert (_get(again, "go"), _get(again, "extra")) == (b"feature", b"feature")
    with pytest.raises(CacheError) as exists:
        again.reserve("extra", "v", 1)
    assert exists.value.status == 409
    main, other = _open(cache, "main2", save=False), _open(cache, "other", branch="other")
    assert (_get(main, "go"), _get(main, "extra")) == (b"main", None)
    assert (_get(other, "go"), _get(other, "extra")) == (b"main", None)
    hit = again.find(["extra"], "v")
    assert hit is not None
    assert main.open_entry(hit.entry) is None and other.open_entry(hit.entry) is None
    assert sorted(k for _, k, _ in cache.saved_entries(main.repo_key, D, "v")) == ["go"]


def test_runs_without_access_never_open_the_cache(cache: DependencyCache) -> None:
    assert cache.open_run(repo_id=1, git_url=URL, run_id="fork", access=NO_ACCESS) is None


def test_an_entry_that_cant_be_added_leaves_no_file(
    cache: DependencyCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FailingInsert:
        def __init__(self, conn: sqlite3.Connection) -> None:
            self.conn = conn

        def execute(self, sql: str, params: Any = ()) -> Any:
            if sql.startswith("INSERT") and params[3] == "bad":
                raise sqlite3.OperationalError("disk I/O error")
            return self.conn.execute(sql, params)

        def __getattr__(self, name: str) -> Any:
            return getattr(self.conn, name)

        def __enter__(self) -> FailingInsert:
            self.conn.__enter__()
            return self

        def __exit__(self, *exc: Any) -> Any:
            return self.conn.__exit__(*exc)

    real = cache._connect
    monkeypatch.setattr(cache, "_connect", lambda: FailingInsert(real()))
    _save(cache, "run", bad=b"bad", good=b"good")
    assert _leftovers(cache) == ([], [])
    check = _open(cache, "check")
    assert (_get(check, "bad"), _get(check, "good")) == (None, b"good")


def test_an_older_index_layout_is_replaced(cache: DependencyCache) -> None:
    _save(cache, "run", go=b"one")
    with closing(sqlite3.connect(cache.root / "index.db")) as conn:
        conn.execute("PRAGMA user_version = 1")
    restarted = DependencyCache(cache.root, cache.max_bytes)
    restarted.start(KEYS)
    assert restarted.saved_bytes() == 0 and _leftovers(restarted) == ([], [])
    _save(restarted, "new", go=b"two")
    assert _get(_open(restarted, "check"), "go") == b"two"


# ---- Limits ----


def test_run_limit_counts_claimed_space_once(cache: DependencyCache) -> None:
    run = _open(cache, "run")
    with pytest.raises(CacheError):
        run.reserve("too-big", "v", 11 * MIB)
    upload = run.reserve("a", "v", None)
    for _ in range(5):  # retries don't use up more of the limit
        with run.start_write(upload, 0, 6 * MIB) as writer:
            writer.write(b"x" * (6 * MIB))
    second = run.reserve("b", "v", None)
    with pytest.raises(CacheError):
        run.start_write(second, 0, 5 * MIB)
    with pytest.raises(CacheError):
        run.start_write(second, 10**14, 10**14 + 1)  # a huge gap counts too
    run.start_write(second, 0, 3 * MIB).__exit__()


def test_empty_entries_also_count_towards_limits(
    cache: DependencyCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _open(cache, "many")
    for i in range(dep_cache_module.MAX_ENTRIES_PER_RUN):
        run.reserve(f"key-{i}", "v", None)
    with pytest.raises(CacheError):
        run.reserve("one-more", "v", None)

    small = DependencyCache(cache.root.parent / "small", 3 * 4096)
    small.start(KEYS)
    run = _open(small, "run")
    for i in range(3):
        run.reserve(f"key-{i}", "v", None)
    with pytest.raises(CacheError):
        run.reserve("key-3", "v", None)

    monkeypatch.setattr(dep_cache_module, "MAX_RANGES_PER_ENTRY", 2)
    upload = _open(cache, "parts").reserve("parts", "v", None)
    run = _open(cache, "parts2")
    upload = run.reserve("parts", "v", None)
    for start in (0, 1):
        with run.start_write(upload, start, start + 1) as writer:
            writer.write(b"x")
    with pytest.raises(CacheError):
        run.start_write(upload, 2, 3)


def _set_free_space(monkeypatch: pytest.MonkeyPatch, free: list[int]) -> None:
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(
        dep_cache_module.shutil, "disk_usage", lambda _path: usage(0, 0, free[0])
    )


def test_uploads_never_use_the_reserved_disk_space(
    cache: DependencyCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, other = _open(cache, "run"), _open(cache, "other")
    uploads = [run.reserve(f"key-{i}", "v", None) for i in range(2)]
    other_upload = other.reserve("key", "v", None)
    free = [dep_cache_module.MIN_FREE_BYTES + 4 * MIB]
    _set_free_space(monkeypatch, free)

    with run.start_write(uploads[0], 0, 3 * MIB):
        # Uploads in progress count, even in other runs.
        for target, upload in ((run, uploads[1]), (other, other_upload)):
            with pytest.raises(CacheError, match="disk space"):
                target.start_write(upload, 0, 2 * MIB)
        other.start_write(other_upload, 0, MIB).__exit__()

    # Space claimed by a cancelled upload is checked again before it's written.
    run.start_write(uploads[1], 0, 4 * MIB).__exit__()
    free[0] = dep_cache_module.MIN_FREE_BYTES + 2 * MIB
    for upload, size in ((uploads[0], 3 * MIB), (uploads[1], 4 * MIB)):
        with pytest.raises(CacheError, match="disk space"):
            run.start_write(upload, 0, size)
    free[0] = 0
    with pytest.raises(CacheError, match="disk space"):
        run.reserve("another", "v", None)
    assert cache._pending == 0


def test_space_is_released_after_errors(
    cache: DependencyCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _open(cache, "run")
    upload = run.reserve("key", "v", None)
    with pytest.raises(RuntimeError):
        with run.start_write(upload, 0, MIB):
            raise RuntimeError("connection lost")
    (run.folder / f"{upload}.part").unlink()
    with pytest.raises(OSError):
        run.start_write(upload, 0, MIB)
    assert cache._pending == 0


def test_entries_unused_for_longest_are_deleted_first_across_repositories(
    cache: DependencyCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1_000_000.0]
    monkeypatch.setattr(dep_cache_module.time, "time", lambda: now[0])
    for repo in (1, 2):
        now[0] += 1
        run = _open(cache, f"run-{repo}", repo=repo)
        _put(run, "key", b"x" * (4 * MIB))
        cache.close_run(run, save=True)
    now[0] += 1
    assert _get(_open(cache, "use", save=False, repo=1), "key") is not None
    now[0] += 1
    run = _open(cache, "run-3", repo=3)
    _put(run, "key", b"x" * (4 * MIB))
    cache.close_run(run, save=True)
    found = [_get(_open(cache, f"check-{r}", repo=r), "key") is not None for r in (1, 2, 3)]
    assert found == [True, False, True]
    assert cache.saved_bytes() <= cache.max_bytes
    assert _leftovers(cache)[0] == []


def test_saved_entries_have_a_count_limit(
    cache: DependencyCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dep_cache_module, "MAX_ENTRIES", 2)
    for name in ("a", "b", "c"):
        _save(cache, name, **{name: b"x"})
    check = _open(cache, "check")
    assert [_get(check, name) for name in ("a", "b", "c")] == [None, b"x", b"x"]


@pytest.mark.parametrize("clean", [True, False])
def test_entries_expire(
    cache: DependencyCache, monkeypatch: pytest.MonkeyPatch, clean: bool
) -> None:
    now = [1_000_000.0]
    monkeypatch.setattr(dep_cache_module.time, "time", lambda: now[0])
    _save(cache, "run", used=b"used", unused=b"unused")

    def check(key: str) -> bytes | None:
        if clean:
            cache.clean(KEYS)
        return _get(_open(cache, "check", save=False), key)

    start = now[0]
    now[0] = start + MAX_UNUSED_SECONDS - 1
    assert check("used") == b"used"
    now[0] = start + MAX_UNUSED_SECONDS + 1
    assert (check("used"), check("unused")) == (b"used", None)
    while now[0] < start + MAX_AGE_SECONDS - MAX_UNUSED_SECONDS:
        now[0] += MAX_UNUSED_SECONDS - 1
        assert check("used") == b"used"
    now[0] = start + MAX_AGE_SECONDS + 1
    assert check("used") is None


# ---- Clearing, restarts and errors ----


def test_clearing_also_stops_active_runs_from_saving(cache: DependencyCache) -> None:
    _save(cache, "first", go=b"one")
    active = _open(cache, "active")
    _put(active, "new", b"new")
    assert cache.clear() == 4096
    assert cache.saved_bytes() == 0
    assert _get(active, "new") == b"new"
    cache.close_run(active, save=True)
    assert cache.saved_bytes() == 0
    _save(cache, "after", go=b"two")
    assert _get(_open(cache, "check"), "go") == b"two"


def test_startup_removes_leftovers_and_deleted_repositories(cache: DependencyCache) -> None:
    _save(cache, "keep", go=b"keep")
    other = _open(cache, "deleted", repo=2)
    _put(other, "go", b"deleted")
    cache.close_run(other, save=True)
    _save(cache, "lost", lost=b"lost", short=b"short")
    _put(_open(cache, "interrupted"), "x", b"x")
    (cache.root / "entries" / "unknown").write_bytes(b"left by a crash")
    with sqlite3.connect(cache.root / "index.db") as conn:
        ids = dict(conn.execute("SELECT key, id FROM entries WHERE key != 'go'").fetchall())
    (cache.root / "entries" / ids["lost"]).unlink()
    os.chmod(cache.root / "entries" / ids["short"], 0o600)
    (cache.root / "entries" / ids["short"]).write_bytes(b"s")

    restarted = DependencyCache(cache.root, cache.max_bytes)
    restarted.start({DependencyCache.repo_key(1, URL)})
    assert _leftovers(restarted) == ([], [])
    check = _open(restarted, "check")
    assert [_get(check, key) for key in ("go", "lost", "short")] == [b"keep", None, None]
    assert _get(_open(restarted, "check2", repo=2), "go") is None


def test_a_damaged_cache_is_replaced(cache: DependencyCache) -> None:
    _save(cache, "run", go=b"one")
    (cache.root / "index.db").write_bytes(b"not a database" * 1000)
    # Until the restart, it acts as if it's empty and never raises an error.
    run = _open(cache, "damaged")
    assert run.find(["go"], "v") is None
    _put(run, "go", b"two")
    cache.close_run(run, save=True)
    assert cache.saved_bytes() == 0

    restarted = DependencyCache(cache.root, cache.max_bytes)
    restarted.start(KEYS)
    _save(restarted, "new", go=b"three")
    assert _get(_open(restarted, "check"), "go") == b"three"


def test_turning_the_cache_off_deletes_it_and_bad_folders_turn_it_off(
    cache: DependencyCache, tmp_path: Path
) -> None:
    _save(cache, "run", go=b"one")
    off = DependencyCache(cache.root, 0)
    off.start(KEYS)
    assert not cache.root.exists()
    assert off.open_run(repo_id=1, git_url=URL, run_id="r", access=SAVE_DEFAULT) is None

    (tmp_path / "file").write_text("not a folder")
    broken = DependencyCache(tmp_path / "file" / "cache", 10 * MIB)
    broken.start(KEYS)
    assert not broken.enabled
    assert broken.open_run(repo_id=1, git_url=URL, run_id="r", access=SAVE_DEFAULT) is None


# ---- Server ----


@dataclasses.dataclass
class Served:
    server: Served
    run: RunCache
    url: str


def _serve(server: Served, run: RunCache) -> Served:
    return Served(server, run, server.add_run(run, f"http://{LOCAL}:{server.port}"))


@pytest.fixture
def server(cache: DependencyCache) -> Iterator[Served]:
    listener = CacheServer(address=LOCAL)
    yield _serve(listener, _open(cache, "server-run"))
    listener.close()


class Client:
    def __init__(self, server: Any) -> None:
        url = urlsplit(server.url)
        self.host, self.port = url.hostname, url.port
        self.base = url.path + "_apis/artifactcache/"

    def send(
        self,
        method: str,
        path: str,
        body: Any = None,
        headers: dict[str, str] | None = None,
        *,
        base: str | None = None,
    ) -> tuple[int, bytes, dict[str, str]]:
        conn = http.client.HTTPConnection(self.host or "", self.port, timeout=10)
        try:
            if isinstance(body, dict):
                body = json.dumps(body)
            url = (self.base if base is None else base) + path
            conn.request(method, url, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, resp.read(), dict(resp.getheaders())
        finally:
            conn.close()

    def raw(self, data: bytes, *, half_close: bool = False) -> bytes:
        with socket.create_connection((self.host, self.port), timeout=10) as sock:
            sock.sendall(data)
            if half_close:
                sock.shutdown(socket.SHUT_WR)
            received = b""
            try:
                while part := sock.recv(65536):
                    received += part
            except ConnectionError:
                pass
            return received

    def save(self, key: str, parts: list[bytes], *, chunked: bool = True) -> None:
        size = sum(len(part) for part in parts)
        status, body, _ = self.send(
            "POST", "caches", {"key": key, "version": "v", "cacheSize": size}
        )
        assert status == 200, body
        upload, start = json.loads(body)["cacheId"], 0
        for part in parts:
            headers = {"Content-Range": f"bytes {start}-{start + len(part) - 1}/*"}
            # Like Node, send a body of unknown length in chunks.
            data = iter([part[:5], part[5:]]) if chunked else part
            status, reply, _ = self.send("PATCH", f"caches/{upload}", data, headers)
            assert status == 200, reply
            start += len(part)
        status, reply, _ = self.send("POST", f"caches/{upload}", {"size": size})
        assert status == 200, reply

    def find(self, key: str) -> dict[str, Any] | None:
        status, body, _ = self.send("GET", f"cache?keys={quote(key)}&version=v")
        assert status in (200, 204)
        return json.loads(body) if status == 200 else None


@pytest.mark.parametrize("chunked", [True, False])
def test_server_saves_and_restores(server: Served, chunked: bool) -> None:
    client = Client(server)
    assert client.find("Linux-go") is None
    data = [os.urandom(300_000), os.urandom(70_000)]
    client.save("Linux-go", data, chunked=chunked)
    hit = client.find("linux-GO")
    assert hit is not None and hit["result"] == "hit" and hit["cacheKey"] == "Linux-go"
    assert hit["archiveLocation"].startswith(server.url)
    path = urlsplit(hit["archiveLocation"]).path
    expected = b"".join(data)
    status, body, headers = client.send("GET", path, base="")
    assert (status, body) == (200, expected)
    assert headers["Content-Length"] == str(len(expected))
    status, body, headers = client.send("HEAD", path, base="")
    assert (status, body, headers["Content-Length"]) == (200, b"", str(len(expected)))
    for value, start, end in (("bytes=5-9", 5, 10), ("bytes=369990-", 369990, 370000)):
        status, body, headers = client.send("GET", path, headers={"Range": value}, base="")
        assert (status, body) == (206, expected[start:end])
        assert headers["Content-Range"] == f"bytes {start}-{end - 1}/370000"
    assert client.send("GET", path, headers={"Range": "bytes=370000-"}, base="")[0] == 416
    assert client.send("POST", "caches", {"key": "Linux-go", "version": "v"})[0] == 409
    assert client.send("POST", "clean", {})[0] == 200


def test_server_handles_parallel_parts(server: Served) -> None:
    client, part = Client(server), 512 * 1024
    data = os.urandom(8 * part)
    _, body, _ = client.send(
        "POST", "caches", {"key": "big", "version": "v", "cacheSize": len(data)}
    )
    upload = json.loads(body)["cacheId"]
    results: list[int] = []

    def send(start: int) -> None:
        headers = {"Content-Range": f"bytes {start}-{start + part - 1}/*"}
        piece = data[start : start + part]
        results.append(client.send("PATCH", f"caches/{upload}", iter([piece]), headers)[0])

    threads = [threading.Thread(target=send, args=(i * part,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == [200] * 8
    assert client.send("POST", f"caches/{upload}", {"size": len(data)})[0] == 200
    hit = client.find("big")
    assert hit is not None
    assert client.send("GET", urlsplit(hit["archiveLocation"]).path, base="")[1] == data


def test_every_request_needs_the_token(server: Served) -> None:
    client = Client(server)
    client.save("go", [b"secret data"])
    hit = client.find("go")
    assert hit is not None
    path = urlsplit(hit["archiveLocation"]).path
    token = server.run.token
    assert re.fullmatch(r"[0-9a-f]{64}", token)
    for wrong in ("", "/" + "0" * 64, "/" + token[:-1], "/" + token + "0", "/x/" + token):
        base = f"{wrong}/_apis/artifactcache/"
        for method, request in (
            ("GET", "cache?keys=go&version=v"),
            ("POST", "caches"),
            ("PATCH", "caches/1"),
            ("POST", "caches/1"),
        ):
            status, _, headers = client.send(method, request, base=base)
            assert (status, headers.get("Connection")) == (404, "close")
        assert client.send("GET", path.replace("/" + token, wrong), base="")[0] == 404
    # Nothing but the cache API is served, even with the token.
    for other_path in ("", "repos", "login", "api/v1/runs", "mcp", "healthz"):
        assert client.send("GET", other_path, base=f"/{token}/")[0] == 404
    # Another run on the same server can't use this run's entries, even with their ID.
    other = _serve(server.server, _open(server.run._cache, "another", repo=2))
    assert other.run.token != token
    other_path = path.replace(token, other.run.token)
    assert Client(other).send("GET", other_path, base="")[0] == 404
    # A connection can only be used with one token.
    first = f"GET {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode()
    second = f"GET {other_path} HTTP/1.1\r\nHost: x\r\n\r\n".encode()
    reply = client.raw(first + second, half_close=True)
    assert reply.startswith(b"HTTP/1.1 200 ") and b"HTTP/1.1 404 " in reply


@pytest.mark.parametrize(
    ("method", "path", "body", "headers", "status"),
    [
        ("GET", "artifacts/../../index.db", None, {}, 404),
        ("GET", "artifacts/..%2f..%2findex.db", None, {}, 404),
        ("GET", "artifacts/run-999", None, {}, 404),
        ("GET", "artifacts/", None, {}, 404),
        ("GET", "unknown", None, {}, 404),
        ("POST", "caches", "not json", {}, 400),
        ("POST", "caches", "[]", {}, 400),
        ("POST", "caches", "[" * 50_000, {}, 400),
        ("POST", "caches", {"key": 1, "version": "v"}, {}, 400),
        ("POST", "caches", {"key": "", "version": "v"}, {}, 400),
        ("POST", "caches", {"key": "a,b", "version": "v"}, {}, 400),
        ("POST", "caches", {"key": "x" * 513, "version": "v"}, {}, 400),
        ("POST", "caches", {"key": "x", "version": "v", "cacheSize": 11 * MIB}, {}, 400),
        ("PATCH", "caches/1", b"x", {"Content-Range": "bytes 0-0/*"}, 404),
        ("PATCH", "caches/1", b"x", {}, 400),
        ("PATCH", "caches/1", b"x", {"Content-Range": "bytes -1-0/*"}, 400),
        ("PATCH", "caches/x", b"x", {"Content-Range": "bytes 0-0/*"}, 404),
        ("POST", "caches/1", {"size": 1}, {}, 404),
        ("POST", "caches/1", {"size": True}, {}, 400),
        ("POST", "caches/1", {"size": "1"}, {}, 400),
    ],
)
def test_bad_requests_are_refused(
    server: Served, method: str, path: str, body: Any, headers: dict[str, str], status: int
) -> None:
    client = Client(server)
    assert client.send(method, path, body, headers)[0] == status
    client.save("still-works", [b"after a bad request"])


def test_upload_size_must_match_its_range(server: Served, cache: DependencyCache) -> None:
    client = Client(server)
    _, body, _ = client.send("POST", "caches", {"key": "k", "version": "v"})
    upload = json.loads(body)["cacheId"]
    for data in (b"123", b"12345"):
        for sent in (data, iter([data])):
            headers = {"Content-Range": "bytes 0-3/*"}
            assert client.send("PATCH", f"caches/{upload}", sent, headers)[0] == 400
    assert (server.run.folder / f"{upload}.part").stat().st_size <= 4
    assert client.send("POST", f"caches/{upload}", {"size": 4})[0] == 400
    assert cache._pending == 0


def test_large_json_is_refused_without_reading_it_all(server: Served) -> None:
    client = Client(server)
    request = f"POST {client.base}caches HTTP/1.1\r\nHost: x\r\n".encode()
    # The rest of the body never arrives, so the server must answer without waiting for it.
    start = time.monotonic()
    reply = client.raw(
        request + b"Content-Length: 4000000000\r\n\r\n" + b"x" * (MAX_JSON_BYTES + 1)
    )
    assert b" 413 " in reply.split(b"\r\n")[0]
    chunk = b"%x\r\n" % (MAX_JSON_BYTES + 1) + b"x" * (MAX_JSON_BYTES + 1) + b"\r\n"
    reply = client.raw(request + b"Transfer-Encoding: chunked\r\n\r\n" + chunk)
    assert b" 413 " in reply.split(b"\r\n")[0]
    assert time.monotonic() - start < 5


@pytest.mark.parametrize(
    "extra",
    [
        b"Content-Length: 1\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
        b"Content-Length: 2\r\nContent-Length: 2\r\n\r\n{}",
        b"Content-Length: +2\r\n\r\n{}",
        b"Content-Length: -1\r\n\r\n{}",
        b"Transfer-Encoding: gzip, chunked\r\n\r\n0\r\n\r\n",
        b"Transfer-Encoding: chunked\r\n\r\n-2\r\n{}\r\n0\r\n\r\n",
        b"Transfer-Encoding: chunked\r\n\r\n+2\r\n{}\r\n0\r\n\r\n",
        b"Transfer-Encoding: chunked\r\n\r\n2\r\n{}XX0\r\n\r\n",
        b"Transfer-Encoding: chunked\r\n\r\nfffffffff\r\n",
    ],
)
def test_ambiguous_bodies_are_refused_and_close_the_connection(
    server: Served, extra: bytes
) -> None:
    client = Client(server)
    hidden = f"GET {client.base}cache?keys=x&version=v HTTP/1.1\r\nHost: x\r\n\r\n".encode()
    request = f"POST {client.base}clean HTTP/1.1\r\nHost: x\r\n".encode()
    reply = client.raw(request + extra + hidden)
    assert b" 400 " in reply.split(b"\r\n")[0]
    assert reply.count(b"HTTP/1.1 ") == 1


def test_bodies_on_other_requests_are_not_read_as_new_requests(server: Served) -> None:
    client = Client(server)
    hidden = f"GET {client.base}cache?keys=x&version=v HTTP/1.1\r\nHost: x\r\n\r\n".encode()
    for path in ("cache?keys=x&version=v", "artifacts/run-1", "unknown"):
        request = f"GET {client.base}{path} HTTP/1.1\r\nHost: x\r\n".encode()
        reply = client.raw(request + b"Content-Length: %d\r\n\r\n" % len(hidden) + hidden)
        assert reply.count(b"HTTP/1.1 ") == 1


def _wait_for(condition: Any, seconds: float = 5) -> None:
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert condition()


def _closed(connection: socket.socket) -> bool:
    try:
        return connection.recv(1) == b""
    except ConnectionError:
        return True


def test_connections_are_limited_and_removing_the_run_ends_them(
    cache: DependencyCache, server: Served
) -> None:
    client = Client(server)
    _, body, _ = client.send("POST", "caches", {"key": "k", "version": "v"})
    upload = json.loads(body)["cacheId"]
    patch = (
        f"PATCH {client.base}caches/{upload} HTTP/1.1\r\nHost: x\r\n"
        "Content-Range: bytes 0-999/*\r\nContent-Length: 1000\r\n\r\npartial"
    ).encode()
    stuck = f"POST {client.base}clean HTTP/1.1\r\nHost: x\r\nContent-Length: 9\r\n\r\n{{".encode()
    http = server.server._http
    slow: list[socket.socket] = []
    try:
        for i in range(MAX_CONNECTIONS):
            slow.append(socket.create_connection((client.host, client.port)))
            slow[-1].sendall(stuck if i else patch)  # each waits for the rest of its body
            _wait_for(lambda: len(http._bound) == len(slow))
        assert cache._pending == 1000
        assert not http._waiting
        # The run's limit is reached, so another connection with the token is refused...
        status, _, headers = client.send("GET", "cache?keys=k&version=v")
        assert (status, headers["Connection"]) == (503, "close")
        # ...but other runs still have their own.
        other = _serve(server.server, _open(cache, "other", repo=2))
        assert Client(other).find("k") is None
        start = time.monotonic()
        assert server.server.remove_run(server.run)
        assert time.monotonic() - start < cache_server_module.STOP_SECONDS
        assert all(_closed(connection) for connection in slow)
        assert client.send("GET", "cache?keys=k&version=v")[0] == 404
        cache.close_run(server.run, save=False)
        assert cache._pending == 0
    finally:
        for connection in slow:
            connection.close()
    assert server.server.close()
    with pytest.raises(OSError):
        socket.create_connection((client.host, client.port), timeout=1)


def test_connections_without_a_valid_token_cant_use_up_a_runs_connections(
    server: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cache_server_module, "WAITING_SECONDS", 0.5)
    client = Client(server)
    http = server.server._http
    # Slowly sending a request line keeps a connection open, but only until its deadline.
    idle = [socket.create_connection((client.host, client.port)) for _ in range(MAX_WAITING)]
    try:
        for connection in idle:
            connection.sendall(b"GET /")
        _wait_for(lambda: len(http._waiting) == MAX_WAITING)
        with socket.create_connection((client.host, client.port), timeout=5) as extra:
            assert _closed(extra)  # no more can wait for now
        start = time.monotonic()
        for connection in idle:
            connection.settimeout(5)
            assert _closed(connection)
        assert time.monotonic() - start < 3
        _wait_for(lambda: not http._waiting)
        assert not http._bound
    finally:
        for connection in idle:
            connection.close()
    # Afterwards, a run can use all of its connections.
    assert client.find("missing") is None


def test_unix_socket_server(cache: DependencyCache, tmp_path: Path) -> None:
    path = tmp_path / "slot-0.sock"
    path.write_text("left by an earlier start")
    listener = CacheServer(socket_path=path)
    try:
        assert listener.port is None and path.is_socket()
        assert path.stat().st_mode & 0o777 == 0o660
        run = _open(cache, "run")
        url = listener.add_run(run, "http://10.0.0.5:8756")
        assert url == f"http://10.0.0.5:8756/{run.token}/"
        _put(run, "go", b"data")
        for request_path, expected in (
            (f"/{run.token}/_apis/artifactcache/cache?keys=go&version=v", b" 200 "),
            (f"/{run.token}/", b" 404 "),
            ("/repos", b" 404 "),
        ):
            with socket.socket(socket.AF_UNIX) as conn:
                conn.settimeout(5)
                conn.connect(str(path))
                conn.sendall(f"GET {request_path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
                conn.shutdown(socket.SHUT_WR)
                reply = b""
                while part := conn.recv(65536):
                    reply += part
            assert expected in reply.split(b"\r\n")[0]
            if expected == b" 200 ":
                # Jobs are told the proxy's address, never the socket.
                assert f'"{url}_apis/artifactcache/artifacts/'.encode() in reply
    finally:
        assert listener.close()
    assert not path.exists()


def test_idle_connections_are_closed(
    server: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cache_server_module._Handler, "timeout", 0.2)
    client = Client(server)
    start = time.monotonic()
    assert client.raw(b"GET /") == b""
    assert time.monotonic() - start < 5


# ---- Runs ----


def _cache_worker(
    settings: Settings, *, address: str | None = LOCAL, **overrides: Any
) -> tuple[RunnerWorker, Any]:
    values = {
        "cache_max_mb": 10, "docker_binary": "no-docker",
        "metrics_sample_interval_seconds": 0.0, **overrides,
    }
    app = create_app(dataclasses.replace(settings, **values))
    worker = app.state.worker
    if address is not None:
        # Settings refuse loopback addresses, because jobs can't reach them. These tests can.
        worker.settings = dataclasses.replace(worker.settings, cache_address=address)
    repo = app.state.service.create_repo_admin(name="app", git_url=URL)
    worker.dep_cache.start({DependencyCache.repo_key(repo["id"], URL)})
    return worker, app.state.service


async def _run(worker: RunnerWorker, svc: Any, **request: Any) -> Any:
    run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", **request))
    claimed = worker.db.claim_next_run(
        healthy_slots=["slot-0"], ram_budget_mb=None, cpu_budget=None,
        default_run_ram_mb=1024, default_run_cpus=1.0, max_skip_wait_seconds=900,
    )
    assert claimed is not None and claimed["id"] == run.id
    try:
        await worker.execute_claimed_run(claimed)
    finally:
        await asyncio.to_thread(worker._close_cache_servers)
    return svc.get_run_status(ADMIN_PRINCIPAL, run.id)


def _fake_clone(commit: str, refs: str = REFS) -> Any:
    async def clone(**kwargs: Any) -> str:
        assert kwargs["slot_state"].remote_refs == ""  # nothing is left from an earlier run
        kwargs["slot_state"].remote_refs = refs
        kwargs["workspace_dir"].joinpath(".git/info").mkdir(parents=True, exist_ok=True)
        return commit

    return clone


def _saved(worker: RunnerWorker, scope: str) -> list[str]:
    repo = worker.db.get_repo_by_name("app")
    key = DependencyCache.repo_key(repo["id"], URL)
    return [k for _, k, _ in worker.dep_cache.saved_entries(key, scope, "v")]


@pytest.mark.parametrize(
    ("commit", "act_rc", "request_args", "scope"),
    [
        (MAIN, 0, {}, D),
        (MAIN, 1, {}, D),  # a job failed, but others may have passed
        (MAIN, 2, {}, None),
        (MAIN, 137, {}, None),
        (BRANCH, 0, {"ref": "feature"}, FEATURE),  # a branch saves to its own entries
        (MAIN, 0, {"overlay": {"x.txt": "x"}}, None),
        (MAIN, 0, {"replacement_workflow": "on: push\n"}, None),
        (BRANCH, 0, {"ref": "feature", "overlay": {"x.txt": "x"}}, None),
    ],
)
async def test_only_finished_runs_that_can_save_change_the_cache(
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    commit: str,
    act_rc: int,
    request_args: dict[str, Any],
    scope: str | None,
) -> None:
    worker, svc = _cache_worker(test_settings)
    caches: list[ActiveRunCache] = []

    async def fake_act(**kwargs: Any) -> int:
        cache = kwargs["slot_state"].cache
        caches.append(cache)
        await asyncio.to_thread(Client(cache).save, "go", [b"data from this run"])
        return act_rc

    monkeypatch.setattr(worker, "_clone_and_checkout", _fake_clone(commit))
    monkeypatch.setattr(worker, "_invoke_act", fake_act)
    worker.slots[0].remote_refs = f"{BRANCH}\tHEAD\n"  # left by a run that crashed
    await _run(worker, svc, **request_args)
    for each in (D, FEATURE):
        assert _saved(worker, each) == (["go"] if each == scope else [])
    assert worker.slots[0].remote_refs == "" and worker.slots[0].cache is None
    with pytest.raises(OSError):
        Client(caches[0]).find("go")  # the server is closed
    assert list((worker.dep_cache.root / "runs").iterdir()) == []


async def test_branch_runs_read_their_own_entries_then_the_default_branchs(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, svc = _cache_worker(test_settings)
    found: list[Any] = []

    def act(save: dict[str, bytes]) -> Any:
        async def fake_act(**kwargs: Any) -> int:
            client = Client(kwargs["slot_state"].cache)

            def use() -> None:
                found.append({key: (client.find(key) or {}).get("cacheKey") for key in "ab"})
                for key, data in save.items():
                    client.save(key, [data])

            await asyncio.to_thread(use)
            return 0

        return fake_act

    refs = REFS + f"{TAGGED}\trefs/heads/other\n"
    steps = [
        (MAIN, "main", {"a": b"main"}),
        (BRANCH, "feature", {"a": b"feature", "b": b"feature"}),
        (BRANCH, "feature", {}),
        (MAIN, "main", {}),
        (TAGGED, "other", {}),
    ]
    for commit, ref, save in steps:
        monkeypatch.setattr(worker, "_clone_and_checkout", _fake_clone(commit, refs))
        monkeypatch.setattr(worker, "_invoke_act", act(save))
        assert (await _run(worker, svc, ref=ref)).status == "passed"
    assert found == [
        {"a": None, "b": None},
        {"a": "a", "b": None},  # the default branch's entry
        {"a": "a", "b": "b"},  # now its own
        {"a": "a", "b": None},  # the default branch never sees the branch's entries
        {"a": "a", "b": None},  # nor do other branches
    ]
    assert _saved(worker, D) == ["a"] and sorted(_saved(worker, FEATURE)) == ["a", "b"]


async def test_nothing_is_saved_while_a_request_is_still_active(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, svc = _cache_worker(test_settings)

    async def fake_act(**kwargs: Any) -> int:
        cache = kwargs["slot_state"].cache
        await asyncio.to_thread(Client(cache).save, "go", [b"data"])
        real = cache.server.remove_run
        monkeypatch.setattr(cache.server, "remove_run", lambda run: real(run) and False)
        return 0

    monkeypatch.setattr(worker, "_clone_and_checkout", _fake_clone(MAIN))
    monkeypatch.setattr(worker, "_invoke_act", fake_act)
    assert (await _run(worker, svc)).status == "passed"
    assert worker.dep_cache.saved_bytes() == 0


@pytest.mark.parametrize("ending", ["cancelled", "failed"])
async def test_cache_is_closed_and_not_saved_when_a_run_stops_early(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    from act_ci.runner import _RunCancelled

    worker, svc = _cache_worker(test_settings)
    caches: list[ActiveRunCache] = []
    after: list[int] = []

    async def fake_act(**kwargs: Any) -> int:
        caches.append(kwargs["slot_state"].cache)
        await asyncio.to_thread(Client(caches[0]).save, "go", [b"data"])
        raise _RunCancelled() if ending == "cancelled" else RuntimeError("act could not start")

    async def record(st: Any) -> bool:
        # The server stays open for the slot, but this run's token no longer works.
        status = (await asyncio.to_thread(Client(caches[0]).send, "GET", "cache?keys=go&version=v"))
        after.append(status[0])
        return True

    monkeypatch.setattr(worker, "_clone_and_checkout", _fake_clone(MAIN))
    monkeypatch.setattr(worker, "_invoke_act", fake_act)
    monkeypatch.setattr(worker, "_cleanup_and_reset_slot", record)
    assert (await _run(worker, svc)).status == ending
    assert worker.dep_cache.saved_bytes() == 0
    assert after == [404]


@pytest.mark.parametrize(
    ("commit", "refs", "settings"),
    [
        (FORK, REFS, {}),
        (MAIN, "", {}),
        (MAIN, REFS, {"address": "203.0.113.9"}),  # not an address on this machine
        (MAIN, REFS, {"address": None}),  # no proxy folder or address
        (MAIN, REFS, {"address": None, "cache_dir": "proxy"}),  # the proxy isn't running
        (MAIN, REFS, {"cache_max_mb": 0}),
    ],
    ids=[
        "fork commit", "git refs unavailable", "address can't be used", "not set up",
        "no proxy", "cache off",
    ],
)
async def test_runs_continue_without_a_cache(
    test_settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commit: str,
    refs: str,
    settings: dict[str, Any],
) -> None:
    if "cache_dir" in settings:
        settings = {**settings, "cache_dir": tmp_path / settings["cache_dir"]}
    worker, svc = _cache_worker(test_settings, **settings)

    async def fake_act(**kwargs: Any) -> int:
        assert kwargs["slot_state"].cache is None
        return 0

    monkeypatch.setattr(worker, "_clone_and_checkout", _fake_clone(commit, refs))
    monkeypatch.setattr(worker, "_invoke_act", fake_act)
    assert (await _run(worker, svc)).status == "passed"
    runs = worker.dep_cache.root / "runs"
    assert not runs.exists() or list(runs.iterdir()) == []


async def test_jobs_reach_the_cache_through_the_slots_proxy(
    test_settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "proxy"
    worker, svc = _cache_worker(
        test_settings, address=None, cache_dir=folder,
        docker_hosts=("unix:///none-0.sock", "unix:///none-1.sock"),
        ram_budget_mb=4096, cpu_budget=4.0,
    )
    folder.mkdir()
    cache_proxy.write_address(folder, 0, "10.20.0.3:8756")
    assert worker.cache_problem() == "the cache proxy for slot 1 isn't running"
    cache_proxy.write_address(folder, 1, "10.21.0.3:8756")
    assert worker.cache_problem() is None
    seen: list[tuple[str, int]] = []

    async def fake_act(**kwargs: Any) -> int:
        cache = kwargs["slot_state"].cache
        token = cache.run.token
        assert cache.url == f"http://10.20.0.3:8756/{token}/"
        request = f"GET /{token}/_apis/artifactcache/cache?keys=x&version=v HTTP/1.1\r\n"

        def ask() -> None:
            with socket.socket(socket.AF_UNIX) as conn:
                conn.settimeout(5)
                conn.connect(str(cache_proxy.socket_path(folder, 0)))
                conn.sendall(f"{request}Host: x\r\n\r\n".encode())
                seen.append((cache.url, int(conn.recv(100).split(b" ")[1])))

        await asyncio.to_thread(ask)
        return 0

    monkeypatch.setattr(worker, "_clone_and_checkout", _fake_clone(MAIN))
    monkeypatch.setattr(worker, "_invoke_act", fake_act)
    assert (await _run(worker, svc)).status == "passed"
    assert [status for _, status in seen] == [204]


async def test_the_proxy_only_passes_bytes_to_the_cache_socket(
    cache: DependencyCache, tmp_path: Path
) -> None:
    folder = tmp_path / "proxy"
    folder.mkdir()
    listener = CacheServer(socket_path=cache_proxy.socket_path(folder, 0))
    proxy = cache_proxy.CacheProxy(folder, 0, 0)
    tcp = await asyncio.start_server(proxy.handle, LOCAL, 0)
    port = tcp.sockets[0].getsockname()[1]
    try:
        run = _open(cache, "run")
        served = Served(listener, run, listener.add_run(run, f"http://{LOCAL}:{port}"))
        client = Client(served)
        await asyncio.to_thread(client.save, "go", [os.urandom(300_000), b"end"])
        hit = await asyncio.to_thread(client.find, "go")
        assert hit is not None and hit["archiveLocation"].startswith(served.url)
        status, body, _ = await asyncio.to_thread(
            client.send, "GET", urlsplit(hit["archiveLocation"]).path, base=""
        )
        assert status == 200 and body.endswith(b"end") and len(body) == 300_003
        assert (await asyncio.to_thread(client.send, "GET", "", base="/"))[0] == 404
        listener.close()
        # Without the cache server, connections are just closed.
        assert await asyncio.to_thread(client.raw, b"GET / HTTP/1.1\r\n\r\n") == b""
    finally:
        tcp.close()
        await tcp.wait_closed()
        listener.close()


def test_proxy_addresses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    good = {"10.0.0.3:8756": "10.0.0.3:8756", " 172.18.0.2:1 \n": "172.18.0.2:1"}
    bad = ["", "10.0.0.3", "10.0.0.3:0", "10.0.0.3:65536", "127.0.0.1:80", "0.0.0.0:80",
           "::1:80", "[fd00::1]:80", "example.com:80", "10.0.0.3:+80", "224.0.0.1:80"]
    for text, expected in good.items():
        assert cache_proxy.parse_address(text) == expected
    for text in bad:
        assert cache_proxy.parse_address(text) is None, text
    assert cache_proxy.read_address(tmp_path, 0) is None
    cache_proxy.write_address(tmp_path, 0, "10.0.0.3:8756")
    assert cache_proxy.read_address(tmp_path, 0) == "10.0.0.3:8756"
    assert cache_proxy.read_address(tmp_path, 1) is None
    cache_proxy.address_path(tmp_path, 1).write_text("127.0.0.1:8756")
    assert cache_proxy.read_address(tmp_path, 1) is None
    assert sorted(p.name for p in tmp_path.iterdir()) == ["slot-0.address", "slot-1.address"]

    monkeypatch.setattr(
        cache_proxy, "default_gateways", lambda: frozenset({ipaddress.ip_address(LOCAL)})
    )
    assert cache_proxy.detect_address() is None  # a loopback address is never used
    monkeypatch.setattr(cache_proxy, "default_gateways", lambda: frozenset())
    assert cache_proxy.detect_address() is None


async def test_failed_ref_check_never_gives_access(
    test_settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha = init_local_git_fixture(tmp_path / "source")
    worker, _ = _cache_worker(test_settings)
    real = worker._exec_git_allow_fail

    async def fail_ls_remote(cmd: list[str], *args: Any, **kwargs: Any) -> tuple[int, str]:
        if "ls-remote" in cmd:
            return 128, f"{sha}\tHEAD\nfatal: the remote end hung up\n"
        return await real(cmd, *args, **kwargs)

    monkeypatch.setattr(worker, "_exec_git_allow_fail", fail_ls_remote)
    (tmp_path / "ws").mkdir()
    (tmp_path / "tmp").mkdir()
    await worker._clone_and_checkout(
        run_id="run_test", git_url=str(tmp_path / "source"), requested_ref="HEAD",
        credential_type="none", credential="", workspace_dir=tmp_path / "ws",
        run_tmp_dir=tmp_path / "tmp", masker=SecretMasker([]),
        deadline=asyncio.get_running_loop().time() + 30, slot_state=worker.slots[0],
    )
    assert worker.slots[0].remote_refs == ""


async def test_act_gets_the_url_and_the_token_is_hidden_everywhere(
    test_settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # This fake act prints its cache URL in a job name, a step name, a log line and plain output.
    stub = tmp_path / "fake-act"
    stub.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "assert '--no-cache-server' in args\n"
        "url = args[args.index('--env') + 1].removeprefix('ACTIONS_CACHE_URL=')\n"
        "token = url.split('/')[3]\n"
        "print(json.dumps({'job': 'job ' + url, 'jobID': 'j', 'step': 'step ' + token,\n"
        "    'stepID': ['1'], 'stage': 'Main', 'msg': 'only ' + token, 'raw_output': True}))\n"
        "print('plain ' + url)\n"
        "open(sys.argv[0] + '.token', 'w').write(token)\n"
    )
    stub.chmod(0o755)
    worker, svc = _cache_worker(test_settings, act_binary=str(stub))
    monkeypatch.setattr(worker, "_clone_and_checkout", _fake_clone(MAIN))
    run = await _run(worker, svc)
    token = Path(f"{stub}.token").read_text()
    assert run.status == "passed" and re.fullmatch(r"[0-9a-f]{64}", token)
    stored = json.dumps(worker.db.list_run_steps(run.id))
    assert "only ***" in stored and "step ***" in stored and "/***/" in stored
    assert token not in stored


async def test_expired_entries_are_cleaned_even_without_image_cleanup(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, _ = _cache_worker(
        test_settings, prune_interval_seconds=0, enable_worker=True
    )
    calls: list[set[str]] = []
    monkeypatch.setattr(runner_module, "CACHE_CLEAN_SECONDS", 0.01)
    monkeypatch.setattr(worker.dep_cache, "clean", calls.append)

    async def healthy(st: Any) -> bool:
        return True

    monkeypatch.setattr(worker, "_cleanup_and_reset_slot", healthy)
    await worker.start()
    try:
        assert worker._prune_task is None
        for _ in range(500):
            if len(calls) >= 3:  # once at startup, then on its own schedule
                break
            await asyncio.sleep(0.01)
        assert len(calls) >= 3
    finally:
        await worker.stop()
    assert worker._cache_clean_task is None


# ---- Settings and admin page ----


def test_settings_are_off_by_default_and_checked(
    monkeypatch: pytest.MonkeyPatch, test_settings: Settings
) -> None:
    for value in ("", "0"):
        monkeypatch.setenv("ACT_CI_CACHE_MAX_MB", value)
        assert load_settings().cache_max_mb == 0
    assert load_settings().cache_dir is None
    monkeypatch.setenv("ACT_CI_CACHE_MAX_MB", "5120")
    monkeypatch.setenv("ACT_CI_CACHE_ADDRESS", "172.18.0.3")
    monkeypatch.setenv("ACT_CI_CACHE_DIR", "/var/run/actci-cache")
    loaded = load_settings()
    assert (loaded.cache_max_mb, loaded.cache_address) == (5120, "172.18.0.3")
    assert loaded.cache_dir == Path("/var/run/actci-cache")
    validate_scheduler_settings(loaded)
    addresses = ("0.0.0.0", "127.0.0.1", "::1", "example.com", "172.18.0.3:80")
    for bad in ({"cache_max_mb": -1}, *({"cache_address": a} for a in addresses)):
        with pytest.raises(RuntimeError, match="ACT_CI_CACHE"):
            validate_scheduler_settings(dataclasses.replace(test_settings, **bad))


def test_admins_can_see_and_clear_the_cache(
    test_settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the Repositories page shows comes from GET /admin/api/repos; its text ("4.0 KB of
    10.0 MB", "Not working: ...") is checked in frontend/src/pages/repos/repos.test.tsx."""
    with TestClient(create_app(test_settings)) as off:
        assert AdminApi(off).get("/repos").json()["dependency_cache"] is None
        assert AdminApi(off).send("POST", "/dependency-cache/clear").status_code == 409

    _cache_worker(test_settings)  # adds the repository
    app = create_app(dataclasses.replace(test_settings, cache_max_mb=10))
    worker = app.state.worker
    repo = app.state.db.get_repo_by_name("app")
    worker.dep_cache.start({DependencyCache.repo_key(repo["id"], URL)})
    with TestClient(app) as client:
        api = AdminApi(client)

        def shown() -> dict[str, Any]:
            return api.get("/repos").json()["dependency_cache"]

        assert "set ACT_CI_CACHE_DIR" in shown()["problem"]
        folder = tmp_path / "proxy"
        worker.settings = dataclasses.replace(worker.settings, cache_dir=folder)
        assert "the cache proxy for slot 0" in shown()["problem"]
        folder.mkdir()
        cache_proxy.write_address(folder, 0, "10.20.0.3:8756")
        run = _open(worker.dep_cache, "run", repo=repo["id"])
        _put(run, "go", b"one")
        worker.dep_cache.close_run(run, save=True)
        assert shown() == {"saved_bytes": 4096, "max_bytes": 10 * 1024 * 1024, "problem": None}

        resp = api.send("POST", "/dependency-cache/clear", csrf=False)
        assert resp.status_code == 403 and resp.json()["code"] == "csrf_invalid"
        resp = api.send("POST", "/dependency-cache/clear", headers={"X-CSRF-Token": "wrong"})
        assert resp.status_code == 403
        _, token = app.state.service.create_token(name="op", role="operator")
        bearer = {"Authorization": f"Bearer {token}"}
        resp = api.send("POST", "/dependency-cache/clear", headers=bearer)
        assert resp.status_code == 403 and resp.json()["code"] == "bearer_rejected"
        assert worker.dep_cache.saved_bytes() > 0

        resp = api.send("POST", "/dependency-cache/clear")
        assert resp.status_code == 200 and resp.json() == {"cleared_bytes": 4096}
        assert worker.dep_cache.saved_bytes() == 0

        def broken() -> int:
            raise sqlite3.DatabaseError("damaged")

        monkeypatch.setattr(worker.dep_cache, "clear", broken)
        resp = api.send("POST", "/dependency-cache/clear")
        assert resp.status_code == 500 and "could not be cleared" in resp.json()["detail"]
