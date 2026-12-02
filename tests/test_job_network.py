"""Jobs can't reach private networks, except ones an admin allows (ACT-30).

The firewall itself runs in each Docker sidecar, so these tests run the Compose files' sidecar
script with a fake ``iptables`` that keeps its chains in a JSON file. A real sidecar is checked by
the Level 3 smoke test.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from act_ci import runner as runner_module
from act_ci.app import create_app
from act_ci.config import Settings, load_settings
from act_ci.job_network import (
    BLOCKED_NETWORKS_V4,
    BLOCKED_NETWORKS_V6,
    JobNetworkError,
    apply_allowed_networks,
    firewall_dir,
    parse_networks,
)
from act_ci.models import TriggerRunRequest
from act_ci.runner import RunnerWorker
from act_ci.ui_routes import ADMIN_PRINCIPAL

REPO_ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILES = ("docker-compose.yml", "docker-compose.vps.yml", "docker-compose.multi.yml")
START = "# >>> act-ci job firewall"
END = "# <<< act-ci job firewall"


def _compose(name: str) -> str:
    return (REPO_ROOT / name).read_text(encoding="utf-8")


def _block(name: str) -> list[str]:
    """The firewall script lines from a Compose file, as written there."""
    lines = _compose(name).splitlines()
    start = next(i for i, line in enumerate(lines) if START in line)
    end = next(i for i, line in enumerate(lines) if END in line)
    return lines[start : end + 1]


def _script(name: str) -> str:
    """The firewall script as the sidecar's shell gets it."""
    block = _block(name)
    indent = len(block[0]) - len(block[0].lstrip())
    return "\n".join(line[indent:] for line in block).replace("$$", "$") + "\n"


# ---- The Compose files ----


def test_every_compose_file_has_the_same_firewall() -> None:
    scripts = {name: _script(name) for name in COMPOSE_FILES}
    assert len(set(scripts.values())) == 1


@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_firewall_lines_are_short_enough_for_umbrel(name: str) -> None:
    # umbrelOS rewraps lines of 80 characters or more, which breaks the script.
    lines = _block(name)
    text = _compose(name)
    start = text.index("# Nobody else can use the socket before the firewall is up.")
    lines += text[start:].splitlines()[:7]
    assert [line for line in lines if len(line) >= 80] == []
    assert not any(line.rstrip().endswith("\\") for line in _block(name))


@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_firewall_is_up_before_anyone_can_use_the_socket(name: str) -> None:
    text = _compose(name)
    starts = text.index("if ! fw_start; then")
    assert text.index(START) < text.index("dockerd-entrypoint.sh dockerd") < starts
    assert starts < text.index("chmod 0666 /var/run/dind/docker.sock")
    assert 'ACT_CI_JOB_ALLOWED_NETWORKS: "${ACT_CI_JOB_ALLOWED_NETWORKS:-}"' in text


def test_blocked_networks_match_the_documented_lists() -> None:
    script = _script("docker-compose.yml")
    fw4 = " ".join(re.findall(r'^FW4="(?:\$FW4 )?([^"]*)"$', script, re.M)).split()
    fw6 = re.search(r'^FW6="([^"]*)"$', script, re.M).group(1).split()  # type: ignore[union-attr]
    assert fw4 == list(BLOCKED_NETWORKS_V4)
    assert fw6 == list(BLOCKED_NETWORKS_V6)
    for wanted in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10"):
        assert wanted in fw4
    assert "169.254.0.0/16" in fw4  # 169.254.169.254
    assert "fc00::/7" in fw6  # fd00:ec2::254 and Tailscale's IPv6 addresses
    assert "fe80::/10" in fw6


# ---- The sidecar script, with a fake iptables ----

FAKE_IPTABLES = r'''
import ipaddress, json, os, sys
tool = os.path.basename(sys.argv[0])
state_file = os.path.join(os.environ["FAKE_IPT_DIR"], tool + ".json")
with open(state_file) as f:
    chains = json.load(f)
with open(state_file + ".log", "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\n")
args = sys.argv[1:]
if args[:2] == ["-n", "-L"]:
    sys.exit(0 if len(args) == 2 or args[2] in chains else 1)
op, chain, rule = args[0], args[1], " ".join(args[2:])
version = 6 if tool.startswith("ip6") else 4
if "-d" in args:
    try:
        net = ipaddress.ip_network(args[args.index("-d") + 1], strict=False)
    except ValueError:
        sys.exit(2)
    if net.version != version:
        sys.exit(2)
if "-j" in args:
    target = args[args.index("-j") + 1]
    if target not in ("RETURN", "REJECT", "ACCEPT", "DROP") and target not in chains:
        sys.exit(1)
if op == "-N":
    if chain in chains:
        sys.exit(1)
    chains[chain] = []
elif chain not in chains:
    sys.exit(1)
elif op == "-F":
    chains[chain] = []
elif op == "-X":
    if chains[chain] or any(r == "-j " + chain for rules in chains.values() for r in rules):
        sys.exit(1)
    del chains[chain]
elif op == "-A":
    chains[chain].append(rule)
elif op == "-I":
    chains[chain].insert(0, rule)
elif op == "-D":
    if rule not in chains[chain]:
        sys.exit(1)
    chains[chain].remove(rule)
else:
    sys.exit(3)
with open(state_file, "w") as f:
    json.dump(chains, f)
'''


