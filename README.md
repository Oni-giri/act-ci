<p align="center">
  <img src="assets/icon.svg" width="120" height="120" alt="Act-CI Logo">
</p>

# Act-CI

Self-hosted GitHub Actions CI service powered by [`nektos/act`](https://github.com/nektos/act), packaged as a one-click [umbrelOS](https://umbrel.com/) app.

Act-CI runs `.github/workflows` locally against an isolated Docker-in-Docker sidecar. By default it has **no inbound GitHub integration** (no OAuth app, no webhooks, no public endpoints): it clones repositories using optional read-only credentials, and runs are triggered from its browser UI, REST API, or built-in Model Context Protocol (MCP) server over your LAN or Tailscale network. Optional, opt-in GitHub features can run new pull request commits and post results to GitHub: see [GitHub pull requests](#github-pull-requests-optional).

> **Security notice:** Act-CI runs a privileged Docker-in-Docker sidecar container and executes workflow code from the repositories and overlays you run. Never mount the host Docker socket; install Act-CI only on an Umbrel or server you trust and keep it behind Umbrel's login and a private network (LAN / Tailscale).

---

## Install

### On Umbrel

1. Open the **App Store** on your Umbrel.
2. Add the community app store containing `yakitori-act-ci` (or open it directly once synced).
3. Install **Act-CI** and click **Open**.
   - Umbrel's own login protects the browser UI and all admin routes automatically.
   - Only `/api/*` and `/mcp` are exempted from Umbrel's cookie proxy (`PROXY_AUTH_WHITELIST`), where Act-CI enforces named bearer-token authentication and role-based access control. The only exception is the optional GitHub webhook, `/api/v1/github/webhook`, which is off by default and checks GitHub's signature instead.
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

- **Separate networks:** in the included Compose files, jobs are on different networks from the web app. If you use your own Compose file, do the same: put each Docker sidecar on its own network, and keep `web` off it. Act-CI uses the sidecar's Docker through the shared socket file. The optional [dependency cache](#dependency-cache) and [artifact](#run-artifacts) proxies are the only other services on a jobs network, and they can only reach the cache and `act`'s artifact server.
- **Checks in the app:** without `ACT_CI_ADMIN_PASSWORD`, the admin pages only open if you connect directly from the same computer, using a local address such as `http://localhost:8755`. An SSH tunnel that ends on that computer works too. Other computers, other containers, other host names and requests that show they came through a proxy are refused. The only exception is a proxy listed in `ACT_CI_LOGIN_PROXIES`.

**If you use Tailscale Serve, Caddy, nginx or any other reverse proxy, set `ACT_CI_ADMIN_PASSWORD`.** Jobs may be able to reach a proxy on the same server, and some proxies don't show that they passed on a request. On Umbrel, keep **Require Umbrel login** on for Act-CI.

The API and MCP always need a bearer token.

The admin pages' own JSON endpoints, under `/admin/api`, follow the same rules as the pages and refuse bearer tokens. They're for the admin pages only: agents and scripts should use `/api/v1` or MCP. Requests there that change something also need the CSRF token from `/admin/api/session` (sent as `X-CSRF-Token`, with its cookie) and must come from the same site, and their bodies are limited to 1 MiB. These checks run before Act-CI reads the request body. The admin pages can't be shown inside another website (frame protection), so their buttons can't be clicked through a hidden frame.

While a run is active, its page updates every 1.5 seconds and receives only new log output, not the whole log again. Each update still masks secrets across the step's whole log, and a secret added during the run is hidden in steps already shown too. If the run is deleted or access is refused, the page stops updating and says why. If you're signed out, it says so, keeps what it showed and carries on once you sign in again.

Optional environment variables for standalone Linux / classic Docker deployments (unset on Umbrel, where Umbrel's own proxy handles authentication and isolates the app):

| Variable | Default (Compose / Python) | Purpose |
| --- | --- | --- |
| `ACT_CI_ADMIN_PASSWORD` | unset | **Recommended.** Requires a password to open the admin pages. `/api/*` and `/mcp` still use bearer tokens, and `/healthz` stays open. Without a password, see [Who can open the admin pages](#who-can-open-the-admin-pages). |
| `ACT_CI_LOGIN_PROXIES` | unset | Only used without a password. Proxies that **check logins themselves**, as a comma-separated list of IP addresses, networks such as `10.0.0.0/24`, or `gateway` for the container's default gateway. **Every request from these addresses can open the admin pages**, so never include an address that jobs can use. If the proxy runs on this computer, make sure jobs can't reach Act-CI through another one there. |
| `ACT_CI_PUBLISHED_HOST` | `ACT_CI_LISTEN_HOST` (`127.0.0.1`) in Compose / unset on Umbrel | Host address published by Compose. If set to a non-loopback address without `ACT_CI_ADMIN_PASSWORD`, Act-CI refuses to start. |
| `ACT_CI_ALLOW_DIND_JOBS` | `0` in `docker-compose.vps.yml`, `docker-compose.multi.yml` and when unset / `1` in `docker-compose.yml` | Enables the per-repository **Allow Docker inside workflow jobs** toggle on the Repos page (exposing the isolated DinD sidecar daemon and shared temp mounts to workflow steps). **Jobs of a repository with it on can probably take over the server**, including the master key, the database and every repository's secrets, because the sidecar is privileged. Only allow it for repositories you fully trust. Disabled (`0`) when omitted on Umbrel. `docker-compose.multi.yml` set it to `1` up to 0.2.1, so check this when you update. |
| `ACT_CI_JOB_ALLOWED_NETWORKS` | unset | Private IP addresses or networks that **every** repository's jobs may reach, separated by commas, such as `192.168.1.20, 10.0.5.0/24`. See [What jobs can reach on the network](#what-jobs-can-reach-on-the-network). |
| `ACT_CI_DEFAULT_RUNNER_IMAGE` | `catthehacker/ubuntu:act-22.04` | Default runner image pre-filled for new repositories (for non-root GitHub Actions parity, use `ghcr.io/catthehacker/ubuntu:runner-24.04`). |
| `ACT_CI_CONCURRENT_JOBS` | `1` | How many jobs of one run `act` runs at the same time. Each extra job needs its own RAM, so measure first: see [Running a run's jobs in parallel](#running-a-runs-jobs-in-parallel). |
| `ACT_CI_PRUNE_UNTIL` | `168h` | How long an image can go unused before image cleanup (every 6 hours) deletes it from a slot's Docker. An image counts as used when a run creates a container from it, so an image used at least once a week is never deleted. An image no run has used yet counts from when Act-CI first saw it. Images in use are never deleted. Unused build cache older than this is also deleted. |
| `ACT_CI_RAM_BUDGET_MB` | unset | RAM in MB that all running runs may share. Set it together with `ACT_CI_CPU_BUDGET` to enforce [RAM and CPU limits](#ram-and-cpu-limits). |
| `ACT_CI_CPU_BUDGET` | unset | CPU cores that all running runs may share. |
| `ACT_CI_DEFAULT_RUN_RAM_MB` | `4096` | RAM limit for a run when nothing else sets one (only with a budget). |
| `ACT_CI_DEFAULT_RUN_CPUS` | `2` | CPU limit for a run when nothing else sets one (only with a budget). |
| `ACT_CI_GITHUB_POLL_SECONDS` | `60` | How often Act-CI checks GitHub for new pull request commits, in seconds (at least 15). Only used for repositories with **Run new PR commits** turned on. |
| `ACT_CI_CACHE_MAX_MB` | `0` (off) | Maximum total size of saved dependency caches, in MiB, for example `5120`. In Compose, also set `COMPOSE_PROFILES=cache`. See [Dependency cache](#dependency-cache). |
| `ACT_CI_CACHE_DIR` | `/var/run/actci-cache` in Compose / unset | Folder shared only between `web` and the cache and artifact proxies. `web`'s cache server and artifact relay listen there, and each proxy writes the address jobs use to reach it. |
| `ACT_CI_RUN_WAIT_MAX_SECONDS` | `300` | The longest one [wait for a run](#wait-for-a-run-to-finish) call may wait, in seconds. Longer requests are lowered to this. |
| `ACT_CI_RUN_WAIT_MAX_WAITERS` | `100` | How many wait calls may wait at the same time (each token at most 10). Calls over the limit return the current status at once. `0` turns waiting off. |
| `ACT_CI_CACHE_ADDRESS` | unset | Only for setups without a cache proxy. An IPv4 address on the server running Act-CI that jobs can reach, but that isn't public. Act-CI's cache server listens there, on a random port, instead of in `ACT_CI_CACHE_DIR`. |
| `ACT_CI_ARTIFACTS_MAX_MB` | `0` (off) | Keep the files runs upload with `actions/upload-artifact`, up to this many MiB in total, for example `2048`. Also starts `act`'s artifact server. In Compose, also set `COMPOSE_PROFILES=artifacts`. See [Run artifacts](#run-artifacts). |
| `ACT_CI_ARTIFACTS_RUN_MAX_MB` | `100` | The most one run can keep, in MiB. Never more than `ACT_CI_ARTIFACTS_MAX_MB`. |
| `ACT_CI_ARTIFACTS_DAYS` | `7` | Days after a run ends that its artifacts are deleted. `0` keeps them until newer runs need the room. |
| `ACT_CI_ARTIFACTS_VIEWER_DOWNLOAD` | `0` | `1` lets viewer tokens download kept artifacts, not only list them. Act-CI can't hide secrets inside artifact files (such as Playwright traces with logins), so by default only operators and admins download them. |
| `ACT_CI_RUNNER_BUILD_MAX_MB` | `8192` | The largest runner image Act-CI uses when it [builds one from a repository](#build-the-runner-image-from-the-repository), in MiB. A larger image is deleted, and the repository's setting decides whether the run uses the default runner image or fails. `0` means no limit. |

On Linux with glibc (as in the image), Act-CI fixes glibc's `malloc` mmap and trim thresholds at 128 KiB when it starts, so memory freed after reading large logs goes back to the system. `MALLOC_MMAP_THRESHOLD_`, `MALLOC_TRIM_THRESHOLD_` or those `GLIBC_TUNABLES`, if set, are kept instead.

### What jobs can reach on the network

Each Docker sidecar in the included Compose files has a firewall for jobs. Jobs can use DNS and the internet, but not:

- private networks: `10.0.0.0/8`, `172.16.0.0/12` and `192.168.0.0/16`, which includes this server through its Docker networks
- the tailnet and carrier-grade NAT: `100.64.0.0/10`
- link-local addresses, including cloud metadata: `169.254.0.0/16` (`169.254.169.254`) and `fe80::/10`
- IPv6 unique local addresses: `fc00::/7`, including `fd00:ec2::254` and Tailscale's IPv6 addresses

If a workflow needs a private service, such as a package server on your LAN, list its address in the repository's **Private networks jobs may reach** field on the Repos page. Use `ACT_CI_JOB_ALLOWED_NETWORKS` for addresses every repository may reach, such as a private registry mirror. Before each run, Act-CI tells the sidecar which networks that run may reach. If the sidecar doesn't confirm within 20 seconds, the run fails without starting.

Limits:

- Jobs can still reach this server's public IP addresses, like anything else on the internet.
- When a run uses the [dependency cache](#dependency-cache), Act-CI also lets its jobs reach the cache's address on its one TCP port (usually the slot's cache proxy). You don't need to add an exception for it. Everything else on that network stays blocked.
- In the same way, while Act-CI [keeps run artifacts](#run-artifacts), each run's jobs may reach the slot's artifact proxy on its one TCP port. Fork pull request runs don't get this, so they can't upload artifacts.
- Job containers of repositories not allowed to use Docker inside workflow jobs run without the `NET_RAW` capability (act's `--container-cap-drop NET_RAW`), so they can't send hand-made packets. In those jobs `ping` doesn't work, nor do other tools that need raw sockets, such as `tcpdump`, `arping` or `nmap`'s SYN scan. act applies this to job containers only: service containers and Docker container actions may keep `NET_RAW`. Jobs of repositories allowed to use Docker keep it.
- Jobs of a repository allowed to use Docker inside workflow jobs can turn the firewall off. None of the checks below apply to them.
- For every other run, act is started with `--container-options-policy restrict`, and Act-CI also checks what act will run (after overlay files and a replacement workflow are written) and refuses the run before act starts if it asks for more access. Without a chosen workflow, only the workflows whose `on:` includes the run's event (`push` if none) are checked, plus the local reusable workflows they call; a workflow whose `on:` can't be read is checked anyway. The checks:
  - `options` of a job `container` or a service: only `--shm-size`, `--memory`/`-m`, `--memory-swap`, `--memory-reservation`, `--memory-swappiness`, `--cpus`, `--cpu-shares`/`-c`, `--cpuset-cpus`, `--cpuset-mems`, `--cpu-period`, `--cpu-quota`, `--blkio-weight`, `--pids-limit`, `--ulimit`, `-e`/`--env`, `--user`/`-u`, `--workdir`/`-w`, `--hostname`/`-h`, `--domainname`, `--tmpfs` (not over `/`, `/proc`, `/sys`, `/dev`, `/run` or `/var/run`), `--label`/`-l`, `--entrypoint`, the `--health-*` options, `--stop-signal`, `--stop-timeout`, `--add-host`, `--dns*`, `--expose`, `--platform`, `--name`, `--network-alias`, `--ipc` (`host`, `private`, `shareable` or `none`), `--init`, `--read-only` and `--no-healthcheck`. `--ipc=host`, which Playwright recommends for Chromium, is fine: jobs run on the slot's Docker sidecar, so `host` is the sidecar's own IPC namespace, not the server's. Everything else, such as `--privileged`, `--cap-add`, `--network`, `--pid`, `--device`, `--security-opt`, `--userns`, `-v` and `--mount`, is refused.
  - `volumes` of a job `container` or a service: only named volumes (`name:/path`) and anonymous ones (`/path`). Folders of the Docker host, such as its Docker socket, are refused.
  - Expressions in `options`, `volumes` or keys, and a `container` or service set by one expression. `container: ${{ matrix.image }}` is allowed when every value of `image` in the job's `matrix` (including `include` entries) is plain text, because then it can only name an image; otherwise write `container: {image: ${{ matrix.image }}}`.
  - Local reusable workflows (`./.github/workflows/...`) are checked too. Reusable workflows from other repositories are allowed, but Act-CI can't check them: act fetches them itself, and only act's `--container-options-policy restrict` limits their containers. Fork pull request runs refuse them.
  - Expressions used as keys anywhere in a workflow (act evaluates them, and `${{ insert }}` can add a whole `container`).
  - act itself ignores flags in the repository's `.actrc` that would give jobs more access or read files outside the run, such as `--privileged`, `--container-options`, `--network`, `--userns`, `--container-cap-add` or `--secret-file`. It still follows `-W`/`--workflows`, so Act-CI refuses an `.actrc` that sets `-W`, `--workflows`, `-C` or `--directory`, or uses environment variables (`$`). Choose the workflow when you start the run instead.
  - YAML that act could read differently from Act-CI, such as YAML tags (`!!binary`), merge keys (`<<`) and repeated keys.
- If the sidecar can't set up its firewall, it stops, and Compose restarts it. If only IPv6 rules fail, it turns IPv6 off for jobs.
- If you use your own Compose file, copy the sidecar's start-up script, including the part between `# >>> act-ci job firewall` and `# <<< act-ci job firewall`. Without it, jobs aren't blocked, and approved fork pull request runs fail without starting. The umbrelOS app needs the same change in its own Compose file.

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
- **Network:** jobs never reach the `web` container. Each slot's proxy is only on that slot's jobs network, and only passes requests on to `web`'s cache server through `ACT_CI_CACHE_DIR`. That server only answers cache requests. Each run gets a random token in its cache address, which is hidden in logs, and every request must include it. A run's token only works while the run is active, and only for its own repository's entries. Connections that don't send a valid token within 10 seconds are closed, and can't use the connections a run needs. The [job firewall](#what-jobs-can-reach-on-the-network) lets jobs reach only the proxy's address and port, and only for runs that use the cache.
- **Clearing:** admins can clear every cache on the **Repositories** page.

Workflows should never cache secrets. Repositories allowed to use Docker can still affect later runs on that slot's Docker, which could also affect what those runs save, so only allow this for repositories you trust.

**Umbrel:** the Umbrel app doesn't include the cache proxy yet, so leave the cache off there.

### Run artifacts

Act-CI can keep the files a workflow uploads with `actions/upload-artifact` (v3 and v4), such as Playwright traces and screenshots, so you can download them after the run. It's **off by default**.

**To turn it on with Compose**, set both of these, for example in `.env`, then run `docker compose up -d` again (with the cache too, use `COMPOSE_PROFILES=cache,artifacts`):

```bash
ACT_CI_ARTIFACTS_MAX_MB=2048
COMPOSE_PROFILES=artifacts
```

`COMPOSE_PROFILES=artifacts` starts a small artifact proxy for each slot (`artifacts`, or `artifacts-0` and `artifacts-1` in `docker-compose.multi.yml`). It needs Act-CI 0.4.0 or newer: with an older image, the `artifacts` service restarts again and again (`executable file not found`). Without a proxy, runs go ahead, but jobs can't upload artifacts and the run's log says why.

- **Where they come from:** `act`'s artifact server stores uploads in the run's temporary folder. When the run ends, whether it passed, failed, was cancelled or timed out, Act-CI copies them to `artifacts/` in the data folder. A v4 artifact is one zip file; a v3 artifact is kept file by file. The run's log gets a **Keep artifacts** step that says what was kept.
- **Upload limit:** `act`'s artifact server has no size limit of its own, and it writes into the data folder, next to the database. So while a run's jobs upload, Act-CI counts what they send through the slot's relay and closes their connections once it passes `ACT_CI_ARTIFACTS_RUN_MAX_MB` (plus 5% and 1 MiB for the HTTP around it): that upload fails, later ones in the run are refused, and the log gets an **Artifact upload limit** step. Act-CI also measures the upload folder every 2 seconds; when it's over that size, holds more than 20,000 files and folders, or the disk has less than 256 MiB free, uploads are stopped the same way, and where jobs reach `act` directly (without the relay), `act` is stopped and the run fails.
- **Limits:** each run keeps up to `ACT_CI_ARTIFACTS_RUN_MAX_MB` (100 MiB) and 2,000 files. Sizes are counted while copying. A file that doesn't fit isn't kept at all, copying stops there, and the run page says the artifacts were cut. When kept artifacts would go over `ACT_CI_ARTIFACTS_MAX_MB`, the oldest runs' artifacts are deleted to make room, but never for a file that's then not kept because it's over the run's limit. If the disk fills up, copying stops and the run still finishes normally.
- **Deleted:** `ACT_CI_ARTIFACTS_DAYS` (7) days after the run ends (checked every hour), when its repository is removed, and oldest first when newer runs need room. If you turn keeping off, artifacts already kept stay until they expire.
- **Downloads:** the run page lists them, as do `GET /api/v1/runs/{run_id}/artifacts` and the MCP tool `list_run_artifacts`. Each file has a `download_url`; API and MCP clients download it with their bearer token. Access is the same as the run's logs (viewers can't see a private run's artifacts), with one more rule: **viewer tokens can list artifacts but not download them**, unless you set `ACT_CI_ARTIFACTS_VIEWER_DOWNLOAD=1`. Logs are masked, but artifact files can't be: Playwright traces, for example, record the requests a test made, including logins and cookies. Operators and admins can always download them. Files are always sent as downloads (`Content-Disposition: attachment`, `X-Content-Type-Options: nosniff`), never shown as a page.
- **Secrets:** Act-CI hides secrets in logs, but it can't hide them inside artifact files. Don't upload files that contain secrets, and keep viewer downloads off if traces or reports might hold them.
- **Only safe files are kept:** symlinks, special files and names with `..` or control characters are skipped.
- **Fork pull requests:** fork pull request runs, and reruns of their failed jobs, keep no artifacts, their jobs get no route to the proxy, and `act` starts no artifact server for them (unless `ACT_CI_ARTIFACT_SERVER=1`).
- **Partial runs** (one job, or a [rerun of failed jobs](#rerun-only-the-failed-jobs)) keep their own artifacts, under their own run.
- **Backups** don't include kept artifacts. After a restore, artifacts whose files aren't in the data folder are dropped from the list.
- **Network:** `act`'s artifact server runs inside the `web` container and listens only on its loopback address (port `34567` plus the slot number). Jobs never reach `web`: each slot's proxy is only on that slot's jobs network, and passes connections through `ACT_CI_CACHE_DIR` to a relay in `web` that only connects to that port. `act` checks every request itself: each run gets its own token, and v4 upload and download links are signed. The [job firewall](#what-jobs-can-reach-on-the-network) lets jobs reach only the proxy's address and port, and only while keeping artifacts is on.
- **Without Compose** (no `ACT_CI_CACHE_DIR`), `act` chooses the artifact server's address itself, so it only works where jobs can reach the server running Act-CI. `ACT_CI_ARTIFACT_SERVER=1` starts the artifact server without keeping artifacts, as before.
- **Umbrel:** the Umbrel app doesn't include the artifact proxy yet, so leave this off there.

### Reading long logs

A step log over 2,000 lines (or 100 KB) shows only the lines in view, so the browser's own find can't see the rest. Use **Find in log** above it instead: it searches every line, shows how many lines match, and Enter or Shift+Enter jumps to the next or previous one. **Open as text** opens the whole log, masked, as plain text in a new tab, where the browser's find and save work. In **Plain output** it opens the whole run's log, in the order the steps ran.

---

## Adding a Repository

1. Open the Act-CI web UI and go to **Repositories**.
2. Fill in:
   - **Name:** Short slug used in API and MCP calls (for example, `my-service`).
   - **Git URL:** HTTPS (`https://github.com/owner/repo.git`) or SSH (`git@github.com:owner/repo.git`) clone URL.
   - **Read-Only Clone Credential:**
     - *None* for public repositories.
     - *HTTPS Read-Only Token / PAT* (for example, a fine-grained GitHub Personal Access Token with read-only `Contents` access).
     - *SSH Read-Only Deploy Key* (private key for a repository deploy key without write access).
   - **Default Runner Image:** Container image mapped to `ubuntu-latest` / `ubuntu-24.04` / `ubuntu-22.04` / `ubuntu-20.04` (defaults to `catthehacker/ubuntu:act-22.04`).
   - **Build the runner image from the repository:** optional, off by default, see [Build the runner image from the repository](#build-the-runner-image-from-the-repository).
   - **Per-Run Timeout:** Maximum run wall-clock duration in seconds before overdue containers are terminated (`timed_out`).
   - **Workflow Secrets:** Optional `KEY=VALUE` lines passed to `act`.
   - **Max Active Runs** and **Queue Priority:** optional, see [Sharing the queue fairly](#sharing-the-queue-fairly).
   - **Cancel Outdated Branch Runs** and **Default Branch:** optional, off by default, see [Cancel outdated branch runs by default](#cancel-outdated-branch-runs-by-default-per-repository).
   - **Default branch only secrets:** The same, for deploy keys and anything a branch must not read. See [Secrets only for the default branch](#secrets-only-for-the-default-branch).
3. Click **Add repository**.
   - Clone credentials and workflow secrets are encrypted at rest with Fernet (`AES-128-CBC` + `HMAC-SHA256`), never returned by any API or UI response, and automatically masked (`***`) in run logs.
4. Click **Run HEAD** next to any repository to queue an immediate run from `HEAD`, or use **Run workflow** on the **Runs** page to specify a branch, tag, commit SHA, or workflow file.

### Secrets only for the default branch

Every run of a repository gets its secrets, whatever branch it runs. Anyone who can push a branch, or trigger a run with an `operator` token, can read them. For deploy keys and other secrets a branch must not read, put them in **Default branch only secrets**, or tick them under that box when editing the repository.

A run gets these secrets only if the commit it checked out is the latest commit on the repository's default branch. Act-CI asks the Git server (`git ls-remote`) just after checkout; the ref someone asked for doesn't count. Runs of other branches, tags and older commits don't get them, and neither do runs with an overlay or a replacement workflow. The run's log says which secrets it didn't get and why. Other secrets work as before.

---

## Creating Bearer Tokens & Access Roles

1. Open **API tokens** in the web UI.
2. Enter a **Token Name** (for example, `coding-agent`) and choose a **Role**:

| Role | Capabilities |
| --- | --- |
| `operator` | Trigger runs (including overlays, replacement workflows, and `private` runs), cancel runs, list repos, set repository and workflow RAM and CPU limits, and read all run statuses and logs. |
| `viewer` | List repos, list runs, read run status for all runs, and read logs of **non-private** runs only (`private: true` logs and overlays are forbidden). |

3. Click **Create token** and copy the `actci_...` token immediately.
   - The plaintext token is shown **once**; only its `SHA-256` hash is stored in SQLite.
   - Every API and MCP request (reads and denials included) is recorded in the append-only **Activity** audit log.
   - Click **Revoke** at any time to immediately invalidate a token.

---

## Sharing the Queue Fairly

By default, queued runs start oldest first. Two optional settings share the queue between agents and repositories. Without them, the queue works as before.

| Setting | Where | Default | Effect |
| --- | --- | --- | --- |
| **Max active runs** | Each repository (Repos page) and each operator token (Tokens page) | blank (no limit) | Most runs of that repository, or started with that token, that run at the same time. Other runs wait and runs from others go first. |
| **Queue priority** | Each repository and each operator token | `0` | A whole number from -10 to 10. A run's priority is its repository's plus its token's. Each point lets a run go ahead of runs queued up to 10 minutes earlier. |

- Priority is a head start, not a strict order, so low priority runs still reach the front. A large run that has waited `ACT_CI_MAX_SKIP_WAIT_SECONDS` still gets space saved for it, as before.
- Only runs that are running count toward a limit, so cancelled runs, slots waiting for a failed cleanup, and runs failed by a restart never use it up. Runs started from the admin UI have no token, so only their repository's limit applies.
- Queued runs show why they wait in `wait_reason`, for example "Waiting for this repository's limit of 2 active runs". Reasons never name other runs that a viewer may not see.
- `GET /api/v1/repos` and the MCP `list_repos` tool show each repository's `max_active_runs` and `queue_priority`. Change them on the Repos page.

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

### Run only one job

Pass `"job"` with a job ID from the workflow to run just that job (Act-CI passes it to `act -j`). Jobs it `needs` run too. The MCP `trigger_run` tool and the **Run workflow** form in the UI have the same option.

```bash
curl -sS -X POST "$ACT_CI_URL/api/v1/runs" \
  -H "Authorization: Bearer $ACT_CI_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"repo": "my-service", "ref": "a1b2c3d4", "job": "unit-tests"}'
```

A job ID starts with a letter or `_` and uses only letters, digits, `-` and `_` (up to 100 characters); anything else is refused. `act` 0.2.98 runs one job at a time, so only one job can be chosen.

These runs are **partial**: the API, MCP, callback and UI show `"partial": true` and the job, so a pass only means that job passed. A partial pass doesn't clear **Needs you**.

### Rerun only the failed jobs

When a run finished and some of its jobs failed, rerun just those jobs: the **Rerun failed jobs** button on the run page, `POST /api/v1/runs/<run_id>/rerun-failed`, or the MCP `rerun_failed_jobs` tool. Operators and admins can do this, like **Re-run commit**.

```bash
curl -sS -X POST -H "Authorization: Bearer $ACT_CI_TOKEN" \
  "$ACT_CI_URL/api/v1/runs/run_0123456789abcdef/rerun-failed"
```

- **One partial run per failed job.** `act` runs one job per `-j`, so each failed job gets its own [run of one job](#run-only-one-job), queued like any other run. The response lists the failed `jobs` and the new `runs`.
- **Jobs it `needs` run again too,** even ones that passed, so their outputs exist. Jobs that were skipped because a job they need failed aren't rerun: use **Re-run commit** for a full result.
- **Same commit and inputs.** Each new run uses the original's exact commit SHA (never the branch's newer commits), workflow, event, private flag, overlay files, replacement workflow and group. A rerun of a pull request run gets the same pull request event, and the same trust: Act-CI treats it like the run it reruns.
- **Same checks as a new run.** Secrets marked default branch only, Docker inside jobs, RAM and CPU limits, drain mode and the fair queue all apply as they do now, not as they did for the original run. A recent passing result is never reused.
- **Fork pull request runs can't be rerun**: each run needs an admin to approve its commit on the GitHub page. A branch run whose commit is also a fork pull request's (for example after a fast-forward merge) can be: like **Re-run commit**, the rerun fails before its jobs start unless that commit is still the head of one of the repository's branches.
- **Commit statuses:** with [commit statuses](docs/github.md) on, a rerun posts `pending` while it waits and reports under the same pull request context (`act-ci/pr/...`) as the run it reruns, with its job added.
- **All or nothing:** the new runs are queued together, so two clicks at once can't both start reruns.
- **Timed-out runs:** the jobs that were still running when the run timed out count as failed, so they're rerun too.
- **Only workflow jobs are rerun.** When a run failed outside its jobs (act or Act-CI itself reported an error), there's nothing to rerun: use **Re-run commit**.
- **Links both ways.** Each new run is partial, with `"rerun_of_run_id"` and `"partial_reason": "partial — reruns failed jobs of run run_…"`. Reading the original run (`GET /api/v1/runs/<id>`, MCP `get_run_status`, [`wait_for_run`](#wait-for-a-run-to-finish), the run page) lists its `reruns`.
- **With other features:** a rerun of a scheduled run isn't counted as the schedule's run (it has no `schedule_id`), it builds the [runner image](#build-the-runner-image-from-the-repository) like the original would, and it keeps its own [artifacts](#run-artifacts).
- **Errors:** a run that is still queued or running, a run where no job failed (for example it failed before `act` started), more than 20 failed jobs, or failed jobs of this run that are still being rerun are refused with a message saying why.

### Reuse a recent passing result (opt-in)

This is **off by default**. To turn it on for a repository, edit it on the **Repos** page and set **Reuse a recent passing result** to a number of hours (1 to 168; 0 turns it off).

When it's on, Act-CI checks each run **after checkout and before `act` starts**, because a branch or tag only becomes a commit then. If an identical run passed within that many hours, the new run doesn't run anything. It ends as `passed` with `"reused": true` and `"reused_from_run_id"` pointing to the original (the callback also includes `reused_from_run_id`). The run page links to the original and has a **Run again** button that always runs.

Everything below must match. It's kept as one keyed hash (HMAC-SHA256 with a key derived from the master key), so secrets, overlays and workflow text are never stored in clear:

- repository and clone URL, commit, workflow path, event and chosen job
- overlay files and the replacement workflow
- the secrets the run really gets, so a run that doesn't get [default branch only secrets](#secrets-only-for-the-default-branch) never reuses one that did
- the runner image name and its image ID on the slot's Docker, and the `act` and Act-CI versions
- RAM and CPU limits, Docker-in-jobs, concurrent jobs, the artifact server setting and the timeout
- the privacy setting: private runs only reuse private runs, and standard runs only standard ones
- the [job firewall](#what-jobs-can-reach-on-the-network) and the private networks the run may reach
- what the run may do with the [dependency cache](#dependency-cache): off, read only, or which entries it saves to
- for GitHub pull request runs, the pull request's number, branches and head repository

**Never for fork pull requests.** Approved fork runs always run, and their results are never reused by other runs.

Only runs that really ran and passed are reused, never a reused result. If the runner image isn't on the slot yet, or `act --version` can't be read, the run just runs.

**Never for deployments.** A run always runs if its event is `deployment`, `deployment_status` or `release`, if a workflow it uses has an `environment:` key, or if a workflow's file name or `name:` mentions deploy, release or publish. Act-CI can't spot every deployment, so pass `"reuse": false` (API and MCP) for anything else that changes the outside world, or leave reuse off for that repository.

> **The same commit doesn't always give the same result.** Actions referenced by tag, such as `actions/checkout@v4`, can change without your commit changing, and so can other container images a workflow uses (`container:`, `services:`, `docker://` steps), downloaded packages and any outside service a workflow calls. Reuse assumes none of this changed. Pin actions to a commit SHA, or leave reuse off when that matters.

### Cancel outdated branch runs by default (per repository)

Turn on **Cancel outdated branch runs** for a repository on the Repos page (off by default). Then, without the request asking:

- A run on a branch gets the branch name as its `group` (a branch name that isn't a valid group name, such as `feat+x` or one over 128 characters, gets a cleaned-up name plus a short hash), and replaces older queued or running runs of the **same branch, workflow and event**. Runs of other workflows, branches and repositories are left alone.
- Runs with overlay files or a replacement workflow never replace other runs and are never replaced, and a private run and a public run never replace each other (this also applies to a request with its own `group`).
- An identical request (same repository, ref, workflow, event, group, `private`, `callback_url` and limits, with no overlay or replacement workflow) **merges** into the run already waiting in the queue: the response is that run, with `"merged_into_existing": true`. Queued runs fetch the branch when they start, so they test the newest commit either way.
- Runs on `HEAD`, `main`, `master`, the repository's **Default branch** setting, tags and commit SHAs are **never cancelled**, because they may deploy. Act-CI can't tell a tag from a branch by its name alone, so it treats `refs/tags/...`, `refs/pull/...`, names that look like versions (`v1.2`, `2.0.1`) and hex commit SHAs as "not a branch". Write a branch as `refs/heads/NAME` to make it clear.
- A request with its own `group` cancels older runs in that group, except runs on the refs above.
- [GitHub pull request runs](docs/github.md) use the group `pr-<number>`. Only a newer commit of the same pull request replaces them: a branch called `pr-7`, or a request that uses that group, never cancels a pull request run or merges into one, and a pull request run never cancels them.

A request can still choose: send `"cancel_outdated": false` or `"group": ""` to turn all of this off for one run, its own `group`, or `"cancel_outdated": true` to cancel as before. `GET /api/v1/repos` and the MCP `list_repos` tool show `cancel_outdated_branches` and `default_branch` for each repository.

### Poll status, fetch logs, or cancel

```bash
# Run status
curl -sS -H "Authorization: Bearer $ACT_CI_TOKEN" \
  "$ACT_CI_URL/api/v1/runs/run_0123456789abcdef"

# Structured job/step logs
curl -sS -H "Authorization: Bearer $ACT_CI_TOKEN" \
  "$ACT_CI_URL/api/v1/runs/run_0123456789abcdef/logs"

# Failed tests only: a small summary instead of the full logs
curl -sS -H "Authorization: Bearer $ACT_CI_TOKEN" \
  "$ACT_CI_URL/api/v1/runs/run_0123456789abcdef/failures"

# Cancel a queued or running job
curl -sS -X POST -H "Authorization: Bearer $ACT_CI_TOKEN" \
  "$ACT_CI_URL/api/v1/runs/run_0123456789abcdef/cancel"

# Kept artifacts (see "Run artifacts"), then download one file by its id
curl -sS -H "Authorization: Bearer $ACT_CI_TOKEN" \
  "$ACT_CI_URL/api/v1/runs/run_0123456789abcdef/artifacts"
curl -sS -OJ -H "Authorization: Bearer $ACT_CI_TOKEN" \
  "$ACT_CI_URL/api/v1/runs/run_0123456789abcdef/artifacts/12"
```

Each step keeps up to 2 MiB of log text. Act-CI stores it in small pieces, so saving new output takes the same time however long the log is. The first start after upgrading from 0.2.1 or older moves existing logs into this format once (about 1 s per 200 MiB of logs).

**Before upgrading from 0.2.1 or older:**

- **Free disk space:** the move happens in one transaction and needs free space on the data volume up to about the size of all saved logs (the size of `act_ci.db` is an upper bound). If the disk fills up, the move is undone and Act-CI doesn't start; free some space and start it again. Nothing is lost.
- **Back up the database first** (see [backups](docs/vps.md#3-backups-database-and-master-key)). After the move, 0.2.1 can't read the logs: if you go back to 0.2.1 with the upgraded database, every run shows an empty log. Restore the backup instead (see [rollback](docs/vps.md#5-rollback)); runs made after the upgrade are then lost.

**Where time and RAM go.** Each step in the logs has `duration_seconds` (empty while it runs; `act` reports whole seconds). In a run's `resources`, `sampled_peak_ram_bytes` is the most RAM the run's containers used at once, as `docker stats` shows it (without page cache the kernel can free). It's sampled every `ACT_CI_METRICS_SAMPLE_INTERVAL_SECONDS` (default 2), so very short spikes can be missed. When `measurement_source` is `cgroup_v2`, `peak_ram_bytes` is the cgroup's peak, which also counts page cache, so it's usually higher than the RAM the run needs. Single-run details also list `containers`, each with its sampled peak RAM and CPU. The run page shows the same figures.

### Wait for a run to finish

Instead of asking for a run's status again and again, wait for it in one call. It returns when the run finishes or after `timeout_seconds` (default 45, at most `ACT_CI_RUN_WAIT_MAX_SECONDS`, 300 unless changed; larger values are lowered). Any token that can read the run can wait for it. Over MCP, use the `wait_for_run` tool with `run_id` and `timeout_seconds`.

```bash
curl -sS -H "Authorization: Bearer $ACT_CI_TOKEN" \
  "$ACT_CI_URL/api/v1/runs/run_0123456789abcdef/wait?timeout_seconds=45"
```

The answer is short: `status`, `finished`, `conclusion` (the final status, once finished), `exit_code`, `error_message`, `duration_seconds`, `failed_jobs` (each with its first failed steps, up to 20 steps; hidden from viewer tokens on private runs, like the logs), and how the wait ended:

- `timed_out: true`: the time limit passed first. Call again to keep waiting.
- `wait_ended`: `finished`, `timeout`, or one of these, which return the current status without waiting: `too_many_waiters` (more than `ACT_CI_RUN_WAIT_MAX_WAITERS` calls, or 10 for one token, are waiting), `draining` (the run is queued and [drain mode](#drain-before-a-restart) is on, so it won't start yet), or `shutting_down`.

For a [partial run](#run-only-one-job), such as a [rerun of failed jobs](#rerun-only-the-failed-jobs), the answer also has `partial: true`, the `job`, and `rerun_of_run_id`, and its `hint` says a pass covers only that job. For a run whose failed jobs were rerun, `reruns` lists the new runs to wait for. A run that is replaced or cancelled, also by a newer pull request commit, ends the wait at once.

A JSON-RPC batch to `/mcp` can hold at most one `wait_for_run` call (and at most 100 calls), so one request never waits longer than the maximum; a `wait_for_run` sent as a notification (without an `id`) doesn't wait.

Many MCP clients and HTTP proxies stop a request after 60 to 120 seconds, so keep `timeout_seconds` below your client's limit and call again if needed. Waiting callers use no thread and don't load the database; Act-CI wakes them when a run ends, and checks each run again every 5 seconds in case it ended some other way. Turning on drain mode releases callers waiting for queued runs, and stopping Act-CI releases all of them, at once.

### Failed tests summary

`GET /api/v1/runs/{run_id}/failures`, the MCP tool `get_run_failures` and the run page list a failed run's failing tests: job, step, test name, file and line when known, and a short error. Act-CI reads them from the step logs, so the test output has to be in the log:

- `go test -json` lines (for example `go test -json ./...`), and plain `go test` output.
- JUnit XML printed to the log (for example `cat junit.xml` in a step with `if: always()`).
- Playwright's JSON report printed to the log (`npx playwright test --reporter=json`), and the failures Playwright's `list` and `line` reporters print.
- pytest's short summary (`FAILED tests/test_a.py::test_x - ...`), Jest, Vitest and `cargo test` failure output.

When the run's [artifacts are kept](#run-artifacts), JUnit XML, Playwright JSON and `go test -json` report files it uploaded are read too, also inside upload-artifact v4 zips (at most 20 reports of 16 MB each per run; a file that can't be read is skipped). A failed step with no recognised tests gets the last 30 lines of its log instead. The summary lists at most 50 tests, with errors cut to 600 characters, and is worked out when you ask for it, so it doesn't slow runs down. Once a run has finished, its summary is kept in memory and reused until its logs, kept artifacts or secrets change. Working one out takes at most about 3 seconds: if the logs and reports need longer, the summary has what was found so far, with `"incomplete": true` and `"truncated": true`. Zips whose list of files is longer than 1 MB aren't opened, and only stored or deflated files in a zip are read (upload-artifact's default), at most 64 MB in all per run. It follows the same rules as the logs: viewers can't read it for private runs, and secrets are masked. XML with a DTD is ignored.

### Drain before a restart

Restarting Act-CI fails every active run. To update without failing any, turn on **drain mode** first: no new runs start, active runs finish, and queued runs stay queued.

- **UI:** click **Drain** on the Runs page. The page shows how many runs are still active, then **Safe to restart**.
- **API:** `POST /api/v1/queue/drain` with `{"draining": true}` (operator tokens), and `GET /api/v1/queue` to see `active_runs`, `queued_runs` and `safe_to_restart` (any token).
- **MCP:** `set_drain_mode` and `get_queue_status`.
- **Signal:** `SIGUSR1` turns drain mode on and `SIGUSR2` turns it off, for example `docker compose kill -s SIGUSR1 web`.

```bash
curl -sS -X POST "$ACT_CI_URL/api/v1/queue/drain" \
  -H "Authorization: Bearer $ACT_CI_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"draining": true}'

# Wait until "safe_to_restart" is true, then restart or update Act-CI
curl -sS -H "Authorization: Bearer $ACT_CI_TOKEN" "$ACT_CI_URL/api/v1/queue"
```

While draining, queued runs show the `wait_reason` "Act-CI is draining". New runs can still be queued, including [GitHub pull request runs](docs/github.md) found by checks or webhooks; they start once draining ends. Drain mode is **not kept across a restart**: after the restart, queued runs start as normal, so a forgotten drain can't leave the queue stopped. Turning drain mode off also lets the queue continue.

### Scheduled runs

Admins can start runs at set times, for example a nightly run of `main`. Click **Schedules** next to a repository on the Repos page, then enter:

- **Cron (UTC):** a standard 5-field cron expression, always in **UTC**: minute, hour, day of month, month, day of week. For example `0 3 * * *` is 03:00 UTC every day, `30 1 * * 1-5` is 01:30 UTC Monday to Friday and `0 */6 * * *` is every 6 hours. Lists (`1,15`), ranges (`1-5`), steps (`*/20`), names (`MON`, `JAN`) and `@hourly`, `@daily`, `@weekly`, `@monthly` and `@yearly` work. When both day fields are set, a day matches if either one does, as in classic cron.
- **Ref** (branch, tag or commit), and optionally a **workflow file** and **event** (blank uses the same event as a run from the Runs page).

Runs must be at least 10 minutes apart, and a repository can have up to 20 schedules. Invalid expressions are refused with the reason. You can change, turn off or remove a schedule on the same page, and removing a repository removes its schedules.

- A scheduled run starts like a run from the Runs page: the fair queue, limits, default branch only secrets, outdated-run rules and the Docker-in-jobs setting all apply. It shows `schedule #N` as who triggered it, and its `schedule_id` in the API. It never [reuses an earlier result](#reuse-a-recent-passing-result-opt-in). If an identical run is already queued, the schedule joins it instead of queuing another.
- If the schedule's previous run is still queued or running, that time is skipped, so runs never pile up. The page shows why.
- Next and last run times are saved in the database, so schedules survive restarts. If Act-CI was off when a schedule was due, it starts **one** run when it's back, however many times were missed.
- [Drain mode](#drain-before-a-restart) holds schedules: no runs are queued while draining. A schedule that came due starts one run when draining ends or after the restart.
- Act-CI checks schedules every 30 seconds, so a run can start up to 30 seconds after its time. Schedules only run when the worker is on (`ACT_CI_ENABLE_WORKER`, on by default).

Changing schedules is admin only, on the web UI: API tokens can't do admin actions. Operator tokens can list them with `GET /api/v1/schedules` (optional `?repo=name`) or the MCP `list_schedules` tool.

---

## RAM and CPU limits

Each run gets a RAM limit and a CPU limit. Act-CI uses the first one that is set, in this order:

1. **Request:** `ram_mb` and `cpus` given when the run is started (API, MCP or the Runs page).
2. **Workflow:** the limit saved for the workflow file the run names, such as `.github/workflows/ci.yml`. It doesn't apply to runs that name no workflow or use a replacement workflow.
3. **Repository:** the repository's default limit.
4. **Server default:** `ACT_CI_DEFAULT_RUN_RAM_MB` and `ACT_CI_DEFAULT_RUN_CPUS`.

RAM and CPU are chosen separately, so a workflow can set only RAM and still use the repository's CPU limit. The run page shows where each limit came from.

Limits are only enforced when the server has a budget (`ACT_CI_RAM_BUDGET_MB` and `ACT_CI_CPU_BUDGET`). No limit can be higher than the budget, and Act-CI says so when you try to save one that is. Without a budget, limits are saved and shown but not enforced.

To set them, open **Repos** and click **Limits** next to a repository. Blank values clear a limit. Saving other repository settings never changes its limits.

Over the API, `operator` tokens can set limits and `viewer` tokens can read them. Each call replaces both values; a missing or `null` value clears it. Clearing both values of a workflow makes it use the repository's defaults again:

```bash
# Read a repository's limits, its workflow limits and the server budget
curl -sS -H "Authorization: Bearer $ACT_CI_TOKEN" "$ACT_CI_URL/api/v1/repos/my-service/limits"

# Repository default: 4 GB RAM, 2 CPUs
curl -sS -X PUT "$ACT_CI_URL/api/v1/repos/my-service/limits" \
  -H "Authorization: Bearer $ACT_CI_TOKEN" -H "Content-Type: application/json" \
  -d '{"ram_mb": 4096, "cpus": 2}'

# One workflow: 6 GB RAM, CPU from the repository default
curl -sS -X PUT "$ACT_CI_URL/api/v1/repos/my-service/limits" \
  -H "Authorization: Bearer $ACT_CI_TOKEN" -H "Content-Type: application/json" \
  -d '{"workflow": ".github/workflows/e2e.yml", "ram_mb": 6144}'
```

The MCP tools `get_resource_limits` and `set_resource_limits` do the same.

### Suggested RAM limits

The **Limits** page also suggests a RAM limit once a workflow has at least 10 comparable runs: the highest whole-run RAM peak plus 30%. Comparable runs have the same repository, workflow and event, passed or failed, had no overlay or replacement workflow, and ran every job (runs of only one job don't count). Only peaks measured by cgroup v2 count, never sampled ones, so suggestions need a RAM and CPU budget. A run that ran out of memory isn't used: it only shows that its limit was too low, and the page warns when that limit was as high as the suggestion.

Nothing is applied automatically. Click **Use** to save a suggestion as the workflow's RAM limit (or as the repository default for runs that named no workflow). The CPU limit stays as it is.

## Running a run's jobs in parallel

`ACT_CI_CONCURRENT_JOBS` sets how many jobs of one run `act` starts at the same time (its `--concurrent-jobs` option). It applies to every run on the server. The default, `1`, runs a run's jobs one after another. Jobs that wait for others with `needs` still wait, and each matrix entry is a separate job.

**RAM cost:** every job that runs at the same time has its own job container, plus any service containers and anything it starts, such as browsers or test workers. Peak RAM grows roughly with the number of jobs that overlap: with `2`, plan for about the sum of the two heaviest jobs that can run together. CPU is shared too. All of this stays inside the run's RAM and CPU limit when the server has a budget, so a run that fitted before can run out of memory. Without a budget, it uses the server's RAM directly.

**Measure before raising it:**

1. Run the workflow a few times with the current value. On each run page, note the duration and the **peak RAM**. Peaks are only exact (cgroup v2) when the server has a RAM and CPU budget; without one, they are sampled and can miss short spikes.
2. Compare the peak with the run's RAM limit (shown on the run page) and, without a budget, with the server's free RAM (for example `free -m` on the server).
3. Raise the value by one only if about twice the heaviest job still fits with some room to spare. If not, raise the run's RAM limit first (see [RAM and CPU limits](#ram-and-cpu-limits)), or leave it.
4. Restart Act-CI with the new value, run the same workflow again, and compare the duration and peak RAM. Keep the new value only if runs are faster and no run ran out of memory. Otherwise go back.

## Impact page

**Impact** shows, for the last 7, 30, 90 or 365 days:

- how long runs waited before starting (average, median, 95th percentile and longest),
- time at full capacity (every slot busy) and time with runs waiting in the queue,
- how many runs were replaced by a newer run (`cancel_outdated`),
- how many runs [reused a recent passing result](#reuse-a-recent-passing-result-opt-in) instead of running,
- an **estimated GitHub cost avoided**.

The estimate is off until you set a rate (US dollars per minute, such as the price of the GitHub-hosted runner you would otherwise use) and choose the repositories to count. Act-CI can't tell which repositories are private, and GitHub doesn't charge for public ones. Only completed work counts: jobs of runs that passed or failed, where every step finished, each rounded up to a full minute. Act-CI's own clone and cleanup steps, and cancelled, timed-out and replaced runs, don't count. GitHub's included minutes and your server's costs aren't subtracted, and jobs may take a different time on GitHub. The page lists these assumptions.

---

## GitHub pull requests (optional)

All off by default, and set up on the **GitHub** page. Full guide: [docs/github.md](docs/github.md).

- **Run new PR commits** (per repository): Act-CI checks GitHub for open pull requests and runs each new head commit once, with `cancel_outdated` and group `pr-<number>`. Uses a separate read-only token (*Pull requests: Read-only*).
- **Fork pull requests** never run on their own. An admin approves each new commit on the **GitHub** page, and Act-CI records who approved which commit. Approved fork runs get no secrets, no saved credentials, no Docker access, no private network exceptions (not even the server-wide ones) and no dependency cache, and Act-CI refuses fork code that asks act for more access. A fork commit can't be run any other way: runs asked for by hand (UI, API or MCP) refuse fork commits Act-CI has seen and, for repositories with **Run new PR commits** on, refs containing `pull/<number>`, and fork runs have no **Re-run commit** button. A run that checks out a known fork commit without approval fails, unless the Git server lists that commit as the head of one of the repository's branches (for example after a fast-forward merge). **Use a dedicated server for untrusted code**: the sidecars are privileged.
- **Webhook**: optional `POST /api/v1/github/webhook`, which answers `404` until you turn it on. Requests must be signed with your webhook secret. Expose only that path, never the whole app; on Umbrel it's already covered by `/api/*` in `PROXY_AUTH_WHITELIST`, so don't change the whitelist.
- **Post results** (per repository): posts `pending`, then `success`, `failure` or `error` to the tested commit as `act-ci/<workflow>` (`act-ci/pr/<workflow>` for PR runs). A run of only one job reports as `act-ci/<workflow>/<job>`, so it never replaces the whole workflow's result. Uses a separate token with only *Commit statuses: Read and write*. If GitHub can't be reached, the run's result doesn't change.

The GitHub tokens and the webhook secret are encrypted at rest, never given to workflows, and masked in logs.

---

## Connecting Coding Agents via MCP

Act-CI exposes a Streamable HTTP MCP server at `/mcp` using the same bearer tokens. The `tools/list` response automatically filters tools to match the token's role (`viewer` vs `operator`), and all RBAC rules are enforced in the core service layer:

- `list_repos` *(viewer, operator)*
- `register_repo` *(operator: name + URL only, inherits the Git account connection)*
- `get_resource_limits` *(viewer, operator)*
- `set_resource_limits` *(operator)*
- `list_recent_runs` *(viewer, operator)*
- `get_run_status` *(viewer, operator)*
- `get_run_log` *(viewer: non-private runs only; operator: all runs)*
- `wait_for_run` *(viewer, operator: waits until a run finishes, see [Wait for a run to finish](#wait-for-a-run-to-finish))*
- `get_run_failures` *(viewer: non-private runs only; operator: all runs)*: a failed run's failing tests in one small answer; see [Failed tests summary](#failed-tests-summary)
- `list_run_artifacts` *(viewer: non-private runs only; operator: all runs)*: names, sizes and a `download_url` for each kept file. MCP doesn't send the files; download them over HTTP with the same token.
- `trigger_run` *(operator)*
- `cancel_run` *(operator)*
- `rerun_failed_jobs` *(operator)*
- `get_queue_status` *(viewer, operator)*
- `set_drain_mode` *(operator)*
- `list_schedules` *(operator)*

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

### Build the runner image from the repository

This is **off by default**. Turn it on when editing the repository, with one of:

- **On; if the build fails, fail the run (recommended):** the run stops before any job starts, with the reason in the log.
- **On; if the build fails, use the default runner image:** the run goes on with the repository's **Default Runner Image**. The **Build runner image** step in the run's log shows as failed, with the reason and a `WARNING` line, but **the run can still pass**, without the tools the image would have added. Anyone reading only the result, such as an agent, won't notice.

Then add a Dockerfile at **`.act-ci/runner.Dockerfile`**. Before each run, Act-CI builds it on the run's slot Docker and uses the image instead of the default runner image, for the same `ubuntu-*` labels. Jobs with `container:` or other `runs-on` labels don't use it. A commit without the file uses the default runner image.

- **Build context:** the `.act-ci` folder only. `COPY` can't reach other files in the repository. The folder can't hold symbolic links or special files, and is limited to 64 MB and 1000 files and folders.
- **Rebuilds:** the image is tagged `act-ci-runner/<repository id>:<hash>`, where the hash covers every file in `.act-ci` (paths, contents and executable bits). Runs reuse the image until a file there changes. Changes elsewhere in the repository don't rebuild it. A base image tag that changes upstream doesn't either: pin versions, or change a file (even a comment) to rebuild.
- **Base image:** each build pulls its `FROM` image from the registry again (`docker build --pull`), so the slot needs to reach the registry, and an image a job put under that name on the slot isn't used.
- **Builder:** Docker's classic builder, as the Act-CI image has no BuildKit client. `# syntax=` lines and BuildKit-only features such as `RUN --mount` don't work.
- **Limits:** a build may take 30 minutes, and counts towards the run's timeout. With RAM and CPU budgets on (`docker-compose.multi.yml`), each build step gets the run's RAM (without swap) and CPUs, the build runs inside the run's whole-run limits too, and its RAM peak and CPU time count in the run's numbers. In `fallback` mode, a build killed for using too much RAM doesn't fail the jobs that then run with the default image. A built image larger than `ACT_CI_RUNNER_BUILD_MAX_MB` (8 GiB) is deleted and not used. Each slot keeps at most the 2 newest built images of a repository: older ones are deleted after each build, so a few pushes can't fill the slot's disk. A build can still use the disk while it runs, up to the size it reaches before it ends.
- **Security:** the build gets no secrets, clone credentials, build arguments, registry logins or host folders. Its steps use the sidecar's default network, so the [job firewall](#what-jobs-can-reach-on-the-network) and the run's allowed networks apply, as for jobs. Its output is in the run's log, with secrets masked.
- **Fork pull requests:** runs of untrusted fork code never build. They use the repository's **Default Runner Image**, and the log says so, so a fork can't put an image under a tag that later trusted runs would use.
- **Image cleanup:** the built image is kept while runs use it, like any other image, and deleted once no run has used it for `ACT_CI_PRUNE_UNTIL` (default 7 days), or when two newer builds of the repository replace it. The next run after that builds it again. Each slot builds its own copy. Removing a repository makes Act-CI forget the images it built for it, so they're never reused, and the same cleanup deletes them.
- **Repositories allowed to use Docker** control the slot's Docker, so they could change the image under a tag. Act-CI remembers the image it built for each tag on each slot and builds again if the tag points to another image, but such repositories can still change the build cache and other repositories' images on the same slot, so only turn Docker on for repositories you trust.

See [Runner images with tools preinstalled](docs/runner-images.md) for an example Dockerfile.

---

## Backup and restore

Open **Backup** in the admin pages and select **Download backup**, or run `python -m act_ci backup --out FILE` (`--out -` writes to standard output, for example `docker compose exec -T web python -m act_ci backup --out - > act-ci-backup.tar.gz`). Backups are safe to make while runs are active, and each one is recorded in the Activity log.

- **The master key is not in the backup**, so a stolen backup doesn't reveal your secrets. Back it up separately: it's `master.key` in the data folder, or `ACT_CI_MASTER_KEY` if you set it. Without it, the saved credentials and secrets in a backup can't be used. The Backup page shows where it is.
- Run artifacts and the dependency cache in the data folder aren't in the backup either. Schedules, rerun links and the other settings in the database are. After a restore, artifacts whose files aren't in the data folder are removed from the run pages.
- To restore, stop Act-CI and run `python -m act_ci restore FILE` with the same data folder and the master key in place. It checks the file's signature (made with a key derived from the master key, so a backup changed after it was made is refused), the database and the key before changing anything, refuses a backup from a newer Act-CI, and keeps the old database as `act_ci.db.before-restore-<time>` (with its `-wal` and `-shm` files, which are moved aside even when the database file itself is missing). The signature is checked before the database is copied out of the file.

See [backups and restore](docs/vps.md#3-backups-database-and-master-key) for the Docker Compose commands.

## Known Differences from GitHub-Hosted Runners

1. **Runner Container Images vs Full GitHub VMs:** GitHub's `ubuntu-latest` VMs bundle ~70 GB of SDKs and browsers. By default Act-CI maps `ubuntu-*` labels to `catthehacker/ubuntu:act-22.04` (configurable per repository). Workflows needing specialized toolchains should install them via `setup-*` actions or set a richer runner image on the repository. Because the tool cache is deleted after each run (see 3), `setup-*` steps download again every time; see [Runner images with tools preinstalled](docs/runner-images.md) for building an image with Go, Node.js and Playwright browsers already in it.
2. **Copy Mode (No Host Bind Mounts):** Because jobs execute inside an isolated Docker-in-Docker sidecar container, Act-CI invokes `act` in its default **copy mode** (never `--bind`), and passes `--container-daemon-socket -` so untrusted workflow steps do not receive the DinD socket by default.
3. **Slots, Queue & Clean Runs:** By default, one isolated Docker daemon runs one workflow at a time, and other runs wait in a queue. `docker-compose.multi.yml` adds more. Before and after each run, Act-CI deletes every container, unused networks and **all volumes** on that run's Docker daemon, including `act`'s shared tool cache, so tools and packages from one run can't affect the next. If cleanup fails, the run doesn't start and the slot isn't used until it's clean. The Repositories page shows each slot's state: ready, busy (with its run), cleaning up, unavailable (with the reason) or runner off. Repositories allowed to use Docker can control the daemon, including its images and build cache, so **only allow this for repositories you trust**.
4. **No GitHub Forge Tokens or Artifacts Server:** `GITHUB_TOKEN` is not automatically minted because Act-CI has no GitHub App/OAuth integration (the optional GitHub tokens are never given to workflows) (pass read-only PATs as repo secrets if a workflow fetches private dependencies). `actions/upload-artifact` files can be kept for download after the run (see [Run artifacts](#run-artifacts)), but not shared between runs. `actions/cache` needs the optional [dependency cache](#dependency-cache).
5. **Host Architecture (`amd64` vs `arm64`):** Job containers run natively on your Umbrel's CPU architecture (`x86_64` on PC/home servers, `arm64` on Raspberry Pi 4/5). Workflows that download x86-only binaries without multi-arch support may need architecture-aware steps on ARM devices.
6. **Systemd / Kernel Modules:** Runner containers execute inside Docker-in-Docker rather than full VMs, so workflows requiring `systemctl`, custom kernel modules, or nested KVM are not supported.

---

## Running Automated Tests

### Level 1 (No Docker required — runs in seconds)

```bash
pytest -m "not docker" -v
```

The browser tests are skipped in this run. They need the built web app and Playwright:

```bash
(cd frontend && npm ci && npm run build)
pip install -e ".[dev,browser]" && python -m playwright install chromium
pytest -m browser -v
```

### Web app (frontend)

The admin pages are a React app in `frontend/` (built with Node 24). The server sends the same `index.html` for every page URL, after the usual access checks, and the app gets its data from `/admin/api`. Only the login page (`/login`) is still made by the server. A browser that opens an unknown address gets the app's "Page not found" page with a `404` status; the API, MCP and other clients get the usual JSON `404`.

The Docker image builds the app. Python tests and the API don't need Node. To run from source, build it and copy it into the package before `pip install .`:

```bash
(cd frontend && npm ci && npm run build)
rm -rf src/act_ci/static/app && cp -r frontend/dist src/act_ci/static/app
pip install .
```

Without a build, the pages return a `503` with these instructions. A damaged or incomplete build gets its own `503`, and Act-CI logs why when it starts; the Docker image refuses to build with one. The app's TypeScript types come from the `/admin/api` routes: after changing one, run `python scripts/admin_api_types.py` and commit `frontend/src/api/`; a Level 1 test fails until you do. See [frontend/DEVELOPMENT.md](frontend/DEVELOPMENT.md) for checks, size limits and the dev server.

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

### Design system (Omakase)

The admin pages use [Omakase](https://github.com/Oni-giri/omakase-design). `src/act_ci/static/omakase/` (CSS, self-hosted fonts, docs) and `frontend/src/omakase/` (React components) are copies of one release, written by one script; don't edit them. The version is in each folder's `VERSION`. To update, run the script, then apply the "Upgrade steps" in `CHANGELOG.md` and bump `?v=` where `templates/login.html` and `frontend/index.html` link `omakase.css` (at the current version the stylesheet and its fonts are cached for a year):

```bash
python3 scripts/update_omakase.py https://github.com/Oni-giri/omakase-design --ref v0.3.0
```

### UI speed

`scripts/ui_bench` measures page loads, page changes and live updates of the admin UI in Chromium, with 200 test runs and a growing 2 MiB log, and compares them with the old Jinja pages' numbers (kept in `scripts/ui_bench/baseline/jinja.json`). It doesn't use Docker. See [scripts/ui_bench/README.md](scripts/ui_bench/README.md).

```bash
pip install -e ".[dev,bench]" && python -m playwright install chromium
PYTHONPATH=src python -m scripts.ui_bench --out /tmp/ui-bench/run1
```

To look at every page, `scripts/capture_ui_screenshots.py` takes screenshots at desktop and phone width, in light and dark, with the same test data, and writes `summary.html` (needs the build and Playwright).

`frontend/route-map.json` says where each old UI route went in the React UI; `tests/test_ui_route_inventory.py` fails when a route is missing from it.
