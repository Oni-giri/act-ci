"""Building a repository's runner image from .act-ci/runner.Dockerfile (ACT-41).

Nothing here talks to Docker: the slot's Docker is a fake that answers the commands Act-CI
runs, and ``docker build`` itself is either faked or replaced by a small script.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from act_ci import runner as runner_module
from act_ci import runner_build
from act_ci.app import create_app
from act_ci.config import Settings, load_settings
from act_ci.db import Database
from act_ci.image_cleanup import load_last_used
from act_ci.models import TriggerRunRequest, ValidationApiError
from act_ci.runner import RunnerWorker, _RunCancelled
from act_ci.runner_build import RunnerBuildError, prepare_context
from act_ci.security import SecretMasker
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.conftest import init_local_git_fixture

SECRET_VALUE = "RUNNER_BUILD_SECRET_VALUE_5521"
DEFAULT_IMAGE = "example.invalid/default-runner:1"
DOCKERFILE = "FROM example.invalid/base:1\nRUN echo hello\n"
HOUR = 3600.0


# ---- Build folder: copying, hashing and limits ----


def _workspace(tmp_path: Path, files: dict[str, str]) -> Path:
    ws = tmp_path / "ws"
    for rel, content in files.items():
        target = ws / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    ws.mkdir(exist_ok=True)
    return ws


def _digest(tmp_path: Path, ws: Path) -> str:
    dest = tmp_path / f"ctx-{time.monotonic_ns()}"
    return prepare_context(ws, dest).digest


def test_hash_covers_paths_contents_and_executable_bits(tmp_path: Path) -> None:
    ws = _workspace(
        tmp_path,
        {
            ".act-ci/runner.Dockerfile": DOCKERFILE,
            ".act-ci/scripts/setup.sh": "echo setup\n",
            "src/app.py": "print('not in the build')\n",
        },
    )
    dest = tmp_path / "ctx"
    context = prepare_context(ws, dest)
    assert context.file_count == 2
    assert (dest / "runner.Dockerfile").read_text() == DOCKERFILE
    assert (dest / "scripts" / "setup.sh").read_text() == "echo setup\n"
    assert not (dest / "src").exists()  # the context is the .act-ci folder only
    # Modes as Git checks files out, whatever the umask: the image gets them.
    assert stat.S_IMODE((dest / "scripts").stat().st_mode) == 0o755
    assert stat.S_IMODE((dest / "scripts" / "setup.sh").stat().st_mode) == 0o644
    first = context.digest
    assert re.fullmatch(r"[0-9a-f]{64}", first)

    # Unchanged files, or a change outside the folder: same hash, so the image is reused.
    assert _digest(tmp_path, ws) == first
    (ws / "src" / "app.py").write_text("print('changed')\n")
    assert _digest(tmp_path, ws) == first

    seen = {first}
    (ws / ".act-ci" / "scripts" / "setup.sh").write_text("echo changed\n")
    seen.add(_digest(tmp_path, ws))
    (ws / ".act-ci" / "scripts" / "setup.sh").chmod(0o755)
    seen.add(_digest(tmp_path, ws))
    executable = prepare_context(ws, tmp_path / "ctx-exec").folder / "scripts" / "setup.sh"
    assert stat.S_IMODE(executable.stat().st_mode) == 0o755
    (ws / ".act-ci" / "scripts" / "setup.sh").rename(ws / ".act-ci" / "scripts" / "other.sh")
    seen.add(_digest(tmp_path, ws))
    (ws / ".act-ci" / "empty").mkdir()
    seen.add(_digest(tmp_path, ws))
    (ws / ".act-ci" / "runner.Dockerfile").write_text(DOCKERFILE + "RUN true\n")
    seen.add(_digest(tmp_path, ws))
    assert len(seen) == 6  # every change gives a new hash

    tag = runner_build.image_tag(7, first)
    assert tag == f"act-ci-runner/7:{first[:32]}"


def test_links_special_files_and_big_folders_are_refused(tmp_path: Path) -> None:
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("do not read me\n")

    ws = _workspace(tmp_path, {".act-ci/runner.Dockerfile": DOCKERFILE})
    os.symlink(outside, ws / ".act-ci" / "leak.txt")
    with pytest.raises(RunnerBuildError, match="symbolic link"):
        prepare_context(ws, tmp_path / "c1")

    # The Dockerfile itself, or the whole folder, as a link.
    (ws / ".act-ci" / "leak.txt").unlink()
    (ws / ".act-ci" / "runner.Dockerfile").unlink()
    os.symlink(outside, ws / ".act-ci" / "runner.Dockerfile")
    with pytest.raises(RunnerBuildError, match="symbolic link"):
        prepare_context(ws, tmp_path / "c2")
    ws2 = tmp_path / "ws2"
    ws2.mkdir()
    real = tmp_path / "real-folder"
    real.mkdir()
    (real / "runner.Dockerfile").write_text(DOCKERFILE)
    os.symlink(real, ws2 / ".act-ci")
    with pytest.raises(RunnerBuildError, match="must be a folder"):
        prepare_context(ws2, tmp_path / "c3")

    ws3 = _workspace(tmp_path / "w3", {".act-ci/runner.Dockerfile": DOCKERFILE})
    os.mkfifo(ws3 / ".act-ci" / "pipe")
    with pytest.raises(RunnerBuildError, match="regular file"):
        prepare_context(ws3, tmp_path / "c4")

    ws4 = _workspace(tmp_path / "w4", {".act-ci/other.Dockerfile": DOCKERFILE})
    with pytest.raises(RunnerBuildError, match="runner.Dockerfile"):
        prepare_context(ws4, tmp_path / "c5")

    ws5 = _workspace(
        tmp_path / "w5", {".act-ci/runner.Dockerfile": DOCKERFILE, ".act-ci/big": "x" * 2000}
    )
    with pytest.raises(RunnerBuildError, match="bigger than"):
        prepare_context(ws5, tmp_path / "c6", max_bytes=1000)
    files = {f".act-ci/f{i}": "x" for i in range(5)}
    ws6 = _workspace(tmp_path / "w6", {".act-ci/runner.Dockerfile": DOCKERFILE, **files})
    with pytest.raises(RunnerBuildError, match="more than 3"):
        prepare_context(ws6, tmp_path / "c7", max_files=3)


def test_build_command_and_environment_carry_no_secrets_or_host_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _workspace(tmp_path, {".act-ci/runner.Dockerfile": DOCKERFILE})
    context = prepare_context(ws, tmp_path / "ctx")
    tag = runner_build.image_tag(1, context.digest)
    cmd = runner_build.build_command(
        "docker", "unix:///slot.sock", tag=tag, context=context, ram_mb=2048, cpus=1.5
    )
    assert cmd[:4] == ["docker", "-H", "unix:///slot.sock", "build"]
    assert cmd[cmd.index("--network") + 1] == "bridge"
    assert cmd[cmd.index("--tag") + 1] == tag
    assert cmd[cmd.index("--memory") + 1] == "2048m"
    assert cmd[cmd.index("--memory-swap") + 1] == "2048m"
    assert cmd[cmd.index("--cpu-quota") + 1] == "150000"
    assert cmd[-1] == str(context.folder)
    for flag in ("--build-arg", "--secret", "--ssh", "--add-host", "-v", "--volume"):
        assert flag not in cmd
    unlimited = runner_build.build_command("docker", "unix:///s", tag=tag, context=context)
    assert "--memory" not in unlimited and "--cpu-quota" not in unlimited

    monkeypatch.setenv("SOME_TOKEN", SECRET_VALUE)
    monkeypatch.setenv("DOCKER_AUTH_CONFIG", "{}")
    env = runner_build.build_env(tmp_path / "home")
    assert set(env) == {"PATH", "HOME", "DOCKER_CONFIG", "DOCKER_BUILDKIT", "LC_ALL"}
    assert SECRET_VALUE not in json.dumps(env)
    # An empty Docker config: no registry logins are sent with the build.
    assert list(Path(env["DOCKER_CONFIG"]).iterdir()) == []


def test_build_log_is_masked_and_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    written: list[str] = []
    masker = SecretMasker([SECRET_VALUE])
    log = runner_build.BuildLog(written.append, masker.mask)
    log.feed(f"Step 1/2 : RUN echo {SECRET_VALUE[:10]}")
    log.feed(f"{SECRET_VALUE[10:]}\npartial")
    log.flush()
    text = "".join(written)
    assert SECRET_VALUE not in text and "partial" in text

    monkeypatch.setattr(runner_build, "MAX_LOG_CHARS", 100)
    written.clear()
    log = runner_build.BuildLog(written.append, masker.mask)
    for _ in range(50):
        log.feed("0123456789\n")
        log.flush()
    text = "".join(written)
    assert "cut short" in text and len(text) < 200


def test_recorded_images_survive_bad_files_and_stay_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "runner-images.json"
    assert runner_build.recorded_image_id(path, "t") is None
    path.write_text("not json")
    assert runner_build.recorded_image_id(path, "t") is None
    monkeypatch.setattr(runner_build, "MAX_RECORDED_IMAGES", 3)
    for i in range(5):
        runner_build.record_image(path, f"t{i}", f"sha256:{i}", now=float(i))
    assert set(runner_build.load_recorded_images(path)) == {"t2", "t3", "t4"}
    assert runner_build.recorded_image_id(path, "t4") == "sha256:4"


# ---- Setting: off by default, per repository ----


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    base = dataclasses.replace(
        load_settings(),
        data_dir=tmp_path / "data",
        enable_worker=False,
        allow_local_repos=True,
        docker_binary="fake-docker",  # never Docker: see FakeSlotDocker
        default_runner_image=DEFAULT_IMAGE,
        master_key_env="runner-build-test-master-key-minimum-32-bytes",
        csrf_secret_env="runner-build-test-csrf-secret-minimum-32-bytes",
    )
    return dataclasses.replace(base, **overrides)


def _csrf(html: str) -> str:
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert m is not None
    return m.group(1)


def test_runner_build_is_off_by_default_and_set_per_repository(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    svc = app.state.service
    repo = svc.create_repo_admin(name="plain", git_url="https://github.com/e/plain.git")
    assert repo["runner_build"] == "off"
    with pytest.raises(ValidationApiError):
        svc.set_runner_build_admin(repo["id"], "always")

    form = {
        "name": "plain",
        "git_url": repo["git_url"],
        "credential_type": "global",
        "default_image": DEFAULT_IMAGE,
        "timeout_seconds": "1800",
    }
    with TestClient(app) as client:
        page = client.get(f"/repos?edit={repo['id']}")
        assert 'name="runner_build"' in page.text
        csrf = _csrf(page.text)
        resp = client.post(
            f"/repos/{repo['id']}/edit",
            data={**form, "csrf_token": csrf, "runner_build": "fallback"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert svc.db.get_repo_by_id(repo["id"])["runner_build"] == "fallback"
        assert "builds image" in client.get("/repos").text

        # A form without the field keeps the setting; a bad value changes nothing.
        client.post(
            f"/repos/{repo['id']}/edit",
            data={**form, "csrf_token": csrf},
            follow_redirects=False,
        )
        assert svc.db.get_repo_by_id(repo["id"])["runner_build"] == "fallback"
        resp = client.post(
            f"/repos/{repo['id']}/edit",
            data={**form, "csrf_token": csrf, "runner_build": "sometimes"},
            follow_redirects=False,
        )
        assert "error=" in resp.headers["location"]
        assert svc.db.get_repo_by_id(repo["id"])["runner_build"] == "fallback"

        resp = client.post(
            "/repos",
            data={
                **form,
                "name": "fails",
                "git_url": "https://github.com/e/fails.git",
                "csrf_token": csrf,
                "runner_build": "fail",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert svc.db.get_repo_by_name("fails")["runner_build"] == "fail"


def test_migration_adds_the_setting_turned_off(tmp_path: Path) -> None:
    db = Database(tmp_path / "act.db")
    with db.connection(write=True) as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version = 22")
    Database(tmp_path / "act.db")  # migrates again without failing
    with db.connection() as conn:
        assert conn.execute("SELECT 1 FROM schema_migrations WHERE version = 22").fetchone()
        cols = {r["name"]: r for r in conn.execute("PRAGMA table_info(repos)")}
    assert cols["runner_build"]["dflt_value"] == "'off'"


# ---- Runner path: fake act, fake slot Docker ----


class FakeSlotDocker:
    """The slot's Docker: answers cleanup and ``image inspect``, and fakes ``docker build``."""

    def __init__(self, worker: RunnerWorker, monkeypatch: pytest.MonkeyPatch) -> None:
        self.images: dict[str, str] = {}  # tag -> image ID
        self.sizes: dict[str, int] = {}  # tag -> size in bytes (default 100 MB)
        self.removed: list[str] = []
        self.builds: list[dict[str, Any]] = []
        self.build_output = "Step 1/2 : FROM example.invalid/base:1\nSuccessfully built\n"
        self.build_rc = 0
        self.calls: list[list[str]] = []
        self._next_id = 0
        monkeypatch.setattr(
            runner_module.shutil,
            "which",
            lambda name: "/fake/bin/fake-docker" if name == "fake-docker" else None,
        )
        monkeypatch.setattr(worker, "_run_short_cmd", self.run)
        monkeypatch.setattr(worker, "_run_build_process", self.build)

    def new_id(self) -> str:
        self._next_id += 1
        return "sha256:" + f"{self._next_id:x}".rjust(64, "0")

    async def run(self, cmd: list[str], *, timeout: float = 15.0) -> tuple[int, str]:
        assert cmd[0] == "fake-docker" and cmd[1] == "-H"
        args = cmd[3:]
        self.calls.append(args)
        if args[:4] == ["image", "inspect", "--format", "{{.Id}}"]:
            refs = [r for r in args[4:] if r != "--"]
            found = [self.images[r] for r in refs if r in self.images]
            missing = "Error: No such image\n" if len(found) < len(refs) else ""
            return (1 if missing else 0), "".join(f"{i}\n" for i in found) + missing
        if args[:4] == ["image", "inspect", "--format", "{{.Size}}"]:
            tag = args[4]
            if tag not in self.images:
                return 1, "Error: No such image\n"
            return 0, f"{self.sizes.get(tag, 100 * 1024 * 1024)}\n"
        if args[:2] == ["image", "ls"]:
            repository = args[-1]
            return 0, "".join(f"{t}\n" for t in self.images if t.startswith(repository + ":"))
        if args[:2] == ["image", "rm"]:
            tag = args[-1]
            if self.images.pop(tag, None) is None:
                return 1, f"Error: No such image: {tag}\n"
            self.removed.append(tag)
            return 0, f"Untagged: {tag}\n"
        return 0, ""

    async def build(
        self,
        cmd: list[str],
        *,
        env: dict[str, str],
        cwd: Path,
        on_output: Any,
        stop_reason: Any,
        timeout: float,
    ) -> tuple[int, str | None]:
        context = Path(cmd[-1])
        self.builds.append(
            {
                "cmd": cmd,
                "env": env,
                "dockerfile": (context / "runner.Dockerfile").read_text(),
                "files": sorted(
                    str(p.relative_to(context)) for p in context.rglob("*") if p.is_file()
                ),
            }
        )
        on_output(self.build_output)
        if self.build_rc == 0:
            self.images[cmd[cmd.index("--tag") + 1]] = self.new_id()
        return self.build_rc, None


