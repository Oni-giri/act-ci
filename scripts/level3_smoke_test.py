#!/usr/bin/env python3
"""Level 3 stack smoke test (NOT Umbrel verification).

Starts Act-CI and the isolated Docker-in-Docker sidecar with plain Docker Compose, then:
0. Checks the image's web interface build inside the web container (``check_packaged_build``),
   that startup didn't log it as damaged, and that every page URL (``SPA_PAGE_PATTERNS``) serves
   that build's index.html. An unknown browser URL gets index.html with 404; an unknown API URL
   gets JSON. ``/admin/api/session`` reports the same build.
1. Creates an operator bearer token through the admin API (POST /admin/api/tokens), the way the
   web interface does: a CSRF token from /admin/api/session, then JSON requests.
2. Adds a local fixture git repo inside the web container's /data/fixtures volume and registers it
   through the admin API (POST /admin/api/repos), with a secret. The repo list shows the secret's
   name, never its value, and the run's logs never contain the value.
3. Triggers a run via the REST API (/api/v1/runs) using the bearer token.
4. Polls the run page's endpoints (/admin/api/runs/{id} and its /logs, ACT-43) with their
   cursors, and checks the text they add up to equals the full logs read in one go.
5. Reads the final run status and structured logs over the HTTP MCP endpoint (/mcp).
6. Verifies the activity log (/admin/api/activity) recorded the API and MCP calls, that a run
   started from the web interface (POST /admin/api/runs) can be stopped
   (POST /admin/api/runs/{id}/cancel), and `docker ps -a` inside the DinD sidecar is empty.
7. Checks the job firewall: the job can't reach this computer through its gateway or the cloud
   metadata address, but can reach the internet; once the repository allows the gateway
   (PUT /admin/api/repos/{id}), it can. It reaches the dependency cache through the slot's proxy,
   but no other port on that address. The job also can't open the admin pages or admin API.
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
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

BASE_URL = os.environ.get("ACT_CI_SMOKE_URL", "http://127.0.0.1:8755")
COMPOSE_PROJECT = os.environ.get("ACT_CI_SMOKE_PROJECT", "actci-smoke")
_COOKIE_JAR = http.cookiejar.CookieJar()

# Runs in a real job. It tries to open the admin pages and the admin API, pretending to be on the
# same computer. A 200 would be index.html or the session's CSRF token.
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
    for (const path of ["/tokens", "/repos", "/admin/api/session"]) {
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


# A secret value the logs, MCP and admin API must never show.
SMOKE_SECRET = "level3-secret-value-7f3a9c"
FINISHED = ("passed", "failed", "cancelled", "timed_out")
_CSRF: list[str] = []


def _admin(method: str, path: str, body: object | None = None) -> tuple[int, dict, str]:
    """Call /admin/api like the web interface: JSON, with the session's CSRF token (and cookie)
    for requests that change data. Returns the status, the JSON and the raw text."""
    headers = {"Accept": "application/json"}
    data = None
    if method != "GET":
        if not _CSRF:
            code, text, _ = _http("GET", "/admin/api/session")
            assert code == 200, f"Session failed: {code} {text}"
            _CSRF.append(json.loads(text)["csrf_token"])
        headers["X-CSRF-Token"] = _CSRF[0]
        headers["Content-Type"] = "application/json"
        data = json.dumps(body if body is not None else {}).encode("utf-8")
    code, text, _ = _http(method, f"/admin/api{path}", data=data, headers=headers)
    try:
        parsed = json.loads(text) if text else {}
    except ValueError:
        parsed = {}
    return code, parsed, text


def _wait_finished(run_id: str, tries: int = 180) -> dict:
    """Poll the run page's details until the run ends, and return them."""
    for _ in range(tries):
        code, details, text = _admin("GET", f"/runs/{run_id}")
        assert code == 200, f"Run details failed: {code} {text}"
        if details["run"]["status"] in FINISHED:
            return details
        time.sleep(1.0)
    raise AssertionError(f"Run {run_id} didn't finish: {details['run']['status']}")


def _full_logs(run_id: str) -> dict[tuple[str, str], str]:
    """Every step's whole log, read in one go (no cursors yet)."""
    shown: dict[tuple[str, str], tuple[str, str | None]] = {}
    _poll_admin_api(run_id, shown)
    return {key: text for key, (text, _) in shown.items()}


def _job_log(logs: dict[tuple[str, str], str]) -> str:
    return "\n".join(logs.values())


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
    details = _wait_finished(run_id)
    return run_id, details["run"]["status"], _job_log(_full_logs(run_id))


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


