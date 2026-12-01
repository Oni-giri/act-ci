"""Decides which of a slot's Docker images are old enough to delete.

Docker's own ``until`` filter uses an image's build date, so it deletes an older image even if
it was only just downloaded. This uses the time Act-CI first saw the image on the slot instead.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path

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


def load_first_seen(path: Path) -> dict[str, float]:
    """Load the saved times. If they can't be read, every image counts as new."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {str(image_id): float(seen) for image_id, seen in data.items()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        logger.warning("Could not read %s; treating all images as new: %s", path, exc)
        return {}


def save_first_seen(path: Path, first_seen: dict[str, float]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(json.dumps(first_seen, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def update_first_seen(
    first_seen: dict[str, float], image_ids: set[str], *, now: float
) -> dict[str, float]:
    """Add new images, forget deleted ones, and fix times that are in the future."""
    return {image_id: min(first_seen.get(image_id, now), now) for image_id in image_ids}


def expired_images(
    images: list[Image],
    first_seen: dict[str, float],
    in_use: set[str],
    *,
    now: float,
    max_age: float,
) -> list[Image]:
    return [
        image
        for image in images
        if image.id not in in_use and now - first_seen.get(image.id, now) >= max_age
    ]