class _Env:
    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        mode: str = "fallback",
        files: dict[str, str] | None = None,
        **settings: Any,
    ) -> None:
        self.repo_dir = tmp_path / "fixture-repo"
        self.sha = init_local_git_fixture(
            self.repo_dir,
            {".act-ci/runner.Dockerfile": DOCKERFILE} if files is None else files,
        )
        self.args_log = tmp_path / "act-args.jsonl"
        stub = tmp_path / "stub_act.py"
        stub.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "if sys.argv[1:] == ['--version']:\n"
            "    print('act version 0.2.98')\n"
            "    sys.exit(0)\n"
            f"open({str(self.args_log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "print(json.dumps({'jobID':'test','job':'Test','stepID':'s1','step':'Run',"
            "'stage':'Main','executionResult':'success','msg':'ok'}), flush=True)\n",
            encoding="utf-8",
        )
        stub.chmod(os.stat(stub).st_mode | stat.S_IEXEC)
        self.app = create_app(
            _settings(tmp_path, act_binary=str(stub), enable_worker=True, **settings)
        )
        self.svc = self.app.state.service
        self.worker: RunnerWorker = self.app.state.worker
        self.docker = FakeSlotDocker(self.worker, monkeypatch)
        self.repo = self.svc.create_repo_admin(
            name="local",
            git_url=str(self.repo_dir),
            default_image=DEFAULT_IMAGE,
            secrets_dict={"TOKEN": SECRET_VALUE},
        )
        if mode != "off":
            self.svc.set_runner_build_admin(self.repo["id"], mode)

    def act_images(self) -> list[str]:
        """The image act was given for ubuntu-latest, for each act run."""
        if not self.args_log.exists():
            return []
        images = []
        for line in self.args_log.read_text().splitlines():
            args = json.loads(line)
            images.append(next(a.split("=", 1)[1] for a in args if a.startswith("ubuntu-latest=")))
        return images

    def commit(self, rel: str, content: str) -> str:
        target = self.repo_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        for cmd in (["git", "add", "."], ["git", "commit", "-qm", f"change {rel}"]):
            subprocess.run(cmd, cwd=self.repo_dir, check=True, capture_output=True)
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.repo_dir, check=True, capture_output=True
        )
        return out.stdout.decode().strip()

    async def run(self, **kwargs: Any):
        kwargs.setdefault("ref", self.sha)
        run = self.svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="local", **kwargs))
        for _ in range(300):
            status = self.svc.get_run_status(ADMIN_PRINCIPAL, run.id)
            if status.status not in ("queued", "running"):
                return status
            await asyncio.sleep(0.03)
        raise AssertionError(f"{run.id} did not finish")

    def build_step(self, run_id: str) -> Any:
        logs = self.svc.get_run_logs(ADMIN_PRINCIPAL, run_id)
        steps = [s for job in logs.jobs for s in job.steps if s.step_id == "runner-image"]
        assert len(steps) == 1
        return steps[0]


