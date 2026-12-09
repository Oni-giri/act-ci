"""Deterministic test data for the UI speed harness, built through CiService and the DB.

The shape of the data (repos, runs, statuses, jobs, steps, log sizes, limits, schedules, tokens,
activity, artifacts, GitHub settings) is the same on every call. IDs and timestamps differ,
because the app creates them.

No Docker, Git or network access: runs are created with ``trigger_run`` (the worker is off,
so they stay queued) and then given steps, logs and a final status with the DB functions the
runner uses (``upsert_step_log``, ``upsert_run_resources``, ``finish_run``).
"""

from __future__ import annotations

import random
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from act_ci import github_store, insights, schedules
from act_ci.db import MAX_STEP_LOG_CHARS
from act_ci.models import Principal, SetResourceLimitsRequest, TriggerRunRequest

ADMIN = Principal(role="admin", token_id=None, token_name="admin-ui", source="admin")

DEFAULT_RUNS = 200
LIVE_STEP_START_CHARS = MAX_STEP_LOG_CHARS - 384 * 1024
SECOND_LIVE_STEP_START_CHARS = 64 * 1024
LIVE_STEP_MAX_CHARS = MAX_STEP_LOG_CHARS - 4 * 1024  # stop before the DB's 2 MiB cap

REPOS: list[dict[str, Any]] = [
    {"name": "api-gateway", "credential_type": "global", "secrets": 4, "limits": (2048, 2.0)},
    {"name": "web-app", "credential_type": "token", "secrets": 6, "limits": None},
    {"name": "billing", "credential_type": "deploy_key", "secrets": 3, "limits": (1024, 1.0)},
    {"name": "mobile-sdk", "credential_type": "none", "secrets": 0, "limits": None},
    {"name": "infra", "credential_type": "token", "secrets": 5, "limits": (4096, 4.0)},
    {"name": "docs-site", "credential_type": "none", "secrets": 1, "limits": None},
    {"name": "data-pipeline", "credential_type": "deploy_key", "secrets": 2, "limits": None},
    {"name": "auth-service", "credential_type": "global", "secrets": 4, "limits": (1536, 1.5)},
]

JOBS = [
    ("lint", "Lint and type check"),
    ("test", "Unit tests"),
    ("build", "Build image"),
    ("e2e", "End-to-end tests"),
]
STEPS = [
    ("Set up job", "Pre"),
    ("Check out repository", "Main"),
    ("Set up Python", "Main"),
    ("Install dependencies", "Main"),
    ("Run checks", "Main"),
    ("Upload report", "Post"),
    ("Complete job", "Post"),
]
WORKFLOWS = [".github/workflows/ci.yml", ".github/workflows/e2e.yml", ".github/workflows/nightly.yml"]


@dataclass
class LiveStep:
    """A running step that the grower appends to."""

    run_id: str
    job_id: str
    job_name: str
    step_id: str
    step_name: str
    max_chars: int = LIVE_STEP_MAX_CHARS


@dataclass
class SeedResult:
    # Values for the {placeholders} in page definitions.
    ids: dict[str, str]
    live_steps: list[LiveStep]
    counts: dict[str, int] = field(default_factory=dict)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def log_line(rng: random.Random, n: int) -> str:
    kind = n % 7
    if kind == 0:
        return f"tests/test_module_{n % 97:02d}.py::test_case_{n:06d} PASSED                [{n % 100:3d}%]\n"
    if kind == 1:
        return f"  Downloading package_{n % 53}-1.{n % 17}.{n % 9}-py3-none-any.whl (184 kB)\n"
    if kind == 2:
        return f"[{n:07d}] compile src/module_{n % 211}/file_{n % 13}.ts -> dist/chunk-{n:x}.js\n"
    if kind == 3:
        return f"2026-12-09T10:{(n // 60) % 60:02d}:{n % 60:02d}.{n % 1000:03d}Z INFO worker {n % 8}: ok <tag> & \"quoted\"\n"
    if kind == 4:
        return f"    at Object.<anonymous> (/workspace/src/handler_{n % 31}.js:{n % 400}:{n % 80})\n"
    if kind == 5:
        return f"\x1b[32m✓\x1b[0m step {n} finished in {rng.randint(1, 900)} ms\n"
    return f"collected {n % 400} items / {n % 3} skipped / {n % 5} deselected\n"


