"""Image cleanup goes by when Act-CI first saw an image, not when the image was built."""

from __future__ import annotations

import json
from typing import Any

import pytest

from act_ci import runner as runner_module
from act_ci.app import create_app
from act_ci.config import Settings
from act_ci.image_cleanup import (
    DEFAULT_MAX_AGE_SECONDS,
    Image,
    load_first_seen,
    parse_images,
    parse_max_age,
)
from act_ci.runner import RunnerWorker, Slot

HOUR = 3600.0
A, B = "sha256:" + "a" * 64, "sha256:" + "b" * 64


class FakeDocker:
    """Answers the Docker commands that cleanup runs, and records what it deletes."""

    def __init__(self, worker: RunnerWorker, monkeypatch: pytest.MonkeyPatch) -> None:
        self.images: dict[str, tuple[list[str], list[str]]] = {}
        self.in_use: dict[str, str] = {}
        self.fail: str | None = None
        self.warning = ""
        self.calls: list[list[str]] = []
        self.now = 1_000_000.0
        monkeypatch.setattr(runner_module.shutil, "which", lambda _name: "/usr/bin/docker")
        monkeypatch.setattr(runner_module.time, "time", lambda: self.now)
        monkeypatch.setattr(worker, "_run_short_cmd", self.run)

    @property
    def deleted(self) -> list[list[str]]:
        return [cmd[2:] for cmd in self.calls if cmd[:2] == ["image", "rm"]]

    async def run(self, cmd: list[str], *, timeout: float = 15.0) -> tuple[int, str]:
        rc, out = await self._run(cmd)
        return rc, self.warning + out  # Act-CI reads warnings and output together

    async def _run(self, cmd: list[str]) -> tuple[int, str]:
        assert cmd[1] == "-H"
        args = cmd[3:]
        self.calls.append(args)
        if self.fail and " ".join(args).startswith(self.fail):
            return 1, "Cannot connect to the Docker daemon\n"
        if args[:2] == ["image", "ls"]:
            # A shared image is listed once for each of its names.
            rows = [i for i, (tags, _) in self.images.items() for _ in (tags or [None])]
            return 0, "".join(f"{row}\n" for row in rows)
        if args[:2] == ["image", "inspect"]:
            return 0, "".join(
                f"{i}\t{json.dumps(self.images[i][0])}\t{json.dumps(self.images[i][1])}\n"
                for i in args[4:]
            )
        if args[:2] == ["ps", "-aq"]:
            return 0, "".join(f"{container}\n" for container in self.in_use)
        if args[:2] == ["container", "inspect"]:
            if any(c not in self.in_use for c in args[4:]):
                return 1, "Error: No such container\n"
            return 0, "".join(f"{self.in_use[c]}\n" for c in args[4:])
        return 0, ""


@pytest.fixture
def worker(test_settings: Settings) -> RunnerWorker:
    return create_app(test_settings).state.worker