@pytest.mark.asyncio
async def test_off_by_default_runs_use_the_default_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _Env(tmp_path, monkeypatch, mode="off")
    await env.worker.start()
    try:
        run = await env.run()
    finally:
        await env.worker.stop()
    assert run.status == "passed"
    assert env.docker.builds == []
    assert env.act_images() == [DEFAULT_IMAGE]
    logs = env.svc.get_run_logs(ADMIN_PRINCIPAL, run.id)
    assert "runner-image" not in {s.step_id for job in logs.jobs for s in job.steps}


@pytest.mark.asyncio
async def test_builds_once_reuses_unchanged_files_and_rebuilds_after_a_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _Env(
        tmp_path,
        monkeypatch,
        files={".act-ci/runner.Dockerfile": DOCKERFILE, ".act-ci/tool.sh": "echo 1\n"},
    )
    docker = env.docker
    docker.build_output = f"Step 2/2 : RUN echo {SECRET_VALUE}\n"
    await env.worker.start()
    try:
        first = await env.run()
        assert first.status == "passed"
        assert len(docker.builds) == 1
        build = docker.builds[0]
        tag = build["cmd"][build["cmd"].index("--tag") + 1]
        assert re.fullmatch(rf"act-ci-runner/{env.repo['id']}:[0-9a-f]{{32}}", tag)
        assert build["files"] == ["runner.Dockerfile", "tool.sh"]  # only .act-ci
        assert build["dockerfile"] == DOCKERFILE
        # The build gets no secrets in its command or environment.
        assert SECRET_VALUE not in json.dumps(build["cmd"]) + json.dumps(build["env"])
        assert env.act_images() == [tag]  # act uses the built image
        step = env.build_step(first.id)
        assert step.status == "passed" and f"Built {tag}" in step.log
        assert "Step 2/2" in step.log and SECRET_VALUE not in step.log  # masked
        slot = env.worker.slot
        assert runner_build.recorded_image_id(slot.runner_images_path, tag) == docker.images[tag]
        # Cleanup counts the image as used now.
        assert docker.images[tag] in load_last_used(slot.images_last_used_path)

        # Same files, even with other changes in the commit: no build, same image.
        env.sha = env.commit("README.md", "changed\n")
        second = await env.run()
        assert second.status == "passed" and len(docker.builds) == 1
        assert env.act_images()[-1] == tag
        assert "built earlier on this slot" in env.build_step(second.id).log

        # A change in the folder builds a new image under a new tag.
        env.sha = env.commit(".act-ci/tool.sh", "echo 2\n")
        third = await env.run()
        assert third.status == "passed" and len(docker.builds) == 2
        new_tag = docker.builds[1]["cmd"][docker.builds[1]["cmd"].index("--tag") + 1]
        assert new_tag != tag and new_tag.startswith(f"act-ci-runner/{env.repo['id']}:")
        assert env.act_images()[-1] == new_tag

        # An image put under the tag by something else (a job with Docker access) is rebuilt.
        docker.images[new_tag] = "sha256:" + "e" * 64
        fourth = await env.run()
        assert fourth.status == "passed" and len(docker.builds) == 3
        assert "Act-CI didn't build it" in env.build_step(fourth.id).log
        assert docker.images[new_tag] != "sha256:" + "e" * 64
    finally:
        await env.worker.stop()


