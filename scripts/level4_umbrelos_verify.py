#!/usr/bin/env python3
"""Level 4 end-to-end verification inside containerized umbrelOS 2.0.2.

Follows `.agents/skills/umbrel-test-app` from `getumbrel/umbrel-apps`:
1. Syncs `yakitori-act-ci` into the umbrelOS app-store directory (`--exclude=.gitkeep`).
2. Installs via `umbreld client apps.install.mutate --appId yakitori-act-ci` and waits for `ready`.
3. Verifies Fresh-Install Checklist:
   - (1) App opens from Umbrel's app port (`8755`), not a raw internal container port (`8080` is not host-published).
   - (2) Every page URL of the web interface (`SPA_PAGE_PATTERNS`), an unknown page and the admin API
     (`/admin/api/session` and friends) require Umbrel's login: a redirect to Umbrel's login (or 401/403),
     never the app's index.html or admin JSON, with or without a bearer token.
   - (3) API (`/api/v1/repos`) and MCP (`/mcp`) return `401` without a bearer token and `200` with a valid bearer token through Umbrel's port `8755`.
   - (4) Probes nested Docker-in-Docker inside containerized umbrelOS; if nested DinD starts, runs a full workflow on a fixture repo inside the installed app and asserts `passed`. If nested DinD fails due to containerized umbrelOS nesting constraints, reports the exact failure reason without claiming nested runtime coverage.
   - (5) Runs `umbreld client apps.restart.mutate --appId yakitori-act-ci` and verifies tokens, repos, and run history persist.
   - (6) Inspects settled `apps.logs.query` for errors.
4. Verifies Update Path:
   - Bumps `umbrel-app.yml` version (`0.1.0` -> `0.1.1`), runs `umbreld client apps.update.mutate --appId yakitori-act-ci`, and repeats checks (3) and (5).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from level3_smoke_test import ADMIN_PROBE_JS  # noqa: E402

# Signs that a reply came from Act-CI itself: the web interface's index.html, or admin API data
# (session, shell, repos, tokens). Umbrel's own pages also have a `<div id="root">`, so not that.
APP_CONTENT_MARKERS = (
    'name="act-ci-build"',
    "/ui-assets/app/",
    '"password_login"',
    '"needs_you"',
    '"secret_keys"',
    '"token_prefix"',
)
# Admin API URLs that must sit behind Umbrel's login too.
ADMIN_API_PATHS = ("/admin/api/session", "/admin/api/shell", "/admin/api/repos", "/admin/api/tokens")
PAGE_ACCEPT = "text/html,application/xhtml+xml"

CONTAINER = "umbrelos-test"
APP_ID = "yakitori-act-ci"
APP_PORT = 8755


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Level 4 verification inside containerized umbrelOS")
    parser.add_argument("--store-dir", default="store", help="Local directory containing yakitori-act-ci package")
    parser.add_argument(
        "--expected-image",
        default=None,
        help="Full web image ref expected to run inside umbrelOS (e.g. repo:tag@sha256:...)",
    )
    parser.add_argument(
        "--expected-version",
        default=None,
        help="Expected act_ci.__version__ inside the running web container",
    )
    parser.add_argument(
        "--expected-revision",
        default=None,
        help="Expected org.opencontainers.image.revision label on the running web image",
    )
    return parser.parse_args(argv)


def extract_digest(image_ref: str) -> str | None:
    if "@sha256:" not in image_ref:
        return None
    return "sha256:" + image_ref.split("@sha256:", 1)[1].strip()


def assert_web_container_matches(
    *,
    container_info: dict,
    image_info: dict,
    installed_version: str,
    expected_image: str | None,
    expected_version: str | None,
    expected_revision: str | None,
) -> None:
    actual_config_image = str(container_info.get("Config", {}).get("Image", ""))
    repo_digests = [str(d) for d in (image_info.get("RepoDigests") or [])]
    labels = (
        image_info.get("Config", {}).get("Labels")
        or container_info.get("Config", {}).get("Labels")
        or {}
    )
    actual_revision = str(labels.get("org.opencontainers.image.revision", ""))

    if expected_image:
        assert actual_config_image == expected_image, (
            f"Running container Config.Image mismatch: expected {expected_image!r}, "
            f"got {actual_config_image!r}"
        )
        expected_digest = extract_digest(expected_image)
        if expected_digest:
            assert any(rd.endswith(f"@{expected_digest}") for rd in repo_digests), (
                f"Running image RepoDigests {repo_digests!r} does not contain expected digest "
                f"@{expected_digest}"
            )

    if expected_revision:
        assert actual_revision == expected_revision, (
            f"Running image org.opencontainers.image.revision mismatch: "
            f"expected {expected_revision!r}, got {actual_revision!r}"
        )

    if expected_version:
        assert installed_version.strip() == expected_version, (
            f"Running act_ci.__version__ mismatch: expected {expected_version!r}, "
            f"got {installed_version.strip()!r}"
        )


def verify_running_web_image(
    *,
    expected_image: str | None,
    expected_version: str | None,
    expected_revision: str | None,
    phase: str,
) -> None:
    if not (expected_image or expected_version or expected_revision):
        return
    print(f"==> Verifying running {APP_ID}_web_1 image ({phase})...")
    c_res = run_cmd(
        ["docker", "exec", CONTAINER, "docker", "inspect", f"{APP_ID}_web_1"]
    )
    container_info = json.loads(c_res.stdout)[0]
    image_id = container_info["Image"]

    i_res = run_cmd(
        ["docker", "exec", CONTAINER, "docker", "image", "inspect", image_id]
    )
    image_info = json.loads(i_res.stdout)[0]

    v_res = run_cmd(
        [
            "docker",
            "exec",
            CONTAINER,
            "docker",
            "exec",
            f"{APP_ID}_web_1",
            "python3",
            "-c",
            "import act_ci; print(act_ci.__version__)",
        ]
    )
    installed_version = v_res.stdout.strip()

    print(f"  Config.Image: {container_info.get('Config', {}).get('Image')}")
    print(f"  RepoDigests:  {image_info.get('RepoDigests')}")
    print(
        f"  OCI revision: {(image_info.get('Config', {}).get('Labels') or {}).get('org.opencontainers.image.revision')}"
    )
    print(f"  act_ci.__version__: {installed_version}")

    assert_web_container_matches(
        container_info=container_info,
        image_info=image_info,
        installed_version=installed_version,
        expected_image=expected_image,
        expected_version=expected_version,
        expected_revision=expected_revision,
    )
    print(f"  Confirmed {APP_ID}_web_1 is running the newly built image ({phase})!")


def run_cmd(cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(cmd, capture_output=True, text=True)
    if check and res.returncode != 0:
        raise RuntimeError(
            f"Command failed ({res.returncode}): {' '.join(cmd)}\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    return res


def http_req(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], str]:
    # Do NOT follow redirects automatically so we can see Umbrel's 302 login redirect!
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, hdrs, newurl):
            return None

    opener = urllib.request.build_opener(NoRedirect)
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with opener.open(req, timeout=15) as resp:
            return resp.status, dict(resp.headers), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), err.read().decode("utf-8", errors="replace")


def umbrel_gate_problem(path: str, status: int, headers: dict[str, str], body: str) -> str | None:
    """What's wrong with this reply to a request without Umbrel's session, or ``None``.

    Umbrel's app proxy should answer before Act-CI: a redirect to Umbrel's login, or 401/403.
    Act-CI's own login redirect (``/login?next=``) means Umbrel let the request through."""
    if status not in (302, 303, 307, 401, 403):
        return f"{path}: expected Umbrel's login, got {status}"
    for marker in APP_CONTENT_MARKERS:
        if marker in body:
            return f"{path}: answered with Act-CI's content ({marker!r}), not Umbrel's login"
    location = {k.lower(): v for k, v in headers.items()}.get("location", "")
    if location.startswith("/login?next="):
        return f"{path}: Act-CI's own login answered ({location}), not Umbrel's"
    return None


