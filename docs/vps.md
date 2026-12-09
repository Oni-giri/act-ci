# Running Act-CI on a Private VPS or Home Server

This guide covers deploying the published multi-arch Act-CI image (`linux/amd64` and `linux/arm64`) on a standalone Linux VPS or home server using [`docker-compose.vps.yml`](../docker-compose.vps.yml), without building from source on the server.

> **Security model:** Act-CI runs a privileged Docker-in-Docker sidecar (`docker:27.2.0-dind`) and never mounts the host Docker socket. Keep it on a private network (Tailscale or LAN behind HTTPS), protect the Admin Web UI with `ACT_CI_ADMIN_PASSWORD`, and do not run untrusted fork pull requests on a server that holds sensitive credentials.

---

## 1. Quick Start

Create a directory for your deployment (keep the Compose project name `act-ci` so volume names stay stable across updates):

```bash
mkdir -p ~/act-ci && cd ~/act-ci
curl -fsSLO https://raw.githubusercontent.com/Oni-giri/act-ci/main/docker-compose.vps.yml
```

Create a `.env` file (`chmod 600 .env`) with at least an admin password:

```bash
cat <<'EOF' > .env
# Keep bound to loopback when using Tailscale Serve or a local HTTPS reverse proxy.
# If you bind a non-loopback address (e.g. 0.0.0.0 or a Tailscale IP), Act-CI
# refuses to start unless ACT_CI_ADMIN_PASSWORD is set.
ACT_CI_LISTEN_HOST=127.0.0.1
ACT_CI_LISTEN_PORT=8755

# Required whenever ACT_CI_LISTEN_HOST is not loopback, and recommended even behind a proxy.
ACT_CI_ADMIN_PASSWORD=replace-with-a-long-random-password

# Docker inside workflow jobs is off. Turning it on lets jobs of the repositories you
# allow it for control the privileged Docker sidecar, which probably means root on
# this server, including the master key, the database and every secret. Set it to 1
# only if a repository you fully trust needs Docker in its jobs.
ACT_CI_ALLOW_DIND_JOBS=0

# Optional: pin a specific release digest (defaults to the version in docker-compose.vps.yml)
# ACT_CI_IMAGE=ghcr.io/oni-giri/act-ci:0.3.0@sha256:ca569032ce41e5988cb3dff6b8d0e237763413ab8bc6426c4089902a0a875703

# Optional: the dependency cache (see the README). Needs an image newer than 0.2.1.
# ACT_CI_CACHE_MAX_MB=5120
# COMPOSE_PROFILES=cache
EOF
chmod 600 .env
```

`ACT_CI_ALLOW_DIND_JOBS` defaults to `0` in `docker-compose.vps.yml` and `docker-compose.multi.yml`. Versions up to 0.2.1 set it to `1`, so check this when you update. If a repository needs Docker in its jobs, set `ACT_CI_ALLOW_DIND_JOBS=1` in `.env`, then turn on **Allow Docker inside workflow jobs** for that repository only. Every other repository keeps it off.

Start the stack:

```bash
docker compose -p act-ci -f docker-compose.vps.yml up -d
curl -fsS http://127.0.0.1:8755/healthz
```

---

## 2. Remote Access: Tailscale Serve or HTTPS Reverse Proxy

### Option A: Tailscale Serve (recommended — automatic HTTPS, no public ports)

Keep `ACT_CI_LISTEN_HOST=127.0.0.1` and publish over your tailnet with automatic TLS:

```bash
tailscale serve --bg http://127.0.0.1:8755
tailscale serve status
```