@pytest.mark.asyncio
async def test_commit_without_a_dockerfile_uses_the_default_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _Env(tmp_path, monkeypatch, files={})
    await env.worker.start()
    try:
        run = await env.run()
    finally:
        await env.worker.stop()
    assert run.status == "passed" and env.docker.builds == []
    assert env.act_images() == [DEFAULT_IMAGE]
    step = env.build_step(run.id)
    assert step.status == "skipped" and "no .act-ci/runner.Dockerfile" in step.log


@pytest.mark.asyncio
async def test_failed_build_falls_back_with_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _Env(tmp_path, monkeypatch, mode="fallback")
    env.docker.build_rc = 1
    env.docker.build_output = "E: Unable to locate package nope\n"
    await env.worker.start()
    try:
        run = await env.run()
    finally:
        await env.worker.stop()
    assert run.status == "passed"
    assert env.act_images() == [DEFAULT_IMAGE]
    step = env.build_step(run.id)
    assert step.status == "failed"
    assert "Unable to locate package" in step.log
    assert "exit code 1" in step.log
    assert f"WARNING: jobs use the repository's default runner image, {DEFAULT_IMAGE}" in step.log


@pytest.mark.asyncio
async def test_failed_build_fails_the_run_when_the_repository_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _Env(tmp_path, monkeypatch, mode="fail")
    env.docker.build_rc = 2
    await env.worker.start()
    try:
        run = await env.run()
    finally:
        await env.worker.stop()
    assert run.status == "failed"
    assert env.act_images() == []  # act never started
    assert "runner image couldn't be built" in (run.error_message or "")
    step = env.build_step(run.id)
    assert step.status == "failed" and "The run stops here" in step.log