def _create_token(name: str, role: str) -> str:
    """Create a bearer token through the admin API, and return it."""
    code, created, text = _admin("POST", "/tokens", {"name": name, "role": role})
    assert code == 201, f"Expected 201 creating the {role} token, got {code} {text}"
    assert created["token"]["role"] == role, created
    value = created["value"]
    assert re.fullmatch(r"actci_[A-Za-z0-9_-]+", value), "Unexpected token format"
    # Act-CI keeps only the hash: the list never shows the value.
    code, _, listing = _admin("GET", "/tokens")
    assert code == 200 and name in listing and value not in listing
    return value


def _add_repo(name: str, git_url: str, secrets_text: str = "") -> dict:
    """Register a repository through the admin API, and return it."""
    code, repo, text = _admin(
        "POST",
        "/repos",
        {
            "name": name,
            "git_url": git_url,
            "credential_type": "none",
            "default_image": "node:20-bookworm-slim",
            "timeout_seconds": 180,
            "secrets_text": secrets_text,
        },
    )
    assert code == 200 and repo["name"] == name, f"Adding {name} failed: {code} {text}"
    return repo


PAGE_ACCEPT = {"Accept": "text/html,application/xhtml+xml"}


def packaged_build_id(check_output: str) -> str:
    """The build ID ``check_packaged_build`` printed."""
    found = re.search(r"Web interface build ([0-9a-f]{8,64}) in \S+ is complete", check_output)
    assert found, check_output
    return found.group(1)


def _check_pages(build_id: str, page_patterns: list[str], run_id: str, repo_id: int) -> None:
    """Every page URL serves the image's index.html; unknown URLs get the right 404."""
    for pattern in page_patterns:
        path = pattern.format(run_id=run_id, repo_id=repo_id)
        code, html, headers = _http("GET", path, headers=PAGE_ACCEPT)
        low = {k.lower(): v for k, v in headers.items()}
        assert code == 200, f"{path}: {code}"
        assert low.get("content-type", "").startswith("text/html"), (path, low)
        assert low.get("x-act-ci-build") == build_id, (path, low.get("x-act-ci-build"), build_id)
        assert '<div id="root">' in html and f'content="{build_id}"' in html, path
    # An unknown page: the app's "Page not found" page, with a 404 status.
    code, html, _ = _http("GET", "/no-such-page-level3", headers=PAGE_ACCEPT)
    assert code == 404 and '<div id="root">' in html, (code, html[:200])
    # Unknown API URLs stay JSON, even for a browser.
    for path in ("/api/v1/no-such-thing", "/admin/api/no-such-thing"):
        code, text, _ = _http("GET", path, headers=PAGE_ACCEPT)
        assert code == 404 and '<div id="root">' not in text, (path, code, text[:200])
        json.loads(text)
    code, session, _ = _admin("GET", "/session")
    assert code == 200 and session["build_id"] == build_id, session
    print(f"==> Verified {len(page_patterns)} page URLs serve build {build_id}, and the 404s")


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