def fill_text(rng: random.Random, size: int, start: int = 0) -> str:
    """ASCII-mostly log text of exactly ``size`` characters."""
    parts: list[str] = []
    total = 0
    n = start
    while total < size:
        line = log_line(rng, n)
        parts.append(line)
        total += len(line)
        n += 1
    return "".join(parts)[:size]


FAILURE_TEXT = (
    "=================================== FAILURES ===================================\n"
    "_____________________________ test_refund_rounding _____________________________\n"
    "    def test_refund_rounding():\n"
    ">       assert refund(Decimal('10.005')) == Decimal('10.01')\n"
    "E       AssertionError: assert Decimal('10.00') == Decimal('10.01')\n"
    "tests/test_refunds.py:42: AssertionError\n"
    "=========================== short test summary info ============================\n"
    "FAILED tests/test_refunds.py::test_refund_rounding - AssertionError: assert Decimal('10.00') == ...\n"
    "FAILED tests/test_refunds.py::test_partial_refund - KeyError: 'currency'\n"
    "========================= 2 failed, 311 passed in 41.20s =========================\n"
    "Error: Process completed with exit code 1.\n"
)


def _status_plan(total: int) -> dict[str, int]:
    """How many runs of each status; always at least one of each, two running."""
    plan = {
        "running": 2,
        "queued": max(1, round(total * 0.04)),
        "cancelled": max(1, round(total * 0.07)),
        "timed_out": max(1, round(total * 0.03)),
        "failed": max(1, round(total * 0.25)),
    }
    plan["passed"] = total - sum(plan.values())
    if plan["passed"] < 1:
        raise ValueError(f"Need more runs than {total} to cover every status")
    return plan


def _add_steps(db, rng: random.Random, run_id: str, *, outcome: str, jobs: int, fail_job: int = 0,
               line_base: int = 0) -> None:
    """Steps and logs for a finished run. ``outcome`` is the run's final status."""
    for j in range(jobs):
        job_id, job_name = JOBS[j % len(JOBS)]
        n_steps = rng.randint(4, len(STEPS))
        failed_here = outcome in ("failed", "timed_out", "cancelled") and j == fail_job
        stop_at = rng.randint(2, n_steps - 1) if failed_here else n_steps
        for s in range(n_steps):
            step_name, stage = STEPS[s]
            if s < stop_at:
                status = "passed"
            elif s == stop_at:
                status = {"failed": "failed", "timed_out": "running", "cancelled": "running"}[outcome]
            else:
                status = "skipped"
            if status == "skipped":
                text = ""
            else:
                text = fill_text(rng, rng.randint(300, 6000), start=line_base + s * 1000)
            if status == "failed":
                text += FAILURE_TEXT
            db.upsert_step_log(
                run_id,
                job_id=job_id,
                job_name=job_name,
                step_id=str(s + 1),
                step_name=step_name,
                stage=stage,
                status=status,
                exit_code=(1 if status == "failed" else 0 if status == "passed" else None),
                append_text=text,
            )


def _resources(db, rng: random.Random, run_id: str, *, slot: str, run_seconds: float) -> None:
    db.upsert_run_resources(
        run_id,
        slot_id=slot,
        queue_seconds=round(rng.uniform(0.2, 90.0), 2),
        run_seconds=run_seconds,
        peak_ram_bytes=rng.randint(300, 3500) * 1024 * 1024,
        peak_cpu_percent=round(rng.uniform(20, 390), 1),
        cpu_seconds=round(run_seconds * rng.uniform(0.3, 2.5), 1),
        sample_count=max(1, int(run_seconds / 2)),
        requested_ram_mb=2048,
        requested_cpus=2.0,
        ram_limit_source="default",
        cpu_limit_source="default",
    )