@pytest.mark.asyncio
async def test_bad_build_folder_falls_back_without_building(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _Env(tmp_path, monkeypatch)
    (env.repo_dir / ".act-ci" / "runner.Dockerfile").unlink()
    os.symlink("/etc/passwd", env.repo_dir / ".act-ci" / "runner.Dockerfile")
    subprocess.run(["git", "add", "-A"], cwd=env.repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "link"], cwd=env.repo_dir, check=True)
    env.sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=env.repo_dir, check=True, capture_output=True, text=True
    ).stdout.strip()
    await env.worker.start()
    try:
        run = await env.run()
    finally:
        await env.worker.stop()
    assert run.status == "passed" and env.docker.builds == []
    assert env.act_images() == [DEFAULT_IMAGE]
    step = env.build_step(run.id)
    assert step.status == "failed" and "symbolic link" in step.log and "WARNING" in step.log


@pytest.mark.asyncio
async def test_fork_pull_request_runs_never_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Untrusted runs use the default image, so a fork can't put an image under a reused tag."""
    env = _Env(tmp_path, monkeypatch)
    ws = _workspace(tmp_path, {".act-ci/runner.Dockerfile": DOCKERFILE})
    run_tmp = tmp_path / "run-tmp"
    run_tmp.mkdir()
    run_id = env.svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="local")).id
    repo_row = env.svc.db.get_repo_by_id(env.repo["id"])
    image = await env.worker._runner_image_for_run(
        run_id=run_id,
        repo_row=repo_row,
        slot_state=env.worker.slots[0],
        workspace_dir=ws,
        run_tmp_dir=run_tmp,
        masker=SecretMasker([]),
        deadline=asyncio.get_running_loop().time() + 60,
        untrusted=True,
        ram_mb=1024,
        cpus=1.0,
    )
    assert image is None
    assert env.docker.builds == [] and env.docker.calls == []
    steps = env.svc.db.list_run_steps(run_id)
    step = next(s for s in steps if s["step_id"] == "runner-image")
    assert step["status"] == "skipped"
    log = env.svc.get_run_logs(ADMIN_PRINCIPAL, run_id).raw_log
    assert "Fork pull request runs don't build the runner image" in log
    assert DEFAULT_IMAGE in log


