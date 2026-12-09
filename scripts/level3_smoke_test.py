#!/usr/bin/env python3
"""Level 3 stack smoke test (NOT Umbrel verification).

Starts Act-CI and the isolated Docker-in-Docker sidecar with plain Docker Compose, then:
1. Creates an operator bearer token through the Admin Web UI (/tokens).
2. Adds a local fixture git repo inside the web container's /data/fixtures volume and registers it via the Web UI (/repos).
3. Triggers a run via the REST API (/api/v1/runs) using the bearer token.
4. Polls the live UI endpoint (/runs/{id}/live) and renders the HTML detail page (/runs/{id}) to watch the log update.
   Also polls the run page's endpoints (/admin/api/runs/{id} and its /logs, ACT-43) with their
   cursors, and checks the text they add up to equals the full logs.
5. Reads the final run status and structured logs over the HTTP MCP endpoint (/mcp).
6. Verifies the Activity page (/activity) recorded every API and MCP call, and `docker ps -a` inside the DinD sidecar is empty.
   Before all that, checks the image's web interface build inside the web container
   (``check_packaged_build``) and that startup didn't log it as damaged.
7. Checks the job firewall: the job can't reach this computer through its gateway or the cloud
   metadata address, but can reach the internet; once the repository allows the gateway, it can.
   It reaches the dependency cache through the slot's proxy, but no other port on that address.
8. Checks kept artifacts through the slot's artifact proxy (ACT-36, with ACT-35): a failing run
   uploads a file and a JUnit report with actions/upload-artifact@v4. The API lists the file and
   an operator token downloads the same bytes, a viewer token gets 403, and get_run_failures over
   MCP reports the failing test from the kept report.
"""

from __future__ import annotations

import http.cookiejar
import io
import json
import os
import re
import socketserver
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

BASE_URL = os.environ.get("ACT_CI_SMOKE_URL", "http://127.0.0.1:8755")
COMPOSE_PROJECT = os.environ.get("ACT_CI_SMOKE_PROJECT", "actci-smoke")
_COOKIE_JAR = http.cookiejar.CookieJar()

# Runs in a real job. It tries to open the admin pages, pretending to be on the same computer.
ADMIN_PROBE_JS = """
const http = require("http");
const spoofed = {
  "X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1", "X-Forwarded-Host": "localhost",
};
function probe(target, path, extra) {
  const [host, port] = target.split(":");
  const headers = { Host: "localhost:8755", ...extra };
  return new Promise((done) => {
    const request = http.get({ host, port, path, headers, timeout: 4000 }, (reply) => {
      let body = "";
      reply.on("data", (data) => (body += data));
      reply.on("end", () => done([reply.statusCode, body]));
    });
    request.on("timeout", () => request.destroy(new Error("timeout")));
    request.on("error", (error) => done([error.code || error.message, ""]));
  });
}
(async () => {
  let opened = false;
  for (const target of process.argv.slice(2)) {
    for (const path of ["/tokens", "/repos"]) {
      for (const extra of [{}, spoofed]) {
        const [status, body] = await probe(target, path, extra);
        console.log(`ADMIN_PROBE ${target} ${path} ${status}`);
        if (status === 200 || body.includes("csrf_token")) opened = true;
      }
    }
  }
  console.log(opened ? "ADMIN_PROBE_OPENED" : "ADMIN_PROBE_BLOCKED");
  process.exit(opened ? 1 : 0);
})();
"""
_UI_OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_COOKIE_JAR))

