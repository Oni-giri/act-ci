"""How features from different branches work together.

Each test names the issues it connects. The features themselves are tested in their own files.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from act_ci import runner as runner_module
from act_ci.config import Settings
from act_ci.job_network import JobNetworkError, apply_allowed_networks, tcp_endpoint_of
from tests.test_dep_cache import MAIN, _cache_worker, _fake_clone, _run
from tests.test_job_network import Sidecar, _shells, _v4, _v6

# ---- ACT-30 + ACT-11: jobs reach the cache proxy through the job firewall ----


def test_only_blocked_ipv4_http_addresses_need_an_exception() -> None:
    assert tcp_endpoint_of("http://10.20.0.3:8756/tok/") == "10.20.0.3:8756"
    assert tcp_endpoint_of("http://172.18.0.5:41234/tok/") == "172.18.0.5:41234"
    assert tcp_endpoint_of("http://203.0.113.9:8756/tok/") is None  # not blocked anyway
    assert tcp_endpoint_of("http://[fd00::1]:8756/") is None
    assert tcp_endpoint_of("http://10.20.0.3/tok/") is None  # no port
    assert tcp_endpoint_of("https://10.20.0.3:8756/") is None
    assert tcp_endpoint_of(None) is None


@pytest.mark.parametrize("shell", _shells())
async def test_sidecar_allows_only_the_cache_port(tmp_path: Path, shell: str) -> None:
    side = Sidecar(tmp_path, shell)
    try:
        host = side.docker_host
        assert await apply_allowed_networks(
            host, ["192.168.1.20/32"], tcp_endpoints=["172.18.0.5:8756"]
        )
        rules = side.active()
        port_rule = "-p tcp -d 172.18.0.5 --dport 8756 -j RETURN"
        assert port_rule in rules
        # Everything else in 172.16.0.0/12 stays blocked, and the rule comes before the blocks.
        assert [r for r in rules if r != port_rule] == _v4("192.168.1.20/32")
        assert rules.index(port_rule) < rules.index(
            "-d 172.16.0.0/12 -j REJECT --reject-with icmp-admin-prohibited"
        )
        assert side.active("ip6tables") == _v6()
        # The next run without a cache gets no exception.
        assert await apply_allowed_networks(host, ["192.168.1.20/32"])
        assert side.active() == _v4("192.168.1.20/32")
    finally:
        side.stop()


async def test_bad_endpoints_are_refused_before_reaching_the_sidecar(tmp_path: Path) -> None:
    (tmp_path / "egress").mkdir()
    for bad in ("10.0.0.1", "10.0.0.1:0", "10.0.0.1:70000", "fd00::1:80", "x:80"):
        with pytest.raises(ValueError):
            await apply_allowed_networks(
                f"unix://{tmp_path}/docker.sock", [], tcp_endpoints=[bad], timeout=0.1
            )


def _cache_proxy_worker(test_settings: Settings, tmp_path: Path) -> tuple[Any, Any]:
    from act_ci import cache_proxy

    folder = tmp_path / "proxy"
    worker, svc = _cache_worker(test_settings, address=None, cache_dir=folder)
    folder.mkdir()
    cache_proxy.write_address(folder, 0, "10.20.0.3:8756")
    return worker, svc


async def test_runs_with_a_cache_open_the_firewall_for_the_proxy_only(
    test_settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, svc = _cache_proxy_worker(test_settings, tmp_path)
    calls: list[tuple[list[str], list[str]]] = []

    async def fake_apply(docker_host: str, networks: list[str], **kwargs: Any) -> bool:
        calls.append((list(networks), list(kwargs.get("tcp_endpoints", []))))
        return True

    seen: list[Any] = []

    async def fake_act(**kwargs: Any) -> int:
        seen.append(kwargs["slot_state"].cache)
        return 0

    monkeypatch.setattr(runner_module, "apply_allowed_networks", fake_apply)
    monkeypatch.setattr(worker, "_clone_and_checkout", _fake_clone(MAIN))
    monkeypatch.setattr(worker, "_invoke_act", fake_act)
    assert (await _run(worker, svc)).status == "passed"
    assert calls == [([], []), ([], ["10.20.0.3:8756"])]
    assert seen[0] is not None and seen[0].url.startswith("http://10.20.0.3:8756/")


async def test_cache_is_dropped_if_the_sidecar_cant_add_the_exception(
    test_settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, svc = _cache_proxy_worker(test_settings, tmp_path)
    calls: list[list[str]] = []

    async def fake_apply(docker_host: str, networks: list[str], **kwargs: Any) -> bool:
        endpoints = list(kwargs.get("tcp_endpoints", []))
        calls.append(endpoints)
        if endpoints:
            raise JobNetworkError("The Docker sidecar couldn't apply the job network rules")
        return True

    seen: list[Any] = []

    async def fake_act(**kwargs: Any) -> int:
        seen.append(kwargs["slot_state"].cache)
        return 0

    monkeypatch.setattr(runner_module, "apply_allowed_networks", fake_apply)
    monkeypatch.setattr(worker, "_clone_and_checkout", _fake_clone(MAIN))
    monkeypatch.setattr(worker, "_invoke_act", fake_act)
    assert (await _run(worker, svc)).status == "passed"
    # Back to the run's own rules, and act runs without a cache.
    assert calls == [[], ["10.20.0.3:8756"], []]
    assert seen == [None]


async def test_no_exception_without_a_firewall(
    test_settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, svc = _cache_proxy_worker(test_settings, tmp_path)
    calls: list[Any] = []

    async def no_firewall(docker_host: str, networks: list[str], **kwargs: Any) -> bool:
        calls.append(kwargs)
        return False

    monkeypatch.setattr(runner_module, "apply_allowed_networks", no_firewall)
    monkeypatch.setattr(worker, "_clone_and_checkout", _fake_clone(MAIN))
    monkeypatch.setattr(worker, "_invoke_act", lambda **kw: _passed())
    assert (await _run(worker, svc)).status == "passed"
    assert calls == [{}]


async def _passed() -> int:
    return 0


# ---- ACT-32 + ACT-11: one rule for "latest commit of the default branch" ----

_A, _B = "a" * 40, "b" * 40


@pytest.mark.parametrize(
    "refs",
    [
        f"{_A}\tHEAD\n{_A}\trefs/heads/main\n",
        f"{_B}\tHEAD\n{_A}\trefs/heads/main\n",  # main isn't the default branch
        f"{_A}\trefs/heads/main\n",  # no HEAD
        "",
        f"{_A}\tHEAD\r\n",
        f"{_A}\tHEAD  \n",
        f"{_A.upper()}\tHEAD\n",  # not how Git writes it
        f"{_A[:39]}\tHEAD\n",
        f"{_A} HEAD\n",  # no tab
        f"{_B}\tHEAD\n{_A}\tHEAD\n",  # the first HEAD counts
        f"{_A}\tHEAD\n{_B}\tHEAD\n",
        f"garbage\n{_A}\tHEAD\n",
    ],
)
@pytest.mark.parametrize("commit", [_A, _B, _A.upper(), "HEAD", ""])
def test_secrets_and_cache_agree_on_the_default_branch(refs: str, commit: str) -> None:
    from act_ci.branch_secrets import choose_run_secrets
    from act_ci.dep_cache import DEFAULT_SCOPE, cache_access
    from act_ci.git_refs import is_default_branch_head

    secrets = choose_run_secrets(
        {"DEPLOY": "x"}, ["DEPLOY"], remote_refs=refs, commit_sha=commit, changed=False
    )
    cache = cache_access(refs, commit, changed=False)
    gets_secret = "DEPLOY" in secrets.given
    saves_default = cache.save_scope == DEFAULT_SCOPE
    assert gets_secret == saves_default == is_default_branch_head(refs, commit)


# ---- ACT-3 + ACT-30/32/11: approved fork runs get no exceptions, protected secrets or cache ----

_URL = "https://github.com/example/app.git"


def _fork_setup(tmp_path: Path) -> tuple[Any, Any, dict[str, Any]]:
    import dataclasses

    from act_ci.dep_cache import DependencyCache
    from tests.github_fakes import FakeGitHub, make_app

    app = make_app(
        tmp_path, FakeGitHub(), cache_max_mb=10, metrics_sample_interval_seconds=0.0,
        job_allowed_networks=("10.9.0.0/16",),
    )
    worker, svc = app.state.worker, app.state.service
    # Settings refuse loopback addresses, because jobs can't reach them. These tests can.
    worker.settings = dataclasses.replace(worker.settings, cache_address="127.0.0.1")
    repo = svc.create_repo_admin(
        name="app", git_url=_URL, secrets_dict={"DEPLOY": "deploy-secret-1", "PLAIN": "plain-2"}
    )
    svc.set_default_branch_secret_keys_admin(repo["id"], ["DEPLOY"])
    svc.set_job_allowed_networks_admin(repo["id"], "192.168.1.20")
    worker.dep_cache.start({DependencyCache.repo_key(repo["id"], _URL)})
    return app, worker, repo


def _queue_pr(app: Any, repo: dict[str, Any], *, fork: bool, number: int = 7) -> dict[str, Any]:
    from act_ci import github_store as store

    def claim(conn: Any, run_row: dict[str, Any]) -> None:
        store.insert_pr_commit(
            conn, repo_id=repo["id"], pr_number=number, head_sha=MAIN, head_ref="feature",
            base_ref="main", head_repo="stranger/app" if fork else "example/app",
            is_fork=fork, state="approved" if fork else "started", source="poll",
            run_id=run_row["id"],
        )

    return app.state.github._queue_pr_run(
        repo, number, MAIN, untrusted=fork, triggered_by="test", in_transaction=claim
    )


async def _execute(worker: Any, run_id: str, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    import asyncio

    seen: dict[str, Any] = {"networks": []}

    async def fake_apply(docker_host: str, networks: list[str], **kwargs: Any) -> bool:
        seen["networks"].append((list(networks), list(kwargs.get("tcp_endpoints", []))))
        return True

    async def fake_act(**kwargs: Any) -> int:
        seen["secrets"] = dict(kwargs["secrets_dict"])
        seen["cache"] = kwargs["slot_state"].cache
        return 0

    monkeypatch.setattr(runner_module, "apply_allowed_networks", fake_apply)
    # The worst case: the fork's commit is also the default branch's latest commit.
    monkeypatch.setattr(worker, "_clone_and_checkout", _fake_clone(MAIN))
    monkeypatch.setattr(worker, "_invoke_act", fake_act)
    claimed = worker.db.claim_next_run(
        healthy_slots=["slot-0"], ram_budget_mb=None, cpu_budget=None,
        default_run_ram_mb=1024, default_run_cpus=1.0, max_skip_wait_seconds=900,
    )
    assert claimed is not None and claimed["id"] == run_id
    try:
        await worker.execute_claimed_run(claimed)
    finally:
        await asyncio.to_thread(worker._close_cache_servers)
    seen["row"] = worker.db.get_run(run_id)
    return seen


async def test_approved_fork_runs_get_no_exceptions_protected_secrets_or_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, worker, repo = _fork_setup(tmp_path)
    run = _queue_pr(app, repo, fork=True)
    seen = await _execute(worker, run["id"], monkeypatch)
    assert seen["row"]["status"] == "passed"
    assert seen["networks"] == [([], [])]  # neither the repository's nor the server's
    assert seen["secrets"] == {}  # no secrets at all, so none marked default branch only
    assert seen["cache"] is None


async def test_same_repository_pr_runs_keep_all_three(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, worker, repo = _fork_setup(tmp_path)
    run = _queue_pr(app, repo, fork=False)
    seen = await _execute(worker, run["id"], monkeypatch)
    assert seen["row"]["status"] == "passed"
    assert seen["networks"][0] == (["10.9.0.0/16", "192.168.1.20/32"], [])
    assert seen["secrets"] == {"DEPLOY": "deploy-secret-1", "PLAIN": "plain-2"}
    assert seen["cache"] is not None


def test_fork_runs_cannot_be_run_again(tmp_path: Path) -> None:
    from act_ci.models import ValidationApiError
    from act_ci.ui_routes import ADMIN_PRINCIPAL

    app, _worker, repo = _fork_setup(tmp_path)
    fork_run = _queue_pr(app, repo, fork=True, number=7)
    with pytest.raises(ValidationApiError, match="Fork pull request runs can't be run again"):
        app.state.service.run_again(ADMIN_PRINCIPAL, fork_run["id"])
    same_repo = _queue_pr(app, repo, fork=False, number=8)
    assert app.state.service.run_again(ADMIN_PRINCIPAL, same_repo["id"]).status == "queued"