def _set_times(db, run_id: str, created: datetime, run_seconds: float | None, *, started: bool,
               finished: bool) -> None:
    started_at = created + timedelta(seconds=12)
    finished_at = started_at + timedelta(seconds=run_seconds or 0)
    with db.connection(write=True) as conn:
        conn.execute(
            "UPDATE runs SET created_at = ?, started_at = ?, finished_at = ? WHERE id = ?",
            (
                _iso(created),
                _iso(started_at) if started else None,
                _iso(finished_at) if finished else None,
                run_id,
            ),
        )


def seed(app: Any, *, runs: int = DEFAULT_RUNS, rng_seed: int = 44,
         live_step_chars: int = LIVE_STEP_START_CHARS) -> SeedResult:
    """Fill a fresh app with benchmark data. ``app`` is the FastAPI app from ``create_app``."""
    svc = app.state.service
    db = app.state.db
    gh = app.state.github
    rng = random.Random(rng_seed)
    now = datetime.now(timezone.utc)

    # ---- Git connection, repositories and secrets (every credential type) ----
    svc.set_global_git_credential_admin(
        credential_type="token", credential_value="github_pat_bench_global_0123456789abcdef"
    )
    repos: list[dict[str, Any]] = []
    for i, spec in enumerate(REPOS):
        cred = spec["credential_type"]
        value = {
            "token": f"ghp_bench_repo_token_{i:02d}_0123456789abcdef",
            "deploy_key": "-----BEGIN OPENSSH PRIVATE KEY-----\nYmVuY2gta2V5\n-----END OPENSSH PRIVATE KEY-----",
        }.get(cred, "")
        secrets = {f"SECRET_{k}": f"bench-secret-{i}-{k}-value" for k in range(spec["secrets"])}
        ram, cpus = spec["limits"] or (None, None)
        row = svc.create_repo_admin(
            name=spec["name"],
            git_url=f"https://github.com/bench-org/{spec['name']}.git",
            credential_type=cred,
            credential_value=value,
            default_ram_mb=ram,
            default_cpus=cpus,
            secrets_dict=secrets or None,
            reuse_max_age_hours=(24 if i % 3 == 0 else 0),
            default_branch_secret_keys=(["SECRET_0"] if spec["secrets"] else None),
        )
        repos.append(row)
    svc.set_job_allowed_networks_admin(repos[4]["id"], "10.0.5.0/24\n192.168.1.20")

    # ---- Workflow limits and schedules ----
    for i, repo in enumerate(repos):
        for w in range(i % 3):
            svc.set_workflow_resource_limit_admin(
                repo["id"], WORKFLOWS[w], ram_mb=1024 * (w + 1), cpus=float(w + 1)
            )
        for s in range((i % 4) + (1 if i == 0 else 0)):
            schedules.create_schedule_admin(
                svc, repo["id"], cron=f"{(s * 13) % 60} {(3 + s) % 24} * * *", ref="main",
                workflow=WORKFLOWS[s % len(WORKFLOWS)], event="schedule", enabled=(s % 3 != 2),
            )
    svc.set_resource_limits(ADMIN, repos[1]["name"], SetResourceLimitsRequest(ram_mb=3072, cpus=3.0))

    # ---- API tokens ----
    tokens: list[tuple[dict[str, Any], str]] = []
    for name, role in [
        ("claude-impl", "operator"), ("codex-review", "viewer"), ("ci-bot", "operator"),
        ("dashboard", "viewer"), ("old-laptop", "operator"), ("release-agent", "operator"),
    ]:
        tokens.append(svc.create_token(name=name, role=role))
    principals = [
        svc.authenticate_bearer(f"Bearer {tokens[0][1]}", source="mcp", attempted_action="runs.trigger"),
        svc.authenticate_bearer(f"Bearer {tokens[2][1]}", source="api", attempted_action="runs.trigger"),
        ADMIN,
    ]
    viewer = svc.authenticate_bearer(f"Bearer {tokens[1][1]}", source="api", attempted_action="runs.list")

    # ---- Runs ----
    plan = _status_plan(runs)
    history_plan = dict(plan)
    history_plan["running"] = 0
    history_plan["queued"] -= 1  # the rerun of the featured run is queued
    history_plan["failed"] -= 1  # the featured run
    if history_plan["queued"] < 0:
        history_plan["queued"] = 0
        history_plan["passed"] -= 1
    queued_count = history_plan.pop("queued")
    history: list[str] = []
    for status, count in history_plan.items():
        history += [status] * count
    rng.shuffle(history)

    created_ids: list[str] = []
    n_hist = len(history)
    for k, status in enumerate(history):
        repo = repos[rng.randrange(len(repos))]
        principal = principals[k % len(principals)]
        overlay = {"tests/test_holdout.py": f"def test_holdout_{k}():\n    assert True\n"} if k % 7 == 0 else None
        run = svc.trigger_run(
            principal,
            TriggerRunRequest(
                repo=repo["name"],
                ref=rng.choice(["main", "main", "feat/checkout-v2", "fix/rounding", "HEAD"]),
                workflow=(WORKFLOWS[k % 2] if k % 5 == 0 else None),
                overlay=overlay,
                private=(k % 11 == 0),
            ),
        )
        db.set_run_commit_sha(run.id, f"{rng.getrandbits(160):040x}")
        jobs = rng.randint(1, 3)
        _add_steps(db, rng, run.id, outcome=status, jobs=jobs, fail_job=rng.randrange(jobs), line_base=k * 50)
        run_seconds = round(rng.uniform(20, 1500), 1)
        _resources(db, rng, run.id, slot=f"slot-{k % 2}", run_seconds=run_seconds)
        error = {
            "failed": "act exited with code 1",
            "timed_out": "Run timed out after 1800 seconds",
            "cancelled": None,
            "passed": None,
        }[status]
        db.finish_run(run.id, status=status, exit_code=(0 if status == "passed" else 1), error_message=error)
        # Spread history over the last 14 days, oldest first.
        created = now - timedelta(days=14) + timedelta(seconds=(14 * 86400 - 7200) * k / max(1, n_hist))
        _set_times(db, run.id, created, run_seconds, started=True, finished=True)
        created_ids.append(run.id)

    # The featured finished run: several jobs, a failure summary, an overlay and artifacts.
    featured = svc.trigger_run(
        principals[0],
        TriggerRunRequest(
            repo=repos[2]["name"], ref="fix/rounding",
            overlay={"tests/test_refunds.py": "def test_refund_rounding():\n    assert False\n"},
        ),
    )
    db.set_run_commit_sha(featured.id, "5f3a9c18d4e011223344556677889900aabbccdd")
    _add_steps(db, rng, featured.id, outcome="failed", jobs=3, fail_job=1, line_base=900_000)
    _resources(db, rng, featured.id, slot="slot-0", run_seconds=312.5)
    db.finish_run(featured.id, status="failed", exit_code=1, error_message="act exited with code 1")
    _set_times(db, featured.id, now - timedelta(minutes=50), 312.5, started=True, finished=True)
    with tempfile.TemporaryDirectory() as td:
        src = Path(td)
        for rel, data in [
            ("1/test-report/report.html", b"<html><body>report</body></html>" * 200),
            ("1/coverage/coverage.xml", b"<coverage line-rate='0.81'/>" * 400),
            ("1/screenshots/screenshots.zip", b"PK\x03\x04" + bytes(range(256)) * 64),
        ]:
            path = src / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        svc.artifact_store().collect(featured.id, src)
    rerun = svc.rerun_failed_jobs(ADMIN, featured.id)
    rerun_ids = [r.id for r in getattr(rerun, "runs", [])]

    # Queued runs (the worker is off, so they stay queued).
    queued_ids = []
    for k in range(queued_count):
        run = svc.trigger_run(principals[k % 2], TriggerRunRequest(repo=repos[k % len(repos)]["name"], ref="main"))
        queued_ids.append(run.id)

    # ---- Two running runs: one with a step near 2 MiB that keeps growing ----
    live_steps: list[LiveStep] = []
    live_ids: list[str] = []
    for idx, (repo, start_chars) in enumerate([(repos[0], live_step_chars), (repos[1], SECOND_LIVE_STEP_START_CHARS)]):
        run = svc.trigger_run(principals[idx], TriggerRunRequest(repo=repo["name"], ref="main"))
        db.set_run_commit_sha(run.id, f"{rng.getrandbits(160):040x}")
        with db.connection(write=True) as conn:
            conn.execute(
                "UPDATE runs SET status = 'running', started_at = ? WHERE id = ?",
                (_iso(now - timedelta(minutes=8 - idx)), run.id),
            )
        _resources(db, rng, run.id, slot=f"slot-{idx}", run_seconds=0.0)
        for s, (step_name, stage) in enumerate(STEPS[:4]):
            db.upsert_step_log(
                run.id, job_id="test", job_name="Unit tests", step_id=str(s + 1),
                step_name=step_name, stage=stage, status="passed", exit_code=0,
                append_text=fill_text(rng, 2000, start=s * 100),
            )
        step = LiveStep(run_id=run.id, job_id="test", job_name="Unit tests", step_id="5",
                        step_name="Run test suite")
        # Write the starting log in runner-sized pieces.
        written = 0
        while written < start_chars:
            piece = min(256 * 1024, start_chars - written)
            db.upsert_step_log(
                run.id, job_id=step.job_id, job_name=step.job_name, step_id=step.step_id,
                step_name=step.step_name, stage="Main", status=("running" if written == 0 else None),
                append_text=fill_text(rng, piece, start=written // 64),
            )
            written += piece
        live_steps.append(step)
        live_ids.append(run.id)

    # ---- Queue limits (after the runs, so they don't refuse any) ----
    svc.set_token_queue_limits_admin(tokens[2][0]["id"], max_active_runs=3, queue_priority=2)
    svc.set_token_queue_limits_admin(tokens[5][0]["id"], max_active_runs=1, queue_priority=-1)
    svc.set_repo_queue_limits_admin(repos[0]["id"], max_active_runs=2, queue_priority=1)
    svc.revoke_token(tokens[4][0]["id"])

    # ---- GitHub settings and PR commits ----
    gh.save_tokens_admin(
        read_token="github_pat_bench_read_0123456789abcdef",
        status_token="github_pat_bench_status_0123456789abcdef",
        public_base_url="https://ci.example.com",
    )
    gh.save_webhook_admin(enabled=True, secret="bench-webhook-secret-0123456789")
    for repo in repos[:3]:
        gh.set_repo_options_admin(repo["id"], pr_auto_run=True, post_statuses=True)
    for p in range(12):
        repo = repos[p % 3]
        github_store.add_pr_commit(
            db, repo_id=repo["id"], pr_number=100 + p, head_sha=f"{rng.getrandbits(160):040x}",
            head_ref=f"feature/pr-{p}", base_ref="main",
            head_repo=("stranger/" + repo["name"]) if p % 4 == 0 else ("bench-org/" + repo["name"]),
            is_fork=(p % 4 == 0),
            state=("awaiting_approval" if p % 4 == 0 else "started"),
            source="poll",
            run_id=(None if p % 4 == 0 else created_ids[-(p + 1)]),
        )

    # ---- Impact settings ----
    insights.save_impact_settings(db, rate_per_minute=0.008, repo_ids=[r["id"] for r in repos[:5]])

    # ---- More activity ----
    svc.list_runs(viewer)
    actions = ["runs.list", "runs.get", "runs.logs", "runs.failures", "repos.list", "queue.get"]
    for k in range(300):
        tok, _ = tokens[k % 4]
        db.append_audit(
            source=("mcp" if k % 3 == 0 else "api"), token_id=tok["id"], token_name=tok["name"],
            role=tok["role"], action=actions[k % len(actions)],
            repo_name=repos[k % len(repos)]["name"],
            run_id=(created_ids[k % len(created_ids)] if k % 2 else None),
            result=("ok" if k % 9 else "denied:role"),
        )

    with db.connection() as conn:
        counts = {
            "repos": conn.execute("SELECT COUNT(*) FROM repos").fetchone()[0],
            "runs": conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
            "steps": conn.execute("SELECT COUNT(*) FROM run_steps").fetchone()[0],
            "log_chars": conn.execute("SELECT COALESCE(SUM(log_chars), 0) FROM run_steps").fetchone()[0],
            "audit_rows": conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0],
        }
        for row in conn.execute("SELECT status, COUNT(*) FROM runs GROUP BY status"):
            counts[f"runs_{row[0]}"] = row[1]

    return SeedResult(
        ids={
            "featured_run": featured.id,
            "live_run": live_ids[0],
            "second_live_run": live_ids[1],
            "queued_run": queued_ids[0] if queued_ids else (rerun_ids[0] if rerun_ids else featured.id),
            "featured_repo": repos[2]["name"],
            "live_repo": repos[0]["name"],
            "repo_id": str(repos[0]["id"]),
            "repo_name": repos[0]["name"],
        },
        live_steps=live_steps,
        counts=counts,
    )