# Runs in a real job. It tries private addresses, which the sidecar's firewall should block
# unless the repository allows them (ACT-30), and the internet, which should work.
NET_PROBE_JS = """
const net = require("net");
const dns = require("dns");
function tryConnect(target) {
  const [host, port] = target.split(":");
  return new Promise((done) => {
    const socket = net.connect({ host, port: Number(port) });
    socket.setTimeout(5000, () => { socket.destroy(); done("TIMEOUT"); });
    socket.on("connect", () => { socket.destroy(); done("open"); });
    socket.on("error", (error) => done(error.code || error.message));
  });
}
(async () => {
  for (const target of process.argv.slice(2)) {
    console.log(`NET_PROBE ${target} ${await tryConnect(target)}`);
  }
  dns.lookup("github.com", (error, address) => {
    console.log(`NET_PROBE dns ${error ? error.code : "ok"}`);
  });
})();
"""
# What a connection blocked by the firewall's REJECT rules looks like to the job.
BLOCKED_CODES = ("EHOSTUNREACH", "EACCES", "EPERM")

# The kept artifacts check (ACT-36): a run that uploads a file and a JUnit report, then fails.
# The report is copied from the repository, so it never appears in a step log: get_run_failures
# can only find the failing test in the kept artifact.
ARTIFACT_MARKER = "LEVEL3_KEPT_ARTIFACT_OK"
ARTIFACT_JUNIT = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<testsuite name="level3" tests="2" failures="1">\n'
    '  <testcase classname="level3.Calc" name="test_passes"/>\n'
    '  <testcase classname="level3.Calc" name="test_level3_answer_from_artifact">\n'
    '    <failure message="expected 42 but got 41">assert 41 == 42</failure>\n'
    "  </testcase>\n"
    "</testsuite>\n"
)
ARTIFACT_WORKFLOW = (
    "name: ArtifactsCI\n"
    "on: [push]\n"
    "jobs:\n"
    "  artifacts:\n"
    "    runs-on: ubuntu-latest\n"
    "    steps:\n"
    "      - uses: actions/checkout@v4\n"
    f"      - run: mkdir -p out reports && echo {ARTIFACT_MARKER} > out/hello.txt"
    " && cp fixtures/report.data reports/junit.xml\n"
    "      - uses: actions/upload-artifact@v4\n"
    "        with:\n"
    "          name: hello\n"
    "          path: out/hello.txt\n"
    "      - uses: actions/upload-artifact@v4\n"
    "        with:\n"
    "          name: junit\n"
    "          path: reports/junit.xml\n"
    "      - name: Run tests\n"
    "        run: exit 1\n"
)


def _http(
    method: str,
    path: str,
    *,
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    use_cookies: bool = True,
) -> tuple[int, str, dict[str, str]]:
    req = urllib.request.Request(
        f"{BASE_URL}{path}",
        data=data,
        headers=headers or {},
        method=method,
    )
    opener = _UI_OPENER if use_cookies else urllib.request.build_opener()
    try:
        with opener.open(req, timeout=20) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return resp.status, body, dict(resp.headers)
    except urllib.error.HTTPError as err:
        body = err.read().decode("utf-8", errors="replace")
        return err.code, body, dict(err.headers)


def _http_bytes(path: str, headers: dict[str, str]) -> tuple[int, bytes, str]:
    """GET without cookies. Returns the status, the raw body (artifact downloads are zips) and
    the Content-Disposition header."""
    req = urllib.request.Request(f"{BASE_URL}{path}", headers=headers, method="GET")
    try:
        with urllib.request.build_opener().open(req, timeout=20) as resp:
            return resp.status, resp.read(), resp.headers.get("Content-Disposition", "")
    except urllib.error.HTTPError as err:
        return err.code, err.read(), err.headers.get("Content-Disposition", "")