def _check_kept_artifacts(operator_token: str) -> None:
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
    _add_repo("artifact-repo", repo)
    viewer_token = _create_token("smoke-viewer", "viewer")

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
        checked = _exec("web", 'python -c "from act_ci.spa import check_packaged_build; check_packaged_build()"')
        print(checked)
        build_id = packaged_build_id(checked)
        page_patterns = _exec(
            "web",
            "python -c 'from act_ci.spa import SPA_PAGE_PATTERNS; print(*SPA_PAGE_PATTERNS, sep=chr(10))'",
        ).splitlines()
        assert "/" in page_patterns and "/runs/{run_id}" in page_patterns, page_patterns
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
                    "      - name: Print the secret (the logs must mask it)\n"
                    "        run: echo \"secret=${{ secrets.LEVEL3_SECRET }}\"\n"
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

        # 1. Create an operator token through the admin API, like the web interface
        raw_token = _create_token("smoke-operator", "operator")
        print("==> Created operator token via the admin API:", raw_token[:12] + "...")

        # 2. Add the fixture repo through the admin API, with a secret
        smoke_repo = _add_repo(
            "smoke-repo", "/data/fixtures/smoke-repo", f"LEVEL3_SECRET={SMOKE_SECRET}\n"
        )
        repo_id = smoke_repo["id"]
        code, _, repos_text = _admin("GET", "/repos")
        assert code == 200 and "smoke-repo" in repos_text
        listed = next(r for r in json.loads(repos_text)["repos"] if r["id"] == repo_id)
        assert listed["secret_keys"] == ["LEVEL3_SECRET"], listed
        assert SMOKE_SECRET not in repos_text, "The repo list shows a secret's value"
        print("==> Registered smoke-repo via the admin API; it shows the secret's name only")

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

        # 4. Watch the logs grow through the run page's incremental endpoints (ACT-43).
        final_ui_status = None
        shown: dict[tuple[str, str], tuple[str, str | None]] = {}
        for _ in range(120):
            details = _poll_admin_api(run_id, shown)
            st = details["run"]["status"]
            if st in FINISHED:
                final_ui_status = st
                break
            time.sleep(1.0)
        # After the run ends, one more update (late output), then the pieces add up to the logs.
        _poll_admin_api(run_id, shown)
        full = _full_logs(run_id)
        job_log = _job_log(full)
        for line in job_log.splitlines():
            if "ADMIN_PROBE" in line:
                print("   ", line.strip())
        if final_ui_status != "passed":
            print("==> Run error:", details["run"].get("error_message"))
            for (job, step), text in full.items():
                print(f"--- {job} / {step}\n{text}")
        assert "ADMIN_PROBE_BLOCKED" in job_log, "The job's admin page check didn't pass"
        assert final_ui_status == "passed", f"Expected passed, got {final_ui_status}"
        assert full, "No step logs"
        for key, text in full.items():
            got = shown.get(key, ("", None))[0]
            assert got == text, f"Live updates differ for {key[0]}/{key[1]}"
        assert "LEVEL3_SMOKE_WORKFLOW_OK" in job_log
        assert "secret=" in job_log and SMOKE_SECRET not in job_log, "The secret wasn't masked"
        code, report, report_text = _admin("GET", f"/runs/{run_id}/report")
        assert code == 200 and "artifacts" in report, report_text
        print(f"==> Verified incremental log updates for {len(shown)} steps, with the secret masked")

        # Every page URL serves the image's build (the run and repo pages with real IDs).
        _check_pages(build_id, page_patterns, run_id, repo_id)

        # The firewall blocks private addresses by default, but not the internet.
        probes = _probe_results(job_log)
        print("==> Network probes:", probes)
        assert probes.get(net_targets[0]) in BLOCKED_CODES, probes
        assert probes.get(net_targets[1]) in BLOCKED_CODES, probes
        assert probes.get(net_targets[2]) == "open", probes
        assert probes.get(net_targets[3]) in BLOCKED_CODES, probes
        assert "LEVEL3_CACHE_STATUS_204" in job_log, "The job couldn't reach the cache proxy"
        assert probes.get("dns") == "ok", probes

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
        assert SMOKE_SECRET not in mcp_log_body, "MCP logs show the secret"
        print("==> Verified run status & logs over MCP (/mcp)")

        # 5b. Allow the gateway for this repository: now the job can reach it.
        code, saved, text = _admin(
            "PUT", f"/repos/{repo_id}", {"job_allowed_networks": [gateway]}
        )
        assert code == 200, f"Saving the allowed network failed: {code} {text}"
        assert saved["job_allowed_networks"] == [f"{gateway}/32"], saved
        assert saved["secret_keys"] == ["LEVEL3_SECRET"], "An edit lost the saved secret"
        status2, log2 = _run_and_wait(auth_hdr)
        probes2 = _probe_results(log2)
        print("==> Network probes with the gateway allowed:", probes2)
        assert status2 == "passed", status2
        assert probes2.get(net_targets[0]) == "open", probes2
        assert probes2.get(net_targets[1]) in BLOCKED_CODES, probes2
        print("==> Verified the job firewall and a repository's allowed network")

        # 5c. Kept artifacts through the artifact proxy, and get_run_failures (ACT-36, ACT-35)
        _check_kept_artifacts(raw_token)

        # 5d. A run started from the web interface can be stopped from it.
        code, started, text = _admin("POST", "/runs", {"repo": "smoke-repo", "ref": "main"})
        assert code == 200 and not started["merged_into_existing"], f"{code} {text}"
        stop_id = started["run"]["id"]
        code, stopping, text = _admin("POST", f"/runs/{stop_id}/cancel")
        assert code == 200, f"Stopping the run failed: {code} {text}"
        stopped = _wait_finished(stop_id)
        assert stopped["run"]["status"] == "cancelled", stopped["run"]
        print("==> Verified a web interface run can be stopped")

        # 6. The activity log recorded the API and MCP calls with the operator token.
        code, activity, text = _admin("GET", "/activity?limit=200")
        assert code == 200, f"Activity failed: {code} {text}"
        ours = [e for e in activity["entries"] if e["token_name"] == "smoke-operator"]
        assert {"api", "mcp"} <= {e["source"] for e in ours}, ours
        assert any(e["run_id"] == run_id for e in ours), ours
        assert raw_token not in text
        print(f"==> Verified the activity log ({len(ours)} entries for smoke-operator)")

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