@pytest.mark.asyncio
async def test_build_gets_the_run_limits_when_budgets_are_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _Env(tmp_path, monkeypatch)
    ws = _workspace(tmp_path, {".act-ci/runner.Dockerfile": DOCKERFILE})
    run_tmp = tmp_path / "run-tmp"
    run_tmp.mkdir()
    run_id = env.svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="local")).id
    monkeypatch.setattr(
        type(env.worker.settings), "budgets_enabled", property(lambda self: True)
    )
    image = await env.worker._runner_image_for_run(
        run_id=run_id,
        repo_row=env.svc.db.get_repo_by_id(env.repo["id"]),
        slot_state=env.worker.slots[0],
        workspace_dir=ws,
        run_tmp_dir=run_tmp,
        masker=SecretMasker([]),
        deadline=asyncio.get_running_loop().time() + 60,
        untrusted=False,
        ram_mb=1536,
        cpus=0.5,
    )
    assert image and image.startswith("act-ci-runner/")
    cmd = env.docker.builds[0]["cmd"]
    assert cmd[cmd.index("--memory") + 1] == "1536m"
    assert cmd[cmd.index("--cpu-quota") + 1] == "50000"


# ---- The build process itself (a script stands in for docker) ----


def _script(tmp_path: Path, body: str) -> list[str]:
    path = tmp_path / "fake_build.py"
    path.write_text(body, encoding="utf-8")
    return [sys.executable, str(path)]