def _wait_ready(timeout_s: float = 60.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            code, body, _ = _http("GET", "/healthz")
            if code == 200 and '"ok"' in body:
                return
        except Exception:
            pass
        time.sleep(1.0)
    raise RuntimeError("Act-CI web container did not become healthy in time")


# spa.py logs this at startup when the web interface build is complete.
_BUILD_OK_LOG = re.compile(r"Web interface build [0-9a-f]{8,64} in /\S+")


def startup_build_ok(logs: str) -> bool:
    """Startup found a complete web interface build, and logged no problem reading it."""
    return (
        _BUILD_OK_LOG.search(logs) is not None
        and "web interface build in" not in logs  # "Couldn't check ..." / "... is damaged ..."
        and "No web interface build" not in logs
    )


def _exec(service: str, command: str, *, stdin: str | None = None) -> str:
    result = subprocess.run(
        ["docker", "compose", "-p", COMPOSE_PROJECT, "exec", "-T", service, "sh", "-ec", command],
        check=True,
        input=stdin,
        stdout=subprocess.PIPE,
        text=True,
    )
    return result.stdout.strip()


class _Listener(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        self.request.sendall(b"ACTCI_FW_OPEN\n")


def _start_host_listener() -> int:
    """Listen on every address of this computer, which jobs reach through their gateway."""
    server = socketserver.ThreadingTCPServer(("0.0.0.0", 0), _Listener)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return int(server.server_address[1])


def _add_network_probe(gateway: str, port: int, cache_proxy: str) -> list[str]:
    # The firewall lets jobs reach the cache proxy's port only (ACT-30 with ACT-11), so another
    # port on the proxy's address stays blocked.
    proxy_host = cache_proxy.rpartition(":")[0]
    targets = [
        f"{gateway}:{port}", "169.254.169.254:80", "github.com:443", f"{proxy_host}:8080"
    ]
    repo = "/data/fixtures/smoke-repo"
    _exec("web", f"cat > {repo}/netprobe.js", stdin=NET_PROBE_JS)
    steps = (
        "      - name: Try private addresses and the internet\n"
        f"        run: node netprobe.js {' '.join(targets)}\n"
    )
    _exec("web", f"cat >> {repo}/.github/workflows/ci.yml", stdin=steps)
    _exec("web", f"cd {repo} && git add . && git commit -q -m 'add network probe'")
    return targets


def _probe_results(job_log: str) -> dict[str, str]:
    found = re.findall(r"NET_PROBE (\S+) (\S+)", job_log)
    return {target: result for target, result in found}


def _trigger_and_wait(auth_hdr: dict[str, str], repo: str) -> tuple[str, str, str]:
    """Trigger a run of ``repo`` over the API, and return its id, status and job log."""
    code, body, _ = _http(
        "POST",
        "/api/v1/runs",
        data=json.dumps({"repo": repo, "ref": "main"}).encode("utf-8"),
        headers=auth_hdr,
        use_cookies=False,
    )
    assert code == 201, f"Trigger failed: {code} {body}"
    run_id = json.loads(body)["id"]
    for _ in range(180):
        code, live_body, _ = _http("GET", f"/runs/{run_id}/live")
        assert code == 200
        live = json.loads(live_body)
        if live["run"]["status"] in ("passed", "failed", "cancelled", "timed_out"):
            break
        time.sleep(1.0)
    log = "\n".join(step["log"] for job in live["jobs"] for step in job["steps"])
    return run_id, live["run"]["status"], log


def _poll_admin_api(
    run_id: str, shown: dict[tuple[str, str], tuple[str, str | None]]
) -> dict:
    """Poll like the run page (ACT-43): run details, then new log text for every step.

    ``shown`` keeps each step's text and cursor. The cursor goes back unchanged; ``reset``
    replaces the text, anything else is appended.
    """
    code, body, headers = _http("GET", f"/admin/api/runs/{run_id}")
    assert code == 200, f"Run details failed: {code} {body}"
    assert {k.lower(): v for k, v in headers.items()}.get("cache-control") == "no-store"
    details = json.loads(body)
    pending = [(job["job_id"], step["step_id"]) for job in details["jobs"] for step in job["steps"]]
    for _ in range(100):
        if not pending:
            break
        batch, pending = pending[:20], pending[20:]
        query = [
            {"job_id": job, "step_id": step, "cursor": shown.get((job, step), ("", None))[1]}
            for job, step in batch
        ]
        code, body, _ = _http(
            "GET",
            f"/admin/api/runs/{run_id}/logs?steps=" + urllib.parse.quote(json.dumps(query)),
        )
        assert code == 200, f"Log update failed: {code} {body}"
        again = []
        for update in json.loads(body)["steps"]:
            key = (update["job_id"], update["step_id"])
            if update["deferred"] or not update["complete"]:
                again.append(key)
            if update["deferred"] or not update["found"]:
                continue
            before = "" if update["reset"] else shown.get(key, ("", None))[0]
            shown[key] = (before + update["text"], update["cursor"])
        pending = again + pending
    assert not pending, "Log updates never completed"
    return details


def _run_and_wait(auth_hdr: dict[str, str]) -> tuple[str, str]:
    """Trigger a run of smoke-repo over the API, and return its status and job log."""
    _, status, log = _trigger_and_wait(auth_hdr, "smoke-repo")
    return status, log


def _create_token(csrf: str, name: str, role: str) -> str:
    """Create a bearer token through the Web UI, and return it."""
    form = urllib.parse.urlencode({"csrf_token": csrf, "name": name, "role": role}).encode()
    code, html, _ = _http(
        "POST", "/tokens", data=form, headers={"Content-Type": "application/x-www-form-urlencoded"}
    )
    assert code == 201, f"Expected 201 creating the {role} token, got {code}"
    return re.search(  # type: ignore[union-attr]
        r'id="new-token-value"[^>]*>(actci_[A-Za-z0-9_-]+)</code>', html
    ).group(1)


def _mcp_call(token: str, tool: str, arguments: dict[str, str]) -> dict:
    code, body, _ = _http(
        "POST",
        "/mcp",
        data=json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            }
        ).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        use_cookies=False,
    )
    assert code == 200, f"MCP {tool} failed: {code} {body}"
    return json.loads(body)["result"]["structuredContent"]


