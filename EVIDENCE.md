# Act-CI — Verification Evidence & Architecture Report

## 1. Latest Release (v0.1.6)

Release run [`46331308587`](https://github.com/Oni-giri/act-ci/actions/runs/46331308587) on commit `3b4e6d7`, 2026-11-30:

| Check | Result |
| --- | --- |
| Level 1 | **PASS** (`106 passed`) |
| Level 2 | **PASS** (`3 passed`, real DinD daemon) |
| Level 3 | **PASS** (Compose stack smoke test) |
| Published image | `ghcr.io/oni-giri/act-ci:0.1.6@sha256:123662be16bbf6eb073aa93042a91b38437dfc3f8bfcffe53d89f8c4040fb4ea` (`linux/amd64` + `linux/arm64`) |
| Level 4 | **PASS, but not for 0.1.6:** it installs the image pinned by the Umbrel store package, which was `ghcr.io/oni-giri/act-ci:0.1.5@sha256:729e1288f8f21585489020e080826e32bdc5415c5aa244c6aa18dcc8d59f4335` |

- **Not verified:** the 0.1.6 image has not been through Level 4 on umbrelOS.
- **Reused tag:** `v0.1.6` was first pushed on `5496fef` (run `46331125821`, image digest `sha256:50265783514d11f548679d0d629c73953a2a04a9cf6eecdc4029d503eb18787c`), then moved to `3b4e6d7`. Use the digest in the table.

---

## 2. v0.1.0 Evidence Table

_Recorded for v0.1.0 and kept as a historical record. Test counts, run IDs and image digests in this table are from that release._

| Check | Command | Result | Environment & Architecture |
| --- | --- | --- | --- |
| **Level 1 — Exhaustive API & MCP Permission Matrix + Route/Tool Completeness Guard** | `.venv/bin/pytest tests/test_level1_core_security.py -k "matrix" -v` | **PASS** (65/65 cases; adding an `/api/*` route or MCP tool without a matrix entry fails suite) | Local container (`linux/amd64`, Python 3.11) & GitHub Actions Ubuntu 26.04 VM (`linux/amd64`, Python 3.12, run `45716684958`) |
| **Level 1 — Private-Run Canary Leak Test** | `.venv/bin/pytest tests/test_level1_core_security.py -k "canary" -v` | **PASS** (canary in private overlay + logs never appears across any API route or MCP tool for `viewer` token; status remains readable) | Local container (`linux/amd64`) & GitHub Actions VM (`linux/amd64`) |
| **Level 1 — Token Lifecycle & Admin Boundary** | `.venv/bin/pytest tests/test_level1_core_security.py -k "tokens_shown_once" -v` | **PASS** (shown once on POST, only SHA-256 hash in SQLite, `last_used_at` updates, revoked rejected `401`, admin routes reject any bearer token `403`) | Local container (`linux/amd64`) & GitHub Actions VM (`linux/amd64`) |
| **Level 1 — Secrets Encrypted at Rest & Log Masking** | `.venv/bin/pytest tests/test_level1_core_security.py -k "secrets_encrypted" -v` | **PASS** (Fernet ciphertext on disk, raw/URL-encoded/base64 secret values masked as `***` and absent from all API/MCP/UI responses) | Local container (`linux/amd64`) & GitHub Actions VM (`linux/amd64`) |
| **Level 1 — Append-Only Audit Log** | `.venv/bin/pytest tests/test_level1_core_security.py -k "audit_log" -v` | **PASS** (every API & MCP read/write/denial creates an audit row; SQLite `BEFORE UPDATE`/`BEFORE DELETE` triggers abort tampering) | Local container (`linux/amd64`) & GitHub Actions VM (`linux/amd64`) |
| **Level 1 — Full Suite (Single Command)** | `.venv/bin/pytest -m "not docker" -v` | **PASS** (`74 passed` in ~11s, including `act --help` v0.2.98 flag verification, JSON stream parser, stub runner queue/timeout, Web UI & CSRF) | Local container (`linux/amd64`) & GitHub Actions VM (`linux/amd64`) |
| **Level 2 — Passing & Failing Commits, Repo Workflow Unchanged, Overlay + Replacement Workflow, Callback POST, Post-Run Cleanup** | `ACT_CI_TEST_DOCKER_HOST=tcp://127.0.0.1:23750 pytest tests/test_level2_docker_runner.py -k "passing_failing" -v` | **PASS** (exact commit SHA checked out, passing commit → `passed`, failing commit → `failed` with step log, overlay + replacement workflow → `passed` with secret masked, callback received `{run_id, status}`, workspace deleted & `docker ps -a` empty) | Isolated `docker:27.2.0-dind` daemon on Ubuntu 26.04 VM (`linux/amd64`, run `45719436439`) |
| **Level 2 — Per-Run Timeout Kill, Running Job Cancel, and Two-Run Sequential Slot Queue** | `ACT_CI_TEST_DOCKER_HOST=tcp://127.0.0.1:23750 pytest tests/test_level2_docker_runner.py -k "timeout_and_cancel" -v` | **PASS** (hanging step killed at 8s → `timed_out`; live container stopped on cancel → `cancelled`; two concurrent runs with identical job names ran sequentially `run_b.started_at >= run_a.finished_at`; `docker ps -a` empty after each) | Isolated `docker:27.2.0-dind` daemon on Ubuntu 26.04 VM (`linux/amd64`, run `45719436439`) |
| **Level 2 — Workflow with Postgres Service Container** | `ACT_CI_TEST_DOCKER_HOST=tcp://127.0.0.1:23750 pytest tests/test_level2_docker_runner.py -k "postgres_service" -v` | **PASS** (`postgres:16-alpine` service container started healthy, job step connected on port `5432`, all job/service containers & networks removed afterward) | Isolated `docker:27.2.0-dind` daemon on Ubuntu 26.04 VM (`linux/amd64`, run `45719436439`) |
| **Level 3 — Plain Docker Compose Stack Smoke Test (Not Umbrel Verification)** | `python3 scripts/level3_smoke_test.py` | **PASS** (started `web` + `docker` DinD via `docker compose`; created token via UI, registered fixture repo via UI, triggered run via REST API, polled live log endpoint & UI detail HTML, read status & logs via HTTP MCP `/mcp`, verified `docker ps -a` empty. Since ACT-50 the script does the UI steps through `/admin/api` and checks that every page URL serves the image's React build; that version hasn't been recorded here yet) | Plain Docker Compose on Ubuntu 26.04 VM (`linux/amd64`, run `45719436439`) |
| **Level 4 (Static) — Official Umbrel App Linter (`--check-images`), `docker compose config`, `git diff --check`, Multi-Arch Digest Inspection** | `npm run lint:apps -- yakitori-act-ci --check-images` / `docker compose config` / `git diff origin/master...HEAD --check` / `docker buildx imagetools inspect` | **PASS** (`0 error(s), 1 warning(s)` — expected `access.privileged` warning on `docker` DinD sidecar; both `ghcr.io/oni-giri/act-ci:0.1.0@sha256:1ea8f5...` and `docker:27.2.0-dind@sha256:d1d6d5...` verified `linux/amd64` + `linux/arm64`) | Local container (`linux/amd64`) & Ubuntu 26.04 VM (`linux/amd64`, run `45723290377`) |
| **Level 4 (Containerized umbrelOS 2.0.2) — Install via `umbreld`, Fresh-Install Checklist (1–6), and Update Path (`0.1.0` → `0.1.1`)** | `python3 act-ci-repo/scripts/level4_umbrelos_verify.py` (driving `umbreld client appStore.addRepository.mutate`, `apps.install.mutate`, `apps.state.query`, `apps.logs.query`, `apps.restart.mutate`, `apps.update.mutate`) | **PASS**: (1) Opens on Umbrel port `8755`, internal `8080` unexposed; (2) `/` and `/tokens` return `302` to Umbrel `:2000/app-auth`; (3) `/api/v1/repos` & `/mcp` return `401` without token and `200` with bearer token; (4) Nested DinD booted and full workflow run `run_df84620628c84b0d` **passed** inside installed app; (5) Tokens, encrypted repos, and run history persisted across `apps.restart.mutate`; (6) Settled logs clean; Update `0.1.0` → `0.1.1` via `apps.update.mutate` preserved auth & data. | Containerized `ghcr.io/getumbrel/umbrelos:2.0.2` (`linux/amd64`, run `45723290377`) |

---

## 3. Untested Items & What Would Be Needed to Test Them

_Recorded for v0.1.0. See section 1 for what v0.1.6 did not cover._

1. **Physical Umbrel Hardware Device & `linux/arm64` Runtime Execution:**
   - *Status:* Multi-arch OCI manifests (`linux/amd64` and `linux/arm64`) were built via QEMU/Buildx and verified with `docker buildx imagetools inspect`, and all Level 4 lifecycle checks (including a live nested DinD `act` workflow run) were executed inside containerized `umbrelOS 2.0.2` on `amd64`. However, no physical Umbrel device (such as an Umbrel Home or Raspberry Pi 4/5 running `arm64`) was connected in this session.
   - *What is needed:* SSH + Umbrel login access (or Umbrel 2.0 MCP connection) to a physical `amd64` or `arm64` Umbrel device on LAN/Tailscale to run `rsync` + `sudo umbreld client apps.install.mutate --appId yakitori-act-ci` and complete browser interactive sign-in on hardware.
2. **Interactive Browser Click-Through of Umbrel's `:2000/app-auth` Cookie Handoff:**
   - *Status:* In Level 4 (`umbrelOS 2.0.2`), we verified that unauthenticated requests to `:8755/` and `:8755/tokens` redirect (`302`) to `http://127.0.0.1:2000/app-auth?origin=host&app=yakitori-act-ci&path=...`, while `/api/*` and `/mcp` bypass cookie auth via `PROXY_AUTH_WHITELIST` and enforce Act-CI bearer tokens. Web UI HTML forms, CSRF checks, and live JS polling were tested directly in Levels 1 and 3. (Since ACT-50 the UI is a React app on `/admin/api`; `scripts/level4_umbrelos_verify.py` now checks that every page URL and `/admin/api` need Umbrel's login, with or without a bearer token. Not run yet.)
   - *What is needed:* A browser session logged into an onboarded Umbrel UI (`:2000`) to click the app tile on the Umbrel home screen and exercise the cookie-authenticated proxy redirect end to end.
3. **Cloning Private GitHub Repositories via Real GitHub SSH Deploy Key:**
   - *Status:* `GIT_ASKPASS` (HTTPS token) and `GIT_SSH_COMMAND` (SSH deploy key) code paths, `0600` temp file handling outside the workspace, immediate post-fetch wipe, and secret masking are unit-tested, and real HTTPS cloning from GitHub (`https://github.com/Oni-giri/act-ci.git`) ran in Level 4. Cloning an actual private repository over SSH `git@github.com:...` with a live deploy key was not run against GitHub.
   - *What is needed:* A test private GitHub repository and a read-only SSH deploy key pair.

---

## 4. Decisions, Assumptions & Known Gaps

- **Naming & Repositories:**
  - App source & workflow repository: [`https://github.com/Oni-giri/act-ci`](https://github.com/Oni-giri/act-ci)
  - Published multi-arch image: `ghcr.io/oni-giri/act-ci:0.1.6@sha256:123662be16bbf6eb073aa93042a91b38437dfc3f8bfcffe53d89f8c4040fb4ea` (v0.1.0 was `ghcr.io/oni-giri/act-ci:0.1.0@sha256:1ea8f527fdcf38d003adf4f22b15e00a312a23bca97cafb2eb2d5cb7125df5f9`)
  - Umbrel App Store package: [`yakitori-act-ci/`](https://github.com/Oni-giri/yakitoris-app-store/tree/master/yakitori-act-ci) on `master` in `Oni-giri/yakitoris-app-store`.
- **Sidecar Isolation Without Host Networking:**
  - `onedev` in `getumbrel/umbrel-apps` uses `docker:27.2.0-dind` with `privileged: true` and `network_mode: host`. For Act-CI, we kept `docker:27.2.0-dind` (`privileged: true`, pinned by tag + multi-arch digest) and shared only a dedicated Unix socket directory (`${APP_DATA_DIR}/data/dind-run:/var/run/dind`) between `docker` and `web`, **without** `network_mode: host` and **never** mounting Umbrel's host `/var/run/docker.sock`. Furthermore, Act-CI passes `--container-daemon-socket -` to `nektos/act` (v0.2.98) so workflow job containers do not receive the sidecar's Docker socket, unless the server sets `ACT_CI_ALLOW_DIND_JOBS=1` **and** the repository's **Allow Docker inside workflow jobs** toggle is on. The Umbrel package leaves that variable unset (off); the standalone `docker-compose.yml` sets it to `1`, with the toggle still off by default for each repository.
- **Core-Layer RBAC & Defense-in-Depth:**
  - Authorization lives in `CiService` (`src/act_ci/service.py`), called identically by `/api/v1/*` and `/mcp`. Even though `tools/list` hides `trigger_run` and `cancel_run` from `viewer` tokens, calling `tools/call` directly with a `viewer` token still hits `CiService._require_role` and is denied (`403` / `-32003`) and logged in `audit_logs`.
  - Admin UI routes live at `/`, `/runs*`, `/repos*`, `/tokens*`, `/activity` (since ACT-50 also `/impact`, `/github`, `/backup` and the app's JSON under `/admin/api`; all outside `PROXY_AUTH_WHITELIST: "/api/*,/mcp,/mcp/*"`), and an explicit router dependency rejects any request carrying an `Authorization` header (`403`), preventing bearer tokens from ever reaching admin routes even if someone accesses the container directly outside Umbrel.
- **Known v1 Gaps (Aligned with Spec & Roadmap):**
  - Single execution slot (`slot-0`) with FIFO queue; parallel multi-slot / multi-host runners are deferred to roadmap.
  - `act` runs in copy mode (`-C`, no `--bind`) with `--no-cache-server`; cross-run `actions/cache` and `actions/upload-artifact` persistence are out of scope for v1.
  - Because `act` runs in copy mode without bind mounts, workflows that inspect repository files inside job steps should include `- uses: actions/checkout@v4` (just like standard GitHub-hosted workflows), whereas workflows running inline shell commands work with or without checkout.