Your browser UI, `/api/v1/*`, and `/mcp` are now reachable at `https://<your-host>.<your-tailnet>.ts.net` only to devices on your tailnet. **Keep `ACT_CI_ADMIN_PASSWORD` set.** Jobs are blocked from the tailnet by default (see [What jobs can reach on the network](../README.md#what-jobs-can-reach-on-the-network)), but a repository you allow it for, or one allowed to use Docker inside jobs, may reach this address too, and without a password Act-CI refuses to open the admin pages through a proxy. With it, browser UI routes require sign-in, while `/api/*` and `/mcp` continue using bearer tokens.

### Option B: Caddy (HTTPS reverse proxy)

Keep `ACT_CI_LISTEN_HOST=127.0.0.1` and proxy from Caddy (restricted to your private network or VPN):

```caddyfile
ci.example.internal {
    reverse_proxy 127.0.0.1:8755 {
        header_up X-Forwarded-Proto {scheme}
        header_up X-Forwarded-Host {host}
    }
}
```

### Direct non-loopback bind safeguard

Because the app always binds `0.0.0.0:8080` inside its container, `docker-compose.vps.yml` passes `ACT_CI_PUBLISHED_HOST=${ACT_CI_LISTEN_HOST:-127.0.0.1}` into the `web` container. If `ACT_CI_PUBLISHED_HOST` is not loopback (`127.0.0.1`, `::1`, or `localhost`) and `ACT_CI_ADMIN_PASSWORD` is unset, Act-CI refuses to start.

---

## 3. Backups (Database **and** Master Key)

Act-CI encrypts saved Git credentials, workflow secrets, and private overlays with Fernet using a master key. **A database backup without the master key cannot decrypt saved credentials or secrets.**

Back up **both**:

1. The SQLite database: `/data/act_ci.db`
2. The master key:
   - `/data/master.key` (auto-generated on first boot if `ACT_CI_MASTER_KEY` is unset), **or**
   - the `ACT_CI_MASTER_KEY` value in your `.env` file if you set it explicitly.

### Consistent online backup script

Use SQLite's online backup API inside the running `web` container (safe with WAL mode) and archive `/data/master.key` alongside it:

```bash
BACKUP_DIR="$HOME/act-ci-backups/$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

# Consistent SQLite snapshot
docker compose -p act-ci -f docker-compose.vps.yml exec -T web \
  python3 -c '
import sqlite3
src = sqlite3.connect("/data/act_ci.db")
dst = sqlite3.connect("/tmp/act_ci.backup.db")
src.backup(dst)
dst.close()
src.close()
'
docker cp "$(docker compose -p act-ci -f docker-compose.vps.yml ps -q web):/tmp/act_ci.backup.db" \
  "$BACKUP_DIR/act_ci.db"
docker compose -p act-ci -f docker-compose.vps.yml exec -T web rm -f /tmp/act_ci.backup.db

# Copy master.key if stored in /data (skip only if you manage ACT_CI_MASTER_KEY externally)
docker cp "$(docker compose -p act-ci -f docker-compose.vps.yml ps -q web):/data/master.key" \
  "$BACKUP_DIR/master.key" 2>/dev/null || echo "Note: /data/master.key not found (using ACT_CI_MASTER_KEY env?)"

chmod 600 "$BACKUP_DIR"/*
ls -la "$BACKUP_DIR"
```

Store `BACKUP_DIR` off the VPS in encrypted storage. You do **not** need to back up `dind-storage` (cached Docker images can be re-pulled) or `/data/slots` (ephemeral workspaces).

---

## 4. Updates

**Important:** restarting Act-CI marks any currently `running` runs as `failed` (`Run interrupted by service restart`). Always check for active runs before updating.

1. **Check for active runs:**
   - Open the Web UI (**Running** tab) or query the API:
     ```bash
     curl -fsS -H "Authorization: Bearer $ACT_CI_TOKEN" \
       "http://127.0.0.1:8755/api/v1/runs?status=running"
     ```
   - Wait until the list is empty (`[]`).
2. **Take a backup** of `/data/act_ci.db` and `/data/master.key` (see Section 3) before upgrading — schema migrations run automatically on startup.
   - **From 0.2.1 or older:** the first start moves all step logs into a new format. It needs free disk space about the size of all saved logs, and afterwards 0.2.1 shows empty logs for every run. To go back, restore this backup (Section 5) rather than starting 0.2.1 on the upgraded database.
3. **Update `ACT_CI_IMAGE`** in `.env` (or pull an updated `docker-compose.vps.yml`) to the new release digest from [GitHub Releases](https://github.com/Oni-giri/act-ci/releases).
4. **Pull and restart only `web`** (unless the DinD sidecar image changed):
   ```bash
   docker compose -p act-ci -f docker-compose.vps.yml pull web
   docker compose -p act-ci -f docker-compose.vps.yml up -d web
   curl -fsS http://127.0.0.1:8755/healthz
   ```

---

## 5. Rollback

If an update misbehaves:

1. **Stop `web`:**
   ```bash
   docker compose -p act-ci -f docker-compose.vps.yml stop web
   ```
2. **If the upgrade ran a schema migration**, restore the pre-upgrade database backup (and `master.key` if changed) into the `app-data` volume:
   ```bash
   docker compose -p act-ci -f docker-compose.vps.yml run --rm -T --entrypoint /bin/sh \
     -v "$BACKUP_DIR:/backup:ro" web -ec '
       rm -f /data/act_ci.db-wal /data/act_ci.db-shm
       cp /backup/act_ci.db /data/act_ci.db
       if [ -f /backup/master.key ]; then cp /backup/master.key /data/master.key; fi
       chmod 600 /data/act_ci.db /data/master.key 2>/dev/null || true
     '
   ```
3. **Pin `ACT_CI_IMAGE` back to the previous digest** in `.env` and start `web`:
   ```bash
   docker compose -p act-ci -f docker-compose.vps.yml up -d web
   curl -fsS http://127.0.0.1:8755/healthz
   ```

---

## 6. Running a run's jobs in parallel

By default, `act` runs a run's jobs one after another (`ACT_CI_CONCURRENT_JOBS=1`). On a server with idle cores, a higher value can make runs faster, but each job that runs at the same time needs its own RAM, so measure first:

1. Note the duration and peak RAM of a few runs on their run pages. Without `ACT_CI_RAM_BUDGET_MB` and `ACT_CI_CPU_BUDGET`, peaks are sampled and can miss short spikes, so also watch `free -m` on the server during a run.
2. Only raise the value if about twice the heaviest job's RAM still fits, with room to spare, in the server's RAM (or in the run's RAM limit when you set a budget).
3. Add it to `.env`, then restart `web` (check for active runs first, see [Updates](#4-updates)):
   ```bash
   echo 'ACT_CI_CONCURRENT_JOBS=2' >> .env
   docker compose -p act-ci -f docker-compose.vps.yml up -d web
   ```
4. Run the same workflow again and compare the duration and peak RAM. Keep the new value only if runs are faster and none ran out of memory; otherwise remove the line and restart `web` again.

See [Running a run's jobs in parallel](../README.md#running-a-runs-jobs-in-parallel) in the README for details.