def _check_kept_artifacts(csrf: str, operator_token: str) -> None:
    """Kept artifacts through the slot's artifact proxy (ACT-36), and get_run_failures reading a
    kept JUnit report (ACT-35)."""
    for _ in range(30):
        proxy = _exec("web", "cat /var/run/actci-cache/slot-0-artifacts.address 2>/dev/null || true")
        if proxy:
            break
        time.sleep(1.0)
    else:
        raise RuntimeError("The artifact proxy didn't write its address")
    print("==> Artifact proxy for slot 0 at", proxy)

    repo = "/data/fixtures/artifact-repo"
    _exec(
        "web",
        f"rm -rf {repo} && mkdir -p {repo}/.github/workflows {repo}/fixtures && cd {repo} && "
        "git init -q -b main && "
        "git config user.name 'Smoke' && git config user.email 'smoke@example.invalid'",
    )
    _exec("web", f"cat > {repo}/fixtures/report.data", stdin=ARTIFACT_JUNIT)
    _exec("web", f"cat > {repo}/.github/workflows/ci.yml", stdin=ARTIFACT_WORKFLOW)
    _exec("web", f"cd {repo} && git add . && git commit -q -m 'artifact fixture'")
    form_repo = urllib.parse.urlencode(
        {
            "csrf_token": csrf,
            "name": "artifact-repo",
            "git_url": repo,
            "credential_type": "none",
            "default_image": "node:20-bookworm-slim",
            "timeout_seconds": "180",
            "secrets_text": "",
        }
    ).encode("utf-8")
    code, repos_html, _ = _http(
        "POST",
        "/repos",
        data=form_repo,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert code == 200 and "artifact-repo" in repos_html
    viewer_token = _create_token(csrf, "smoke-viewer", "viewer")

    auth_hdr = {"Authorization": f"Bearer {operator_token}", "Content-Type": "application/json"}
    run_id, status, log = _trigger_and_wait(auth_hdr, "artifact-repo")
    if status != "failed" or "Kept 2 artifact files" not in log:
        print(log)
    assert status == "failed", f"Expected the artifact run to fail, got {status}"
    assert "test_level3_answer_from_artifact" not in log, "The report shouldn't be in the log"

    # Listed over the API, for operators and viewers alike.
    code, body, _ = _http(
        "GET", f"/api/v1/runs/{run_id}/artifacts", headers=auth_hdr, use_cookies=False
    )
    assert code == 200, f"Listing artifacts failed: {code} {body}"
    listing = json.loads(body)
    files = {f["artifact"]: f for f in listing["files"]}
    assert sorted(files) == ["hello", "junit"], listing
    assert listing["download_allowed"] is True and not listing["truncated"], listing
    hello = files["hello"]

    # The operator downloads the zip upload-artifact@v4 sent, with the file's bytes inside.
    code, data, disposition = _http_bytes(
        hello["download_url"], {"Authorization": f"Bearer {operator_token}"}
    )
    assert code == 200, f"Operator download failed: {code}"
    assert disposition.startswith("attachment"), disposition
    assert len(data) == hello["size_bytes"], (len(data), hello)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.read("hello.txt") == f"{ARTIFACT_MARKER}\n".encode(), archive.namelist()

    # A viewer token lists them, but can't download them (by default).
    viewer_hdr = {"Authorization": f"Bearer {viewer_token}"}
    code, body, _ = _http(
        "GET", f"/api/v1/runs/{run_id}/artifacts", headers=viewer_hdr, use_cookies=False
    )
    assert code == 200 and json.loads(body)["download_allowed"] is False, (code, body)
    code, _, _ = _http_bytes(hello["download_url"], viewer_hdr)
    assert code == 403, f"Expected 403 for a viewer download, got {code}"

    # get_run_failures over MCP finds the failing test in the kept JUnit report.
    failures = _mcp_call(operator_token, "get_run_failures", {"run_id": run_id})
    found = [
        t for t in failures["failed_tests"] if "test_level3_answer_from_artifact" in t["name"]
    ]
    assert len(found) == 1, failures
    assert (found[0].get("artifact") or "").startswith("junit/"), found[0]
    assert "expected 42 but got 41" in found[0]["error"], found[0]
    assert not any("test_passes" in t["name"] for t in failures["failed_tests"]), failures
    print("==> Verified kept artifacts through the artifact proxy, and get_run_failures over MCP")


def _add_admin_probe() -> str:
    """Add the admin page probe, and return the cache proxy's address."""
    """Make the job try every address it could use to reach the admin pages."""
    web_addresses = _exec("web", "hostname -i").split()
    gateways = [
        _exec(service, "ip route 2>/dev/null | awk '/^default/ {print $3}'")
        for service in ("docker",)
    ]
    gateways.append(
        _exec(
            "web",
            "python3 -c 'from act_ci.admin_access import default_gateways as g;"
            ' print(*g())\'',
        )
    )
    targets = [f"{address}:8080" for address in web_addresses]
    for gateway in filter(None, " ".join(gateways).split()):
        targets += [f"{gateway}:8755", f"{gateway}:8080"]
    # The cache proxy is on the jobs network. It must only lead to the cache API.
    for _ in range(30):
        proxy = _exec("web", "cat /var/run/actci-cache/slot-0.address 2>/dev/null || true")
        if proxy:
            targets.append(proxy)
            break
        time.sleep(1.0)
    else:
        raise RuntimeError("The cache proxy didn't write its address")
    assert web_addresses and len(targets) > len(web_addresses), targets
    print("==> The job will try to open the admin pages at:", " ".join(targets))
    repo = "/data/fixtures/smoke-repo"
    _exec("web", f"cat > {repo}/probe.js", stdin=ADMIN_PROBE_JS)
    steps = (
        "      - uses: actions/checkout@v4\n"
        "      - name: Try to open the admin pages\n"
        f"        run: node probe.js {' '.join(targets)}\n"
    )
    _exec("web", f"cat >> {repo}/.github/workflows/ci.yml", stdin=steps)
    _exec("web", f"cd {repo} && git add . && git commit -q -m 'add admin probe'")
    return proxy


def main() -> None:
    print("==> Starting plain Docker Compose stack (web + isolated DinD sidecar)...")
    compose_env = {
        **os.environ,
        "ACT_CI_ALLOW_LOCAL_REPOS": "1",
        "ACT_CI_CACHE_MAX_MB": "100",
        # Keep artifacts, with small limits (ACT-36).
        "ACT_CI_ARTIFACTS_MAX_MB": "20",
        "ACT_CI_ARTIFACTS_RUN_MAX_MB": "5",
        # Starts the cache and artifact proxies. docker-compose.yml builds both from this
        # checkout (build: .), like web; only docker-compose.vps.yml pins a released image.
        "COMPOSE_PROFILES": "cache,artifacts",
    }
    subprocess.run(
        ["docker", "compose", "-p", COMPOSE_PROJECT, "up", "-d", "--build"],
        check=True,
        env=compose_env,
    )
    try:
        _wait_ready()
        print("==> Stack is healthy at", BASE_URL)

        # The image's web interface build is complete and matches the server's page URLs.
        print(_exec("web", 'python -c "from act_ci.spa import check_packaged_build; check_packaged_build()"'))
        logs = subprocess.run(
            ["docker", "compose", "-p", COMPOSE_PROJECT, "logs", "web"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        ).stdout
        assert startup_build_ok(logs), logs[-2000:]

        # Wait until DinD daemon is reachable from the web container via DOCKER_HOST
        for _ in range(30):
            r = subprocess.run(
                [
                    "docker",
                    "compose",
                    "-p",
                    COMPOSE_PROJECT,
                    "exec",
                    "-T",
                    "web",
                    "docker",
                    "-H",
                    "unix:///var/run/dind/docker.sock",
                    "info",
                ],
                capture_output=True,
            )
            if r.returncode == 0:
                break
            time.sleep(1.0)
        else:
            raise RuntimeError("DinD sidecar did not become ready")

        # Create a local git fixture repo inside /data/fixtures on the web container
        subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                COMPOSE_PROJECT,
                "exec",
                "-T",
                "web",
                "sh",
                "-ec",
                (
                    "rm -rf /data/fixtures/smoke-repo && "
                    "mkdir -p /data/fixtures/smoke-repo/.github/workflows && "
                    "cd /data/fixtures/smoke-repo && "
                    "git init -b main && "
                    "git config user.name 'Smoke' && git config user.email 'smoke@example.invalid' && "
                    "cat <<'EOF' > .github/workflows/ci.yml\n"
                    "name: SmokeCI\n"
                    "on: [push]\n"
                    "jobs:\n"
                    "  smoke:\n"
                    "    runs-on: ubuntu-latest\n"
                    "    steps:\n"
                    "      - name: Smoke step\n"
                    "        run: echo 'LEVEL3_SMOKE_WORKFLOW_OK'\n"
                    "      - name: Reach the dependency cache\n"
                    "        run: |\n"
                    "          node -e '\n"
                    "            const path = \"_apis/artifactcache/cache?keys=x&version=y\";\n"
                    "            fetch(process.env.ACTIONS_CACHE_URL + path).then((r) => {\n"
                    "              console.log(\"LEVEL3_CACHE_STATUS_\" + r.status);\n"
                    "              process.exit(r.status === 204 ? 0 : 1);\n"
                    "            });\n"
                    "          '\n"
                    "EOF\n"
                    "git add . && git commit -m 'smoke fixture'"
                ),
            ],
            check=True,
        )

        cache_proxy = _add_admin_probe()
        gateway = _exec("docker", "ip route | awk '/^default/ {print $3}'")
        listener_port = _start_host_listener()
        net_targets = _add_network_probe(gateway, listener_port, cache_proxy)

        # 1. Create an operator token through the Web UI
        code, tok_html, _ = _http("GET", "/tokens")
        assert code == 200
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', tok_html).group(1)  # type: ignore[union-attr]

        form_tok = urllib.parse.urlencode(
            {"csrf_token": csrf, "name": "smoke-operator", "role": "operator"}
        ).encode("utf-8")
        code, created_html, _ = _http(
            "POST",
            "/tokens",
            data=form_tok,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert code == 201, f"Expected 201 creating token, got {code}"
        raw_token = re.search(
            r'id="new-token-value"[^>]*>(actci_[A-Za-z0-9_-]+)</code>', created_html
        ).group(1)  # type: ignore[union-attr]
        print("==> Created operator token via UI:", raw_token[:12] + "...")

        # 2. Add the fixture repo through the Web UI
        form_repo = urllib.parse.urlencode(
            {
                "csrf_token": csrf,
                "name": "smoke-repo",
                "git_url": "/data/fixtures/smoke-repo",
                "credential_type": "none",
                "default_image": "node:20-bookworm-slim",
                "timeout_seconds": "180",
                "secrets_text": "",
            }
        ).encode("utf-8")
        code, repos_html, _ = _http(
            "POST",
            "/repos",
            data=form_repo,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert code == 200 and "smoke-repo" in repos_html
        print("==> Registered smoke-repo via UI")

        # 3. Trigger a run over the REST API
        auth_hdr = {
            "Authorization": f"Bearer {raw_token}",
            "Content-Type": "application/json",
        }
        code, trig_body, _ = _http(
            "POST",
            "/api/v1/runs",
            data=json.dumps({"repo": "smoke-repo", "ref": "main"}).encode("utf-8"),
            headers=auth_hdr,
            use_cookies=False,
        )
        assert code == 201, f"Trigger failed: {code} {trig_body}"
        run_id = json.loads(trig_body)["id"]
        print("==> Triggered run via REST API:", run_id)

        # 4. Watch live log updates through the UI's live endpoint & HTML page, and through
        # the run page's incremental endpoints (ACT-43).
        final_ui_status = None
        shown: dict[tuple[str, str], tuple[str, str | None]] = {}
        for _ in range(120):
            code, live_body, _ = _http("GET", f"/runs/{run_id}/live")
            assert code == 200
            live_data = json.loads(live_body)
            _poll_admin_api(run_id, shown)
            st = live_data["run"]["status"]
            if st in ("passed", "failed", "cancelled", "timed_out"):
                final_ui_status = st
                break
            time.sleep(1.0)
        job_log = "\n".join(step["log"] for job in live_data["jobs"] for step in job["steps"])
        for line in job_log.splitlines():
            if "ADMIN_PROBE" in line:
                print("   ", line.strip())
        if final_ui_status != "passed":
            print("==> Run error:", live_data["run"].get("error_message"))
            for job in live_data["jobs"]:
                for step in job["steps"]:
                    print(f"--- {job['job_name']} / {step['step_name']}\n{step['log']}")
        assert "ADMIN_PROBE_BLOCKED" in job_log, "The job's admin page check didn't pass"
        assert final_ui_status == "passed", f"Expected passed, got {final_ui_status}"

        # After the run ends, one more update (late output), then the pieces add up to the logs.
        _poll_admin_api(run_id, shown)
        code, final_body, _ = _http("GET", f"/runs/{run_id}/live")
        assert code == 200
        for job in json.loads(final_body)["jobs"]:
            for step in job["steps"]:
                got = shown.get((job["job_id"], step["step_id"]), ("", None))[0]
                assert got == step["log"], f"Live updates differ for {job['job_id']}/{step['step_id']}"
        code, report_body, _ = _http("GET", f"/admin/api/runs/{run_id}/report")
        assert code == 200 and "artifacts" in json.loads(report_body), report_body
        print(f"==> Verified incremental log updates for {len(shown)} steps")

        # The firewall blocks private addresses by default, but not the internet.
        probes = _probe_results(job_log)
        print("==> Network probes:", probes)
        assert probes.get(net_targets[0]) in BLOCKED_CODES, probes
        assert probes.get(net_targets[1]) in BLOCKED_CODES, probes
        assert probes.get(net_targets[2]) == "open", probes
        assert probes.get(net_targets[3]) in BLOCKED_CODES, probes
        assert "LEVEL3_CACHE_STATUS_204" in job_log, "The job couldn't reach the cache proxy"
        assert probes.get("dns") == "ok", probes

        code, detail_html, _ = _http("GET", f"/runs/{run_id}")
        assert code == 200 and "LEVEL3_SMOKE_WORKFLOW_OK" in detail_html
        print("==> Verified run logs rendered in Web UI")

        # 5. Read run status and logs over HTTP MCP (/mcp)
        code, mcp_status_body, _ = _http(
            "POST",
            "/mcp",
            data=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "get_run_status", "arguments": {"run_id": run_id}},
                }
            ).encode("utf-8"),
            headers=auth_hdr,
            use_cookies=False,
        )
        assert code == 200
        mcp_status = json.loads(mcp_status_body)["result"]["structuredContent"]
        assert mcp_status["status"] == "passed"

        code, mcp_log_body, _ = _http(
            "POST",
            "/mcp",
            data=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "get_run_log", "arguments": {"run_id": run_id}},
                }
            ).encode("utf-8"),
            headers=auth_hdr,
            use_cookies=False,
        )
        assert code == 200
        mcp_logs = json.loads(mcp_log_body)["result"]["structuredContent"]
        assert "LEVEL3_SMOKE_WORKFLOW_OK" in mcp_logs["raw_log"]
        print("==> Verified run status & logs over MCP (/mcp)")

        # 5b. Allow the gateway for this repository: now the job can reach it.
        code, repos_page, _ = _http("GET", "/repos")
        repo_id = re.search(r"/repos\?edit=(\d+)", repos_page).group(1)  # type: ignore[union-attr]
        form_edit = urllib.parse.urlencode(
            {
                "csrf_token": csrf,
                "name": "smoke-repo",
                "git_url": "/data/fixtures/smoke-repo",
                "credential_type": "none",
                "default_image": "node:20-bookworm-slim",
                "timeout_seconds": "180",
                "job_networks_shown": "1",
                "job_allowed_networks": gateway,
            }
        ).encode("utf-8")
        code, _, _ = _http(
            "POST",
            f"/repos/{repo_id}/edit",
            data=form_edit,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert code == 200, f"Saving the allowed network failed: {code}"
        status2, log2 = _run_and_wait(auth_hdr)
        probes2 = _probe_results(log2)
        print("==> Network probes with the gateway allowed:", probes2)
        assert status2 == "passed", status2
        assert probes2.get(net_targets[0]) == "open", probes2
        assert probes2.get(net_targets[1]) in BLOCKED_CODES, probes2
        print("==> Verified the job firewall and a repository's allowed network")

        # 5c. Kept artifacts through the artifact proxy, and get_run_failures (ACT-36, ACT-35)
        _check_kept_artifacts(csrf, raw_token)

        # 6. Verify DinD sidecar has zero leftover job containers
        ps_sidecar = subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                COMPOSE_PROJECT,
                "exec",
                "-T",
                "web",
                "docker",
                "-H",
                "unix:///var/run/dind/docker.sock",
                "ps",
                "-a",
                "-q",
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert ps_sidecar == "", f"Leftover containers in DinD sidecar: {ps_sidecar}"
        print("==> Level 3 stack smoke test PASSED!")
    finally:
        subprocess.run(
            ["docker", "compose", "-p", COMPOSE_PROJECT, "down", "-v"],
            check=False,
            env=compose_env,  # with the same profiles, so the proxies stop too
        )


if __name__ == "__main__":
    main()