@pytest.mark.asyncio
async def test_build_process_streams_output_and_returns_its_exit_code(
    test_settings: Settings, tmp_path: Path
) -> None:
    worker = create_app(test_settings).state.worker
    cmd = _script(
        tmp_path,
        "import sys\nprint('line one', flush=True)\nsys.stdout.buffer.write('caf\\u00e9\\n'.encode())\n"
        "sys.exit(3)\n",
    )
    out: list[str] = []
    rc, stopped = await worker._run_build_process(
        cmd, env=dict(os.environ), cwd=tmp_path, on_output=out.append,
        stop_reason=lambda: None, timeout=30,
    )
    assert (rc, stopped) == (3, None)
    assert "".join(out) == "line one\ncafé\n"


@pytest.mark.asyncio
async def test_build_process_stops_when_cancelled_or_too_slow(
    test_settings: Settings, tmp_path: Path
) -> None:
    worker = create_app(test_settings).state.worker
    cmd = _script(tmp_path, "import time\nprint('started', flush=True)\ntime.sleep(60)\n")
    started = time.monotonic()
    calls = {"n": 0}

    def cancel_soon() -> str | None:
        calls["n"] += 1
        return "cancelled" if calls["n"] >= 2 else None

    rc, stopped = await worker._run_build_process(
        cmd, env=dict(os.environ), cwd=tmp_path, on_output=lambda _t: None,
        stop_reason=cancel_soon, timeout=30,
    )
    assert stopped == "cancelled" and rc != 0
    rc, stopped = await worker._run_build_process(
        cmd, env=dict(os.environ), cwd=tmp_path, on_output=lambda _t: None,
        stop_reason=lambda: None, timeout=0.6,
    )
    assert stopped == "build_timeout" and rc != 0
    assert time.monotonic() - started < 20


@pytest.mark.asyncio
async def test_cancelling_during_the_build_cancels_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _Env(tmp_path, monkeypatch)

    async def stopped_build(cmd: list[str], **kwargs: Any) -> tuple[int, str | None]:
        return -15, "cancelled"

    monkeypatch.setattr(env.worker, "_run_build_process", stopped_build)
    ws = _workspace(tmp_path, {".act-ci/runner.Dockerfile": DOCKERFILE})
    run_tmp = tmp_path / "run-tmp"
    run_tmp.mkdir()
    run_id = env.svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="local")).id
    with pytest.raises(_RunCancelled):
        await env.worker._runner_image_for_run(
            run_id=run_id,
            repo_row=env.svc.db.get_repo_by_id(env.repo["id"]),
            slot_state=env.worker.slots[0],
            workspace_dir=ws,
            run_tmp_dir=run_tmp,
            masker=SecretMasker([]),
            deadline=asyncio.get_running_loop().time() + 60,
            untrusted=False,
            ram_mb=None,
            cpus=None,
        )
    step = next(
        s for s in env.svc.db.list_run_steps(run_id) if s["step_id"] == "runner-image"
    )
    assert step["status"] == "cancelled"


# ---- Image cleanup keeps the image in use and deletes old hashes ----


