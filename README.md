<p align="center">
  <img src="assets/icon.svg" width="120" height="120" alt="Act-CI Logo">
</p>

# Act-CI

Self-hosted GitHub Actions CI service powered by [`nektos/act`](https://github.com/nektos/act), packaged as a one-click [umbrelOS](https://umbrel.com/) app.

Act-CI runs `.github/workflows` locally against an isolated Docker-in-Docker sidecar. It has **no inbound GitHub integration** (no OAuth app, no webhooks, no public endpoints): it clones repositories using optional read-only credentials, and runs are triggered from its browser UI, REST API, or built-in Model Context Protocol (MCP) server over your LAN or Tailscale network.

> **Security notice:** Act-CI runs a privileged Docker-in-Docker sidecar container and executes workflow code from the repositories and overlays you run. Never mount the host Docker socket; install Act-CI only on an Umbrel or server you trust and keep it behind Umbrel's login and a private network (LAN / Tailscale).

---

## Install

### On Umbrel

1. Open the **App Store** on your Umbrel.
2. Add the community app store containing `yakitori-act-ci` (or open it directly once synced).
3. Install **Act-CI** and click **Open**.
   - Umbrel's own login protects the browser UI and all admin routes automatically.
   - Only `/api/*` and `/mcp` are exempted from Umbrel's cookie proxy (`PROXY_AUTH_WHITELIST`), where Act-CI enforces named bearer-token authentication and role-based access control.
   - All mutable data lives under `${APP_DATA_DIR}/data`, and encryption/CSRF secrets are deterministically derived per install in `exports.sh` via `derive_entropy`. No `.env` editing or SSH is needed.

### Standalone with Docker Compose (VPS / Home Server)

To run the published multi-arch image without building locally (recommended for a VPS or home server), use [`docker-compose.vps.yml`](docker-compose.vps.yml) and follow the [VPS deployment, Tailscale/HTTPS, backup, update, and rollback guide](docs/vps.md):

```bash
docker compose -p act-ci -f docker-compose.vps.yml up -d
```

To build from a local checkout instead:

```bash
docker compose up -d --build
```

Then open `http://localhost:8755`.

> **Warning:** Act-CI needs a Docker daemon that nothing else uses. Before and after each run, it **deletes every container** on that daemon, plus unused networks and volumes. The Compose files include a private one. If you run Act-CI another way, never set `ACT_CI_DOCKER_HOST` or `ACT_CI_DOCKER_HOSTS` to your own Docker or Podman. Act-CI ignores `DOCKER_HOST`.

### Who can open the admin pages

Anyone who can use the admin pages controls Act-CI, including every repository's secrets. Workflow jobs must never be able to open them, so Act-CI has two protections:

- **Separate networks:** in the included Compose files, jobs are on different networks from the web app. If you use your own Compose file, do the same: put each Docker sidecar on its own network, and keep `web` off it. Act-CI uses the sidecar's Docker through the shared socket file. The optional [dependency cache](#dependency-cache) proxy is the only other service on a jobs network, and it can only reach the cache.
- **Checks in the app:** without `ACT_CI_ADMIN_PASSWORD`, the admin pages only open if you connect directly from the same computer, using a local address such as `http://localhost:8755`. An SSH tunnel that ends on that computer works too. Other computers, other containers, other host names and requests that show they came through a proxy are refused. The only exception is a proxy listed in `ACT_CI_LOGIN_PROXIES`.

**If you use Tailscale Serve, Caddy, nginx or any other reverse proxy, set `ACT_CI_ADMIN_PASSWORD`.** Jobs may be able to reach a proxy on the same server, and some proxies don't show that they passed on a request. On Umbrel, keep **Require Umbrel login** on for Act-CI.

The API and MCP always need a bearer token.

Optional environment variables for standalone Linux / classic Docker deployments (unset on Umbrel, where Umbrel's own proxy handles authentication and isolates the app):

| Variable | Default (Compose / Python) | Purpose |
| --- | --- | --- |
| `ACT_CI_ADMIN_PASSWORD` | unset | **Recommended.** Requires a password to open the admin pages. `/api/*` and `/mcp` still use bearer tokens, and `/healthz` stays open. Without a password, see [Who can open the admin pages](#who-can-open-the-admin-pages). |
| `ACT_CI_LOGIN_PROXIES` | unset | Only used without a password. Proxies that **check logins themselves**, as a comma-separated list of IP addresses, networks such as `10.0.0.0/24`, or `gateway` for the container's default gateway. **Every request from these addresses can open the admin pages**, so never include an address that jobs can use. If the proxy runs on this computer, make sure jobs can't reach Act-CI through another one there. |
| `ACT_CI_PUBLISHED_HOST` | `ACT_CI_LISTEN_HOST` (`127.0.0.1`) in Compose / unset on Umbrel | Host address published by Compose. If set to a non-loopback address without `ACT_CI_ADMIN_PASSWORD`, Act-CI refuses to start. |
| `ACT_CI_ALLOW_DIND_JOBS` | `1` in Compose / `0` when unset | Enables the per-repository **Allow Docker inside workflow jobs** toggle on the Repos page (exposing the isolated DinD sidecar daemon and shared temp mounts to workflow steps). Disabled (`0`) when omitted on Umbrel. |
| `ACT_CI_DEFAULT_RUNNER_IMAGE` | `catthehacker/ubuntu:act-22.04` | Default runner image pre-filled for new repositories (for non-root GitHub Actions parity, use `ghcr.io/catthehacker/ubuntu:runner-24.04`). |
| `ACT_CI_CONCURRENT_JOBS` | `1` | Maximum concurrent jobs `act` runs within a workflow run. |
| `ACT_CI_CACHE_MAX_MB` | `0` (off) | Maximum total size of saved dependency caches, in MiB, for example `5120`. In Compose, also set `COMPOSE_PROFILES=cache`. See [Dependency cache](#dependency-cache). |
| `ACT_CI_CACHE_DIR` | `/var/run/actci-cache` in Compose / unset | Folder shared only between `web` and the cache proxies. `web`'s cache server listens there, and each proxy writes the address jobs use to reach it. |
| `ACT_CI_CACHE_ADDRESS` | unset | Only for setups without a cache proxy. An IPv4 address on the server running Act-CI that jobs can reach, but that isn't public. Act-CI's cache server listens there, on a random port, instead of in `ACT_CI_CACHE_DIR`. |

### Dependency cache

This makes `actions/cache` work, and the built-in caching in actions such as `setup-go`, `setup-node` and `setup-python`. It's **off by default**.

**What it speeds up:** only downloads that workflows save with these actions, usually dependency installs such as `pip install` or `npm ci`. It doesn't keep tools, Docker images, build output or browsers between runs, and it doesn't make slow tests faster. In one test with `act`'s own cache, a run that installed Python and Node packages went from 59 s to 48 s.

**Cache API version:** it uses version 1 of GitHub's cache API, the same as `act`'s own cache server, so actions that work with `act`'s cache work here too. GitHub has moved to a newer API, and a future release of these actions may drop version 1. If that happens, pin the older action version, or turn the cache off.

**To turn it on with Compose**, set both of these, for example in `.env`, then run `docker compose up -d` again:

```bash
ACT_CI_CACHE_MAX_MB=5120
COMPOSE_PROFILES=cache
```

`COMPOSE_PROFILES=cache` starts a small cache proxy for each slot (`cache`, or `cache-0` and `cache-1` in `docker-compose.multi.yml`). Use the same profile when you stop the stack, or the proxies keep running. Without a proxy, runs go ahead without the cache, and the **Repositories** page says why. Without Compose, set `ACT_CI_CACHE_ADDRESS` instead.

- **Each repository has its own cache.** If you delete a repository or change its Git URL, its old cache is never used again.
- **Branches:** as on GitHub, a run of the latest commit on a branch saves to that branch's entries. It reads its branch's entries first, then the default branch's. Other branches never see them. Runs of the latest commit on the default branch save to the default branch's entries, which every branch can read. Act-CI checks which branch a commit is on with the Git server, not from what the run asked for. **Run the default branch after merging**, so new branches start with its cache.
- **Who can't save:** runs with an overlay or replacement workflow, runs of tagged commits, and runs that are cancelled, time out or go over their memory budget. They can still read the cache. Jobs in a run that can't save can share entries with each other, but those entries are deleted when the run ends. Other commits, including those only in pull requests from forks, can't use the cache at all.
- **Saving at the same time:** runs can save at the same time without replacing each other's entries. If they save the same key, the first one is kept.
- **Expiry:** entries are deleted after 7 days without use, or 30 days in total, checked every hour. As on GitHub, entries never change, so use a new key when the contents change.
- **Disk space:** all repositories share one limit. When saved entries go over it, the ones that haven't been used for longest are deleted first, from any repository. **So one repository that saves a lot can push out other repositories' entries.** Set the limit large enough for all of them. Each active run can also upload up to the same limit. Uploads are refused if they would leave less than 1 GiB of disk space free. Deleted entries that are still being downloaded use space until those downloads finish. If a cache can't be saved or used, the run continues without it.
- **Network:** jobs never reach the `web` container. Each slot's proxy is only on that slot's jobs network, and only passes requests on to `web`'s cache server through `ACT_CI_CACHE_DIR`. That server only answers cache requests. Each run gets a random token in its cache address, which is hidden in logs, and every request must include it. A run's token only works while the run is active, and only for its own repository's entries. Connections that don't send a valid token within 10 seconds are closed, and can't use the connections a run needs.
- **Clearing:** admins can clear every cache on the **Repositories** page.

Workflows should never cache secrets. Repositories allowed to use Docker can still affect later runs on that slot's Docker, which could also affect what those runs save, so only allow this for repositories you trust.

**Umbrel:** the Umbrel app doesn't include the cache proxy yet, so leave the cache off there.

---

## Adding a Repository

1. Open the Act-CI web UI and navigate to **Repos**.
2. Fill in:
   - **Name:** Short slug used in API and MCP calls (for example, `my-service`).
   - **Git URL:** HTTPS (`https://github.com/owner/repo.git`) or SSH (`git@github.com:owner/repo.git`) clone URL.
   - **Read-Only Clone Credential:**
     - *None* for public repositories.
     - *HTTPS Read-Only Token / PAT* (for example, a fine-grained GitHub Personal Access Token with read-only `Contents` access).
     - *SSH Read-Only Deploy Key* (private key for a repository deploy key without write access).
   - **Default Runner Image:** Container image mapped to `ubuntu-latest` / `ubuntu-24.04` / `ubuntu-22.04` / `ubuntu-20.04` (defaults to `catthehacker/ubuntu:act-22.04`).
   - **Per-Run Timeout:** Maximum run wall-clock duration in seconds before overdue containers are terminated (`timed_out`).
   - **Workflow Secrets:** Optional `KEY=VALUE` lines passed to `act`.
3. Click **Add Repository**.
   - Clone credentials and workflow secrets are encrypted at rest with Fernet (`AES-128-CBC` + `HMAC-SHA256`), never returned by any API or UI response, and automatically masked (`***`) in run logs.
4. Click **Run** next to any repository to queue an immediate run from `HEAD`, or use the **Runs** page to specify a branch, tag, commit SHA, or workflow file.

---

## Creating Bearer Tokens & Access Roles

1. Open **Tokens** in the web UI.
2. Enter a **Token Name** (for example, `coding-agent`) and choose a **Role**:

| Role | Capabilities |
| --- | --- |
| `operator` | Trigger runs (including overlays, replacement workflows, and `private` runs), cancel runs, list repos, and read all run statuses and logs. |
| `viewer` | List repos, list runs, read run status for all runs, and read logs of **non-private** runs only (`private: true` logs and overlays are forbidden). |

3. Click **Create Token** and copy the `actci_...` token immediately.
   - The plaintext token is shown **once**; only its `SHA-256` hash is stored in SQLite.
   - Every API and MCP request (reads and denials included) is recorded in the append-only **Activity** audit log.
   - Click **Revoke** at any time to immediately invalidate a token.

---

## Triggering & Reading Runs over the REST API

Set your base URL (for example `http://umbrel.local:8755`) and bearer token:

```bash
export ACT_CI_URL="http://umbrel.local:8755"
export ACT_CI_TOKEN="actci_..."
```

### List configured repositories

```bash
curl -sS -H "Authorization: Bearer $ACT_CI_TOKEN" \
  "$ACT_CI_URL/api/v1/repos"
```

### Connect your Git account once, then let agents register repos

On the **Repos** page, save a single **Git account connection** (a fine-grained GitHub token
with read-only *Contents*, or an SSH deploy key). It is encrypted at rest and used by every
repository whose credential is `global` (the default) — so you never paste a token per repo,
and agents never need to see it.

An `operator` token can then register a repository over the API or MCP with no secret at all:

```bash
curl -sS -X POST "$ACT_CI_URL/api/v1/repos" \
  -H "Authorization: Bearer $ACT_CI_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name": "my-service", "git_url": "https://github.com/me/my-service.git"}'
```

Registration is idempotent (same name + URL returns the existing repo) and is audited as
`repos.register`. It is limited to known forges (`github.com`, `gitlab.com`, `bitbucket.org`,
`codeberg.org`, `gitea.com`); anything else must be added in the UI. `viewer` tokens are
rejected. Workflow secrets and API keys are intentionally **not** accepted here — add those on
the Repos page yourself.

### Trigger a standard run

```bash
curl -sS -X POST "$ACT_CI_URL/api/v1/runs" \
  -H "Authorization: Bearer $ACT_CI_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "repo": "my-service",
    "ref": "main"
  }'
```

### Trigger a private run with overlay files, replacement workflow, and callback URL

Overlay files and a replacement workflow let coding agents run extra verification suites without committing them to the target repository. Setting `"private": true` hides logs and overlay contents from `viewer` tokens:

```bash
curl -sS -X POST "$ACT_CI_URL/api/v1/runs" \
  -H "Authorization: Bearer $ACT_CI_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "repo": "my-service",
    "ref": "a1b2c3d4",
    "private": true,
    "overlay": {
      "tests/test_agent_holdout.py": "def test_edge_case():\n    assert 2 + 2 == 4\n"
    },
    "replacement_workflow": "name: Holdout\non: [push]\njobs:\n  verify:\n    runs-on: ubuntu-latest\n    steps:\n      - run: pytest tests/test_agent_holdout.py\n",
    "callback_url": "http://agent-box.tailnet.ts.net:9000/ci-done"
  }'
```

When the run finishes, Act-CI `POST`s `{"run_id": "run_...", "status": "passed"}` to `callback_url`.

### Cancel outdated runs in the same group (opt-in)

When agents or developers push follow-up commits to the same pull request, pass an optional per-repository `group` (such as `"pr-42"`) together with `"cancel_outdated": true` to replace older queued or running runs in that group atomically:

```bash
curl -sS -X POST "$ACT_CI_URL/api/v1/runs" \
  -H "Authorization: Bearer $ACT_CI_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "repo": "my-service",
    "ref": "a1b2c3d4",
    "group": "pr-42",
    "cancel_outdated": true
  }'
```

Replaced runs end with status `cancelled`, record `replaced_by_run_id` and `error_message: "Replaced by run_..."`, and still deliver their `callback_url` notification. Both `group` and `cancel_outdated` are also supported by the MCP `trigger_run` tool.

> **Do not use `cancel_outdated` for deployments or release workflows.** Cancelling a running job stops its containers immediately and does **not** roll back side effects it already performed.

### Poll status, fetch logs, or cancel

```bash
# Run status
curl -sS -H "Authorization: Bearer $ACT_CI_TOKEN" \
  "$ACT_CI_URL/api/v1/runs/run_0123456789abcdef"

# Structured job/step logs
curl -sS -H "Authorization: Bearer $ACT_CI_TOKEN" \
  "$ACT_CI_URL/api/v1/runs/run_0123456789abcdef/logs"

# Cancel a queued or running job
curl -sS -X POST -H "Authorization: Bearer $ACT_CI_TOKEN" \
  "$ACT_CI_URL/api/v1/runs/run_0123456789abcdef/cancel"
```

---

## Connecting Coding Agents via MCP

Act-CI exposes a Streamable HTTP MCP server at `/mcp` using the same bearer tokens. The `tools/list` response automatically filters tools to match the token's role (`viewer` vs `operator`), and all RBAC rules are enforced in the core service layer:

- `list_repos` *(viewer, operator)*
- `register_repo` *(operator: name + URL only, inherits the Git account connection)*
- `list_recent_runs` *(viewer, operator)*
- `get_run_status` *(viewer, operator)*
- `get_run_log` *(viewer: non-private runs only; operator: all runs)*
- `trigger_run` *(operator)*
- `cancel_run` *(operator)*

### Example MCP Client Configuration

```json
{
  "mcpServers": {
    "act-ci": {
      "type": "http",
      "url": "http://umbrel.local:8755/mcp",
      "headers": {
        "Authorization": "Bearer actci_..."
      }
    }
  }
}
```

### Example Direct JSON-RPC Call

```bash
curl -sS -X POST "$ACT_CI_URL/mcp" \
  -H "Authorization: Bearer $ACT_CI_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/call",
    "params": {
      "name": "trigger_run",
      "arguments": {
        "repo": "my-service",
        "ref": "main"
      }
    }
  }'
```

---

## Known Differences from GitHub-Hosted Runners

1. **Runner Container Images vs Full GitHub VMs:** GitHub's `ubuntu-latest` VMs bundle ~70 GB of SDKs and browsers. By default Act-CI maps `ubuntu-*` labels to `catthehacker/ubuntu:act-22.04` (configurable per repository). Workflows needing specialized toolchains should install them via `setup-*` actions or set a richer runner image on the repository.
2. **Copy Mode (No Host Bind Mounts):** Because jobs execute inside an isolated Docker-in-Docker sidecar container, Act-CI invokes `act` in its default **copy mode** (never `--bind`), and passes `--container-daemon-socket -` so untrusted workflow steps do not receive the DinD socket by default.
3. **Slots, Queue & Clean Runs:** By default, one isolated Docker daemon runs one workflow at a time, and other runs wait in a queue. `docker-compose.multi.yml` adds more. Before and after each run, Act-CI deletes every container, unused networks and **all volumes** on that run's Docker daemon, including `act`'s shared tool cache, so tools and packages from one run can't affect the next. If cleanup fails, the run doesn't start and the slot isn't used until it's clean. Repositories allowed to use Docker can control the daemon, including its images and build cache, so **only allow this for repositories you trust**.
4. **No GitHub Forge Tokens or Artifacts Server:** `GITHUB_TOKEN` is not automatically minted because Act-CI has no GitHub App/OAuth integration (pass read-only PATs as repo secrets if a workflow fetches private dependencies). `actions/upload-artifact` storage across runs isn't supported. `actions/cache` needs the optional [dependency cache](#dependency-cache).
5. **Host Architecture (`amd64` vs `arm64`):** Job containers run natively on your Umbrel's CPU architecture (`x86_64` on PC/home servers, `arm64` on Raspberry Pi 4/5). Workflows that download x86-only binaries without multi-arch support may need architecture-aware steps on ARM devices.
6. **Systemd / Kernel Modules:** Runner containers execute inside Docker-in-Docker rather than full VMs, so workflows requiring `systemctl`, custom kernel modules, or nested KVM are not supported.

---

## Running Automated Tests

### Level 1 (No Docker required — runs in seconds)

```bash
pytest -m "not docker" -v
```

### Level 2 (Real isolated Docker-in-Docker daemon + `act` v0.2.98)

> **Warning:** These tests delete every container on this Docker daemon, plus unused networks and volumes. Use a temporary one that nothing else needs.

```bash
ACT_CI_TEST_DOCKER_HOST=tcp://127.0.0.1:23750 pytest -m "docker" -v
```

The dependency cache test also needs `ACT_CI_TEST_CACHE_ADDRESS`: an IPv4 address on this computer that jobs in that Docker can reach. Without it, that test is skipped.

### Level 3 (Plain Docker Compose stack smoke test)

```bash
python3 scripts/level3_smoke_test.py
```
