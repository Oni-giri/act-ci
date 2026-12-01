#!/usr/bin/env python3
"""CI release-safety checks and Umbrel manifest patching for Level 4.

Subcommands:
  check-version        Verify pyproject.toml and src/act_ci/__init__.py agree,
                       and (when --tag is passed) match the release tag vX.Y.Z.
  check-not-published  Refuse to publish if the target version tag already exists
                       in GHCR or as a GitHub Release. Fails closed on errors.
  patch-umbrel-package Rewrite services.web.image (and optionally umbrel-app.yml
                       version) in a checked-out Umbrel package directory while
                       preserving comments and formatting.
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Callable, Sequence

SEMVER_TAG_RE = re.compile(r"^v(\d+\.\d+\.\d+)$")
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")

CmdRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


def _default_runner(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True)


def read_pyproject_version(pyproject_path: Path) -> str:
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    version = data.get("project", {}).get("version")
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f"Missing [project].version in {pyproject_path}")
    return version.strip()


def read_init_version(init_path: Path) -> str:
    tree = ast.parse(init_path.read_text(encoding="utf-8"), filename=str(init_path))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "__version__":
                    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                        return node.value.value.strip()
    raise ValueError(f"Missing string __version__ assignment in {init_path}")


def check_version(
    repo_root: Path,
    *,
    tag: str | None = None,
) -> str:
    py_ver = read_pyproject_version(repo_root / "pyproject.toml")
    init_ver = read_init_version(repo_root / "src" / "act_ci" / "__init__.py")

    if not SEMVER_RE.match(py_ver):
        raise ValueError(f"pyproject.toml version '{py_ver}' must be X.Y.Z semver")
    if py_ver != init_ver:
        raise ValueError(
            f"Version mismatch: pyproject.toml has '{py_ver}', "
            f"but src/act_ci/__init__.py has '{init_ver}'"
        )

    if tag is not None:
        m = SEMVER_TAG_RE.match(tag)
        if not m:
            raise ValueError(
                f"Release tag '{tag}' must match vX.Y.Z (for example v0.1.7)"
            )
        tag_ver = m.group(1)
        if tag_ver != py_ver:
            raise ValueError(
                f"Tag '{tag}' does not match package version '{py_ver}' "
                f"(bump pyproject.toml and src/act_ci/__init__.py before tagging)"
            )

    return py_ver


def _is_registry_not_found(output: str) -> bool:
    lower = output.lower()
    return (
        "not found" in lower
        or "manifest unknown" in lower
        or "name unknown" in lower
        or "no such manifest" in lower
    )


def _is_gh_release_not_found(output: str) -> bool:
    lower = output.lower()
    return "404" in lower or "not found" in lower or "release not found" in lower


def check_not_published(
    *,
    image: str,
    version: str,
    repo: str | None = None,
    runner: CmdRunner = _default_runner,
) -> None:
    if not SEMVER_RE.match(version):
        raise ValueError(f"Version '{version}' must be X.Y.Z semver")

    image_tag = f"{image}:{version}"
    inspect_res = runner(["docker", "buildx", "imagetools", "inspect", image_tag])
    if inspect_res.returncode == 0:
        raise RuntimeError(
            f"Refusing to publish: {image_tag} already exists in the container registry. "
            f"Bump the version and push a new tag instead of reusing v{version}."
        )
    combined = f"{inspect_res.stdout}\n{inspect_res.stderr}".strip()
    if not _is_registry_not_found(combined):
        raise RuntimeError(
            f"Failed to verify whether {image_tag} already exists "
            f"(exit {inspect_res.returncode}): {combined}"
        )

    if repo:
        tag = f"v{version}"
        rel_res = runner(["gh", "api", f"repos/{repo}/releases/tags/{tag}"])
        if rel_res.returncode == 0:
            raise RuntimeError(
                f"Refusing to publish: GitHub Release '{tag}' already exists in {repo}. "
                f"Bump the version and push a new tag instead of reusing {tag}."
            )
        rel_combined = f"{rel_res.stdout}\n{rel_res.stderr}".strip()
        if not _is_gh_release_not_found(rel_combined):
            raise RuntimeError(
                f"Failed to verify whether GitHub Release '{tag}' exists in {repo} "
                f"(exit {rel_res.returncode}): {rel_combined}"
            )


def _replace_web_image_in_compose(raw_compose: str, image_ref: str) -> str:
    """Replace `image:` inside the `services.web` block while preserving formatting."""
    lines = raw_compose.splitlines(keepends=True)
    in_services = False
    in_web = False
    web_indent: int | None = None
    replaced = False

    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        indent = len(line) - len(line.lstrip(" "))

        if not stripped or stripped.startswith("#"):
            out.append(line)
            continue

        if indent == 0:
            in_services = stripped == "services:"
            in_web = False
            web_indent = None
            out.append(line)
            continue

        if in_services:
            if not in_web and stripped == "web:":
                in_web = True
                web_indent = indent
                out.append(line)
                continue
            if in_web and web_indent is not None:
                if indent <= web_indent:
                    in_web = False
                    web_indent = None
                elif not replaced and re.match(r"^image\s*:", stripped):
                    newline = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
                    out.append(f"{' ' * indent}image: {image_ref}{newline}")
                    replaced = True
                    continue

        out.append(line)

    if not replaced:
        raise ValueError("Could not find services.web.image in docker-compose.yml")
    return "".join(out)


def _replace_manifest_version(raw_manifest: str, version: str) -> str:
    """Replace top-level `version:` in umbrel-app.yml, preserving double quotes."""
    pattern = re.compile(r'^(version:\s*)(?:"[^"]*"|\'[^\']*\'|[^\s#]+)(.*)$', re.MULTILINE)
    updated, count = pattern.subn(rf'\1"{version}"\2', raw_manifest, count=1)
    if count != 1:
        raise ValueError("Could not find top-level version field in umbrel-app.yml")
    return updated


def patch_umbrel_package(
    package_dir: Path,
    *,
    image_ref: str,
    version: str | None = None,
) -> None:
    compose_path = package_dir / "docker-compose.yml"
    if not compose_path.is_file():
        raise FileNotFoundError(f"Missing {compose_path}")

    new_compose = _replace_web_image_in_compose(
        compose_path.read_text(encoding="utf-8"), image_ref
    )
    compose_path.write_text(new_compose, encoding="utf-8")

    # Validate parsed YAML when PyYAML is available (installed on CI runners).
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        yaml = None

    if yaml is not None:
        doc = yaml.safe_load(new_compose)
        actual_img = doc["services"]["web"]["image"]
        if actual_img != image_ref:
            raise AssertionError(
                f"Patched docker-compose.yml web image mismatch: expected {image_ref!r}, got {actual_img!r}"
            )

    if version is not None:
        if not SEMVER_RE.match(version):
            raise ValueError(f"Version '{version}' must be X.Y.Z semver")
        manifest_path = package_dir / "umbrel-app.yml"
        if not manifest_path.is_file():
            raise FileNotFoundError(f"Missing {manifest_path}")
        new_manifest = _replace_manifest_version(
            manifest_path.read_text(encoding="utf-8"), version
        )
        manifest_path.write_text(new_manifest, encoding="utf-8")
        if yaml is not None:
            manifest_doc = yaml.safe_load(new_manifest)
            actual_ver = str(manifest_doc["version"])
            if actual_ver != version:
                raise AssertionError(
                    f"Patched umbrel-app.yml version mismatch: expected {version!r}, got {actual_ver!r}"
                )


def _write_github_output(path: Path, key: str, value: str) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(f"{key}={value}\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Act-CI release guard and Level 4 helpers")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ver = sub.add_parser("check-version", help="Validate package version and optional release tag")
    p_ver.add_argument("--repo-root", type=Path, default=Path("."), help="Repository root")
    p_ver.add_argument("--tag", default=None, help="Git release tag (e.g. v0.1.7)")
    p_ver.add_argument(
        "--github-output",
        type=Path,
        default=None,
        help="Optional GITHUB_OUTPUT file to append version=<X.Y.Z>",
    )

    p_pub = sub.add_parser(
        "check-not-published",
        help="Fail if version tag already exists in GHCR or GitHub Releases",
    )
    p_pub.add_argument("--image", required=True, help="Container image repository (e.g. ghcr.io/oni-giri/act-ci)")
    p_pub.add_argument("--version", required=True, help="Semver version (e.g. 0.1.7)")
    p_pub.add_argument("--repo", default=None, help="GitHub owner/repo to check for existing Release")

    p_patch = sub.add_parser(
        "patch-umbrel-package",
        help="Patch checked-out Umbrel package to pin the newly built image",
    )
    p_patch.add_argument("--package-dir", type=Path, required=True, help="Path to yakitori-act-ci package dir")
    p_patch.add_argument("--image", required=True, help="Full image reference (e.g. repo:tag@sha256:...)")
    p_patch.add_argument("--version", default=None, help="Optional semver version for umbrel-app.yml")

    args = parser.parse_args(argv)

    try:
        if args.command == "check-version":
            version = check_version(args.repo_root, tag=args.tag)
            print(f"Verified package version: {version}")
            gh_out = args.github_output or (
                Path(os.environ["GITHUB_OUTPUT"]) if os.environ.get("GITHUB_OUTPUT") else None
            )
            if gh_out is not None:
                _write_github_output(gh_out, "version", version)
            return 0

        if args.command == "check-not-published":
            check_not_published(image=args.image, version=args.version, repo=args.repo)
            print(f"Confirmed {args.image}:{args.version} is not yet published.")
            return 0

        if args.command == "patch-umbrel-package":
            patch_umbrel_package(args.package_dir, image_ref=args.image, version=args.version)
            print(f"Patched {args.package_dir} to image={args.image}" + (f", version={args.version}" if args.version else ""))
            return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