@pytest.mark.asyncio
async def test_cleanup_keeps_the_image_in_use_and_deletes_old_hashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_image_cleanup import FakeDocker

    worker = create_app(_settings(tmp_path, docker_binary="docker")).state.worker
    docker = FakeDocker(worker, monkeypatch)
    old_id, new_id = "sha256:" + "1" * 64, "sha256:" + "2" * 64
    old_tag, new_tag = "act-ci-runner/1:" + "a" * 32, "act-ci-runner/1:" + "b" * 32
    docker.images = {old_id: ([old_tag], [])}
    await worker._record_image_use(worker.slot, {old_tag})  # a run used the old image

    # The Dockerfile changed: a new image, which every later run uses.
    docker.now += 24 * HOUR
    docker.images[new_id] = ([new_tag], [])
    deleted_after: list[float] = []
    for day in range(1, 15):
        await worker._record_image_use(worker.slot, {new_tag})
        await worker.prune_old_images(worker.slot)
        if [old_tag] in docker.deleted and not deleted_after:
            deleted_after.append(day)
            del docker.images[old_id]
        docker.now += 24 * HOUR
    # The old hash goes once no run has used it for 168 hours; the one in use stays.
    assert docker.deleted == [[old_tag]]
    assert deleted_after == [7]
    assert new_id in docker.images


# ---- Review 4: disk use and base images ----


def test_build_always_pulls_its_base_image(tmp_path: Path) -> None:
    """B5: without --pull, a FROM image re-tagged on the slot by a job with Docker access is
    baked into the build."""
    ws = _workspace(tmp_path, {".act-ci/runner.Dockerfile": DOCKERFILE})
    context = prepare_context(ws, tmp_path / "ctx")
    cmd = runner_build.build_command(
        "docker", "unix:///s", tag=runner_build.image_tag(1, context.digest), context=context
    )
    assert "--pull" in cmd


@pytest.mark.asyncio
async def test_only_the_newest_two_images_of_a_repository_stay_on_the_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B2: every change used to leave one more image on the slot for 7 days."""
    env = _Env(
        tmp_path,
        monkeypatch,
        files={".act-ci/runner.Dockerfile": DOCKERFILE, ".act-ci/n.txt": "0\n"},
    )
    docker = env.docker
    other_repo = "act-ci-runner/999:" + "a" * 32
    docker.images[other_repo] = docker.new_id()
    unrecorded = f"act-ci-runner/{env.repo['id']}:" + "b" * 32  # left by something else
    docker.images[unrecorded] = docker.new_id()
    tags = []
    await env.worker.start()
    try:
        for n in range(1, 4):
            env.sha = env.commit(".act-ci/n.txt", f"{n}\n")
            run = await env.run()
            assert run.status == "passed"
            tags.append(env.act_images()[-1])
    finally:
        await env.worker.stop()
    assert len(docker.builds) == 3
    prefix = f"act-ci-runner/{env.repo['id']}:"
    assert sorted(t for t in docker.images if t.startswith(prefix)) == sorted(tags[1:])
    assert other_repo in docker.images  # other repositories' images aren't touched
    assert unrecorded in docker.removed and tags[0] in docker.removed
    records = runner_build.load_recorded_images(env.worker.slot.runner_images_path)
    assert tags[0] not in records and set(tags[1:]) <= set(records)
    assert "Deleted 1 older image(s)" in env.build_step(run.id).log


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fallback", "fail"])
async def test_an_image_over_the_size_limit_is_deleted_and_not_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    env = _Env(tmp_path, monkeypatch, mode=mode, runner_build_max_mb=50)  # images are 100 MB
    await env.worker.start()
    try:
        run = await env.run()
    finally:
        await env.worker.stop()
    tag = env.docker.builds[0]["cmd"][env.docker.builds[0]["cmd"].index("--tag") + 1]
    assert tag not in env.docker.images and tag in env.docker.removed
    assert runner_build.recorded_image_id(env.worker.slot.runner_images_path, tag) is None
    step = env.build_step(run.id)
    assert step.status == "failed"
    assert "more than the limit of 50 MB (ACT_CI_RUNNER_BUILD_MAX_MB)" in step.log
    if mode == "fallback":
        assert run.status == "passed" and env.act_images() == [DEFAULT_IMAGE]
    else:
        assert run.status == "failed" and env.act_images() == []


def test_runner_build_size_limit_setting(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from act_ci.config import load_settings

    monkeypatch.setenv("ACT_CI_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ACT_CI_RUNNER_BUILD_MAX_MB", raising=False)
    assert load_settings().runner_build_max_mb == 8192
    monkeypatch.setenv("ACT_CI_RUNNER_BUILD_MAX_MB", "2048")
    assert load_settings().runner_build_max_mb == 2048