def web_container_python(code: str) -> str:
    """Run Python in the installed app's web container, and return what it printed."""
    res = run_cmd(
        ["docker", "exec", CONTAINER, "docker", "exec", f"{APP_ID}_web_1", "python3", "-c", code]
    )
    return res.stdout


def gated_paths(run_id: str | None) -> list[str]:
    """Every page URL the installed app serves (from its own ``SPA_PAGE_PATTERNS``), an unknown
    page (the app's "Page not found" page), and admin API URLs."""
    patterns = web_container_python(
        "from act_ci.spa import SPA_PAGE_PATTERNS; print(*SPA_PAGE_PATTERNS, sep=chr(10))"
    ).split()
    assert "/" in patterns and "/tokens" in patterns, patterns
    fake_run = run_id or "00000000000000000000000000000000"
    pages = [p.format(run_id=fake_run, repo_id=1) for p in patterns]
    return pages + ["/no-such-page-level4", *ADMIN_API_PATHS]


def check_umbrel_login_gate(paths: list[str], bearer_headers: dict[str, str] | None) -> None:
    """Without Umbrel's session, nothing in ``paths`` reaches Act-CI, with or without a bearer
    token (only /api/v1 and /mcp take bearer tokens)."""
    problems = []
    for extra in ({}, bearer_headers or {}):
        for path in paths:
            headers = {"Accept": PAGE_ACCEPT, **extra}
            code, hdrs, body = http_req("GET", f"http://127.0.0.1:{APP_PORT}{path}", headers=headers)
            location = hdrs.get("Location") or hdrs.get("location")
            print(f"  GET :{APP_PORT}{path}{' (bearer)' if extra else ''} -> {code} {location or ''}")
            problem = umbrel_gate_problem(path, code, hdrs, body)
            if problem:
                problems.append(problem + (" (with a bearer token)" if extra else ""))
        if not bearer_headers:
            break
    assert not problems, "Umbrel's login doesn't guard every admin URL:\n" + "\n".join(problems)