def step_chars(db, step: LiveStep) -> int:
    with db.connection() as conn:
        row = conn.execute(
            "SELECT log_chars FROM run_steps WHERE run_id = ? AND job_id = ? AND step_id = ?",
            (step.run_id, step.job_id, step.step_id),
        ).fetchone()
    return int(row[0]) if row else 0


class LogGrower:
    """Appends ``chunk_chars`` of log to each live step every ``interval`` seconds, from a
    background thread, with ``Database.upsert_step_log`` (what the runner calls)."""

    def __init__(self, db, steps: list[LiveStep], *, chunk_chars: int = 1024, interval: float = 1.5,
                 rng_seed: int = 45) -> None:
        self.db = db
        self.steps = steps
        self.chunk_chars = chunk_chars
        self.interval = interval
        self.rng = random.Random(rng_seed)
        self.appended_chars = 0
        self.appends = 0
        self._line = 5_000_000
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def append(self, step: LiveStep, chars: int) -> int:
        """Append up to ``chars`` (never past the step's ``max_chars``). Returns chars written."""
        with self._lock:
            room = step.max_chars - step_chars(self.db, step)
            size = max(0, min(chars, room))
            if size == 0:
                return 0
            text = fill_text(self.rng, size, start=self._line)
            self._line += size // 64 + 1
            self.db.upsert_step_log(
                step.run_id, job_id=step.job_id, job_name=step.job_name, step_id=step.step_id,
                step_name=step.step_name, stage="Main", status=None, append_text=text,
            )
            self.appended_chars += size
            self.appends += 1
            return size

    def top_up(self, step: LiveStep, target_chars: int) -> None:
        """Bring a step up to ``target_chars`` at once, in 256 KiB pieces."""
        while True:
            missing = min(target_chars, step.max_chars) - step_chars(self.db, step)
            if missing <= 0 or self.append(step, min(missing, 256 * 1024)) == 0:
                return

    def tick(self) -> None:
        for step in self.steps:
            self.append(step, self.chunk_chars)

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            self.tick()

    def start(self) -> None:
        if self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="ui-bench-log-grower", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    @property
    def running(self) -> bool:
        return self._thread is not None