def _shells() -> list[str]:
    shells = ["sh"]
    if shutil.which("busybox"):
        shells.append("busybox sh")  # the sidecar's shell
    return shells


class Sidecar:
    """Runs the firewall part of a sidecar's start-up script, with a fake iptables."""

    def __init__(self, tmp: Path, shell: str, *, ipv6: bool = True) -> None:
        self.tmp = tmp
        self.run_dir = tmp / "dind"
        self.run_dir.mkdir()
        self.docker_host = f"unix://{self.run_dir}/docker.sock"
        self.ipt_dir = tmp / "ipt"
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        self.ipt_dir.mkdir()
        tools = ["iptables", *(["ip6tables"] if ipv6 else [])]
        for tool in tools:
            path = bin_dir / tool
            path.write_text(f"#!{sys.executable}\n{FAKE_IPTABLES}")
            path.chmod(0o755)
            chains = {"INPUT": [], "FORWARD": ["-j DOCKER-USER"], "OUTPUT": [], "DOCKER-USER": []}
            (self.ipt_dir / f"{tool}.json").write_text(json.dumps(chains))
        self.proc_dir = tmp / "proc"
        for name in ("all", "default", "eth0"):
            (self.proc_dir / name).mkdir(parents=True)
            (self.proc_dir / name / "disable_ipv6").write_text("0\n")
        script = (
            _script("docker-compose.multi.yml")
            .replace("/var/run/dind/egress", str(self.run_dir / "egress"))
            .replace("/proc/sys/net/ipv6/conf", str(self.proc_dir))
            .replace("while sleep 1; do", "while sleep 0.1; do")
        )
        script += "fw_start || exit 1\necho started\nwait\n"
        env = {
            "PATH": f"{bin_dir}{os.pathsep}/usr/bin:/bin",
            "FAKE_IPT_DIR": str(self.ipt_dir),
        }
        # The same options as the multi-slot sidecar, which are the strictest.
        self.process = subprocess.Popen(
            [*shell.split(), "-eu", "-c", script],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        deadline = time.monotonic() + 15
        while not (self.run_dir / "egress").is_dir():
            assert self.process.poll() is None, self.process.communicate()
            assert time.monotonic() < deadline
            time.sleep(0.05)

    def chains(self, tool: str = "iptables") -> dict[str, list[str]]:
        return json.loads((self.ipt_dir / f"{tool}.json").read_text())

    def active(self, tool: str = "iptables") -> list[str]:
        """The rules jobs' traffic goes through, after checking both hooks use them."""
        chains = self.chains(tool)
        jumps = {rules[0] for name, rules in chains.items() if name in ("OUTPUT", "DOCKER-USER")}
        assert len(jumps) == 1 and chains["OUTPUT"] == [next(iter(jumps))]
        assert chains["DOCKER-USER"] == [next(iter(jumps))]
        chain = next(iter(jumps)).removeprefix("-j ")
        assert chains["FORWARD"] == ["-j DOCKER-USER"] and chains["INPUT"] == []
        # A chain that failed to fill may be left, unused until it's filled again.
        assert set(chains) - {"INPUT", "FORWARD", "OUTPUT", "DOCKER-USER", chain} <= {
            "ACTCI-A",
            "ACTCI-B",
        }
        return chains[chain]

    def stop(self) -> str:
        os.killpg(self.process.pid, signal.SIGTERM)
        _, err = self.process.communicate(timeout=5)
        return err


def _expected(allowed: list[str], blocked: tuple[str, ...], reject: str) -> list[str]:
    return [
        "-o lo -j RETURN",
        "-o docker0 -j RETURN",
        "-o br-+ -j RETURN",
        *(f"-d {n} -j RETURN" for n in allowed),
        *(f"-d {n} -j REJECT --reject-with {reject}" for n in blocked),
    ]


@pytest.fixture(params=_shells())
def sidecar(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    side = Sidecar(tmp_path, request.param)
    yield side
    side.stop()


def _v4(*allowed: str) -> list[str]:
    return _expected(list(allowed), BLOCKED_NETWORKS_V4, "icmp-admin-prohibited")


def _v6(*allowed: str) -> list[str]:
    return _expected(list(allowed), BLOCKED_NETWORKS_V6, "icmp6-adm-prohibited")


async def test_sidecar_blocks_private_networks_from_the_start(sidecar: Sidecar) -> None:
    assert sidecar.active() == _v4()
    assert sidecar.active("ip6tables") == _v6()
    assert oct((sidecar.run_dir / "egress").stat().st_mode & 0o777) == "0o777"


async def test_runner_allows_exactly_the_networks_of_each_run(sidecar: Sidecar) -> None:
    host = sidecar.docker_host
    assert await apply_allowed_networks(host, ["10.1.0.0/16", "fd7a:115c:a1e0::/48"])
    assert sidecar.active() == _v4("10.1.0.0/16")
    assert sidecar.active("ip6tables") == _v6("fd7a:115c:a1e0::/48")

    # The same list again doesn't wait for the sidecar.
    allow = firewall_dir(host) / "allow"  # type: ignore[operator]
    written = allow.stat().st_mtime_ns
    assert await apply_allowed_networks(host, ["10.1.0.0/16", "fd7a:115c:a1e0::/48"])
    assert allow.stat().st_mtime_ns == written

    # The next run without exceptions gets none.
    assert await apply_allowed_networks(host, [])
    assert sidecar.active() == _v4()
    assert sidecar.active("ip6tables") == _v6()


async def test_bad_rules_are_refused_and_the_old_ones_stay(sidecar: Sidecar) -> None:
    host = sidecar.docker_host
    assert await apply_allowed_networks(host, ["192.168.5.0/24"])
    folder = firewall_dir(host)
    assert folder is not None
    # Passes the script's pattern, but iptables refuses it.
    (folder / "allow").write_text("10.0.0.0/99\ntoken abc 123\n")
    deadline = time.monotonic() + 10
    while (folder / "applied").read_text().strip() != "failed abc 123":
        assert time.monotonic() < deadline
        await asyncio.sleep(0.05)
    assert sidecar.active() == _v4("192.168.5.0/24")
    # Lines that aren't addresses are ignored.
    (folder / "allow").write_text("-j ACCEPT\n$(reboot)\ntoken def 456\n")
    while (folder / "applied").read_text().strip() != "ok def 456":
        assert time.monotonic() < deadline
        await asyncio.sleep(0.05)
    assert sidecar.active() == _v4()
    assert await apply_allowed_networks(host, ["192.168.5.7/32"])
    assert sidecar.active() == _v4("192.168.5.7/32")


@pytest.mark.parametrize("shell", _shells())
async def test_ipv6_is_turned_off_without_an_ipv6_firewall(tmp_path: Path, shell: str) -> None:
    side = Sidecar(tmp_path, shell, ipv6=False)
    try:
        assert side.active() == _v4()
        assert await apply_allowed_networks(side.docker_host, ["10.2.0.0/16", "fd00::/8"])
        assert side.active() == _v4("10.2.0.0/16")
        for name in ("all", "default", "eth0"):
            assert (side.proc_dir / name / "disable_ipv6").read_text().strip() == "1"
    finally:
        err = side.stop()
    assert "IPv6 is off" in err


async def test_runner_does_not_wait_for_a_sidecar_without_a_firewall(tmp_path: Path) -> None:
    assert await apply_allowed_networks(f"unix://{tmp_path}/docker.sock", ["10.0.0.1/32"]) is False
    assert await apply_allowed_networks("tcp://127.0.0.1:2375", []) is False
    assert firewall_dir("tcp://127.0.0.1:2375") is None


async def test_runner_refuses_to_run_if_the_sidecar_does_not_answer(tmp_path: Path) -> None:
    (tmp_path / "egress").mkdir()
    with pytest.raises(JobNetworkError, match="in time"):
        await apply_allowed_networks(f"unix://{tmp_path}/docker.sock", [], timeout=0.3)


# ---- Settings ----


def test_parse_networks() -> None:
    assert parse_networks("192.168.1.20, 10.0.5.9/24\nfd00::1 10.0.5.0/24") == [
        "10.0.5.0/24",
        "192.168.1.20/32",
        "fd00::1/128",
    ]
    assert parse_networks("") == []
    for bad in ("example.com", "10.0.0.0/33", "-j ACCEPT", "1.2.3"):
        with pytest.raises(ValueError):
            parse_networks(bad)


def test_server_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ACT_CI_JOB_ALLOWED_NETWORKS", "10.9.0.0/16, fd00::/8")
    assert load_settings().job_allowed_networks == ("10.9.0.0/16", "fd00::/8")
    monkeypatch.setenv("ACT_CI_JOB_ALLOWED_NETWORKS", "nope")
    with pytest.raises(RuntimeError, match="ACT_CI_JOB_ALLOWED_NETWORKS"):
        load_settings()


def _csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match
    return match.group(1)


def test_admin_sets_a_repositorys_networks_on_the_repos_page(test_settings: Settings) -> None:
    app = create_app(dataclasses.replace(test_settings, job_allowed_networks=("10.9.0.0/16",)))
    client = TestClient(app)
    db = app.state.db
    page = client.get("/repos").text
    assert "10.9.0.0/16" in page  # the server's networks are shown
    base = {
        "csrf_token": _csrf(page),
        "name": "net-app",
        "git_url": "https://github.com/example/net-app.git",
        "credential_type": "none",
        "default_image": "catthehacker/ubuntu:act-22.04",
        "timeout_seconds": "600",
    }
    bad = client.post("/repos", data={**base, "job_allowed_networks": "intranet"})
    assert "isn%27t+an+IP+address" in str(bad.url) or "an IP address" in bad.text
    assert db.get_repo_by_name("net-app") is None

    client.post("/repos", data={**base, "job_allowed_networks": "192.168.1.20\n10.0.5.0/24"})
    repo = db.get_repo_by_name("net-app")
    assert repo["job_allowed_networks"] == "10.0.5.0/24\n192.168.1.20/32"
    assert "192.168.1.20/32" in client.get(f"/repos?edit={repo['id']}").text

    # An edit from a form without the field keeps them; an empty field clears them.
    client.post(f"/repos/{repo['id']}/edit", data=base)
    assert db.get_repo_by_id(repo["id"])["job_allowed_networks"] != ""
    shown = {**base, "job_networks_shown": "1"}
    client.post(f"/repos/{repo['id']}/edit", data={**shown, "job_allowed_networks": "bad"})
    assert db.get_repo_by_id(repo["id"])["job_allowed_networks"] != ""
    client.post(f"/repos/{repo['id']}/edit", data={**shown, "job_allowed_networks": ""})
    assert db.get_repo_by_id(repo["id"])["job_allowed_networks"] == ""


# ---- Runs ----


async def _docker_ok(cmd: list[str], *, timeout: float = 15.0) -> tuple[int, str]:
    return 0, ""


def _worker(settings: Settings, monkeypatch: pytest.MonkeyPatch, docker_host: str) -> RunnerWorker:
    app = create_app(
        dataclasses.replace(
            settings,
            docker_host=docker_host,
            docker_hosts=(docker_host,),
            metrics_sample_interval_seconds=0.0,
            check_live_host_ram=False,
            job_allowed_networks=("10.9.0.0/16",),
        )
    )
    worker: RunnerWorker = app.state.worker
    monkeypatch.setattr(runner_module.shutil, "which", lambda _name: "/usr/bin/docker")
    monkeypatch.setattr(worker, "_run_short_cmd", _docker_ok)
    worker.service = app.state.service  # type: ignore[attr-defined]
    return worker


async def _run(worker: RunnerWorker, events: list[str]) -> Any:
    async def fake_clone(**kwargs: Any) -> str:
        events.append("clone")
        return "a" * 40

    async def fake_act(**kwargs: Any) -> int:
        events.append("act")
        return 0

    worker._clone_and_checkout = fake_clone  # type: ignore[method-assign]
    worker._invoke_act = fake_act  # type: ignore[method-assign]
    svc = worker.service  # type: ignore[attr-defined]
    run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="app"))
    claimed = worker.db.claim_next_queued_run()
    await worker.execute_claimed_run(claimed)
    return svc.get_run_status(ADMIN_PRINCIPAL, run.id)