@pytest.fixture
def docker(worker: RunnerWorker, monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    return FakeDocker(worker, monkeypatch)


async def test_images_are_kept_for_the_full_time_then_deleted(
    worker: RunnerWorker, docker: FakeDocker
) -> None:
    docker.images = {A: (["old:1"], [])}
    await worker.prune_old_images()
    docker.now += 100 * HOUR
    docker.images[B] = (["new:1"], [])
    await worker.prune_old_images()
    docker.now += 68 * HOUR - 1
    assert (await worker.prune_old_images())[0] == 0
    assert docker.deleted == []

    docker.now += 1  # 168 hours since the first image was first seen
    await worker.prune_old_images()
    assert docker.deleted == [["old:1"]]


async def test_first_seen_times_survive_a_restart_and_are_separate_for_each_slot(
    worker: RunnerWorker,
    docker: FakeDocker,
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docker.images = {A: (["app:1"], [])}
    await worker.prune_old_images()
    paths = [
        Slot("s", "unix:///x", *test_settings.slot_dirs(i)).images_first_seen_path for i in (0, 1)
    ]
    assert paths[0] != paths[1]
    assert load_first_seen(paths[0]) == {A: docker.now}
    assert not paths[1].exists()

    restarted = create_app(test_settings).state.worker
    later = FakeDocker(restarted, monkeypatch)
    later.images, later.now = docker.images, docker.now + 168 * HOUR
    await restarted.prune_old_images()
    assert later.deleted == [["app:1"]]


async def test_an_image_downloaded_again_after_being_deleted_counts_as_new(
    worker: RunnerWorker, docker: FakeDocker
) -> None:
    docker.images = {A: (["app:1"], [])}
    await worker.prune_old_images()
    docker.images = {}
    docker.now += 10 * HOUR
    await worker.prune_old_images()
    docker.images = {A: (["app:1"], [])}
    docker.now += 160 * HOUR
    await worker.prune_old_images()
    assert docker.deleted == []


async def test_images_in_use_are_kept(worker: RunnerWorker, docker: FakeDocker) -> None:
    docker.images = {A: (["used:1"], []), B: (["unused:1"], [])}
    docker.in_use = {"c" * 64: A}
    await worker.prune_old_images()
    docker.now += 200 * HOUR
    await worker.prune_old_images()
    assert docker.deleted == [["unused:1"]]


@pytest.mark.parametrize("command", ["image ls", "image inspect", "ps", "container inspect"])
async def test_nothing_is_deleted_or_forgotten_if_docker_fails(
    worker: RunnerWorker, docker: FakeDocker, command: str
) -> None:
    docker.images = {A: (["app:1"], [])}
    docker.in_use = {"c" * 64: B}
    await worker.prune_old_images()
    saved = load_first_seen(worker.slot.images_first_seen_path)
    docker.now += 200 * HOUR
    docker.fail = command
    assert (await worker.prune_old_images())[0] == 1
    assert docker.deleted == []
    assert load_first_seen(worker.slot.images_first_seen_path) == saved
    assert docker.calls[-1][:2] == ["builder", "prune"]  # still runs


@pytest.mark.parametrize("content", ["not json", "[]", '{"x": "y"}', '{"x": null}'])
async def test_unreadable_or_future_times_never_delete_an_image_early(
    worker: RunnerWorker, docker: FakeDocker, content: str
) -> None:
    path = worker.slot.images_first_seen_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    docker.images = {A: (["app:1"], [])}
    assert (await worker.prune_old_images())[0] == 0
    assert docker.deleted == []
    assert load_first_seen(path) == {A: docker.now}

    # If the clock was ahead and has been corrected, the age starts again from now.
    docker.now -= 500 * HOUR
    await worker.prune_old_images()
    assert load_first_seen(path) == {A: docker.now}


async def test_one_failed_delete_does_not_stop_the_others(
    worker: RunnerWorker, docker: FakeDocker
) -> None:
    docker.images = {A: (["a:1"], []), B: (["b:1"], [])}
    await worker.prune_old_images()
    docker.now += 200 * HOUR
    docker.fail = "image rm a:1"
    assert (await worker.prune_old_images())[0] == 1
    assert sorted(docker.deleted) == [["a:1"], ["b:1"]]
    assert all("--force" not in call and "-f" not in call for call in docker.deleted)


@pytest.mark.parametrize(
    ("tags", "digests", "refs"),
    [
        (["app:1"], ["app@sha256:1"], ("app:1",)),
        (["app:1", "host:5000/x:2"], ["host:5000/x@sha256:1"], ("app:1", "host:5000/x:2")),
        (["app:1"], ["other@sha256:1"], ("app:1", "other@sha256:1")),
        ([], ["app@sha256:1"], ("app@sha256:1",)),
        ([], [], (A,)),
    ],
)
def test_every_name_of_an_image_is_removed(
    tags: list[str], digests: list[str], refs: tuple[str, ...]
) -> None:
    assert Image(A, tuple(tags), tuple(digests)).refs == refs


def test_inspect_output_ignores_other_lines() -> None:
    output = f'WARNING: something\n{A}\t["a:1"]\tnull\n{B}\tnot json\t[]\nsha256:short\n'
    assert parse_images(output) == [Image(A, ("a:1",), ())]


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        ("168h", 168 * HOUR),
        (" 1h30m ", 1.5 * HOUR),
        ("1.5h", 1.5 * HOUR),
        ("90s", 90.0),
        ("500ms", 0.5),
        # Docker also accepts dates, but an age needs a duration.
        ("2026-12-01", DEFAULT_MAX_AGE_SECONDS),
        ("7d", DEFAULT_MAX_AGE_SECONDS),
        ("", DEFAULT_MAX_AGE_SECONDS),
        ("-1h", DEFAULT_MAX_AGE_SECONDS),
    ],
)
def test_max_age_values(value: str, seconds: Any) -> None:
    assert parse_max_age(value) == pytest.approx(seconds)


async def test_docker_warnings_do_not_stop_cleanup(
    worker: RunnerWorker, docker: FakeDocker
) -> None:
    docker.warning = "WARNING: Error loading config file: /root/.docker/config.json\n"
    docker.images = {A: (["used:1"], []), B: (["unused:1"], [])}
    docker.in_use = {"c" * 64: A}
    await worker.prune_old_images()
    assert set(load_first_seen(worker.slot.images_first_seen_path)) == {A, B}
    docker.now += 200 * HOUR
    assert (await worker.prune_old_images())[0] == 0
    assert docker.deleted == [["unused:1"]]


async def test_nothing_is_deleted_if_some_images_in_use_are_unknown(
    worker: RunnerWorker, docker: FakeDocker
) -> None:
    docker.images = {A: (["app:1"], [])}
    docker.in_use = {"c" * 64: A, "d" * 64: "not an image ID"}
    await worker.prune_old_images()
    docker.now += 200 * HOUR
    assert (await worker.prune_old_images())[0] == 1
    assert docker.deleted == []
