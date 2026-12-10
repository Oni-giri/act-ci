#!/usr/bin/env python3
"""Install or update Act-CI's copy of the Omakase design system from one Omakase commit.

    python3 scripts/update_omakase.py https://github.com/Oni-giri/omakase-design --ref v0.3.0
    python3 scripts/update_omakase.py ../omakase-design --ref v0.3.0

SOURCE is a git URL or a local omakase-design checkout. Files are read from the git objects of
--ref (a tag, branch or commit; default HEAD for a checkout), never from a working tree, so the
copy is byte-identical to that commit. It replaces two folders completely:

- src/act_ci/static/omakase/: the CSS, fonts and their licences, icons, tokens, docs, the HTML
  example, the style check, AGENTS.md and CHANGELOG.md. The Jinja pages load
  /ui-assets/omakase/css/omakase.css, which loads ../fonts/.
- frontend/src/omakase/: Omakase's react/ folder, for the React admin UI.

Each folder gets a VERSION file, the same in both: "<version> (<repo url>@<commit>, <ref>)".
Files from an older copy that aren't in the new one are removed. Running it twice with the same
commit changes nothing. Never edit the copied files; put Act-CI's adjustments in its own CSS.

Left out to keep the repo and the wheel small: docs/screenshots (2 MB; see them in the Omakase
repo at the commit in VERSION), the Tailwind token files, the build and test scripts, logos and
the other examples.

After updating, apply the "Upgrade steps" of every newer CHANGELOG.md entry, and bump the
?v= version where the templates link omakase.css.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

REPO_ROOT = Path(__file__).resolve().parents[1]
STATIC_TARGET = Path("src/act_ci/static/omakase")
REACT_TARGET = Path("frontend/src/omakase")
DEFAULT_REPO_URL = "https://github.com/Oni-giri/omakase-design"

# Patterns are matched against paths in the Omakase repo; "*" never crosses "/".
STATIC_FILES = (
    "AGENTS.md",
    "CHANGELOG.md",
    "css/omakase.css",
    "fonts/*",
    "icons/*",
    "tokens/tokens.json",
    "tokens/tokens.css",
    "docs/*.md",
    "examples/app.html",
    "scripts/check.mjs",
)
REACT_PREFIX = "react/"
REACT_FILES = ("react/**",)


class UpdateError(Exception):
    pass


def _git(*args: str, cwd: Path | None = None, binary: bool = False) -> str | bytes:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=False)
    if proc.returncode != 0:
        msg = proc.stderr.decode("utf-8", "replace").strip()
        raise UpdateError(f"git {' '.join(args)} failed: {msg}")
    return proc.stdout if binary else proc.stdout.decode("utf-8").strip()


def _matches(path: str, pattern: str) -> bool:
    if pattern.endswith("/**"):
        return path.startswith(pattern[:-2])
    parts, pats = PurePosixPath(path).parts, PurePosixPath(pattern).parts
    return len(parts) == len(pats) and all(fnmatch.fnmatchcase(a, b) for a, b in zip(parts, pats))


def _select(paths: list[str], patterns: tuple[str, ...]) -> list[str]:
    chosen: list[str] = []
    for pattern in patterns:
        hits = [p for p in paths if _matches(p, pattern)]
        if not hits:
            raise UpdateError(f"nothing in Omakase matches {pattern!r}; update the lists in this script")
        chosen.extend(h for h in hits if h not in chosen)
    return sorted(chosen)


def _is_url(source: str) -> bool:
    return bool(re.match(r"^[a-z][a-z0-9+.-]*://", source)) or source.startswith("git@")


def _clean_url(url: str) -> str:
    url = url.strip()
    if url.startswith("git@github.com:"):
        url = "https://github.com/" + url[len("git@github.com:") :]
    return url[:-4] if url.endswith(".git") else url


def _read_tree(repo: Path, commit: str) -> dict[str, tuple[str, str]]:
    """path -> (mode, blob id) for every file at ``commit``."""
    out = _git("ls-tree", "-r", "-z", "--full-tree", commit, cwd=repo, binary=True)
    tree: dict[str, tuple[str, str]] = {}
    for entry in out.split(b"\0"):
        if not entry:
            continue
        meta, path = entry.split(b"\t", 1)
        mode, kind, oid = meta.decode().split()
        if kind == "blob":
            tree[path.decode("utf-8")] = (mode, oid)
    return tree


def _blob(repo: Path, oid: str) -> bytes:
    return _git("cat-file", "blob", oid, cwd=repo, binary=True)  # type: ignore[return-value]


def _write_folder(dest: Path, files: dict[str, bytes], modes: dict[str, str]) -> None:
    """Replace ``dest`` with exactly ``files``: built next to it, then swapped in."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{dest.name}-new-", dir=dest.parent))
    try:
        for rel, data in sorted(files.items()):
            target = staging / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            os.chmod(target, 0o755 if modes.get(rel) == "100755" else 0o644)
        os.chmod(staging, 0o755)
        if dest.exists():
            shutil.rmtree(dest)
        staging.rename(dest)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def install(repo: Path, ref: str, repo_url: str, root: Path) -> str:
    """Copy Omakase at ``ref`` from the git repo ``repo`` into ``root``. Returns the VERSION line."""
    commit = _git("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=repo)
    tree = _read_tree(repo, commit)
    for path, (mode, _) in tree.items():
        if mode == "120000" and (path.startswith(REACT_PREFIX) or any(_matches(path, p) for p in STATIC_FILES)):
            raise UpdateError(f"{path} is a symlink; refusing to copy it")
    if "package.json" not in tree:
        raise UpdateError(f"{ref} has no package.json: is {repo} an Omakase repo?")
    version = json.loads(_blob(repo, tree["package.json"][1]))["version"]
    tag = re.fullmatch(r"v(\d+\.\d+\.\d+.*)", ref)
    if tag and tag.group(1) != version:
        raise UpdateError(f"tag {ref} but package.json says version {version}")

    paths = sorted(tree)
    version_line = f"{version} ({repo_url}@{commit}, {ref})\n"

    static = {p: _blob(repo, tree[p][1]) for p in _select(paths, STATIC_FILES)}
    static["VERSION"] = version_line.encode()
    react = {p[len(REACT_PREFIX) :]: _blob(repo, tree[p][1]) for p in _select(paths, REACT_FILES)}
    react["VERSION"] = version_line.encode()

    _write_folder(root / STATIC_TARGET, static, {p: tree[p][0] for p in static if p in tree})
    _write_folder(
        root / REACT_TARGET,
        react,
        {p[len(REACT_PREFIX) :]: tree[p][0] for p in tree if p.startswith(REACT_PREFIX)},
    )
    return version_line.strip()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("source", help="git URL or local path of an omakase-design repository")
    p.add_argument("--ref", help="tag, branch or commit to install (required for a URL; default HEAD for a path)")
    p.add_argument("--repo-url", help="URL written to VERSION (default: the URL, or the checkout's origin)")
    p.add_argument("--root", type=Path, default=REPO_ROOT, help=argparse.SUPPRESS)
    args = p.parse_args(argv)

    old = ""
    version_file = args.root / STATIC_TARGET / "VERSION"
    if version_file.is_file():
        old = version_file.read_text(encoding="utf-8").split(" ", 1)[0]

    try:
        if _is_url(args.source):
            if not args.ref:
                p.error("--ref is required with a URL")
            with tempfile.TemporaryDirectory(prefix="omakase-") as td:
                clone = Path(td) / "omakase"
                _git("clone", "--quiet", "--no-checkout", "--depth", "1", "--branch", args.ref,
                     args.source, str(clone))
                line = install(clone, args.ref, _clean_url(args.repo_url or args.source), args.root)
        else:
            repo = Path(args.source).resolve()
            if not repo.is_dir():
                p.error(f"{args.source} is not a folder")
            url = args.repo_url
            if not url:
                try:
                    url = str(_git("remote", "get-url", "origin", cwd=repo))
                except UpdateError:
                    url = DEFAULT_REPO_URL
            line = install(repo, args.ref or "HEAD", _clean_url(url), args.root)
    except UpdateError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    new = line.split(" ", 1)[0]
    print(f"Installed Omakase {line}")
    print(f"  {STATIC_TARGET}/ and {REACT_TARGET}/")
    if old and old != new:
        print(f"Updated from {old}: apply the Upgrade steps in {STATIC_TARGET}/CHANGELOG.md for every "
              f"version after {old}, oldest first, and bump ?v= where the templates link omakase.css.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