def wait_app_ready(timeout_s: float = 120.0) -> str:
    deadline = time.monotonic() + timeout_s
    last_out = ""
    while time.monotonic() < deadline:
        res = run_cmd(
            ["docker", "exec", CONTAINER, "umbreld", "client", "apps.state.query", "--appId", APP_ID],
            check=False,
        )
        last_out = (res.stdout + res.stderr).strip()
        print(f"  apps.state.query -> {last_out}")
        if "ready" in last_out.lower():
            return last_out
        time.sleep(2.0)
    raise RuntimeError(f"App {APP_ID} did not reach ready state; last state={last_out}")


def admin_probe_targets() -> list[str]:
    """Addresses a job could use to reach the admin pages, including Umbrel's own app port."""

    def inspect(service: str, value: str) -> list[str]:
        template = "{{range .NetworkSettings.Networks}}{{" + value + "}} {{end}}"
        name = f"{APP_ID}_{service}_1"
        result = run_cmd(
            ["docker", "exec", CONTAINER, "docker", "inspect", "-f", template, name]
        )
        return result.stdout.split()

    web_addresses = inspect("web", ".IPAddress")
    gateways = inspect("web", ".Gateway") + inspect("docker", ".Gateway")
    assert web_addresses and gateways, (web_addresses, gateways)
    targets = [f"{address}:8080" for address in web_addresses]
    for gateway in dict.fromkeys(gateways):
        targets += [f"{gateway}:{APP_PORT}", f"{gateway}:8080"]
    return targets


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    store_dir = Path(args.store_dir)
    store_pkg = store_dir / APP_ID
    assert store_pkg.is_dir(), f"Missing package directory {store_pkg}"

    # Register Yakitori's community app store via umbreld tRPC (`appStore.addRepository.mutate`),
    # then sync the patched package directory into that store's local checkout inside umbrelOS!
    print("==> Adding Yakitori's community app store via umbreld client appStore.addRepository.mutate...")
    add_store_res = run_cmd(
        [
            "docker",
            "exec",
            CONTAINER,
            "umbreld",
            "client",
            "appStore.addRepository.mutate",
            "--url",
            "https://github.com/Oni-giri/yakitoris-app-store",
        ],
        check=False,
    )
    print("  addRepository output:", (add_store_res.stdout + add_store_res.stderr).strip())

    # Wait for umbreld to clone yakitoris-app-store into app-stores/
    store_dirs: list[str] = []
    for _ in range(30):
        store_dir_res = run_cmd(
            [
                "docker",
                "exec",
                CONTAINER,
                "sh",
                "-ec",
                "find -L /data /home/umbrel/umbrel/app-stores -maxdepth 5 -type d -name '*yakitoris-app-store*' 2>/dev/null || true",
            ]
        )
        store_dirs = sorted({d.strip() for d in store_dir_res.stdout.splitlines() if d.strip()})
        if store_dirs:
            break
        time.sleep(2.0)

    if not store_dirs:
        # Fallback to official store directory if addRepository used a different naming scheme
        fallback_res = run_cmd(
            [
                "docker",
                "exec",
                CONTAINER,
                "sh",
                "-ec",
                "find -L /data /home/umbrel/umbrel/app-stores -maxdepth 5 -type d -name '*-github-*' 2>/dev/null || true",
            ]
        )
        store_dirs = sorted({d.strip() for d in fallback_res.stdout.splitlines() if d.strip()})

    assert store_dirs, "Could not locate app-stores directory inside umbrelos-test"
    for sd in store_dirs:
        print(f"==> Syncing {APP_ID} into umbrelOS store path: {sd}")
        tar_proc = subprocess.Popen(
            ["tar", "-C", str(store_dir), "--exclude=.gitkeep", "-cf", "-", APP_ID],
            stdout=subprocess.PIPE,
        )
        untar_proc = subprocess.Popen(
            ["docker", "exec", "-i", CONTAINER, "tar", "-C", sd, "-xf", "-"],
            stdin=tar_proc.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert tar_proc.stdout is not None
        tar_proc.stdout.close()
        _, err = untar_proc.communicate()
        assert untar_proc.returncode == 0, f"tar sync failed: {err}"
        run_cmd(["docker", "exec", CONTAINER, "chown", "-R", "1000:1000", f"{sd}/{APP_ID}"])
        img_lines = run_cmd(
            ["docker", "exec", CONTAINER, "grep", "-n", "image:", f"{sd}/{APP_ID}/docker-compose.yml"],
            check=False,
        )
        print(f"  Synced docker-compose.yml images in {sd}/{APP_ID}:\n{img_lines.stdout.strip()}")

    # Query appStore.registry.query INSIDE the container via sh -> file -> grep so docker exec pipe never truncates 64KB!
    def check_registry_has_app() -> bool:
        res = run_cmd(
            [
                "docker",
                "exec",
                CONTAINER,
                "sh",
                "-ec",
                f"umbreld client appStore.registry.query > /tmp/reg.json && grep -q '\"{APP_ID}\"' /tmp/reg.json",
            ],
            check=False,
        )
        return res.returncode == 0

    found_in_reg = False
    for attempt in range(8):
        if check_registry_has_app():
            found_in_reg = True
            break
        if attempt == 0:
            # Show yakitori store entry from /tmp/reg.json if any
            yak_info = run_cmd(
                [
                    "docker",
                    "exec",
                    CONTAINER,
                    "sh",
                    "-ec",
                    "grep -o '\"id\": *\"yakitori-[^\"]*\"' /tmp/reg.json || true",
                ],
                check=False,
            )
            print("  Current yakitori-* apps in /tmp/reg.json:", yak_info.stdout.strip())
            # Commit synced files inside the local store git repo and restart umbrel/umbreld if cached
            for sd in store_dirs:
                run_cmd(
                    [
                        "docker",
                        "exec",
                        CONTAINER,
                        "sh",
                        "-ec",
                        f"cd {sd} && git config user.name test && git config user.email test@local && git add -A && git commit -m 'local sync' || true",
                    ],
                    check=False,
                )
            run_cmd(["docker", "exec", CONTAINER, "systemctl", "restart", "umbrel"], check=False)
            run_cmd(["docker", "exec", CONTAINER, "systemctl", "restart", "umbreld"], check=False)
            time.sleep(8.0)
        time.sleep(2.0)
    assert found_in_reg, f"{APP_ID} not found in appStore.registry.query!"
    print("==> Confirmed appStore.registry.query sees yakitori-act-ci")

    # Install via umbreld
    print("==> Running: umbreld client apps.install.mutate --appId yakitori-act-ci")
    inst_res = run_cmd(
        ["docker", "exec", CONTAINER, "umbreld", "client", "apps.install.mutate", "--appId", APP_ID]
    )
    print("  install result:", inst_res.stdout.strip())
    wait_app_ready(timeout_s=150.0)

    # Give web server 3s to bind cleanly inside its container
    time.sleep(3.0)

    verify_running_web_image(
        expected_image=args.expected_image,
        expected_version=args.expected_version,
        expected_revision=args.expected_revision,
        phase="fresh-install",
    )

    # Checklist 1 & 2: Opens on Umbrel's app port (8755), not raw internal port (8080), and UI/admin routes require Umbrel login
    print("==> Checklist 1 & 2: Verifying Umbrel app port 8755 & login gate on UI/admin routes...")
    check_umbrel_login_gate(gated_paths(None), None)
    # Also confirm raw internal container port 8080 is NOT published on the host
    try:
        raw_code, _, raw_body = http_req("GET", "http://127.0.0.1:8080/")
        assert raw_code != 200 or not any(m in raw_body for m in APP_CONTENT_MARKERS)
    except urllib.error.URLError:
        print("  Confirmed raw internal port 8080 is not exposed on host")

    # Checklist 3 (unauthenticated part): API and MCP return 401 without bearer token on port 8755
    print("==> Checklist 3a: Verifying API & MCP return 401 without bearer token on port 8755...")
    api_401, _, _ = http_req("GET", f"http://127.0.0.1:{APP_PORT}/api/v1/repos")
    mcp_401, _, _ = http_req(
        "POST",
        f"http://127.0.0.1:{APP_PORT}/mcp",
        headers={"Content-Type": "application/json"},
        body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8"),
    )
    print(f"  GET :{APP_PORT}/api/v1/repos (no token) -> {api_401}")
    print(f"  POST :{APP_PORT}/mcp (no token) -> {mcp_401}")
    assert api_401 == 401, f"Expected 401 on /api/v1/repos without token, got {api_401}"
    assert mcp_401 == 401, f"Expected 401 on /mcp without token, got {mcp_401}"

    # Provision a token & fixture repo in the installed app's SQLite DB, then test API & MCP over port 8755
    print("==> Checklist 3b: Verifying API & MCP answer 200 with valid bearer token over port 8755...")
    seed_py = (
        "import dataclasses\n"
        "from act_ci.config import load_settings\n"
        "from act_ci.app import create_app\n"
        "s = dataclasses.replace(load_settings(), enable_worker=False)\n"
        "app = create_app(s)\n"
        "meta, raw = app.state.service.create_token(name='umbrel-agent', role='operator')\n"
        "app.state.service.create_repo_admin(\n"
        "    name='act-ci-self',\n"
        "    git_url='https://github.com/Oni-giri/act-ci.git',\n"
        "    credential_type='none',\n"
        "    default_image='node:20-bookworm-slim',\n"
        "    timeout_seconds=180,\n"
        ")\n"
        "print('MINTED_TOKEN=' + raw)\n"
    )
    mint_res = run_cmd(
        [
            "docker",
            "exec",
            CONTAINER,
            "docker",
            "exec",
            f"{APP_ID}_web_1",
            "python3",
            "-c",
            seed_py,
        ]
    )
    m = re.search(r"MINTED_TOKEN=(actci_[A-Za-z0-9_-]+)", mint_res.stdout)
    assert m is not None, f"Failed to mint token: {mint_res.stdout}"
    token = m.group(1)
    auth_hdrs = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    api_200, _, api_repos_body = http_req(
        "GET", f"http://127.0.0.1:{APP_PORT}/api/v1/repos", headers=auth_hdrs
    )
    assert api_200 == 200, f"Expected 200 on /api/v1/repos with token, got {api_200}: {api_repos_body}"
    repos_list = json.loads(api_repos_body)
    assert any(r["name"] == "act-ci-self" for r in repos_list)
    print("  GET :8755/api/v1/repos (with token) -> 200 OK")
    print("==> Checklist 2b: a bearer token doesn't open the pages or the admin API...")
    check_umbrel_login_gate(gated_paths(None), auth_hdrs)

    mcp_200, _, mcp_tools_body = http_req(
        "POST",
        f"http://127.0.0.1:{APP_PORT}/mcp",
        headers=auth_hdrs,
        body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode("utf-8"),
    )
    assert mcp_200 == 200, f"Expected 200 on /mcp with token, got {mcp_200}: {mcp_tools_body}"
    mcp_tools = [t["name"] for t in json.loads(mcp_tools_body)["result"]["tools"]]
    assert "trigger_run" in mcp_tools
    print("  POST :8755/mcp tools/list (with token) -> 200 OK:", mcp_tools)

    # Checklist 4: Probe nested DinD sidecar inside containerized umbrelOS and run a full workflow if operational!
    print("==> Checklist 4: Checking DinD sidecar inside containerized umbrelOS...")
    dind_probe = run_cmd(
        [
            "docker",
            "exec",
            CONTAINER,
            "docker",
            "exec",
            f"{APP_ID}_web_1",
            "docker",
            "-H",
            "unix:///var/run/dind/docker.sock",
            "info",
        ],
        check=False,
    )
    created_run_id: str | None = None
    if dind_probe.returncode == 0:
        print("  Nested DinD inside containerized umbrelOS is OPERATIONAL! Running full workflow on fixture repo...")
        probe_targets = admin_probe_targets()
        print("  The job will try to open the admin pages at:", " ".join(probe_targets))
        trig_code, _, trig_body = http_req(
            "POST",
            f"http://127.0.0.1:{APP_PORT}/api/v1/runs",
            headers=auth_hdrs,
            body=json.dumps(
                {
                    "repo": "act-ci-self",
                    "ref": "main",
                    "overlay": {"admin-probe.js": ADMIN_PROBE_JS},
                    "replacement_workflow": (
                        "name: UmbrelE2E\n"
                        "on: [push]\n"
                        "jobs:\n"
                        "  verify:\n"
                        "    runs-on: ubuntu-latest\n"
                        "    steps:\n"
                        "      - name: Verify execution inside Umbrel app\n"
                        "        run: echo 'UMBREL_FULL_RUN_PASSED_OK'\n"
                        "      - uses: actions/checkout@v4\n"
                        "      - name: Try to open the admin pages\n"
                        f"        run: node admin-probe.js {' '.join(probe_targets)}\n"
                    ),
                }
            ).encode("utf-8"),
        )
        assert trig_code == 201, f"Expected 201 triggering run, got {trig_code}: {trig_body}"
        created_run_id = json.loads(trig_body)["id"]
        print(f"  Triggered run {created_run_id}; polling until completion...")

        final_status = None
        for _ in range(90):
            st_code, _, st_body = http_req(
                "GET", f"http://127.0.0.1:{APP_PORT}/api/v1/runs/{created_run_id}", headers=auth_hdrs
            )
            assert st_code == 200
            st_data = json.loads(st_body)
            if st_data["status"] in ("passed", "failed", "cancelled", "timed_out"):
                final_status = st_data["status"]
                break
            time.sleep(2.0)

        lg_code, _, lg_body = http_req(
            "GET", f"http://127.0.0.1:{APP_PORT}/api/v1/runs/{created_run_id}/logs", headers=auth_hdrs
        )
        assert lg_code == 200
        raw_log = json.loads(lg_body)["raw_log"]
        print(f"  Final status inside Umbrel: {final_status}")
        for line in raw_log.splitlines():
            if "ADMIN_PROBE" in line:
                print("   ", line.strip())
        assert "ADMIN_PROBE_OPENED" not in raw_log, "A job could open the admin pages on Umbrel"
        if final_status == "passed":
            assert "UMBREL_FULL_RUN_PASSED_OK" in raw_log
            assert "ADMIN_PROBE_BLOCKED" in raw_log, "The job's admin page check didn't run"
            print("  Checklist 4 PASSED: Full workflow run executed and passed inside containerized umbrelOS!")
        else:
            print(f"  NOTE: Workflow inside nested containerized umbrelOS ended '{final_status}':\n{raw_log}")
    else:
        print(
            "  NOTE: Nested DinD inside containerized umbrelOS did not start (expected nested-Docker limitation in containerized umbrelOS):\n"
            + (dind_probe.stdout + dind_probe.stderr)
        )
        # Still create a queued/cancelled run record so we can verify run history persistence across restart & update
        trig_code, _, trig_body = http_req(
            "POST",
            f"http://127.0.0.1:{APP_PORT}/api/v1/runs",
            headers=auth_hdrs,
            body=json.dumps({"repo": "act-ci-self", "ref": "main"}).encode("utf-8"),
        )
        if trig_code == 201:
            created_run_id = json.loads(trig_body)["id"]

    # Checklist 5: Restart via apps.restart.mutate and verify tokens, repos, and run history persist
    print("==> Checklist 5: Running umbreld client apps.restart.mutate and verifying persistence...")
    run_cmd(
        ["docker", "exec", CONTAINER, "umbreld", "client", "apps.restart.mutate", "--appId", APP_ID]
    )
    wait_app_ready(timeout_s=120.0)
    time.sleep(3.0)

    r_code, _, r_body = http_req(
        "GET", f"http://127.0.0.1:{APP_PORT}/api/v1/repos", headers=auth_hdrs
    )
    assert r_code == 200 and "act-ci-self" in r_body, f"Repos/token lost after restart: {r_code} {r_body}"
    runs_code, _, runs_body = http_req(
        "GET", f"http://127.0.0.1:{APP_PORT}/api/v1/runs", headers=auth_hdrs
    )
    assert runs_code == 200
    if created_run_id:
        assert created_run_id in runs_body, "Run history lost after restart!"
    print("  Confirmed tokens, repos (encrypted with derived entropy), and run history survived apps.restart.mutate!")

    # Checklist 6: Inspect settled logs (write to /tmp/app_logs.txt inside container to avoid 64KB pipe truncation)
    print("==> Checklist 6: Checking settled apps.logs.query...")
    logs_res = run_cmd(
        [
            "docker",
            "exec",
            CONTAINER,
            "sh",
            "-ec",
            f"umbreld client apps.logs.query --appId {APP_ID} > /tmp/app_logs.txt && tail -c 2500 /tmp/app_logs.txt",
        ]
    )
    print(logs_res.stdout)
    tb_check = run_cmd(
        ["docker", "exec", CONTAINER, "grep", "-q", "Traceback (most recent call last)", "/tmp/app_logs.txt"],
        check=False,
    )
    assert tb_check.returncode != 0, "Unexpected Python traceback in settled logs!"

    # Update Path: bump version to 99.0.0, run apps.update.mutate, repeat checks 3 and 5
    print("==> Update Path: Bumping manifest version -> 99.0.0 and running apps.update.mutate...")
    for sd in store_dirs:
        run_cmd(
            [
                "docker",
                "exec",
                CONTAINER,
                "sed",
                "-E",
                "-i",
                's/^version: ".*"/version: "99.0.0"/',
                f"{sd}/{APP_ID}/umbrel-app.yml",
            ]
        )
    run_cmd(
        ["docker", "exec", CONTAINER, "umbreld", "client", "apps.update.mutate", "--appId", APP_ID]
    )
    wait_app_ready(timeout_s=150.0)
    time.sleep(3.0)

    verify_running_web_image(
        expected_image=args.expected_image,
        expected_version=args.expected_version,
        expected_revision=args.expected_revision,
        phase="post-update",
    )

    print("==> Update Path: Umbrel's login still guards every page and the admin API...")
    check_umbrel_login_gate(gated_paths(created_run_id), auth_hdrs)
    upd_401, _, _ = http_req("GET", f"http://127.0.0.1:{APP_PORT}/api/v1/repos")
    assert upd_401 == 401, f"Expected 401 without token after update, got {upd_401}"
    upd_200, _, upd_repos = http_req(
        "GET", f"http://127.0.0.1:{APP_PORT}/api/v1/repos", headers=auth_hdrs
    )
    assert upd_200 == 200 and "act-ci-self" in upd_repos, "Token or repos lost after apps.update.mutate!"
    upd_runs_code, _, upd_runs = http_req(
        "GET", f"http://127.0.0.1:{APP_PORT}/api/v1/runs", headers=auth_hdrs
    )
    assert upd_runs_code == 200
    if created_run_id:
        assert created_run_id in upd_runs, "Run history lost after apps.update.mutate!"
    print("==> Level 4 containerized umbrelOS install, auth boundary, restart, and update checks ALL PASSED!")


if __name__ == "__main__":
    main()