async def test_each_run_applies_its_repositorys_networks_before_it_starts(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    worker = _worker(test_settings, monkeypatch, f"unix://{tmp_path}/docker.sock")
    svc = worker.service  # type: ignore[attr-defined]
    repo = svc.create_repo_admin(name="app", git_url="https://github.com/example/app.git")
    svc.set_job_allowed_networks_admin(repo["id"], "192.168.1.20")
    events: list[str] = []

    async def fake_apply(docker_host: str, networks: list[str]) -> bool:
        events.append(f"apply {docker_host} {' '.join(networks)}")
        return True

    monkeypatch.setattr(runner_module, "apply_allowed_networks", fake_apply)
    status = await _run(worker, events)
    assert status.status == "passed"
    assert events == [
        f"apply unix://{tmp_path}/docker.sock 10.9.0.0/16 192.168.1.20/32",
        "clone",
        "act",
    ]

    # If the sidecar can't apply them, the run doesn't start.
    async def broken(docker_host: str, networks: list[str]) -> bool:
        raise JobNetworkError("The Docker sidecar didn't apply the job network rules in time.")

    monkeypatch.setattr(runner_module, "apply_allowed_networks", broken)
    events.clear()
    status = await _run(worker, events)
    assert status.status == "failed"
    assert "job network rules" in (status.error_message or "")
    assert events == []
