"""Decides which of a slot's Docker images have gone unused long enough to delete.

Docker's own ``until`` filter uses an image's build date, so it deletes an older image even if
it was only just downloaded. This uses the last time a run used the image on the slot instead,
or, for an image no run has used yet, the time Act-CI first saw it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx

from act_ci.metrics import build_docker_http_client

logger = logging.getLogger("act_ci.image_cleanup")

DEFAULT_MAX_AGE_SECONDS = 168 * 3600.0

_DURATION_RE = re.compile(r"(?:\d+(?:\.\d+)?(?:h|ms|m|s))+")
_DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)(h|ms|m|s)")
_UNIT_SECONDS = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}

# One image per line, for ``docker image inspect --format``.
IMAGE_INSPECT_FORMAT = "{{.Id}}\t{{json .RepoTags}}\t{{json .RepoDigests}}"


@dataclass(frozen=True)
class Image:
    id: str
    tags: tuple[str, ...] = ()
    digests: tuple[str, ...] = ()

    @property
    def refs(self) -> tuple[str, ...]:
        """What to pass to ``docker image rm``, without ``--force``, to delete the image.

        An image with several names can't be deleted by ID without ``--force``. Removing a
        repository's last tag also removes its digests.
        """
        tagged = {tag.rpartition(":")[0] for tag in self.tags}
        untagged_digests = tuple(
            digest for digest in self.digests if digest.partition("@")[0] not in tagged
        )
        return self.tags + untagged_digests or (self.id,)


def parse_max_age(value: str) -> float:
    """Parse a duration such as ``168h`` or ``1h30m``, as used by ``ACT_CI_PRUNE_UNTIL``."""
    cleaned = value.strip()
    if not _DURATION_RE.fullmatch(cleaned):
        logger.warning(
            "ACT_CI_PRUNE_UNTIL=%r is not a duration such as 168h; keeping images for 168h",
            value,
        )
        return DEFAULT_MAX_AGE_SECONDS
    return sum(
        float(number) * _UNIT_SECONDS[unit]
        for number, unit in _DURATION_PART_RE.findall(cleaned)
    )


def parse_images(output: str) -> list[Image]:
    """Parse ``docker image inspect`` output, skipping any warnings mixed in with it."""
    images: dict[str, Image] = {}
    for line in output.splitlines():
        parts = line.split("\t")
        if len(parts) != 3 or not parts[0].startswith("sha256:"):
            continue
        try:
            tags, digests = (tuple(json.loads(part) or ()) for part in parts[1:])
        except (TypeError, ValueError):
            continue
        images[parts[0]] = Image(parts[0], tags, digests)
    return list(images.values())


def load_last_used(path: Path, legacy_path: Path | None = None) -> dict[str, float]:
    """Load the saved times. If they can't be read, every image counts as new.

    Before ACT-28 only the first-seen times were saved, in ``legacy_path``. If there is no
    last-used file yet, those times are the starting last-used times.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {str(image_id): float(seen) for image_id, seen in data.items()}
    except FileNotFoundError:
        if legacy_path is not None and legacy_path.exists():
            return load_last_used(legacy_path)
        return {}
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        logger.warning("Could not read %s; treating all images as new: %s", path, exc)
        return {}


def save_last_used(
    path: Path, last_used: dict[str, float], *, legacy_path: Path | None = None
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(json.dumps(last_used, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)
    if legacy_path is not None:
        try:
            legacy_path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Could not remove the old file %s: %s", legacy_path, exc)


def update_last_used(
    last_used: dict[str, float],
    image_ids: set[str],
    *,
    now: float,
    used: set[str] | frozenset[str] = frozenset(),
) -> dict[str, float]:
    """Add new images, forget deleted ones, note the ones used now, and fix future times."""
    return {
        image_id: now if image_id in used else min(last_used.get(image_id, now), now)
        for image_id in image_ids
    }


def expired_images(
    images: list[Image],
    last_used: dict[str, float],
    in_use: set[str],
    *,
    now: float,
    max_age: float,
) -> list[Image]:
    return [
        image
        for image in images
        if image.id not in in_use and now - last_used.get(image.id, now) >= max_age
    ]


# An image reference as Docker accepts it. Anything else is ignored, so it can't become a flag.
_IMAGE_REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@+-]{0,511}")
MAX_WATCHED_IMAGES = 200


def image_ref_from_event(line: str) -> str | None:
    """Return the image of a container ``create`` event from Docker's event stream."""
    try:
        event = json.loads(line)
    except ValueError:
        return None
    if not isinstance(event, dict):
        return None
    if (event.get("Type") or event.get("type")) != "container":
        return None
    if (event.get("Action") or event.get("status")) != "create":
        return None
    actor = event.get("Actor")
    attributes = actor.get("Attributes") if isinstance(actor, dict) else None
    ref = attributes.get("image") if isinstance(attributes, dict) else None
    ref = ref or event.get("from")
    if isinstance(ref, str) and _IMAGE_REF_RE.fullmatch(ref):
        return ref
    return None


class ImageUseWatcher:
    """Notes the image of every container created on a slot's Docker while a run goes on.

    act removes its containers as soon as each job or step ends, so they're gone by the time
    the run finishes. Docker's event stream reports every one, even a container that only
    lived for a moment.
    """

    def __init__(
        self,
        docker_host: str,
        *,
        since: float,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self.docker_host = docker_host
        self.since = since
        self.refs: set[str] = set()
        self._client_factory = client_factory

    def _make_client(self) -> httpx.AsyncClient:
        if self._client_factory is not None:
            return self._client_factory()
        return build_docker_http_client(self.docker_host, timeout=5.0)

    async def watch(self) -> None:
        """Collect image references until cancelled. Errors only stop the watching."""
        params = {
            # Docker replays recent events from this time, so none are missed while connecting.
            "since": str(int(self.since) - 1),
            "filters": json.dumps({"type": ["container"], "event": ["create"]}),
        }
        try:
            async with self._make_client() as client:
                async with client.stream(
                    "GET", "/events", params=params, timeout=httpx.Timeout(5.0, read=None)
                ) as response:
                    if response.status_code != 200:
                        logger.warning(
                            "Docker on %s refused the event stream (HTTP %s); images used by "
                            "this run won't be noted",
                            self.docker_host,
                            response.status_code,
                        )
                        return
                    async for line in response.aiter_lines():
                        ref = image_ref_from_event(line)
                        if ref and (ref in self.refs or len(self.refs) < MAX_WATCHED_IMAGES):
                            self.refs.add(ref)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Could not watch Docker events on %s; images used by this run may not be "
                "noted: %s",
                self.docker_host,
                exc,
            )
