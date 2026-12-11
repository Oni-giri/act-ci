"""What the run page polls (ACT-43): run details without logs, and only new log text.

- ``run_details`` reads no log text, so polling a run costs the same however long its logs are.
- ``step_logs`` returns new text for the requested steps, cut from each step's full masked text
  (see ``log_cursors``). A complete cursor for unchanged text and secrets skips reading the log.
- ``run_report`` reads every log (failures), so it's fetched once, never polled.

All of them are for the admin, and call the service as the admin pages do.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from act_ci.db import LOG_CLEARED_PREFIX
from act_ci.failed_tests import failures_text
from act_ci.log_cursors import LogCursorSigner, can_skip, step_update
from act_ci.models import NotFoundError, Principal
from act_ci.security import SecretMasker
from act_ci.service import CiService, compute_duration_seconds, job_status

ADMIN_PRINCIPAL = Principal(role="admin", token_id=None, token_name="admin-ui", source="admin")

ACTIVE_RUN_STATUSES = ("queued", "running")

# One request asks for at most this many steps. The browser asks again for the rest.
MAX_LOG_STEPS_PER_REQUEST = 20
# About how much log text (UTF-8) one response holds. A step with more gets an incomplete cursor
# and continues in the next request.
MAX_LOG_RESPONSE_BYTES = 1024 * 1024
# How much stored log text one request reads and masks. Steps after that wait for the next request.
MAX_LOG_READ_CHARS = 8 * 1024 * 1024


@dataclass(frozen=True)
class StepRequest:
    job_id: str
    step_id: str
    cursor: str | None


def _run_row(svc: CiService, run_id: str) -> dict[str, Any]:
    row = svc.db.get_run(run_id)
    if not row:
        raise NotFoundError(f"Run '{run_id}' not found")
    return row


def _may_be_cleared(run_status: str) -> bool:
    """Log retention only clears finished runs, and runs never become active again."""
    return run_status not in ACTIVE_RUN_STATUSES


def _is_cleared(run_status: str, log_text: str) -> bool:
    return _may_be_cleared(run_status) and log_text.startswith(LOG_CLEARED_PREFIX)


def masker_tag(signer: LogCursorSigner, masker: SecretMasker) -> str:
    """The keyed masker fingerprint every cursor holds, as hex. It changes when a secret is added
    or removed, so the page loads every step again: finished steps too."""
    return signer.masker_tag(masker.fingerprint()).hex()


def run_details(svc: CiService, signer: LogCursorSigner, run_id: str) -> dict[str, Any]:
    """The run, its jobs and steps (status, times, ``log_chars``), without reading any log."""
    run = svc.get_run_status(ADMIN_PRINCIPAL, run_id)
    row = _run_row(svc, run_id)
    masker = svc.build_masker_for_repo(svc.db.get_repo_by_id(row["repo_id"]))
    jobs: dict[str, dict[str, Any]] = {}
    for s in svc.db.list_run_step_meta(run_id):
        job_name = masker.mask(s["job_name"])
        job = jobs.get(s["job_id"])
        if job is None:
            job = {"job_id": s["job_id"], "job_name": job_name, "status": "passed", "steps": []}
            jobs[s["job_id"]] = job
        job["steps"].append(
            {
                "job_id": s["job_id"],
                "job_name": job_name,
                "step_id": s["step_id"],
                # The order steps started in, across jobs (Plain output follows it).
                "seq": int(s["seq"]),
                "step_name": masker.mask(s["step_name"]),
                "stage": s["stage"],
                "status": s["status"],
                "exit_code": s["exit_code"],
                "started_at": s["started_at"],
                "finished_at": s["finished_at"],
                "duration_seconds": compute_duration_seconds(s["started_at"], s["finished_at"]),
                "log_chars": int(s["log_chars"] or 0),
            }
        )
    for job in jobs.values():
        job["status"] = job_status([st["status"] for st in job["steps"]])
    replacement_workflow = None
    if row["has_replacement_workflow"] and row["encrypted_payload"]:
        # Not get_run_private_overlay_admin_or_operator(): that masks every overlay file too.
        try:
            payload = json.loads(svc.secret_box.decrypt_str(row["encrypted_payload"]))
            if payload.get("replacement_workflow"):
                replacement_workflow = masker.mask(str(payload["replacement_workflow"]))
        except Exception:
            replacement_workflow = None
    return {
        "run": run.model_dump(),
        "jobs": list(jobs.values()),
        # Overlay file names are in run.overlay_files; their contents are never sent.
        "replacement_workflow": replacement_workflow,
        "masker_tag": masker_tag(signer, masker),
    }


def step_log_text(svc: CiService, run_id: str, job_id: str, step_id: str) -> str:
    """One step's whole masked log, for "Open as text"."""
    row = _run_row(svc, run_id)
    masker = svc.build_masker_for_repo(svc.db.get_repo_by_id(row["repo_id"]))
    stored = svc.db.get_step_log(row["id"], job_id, step_id)
    if stored is None:
        raise NotFoundError("Step not found")
    return masker.mask(stored["log_text"])


# Said in the text itself: once a stream has started, an error can't change its status.
STEP_LOG_GONE = "[Act-CI: this step's log is no longer available]"
LOG_CUT = "[Act-CI: the log could not be read past this point]"


@dataclass(frozen=True)
class RunLogText:
    """A run's combined log, as Plain output shows it, read and masked a step at a time (so a
    run of hundreds of MiB is never held whole): each step with text, headed
    ``=== [job / step] ===``, in the order the steps started, joined by newlines."""

    svc: CiService
    run_db_id: str
    masker: SecretMasker
    steps: list[dict[str, Any]]

    def piece(self, step: dict[str, Any]) -> str:
        """The step's heading and masked text, or "" when it has none."""
        if not step["log_chars"]:
            return ""
        stored = self.svc.db.get_step_log(self.run_db_id, step["job_id"], step["step_id"])
        # Gone since the list was read (the run's logs cleared or the run deleted): say so.
        text = self.masker.mask(stored["log_text"]) if stored is not None else STEP_LOG_GONE + "\n"
        if not text:
            return ""
        name = f"{self.masker.mask(step['job_name'])} / {self.masker.mask(step['step_name'])}"
        return f"=== [{name}] ===\n{text}"


def run_log_text(svc: CiService, run_id: str) -> RunLogText:
    """The plan for a run's combined log (raises NotFoundError for an unknown run)."""
    row = _run_row(svc, run_id)
    masker = svc.build_masker_for_repo(svc.db.get_repo_by_id(row["repo_id"]))
    return RunLogText(svc, row["id"], masker, svc.db.list_run_step_meta(run_id))


def run_report(svc: CiService, run_id: str) -> dict[str, Any]:
    """The failures summary and kept artifacts. Reads every log when a step failed."""
    _run_row(svc, run_id)
    has_failed_step = any(s["status"] == "failed" for s in svc.db.list_run_step_meta(run_id))
    failures = svc.get_run_failures(ADMIN_PRINCIPAL, run_id) if has_failed_step else None
    artifacts = svc.list_run_artifacts(ADMIN_PRINCIPAL, run_id)
    return {
        "failures": failures.model_dump() if failures is not None else None,
        "failures_text": failures_text(failures) if failures is not None else "",
        "artifacts": artifacts.model_dump(),
    }


def _not_found(want: StepRequest) -> dict[str, Any]:
    return {
        "job_id": want.job_id, "step_id": want.step_id, "found": False, "deferred": False,
        "text": "", "reset": True, "cursor": None, "complete": True, "log_chars": 0,
    }


def step_logs(
    svc: CiService, signer: LogCursorSigner, run_id: str, wanted: list[StepRequest]
) -> dict[str, Any]:
    """New masked text for each requested step (see ``log_cursors``)."""
    row = _run_row(svc, run_id)
    masker = svc.build_masker_for_repo(svc.db.get_repo_by_id(row["repo_id"]))
    masker_tag = signer.masker_tag(masker.fingerprint())
    meta = {(s["job_id"], s["step_id"]): s for s in svc.db.list_run_step_meta(run_id)}
    cursors = {
        (w.job_id, w.step_id): signer.verify(
            w.cursor, run_id=row["id"], job_id=w.job_id, step_id=w.step_id
        )
        for w in wanted
    }

    # Steps that may be unchanged. Only a finished run's log can have been cleared, and then
    # only the start of its first chunk is read to tell.
    cleared_ids: set[int] = set()
    if _may_be_cleared(row["status"]):
        candidates = [
            int(meta[key]["id"])
            for key, cursor in cursors.items()
            if key in meta
            and cursor is not None
            and cursor.complete
            and cursor.log_chars == int(meta[key]["log_chars"] or 0)
        ]
        cleared_ids = svc.db.step_logs_starting_with(candidates, LOG_CLEARED_PREFIX)

    budget = MAX_LOG_RESPONSE_BYTES
    read_chars = 0
    read_any = False
    out: list[dict[str, Any]] = []
    for want in wanted:
        key = (want.job_id, want.step_id)
        step = meta.get(key)
        if step is None:
            out.append(_not_found(want))
            continue
        cursor = cursors[key]
        log_chars = int(step["log_chars"] or 0)
        if can_skip(
            cursor,
            log_chars=log_chars,
            cleared=int(step["id"]) in cleared_ids,
            masker_tag=masker_tag,
        ):
            out.append(
                {
                    "job_id": want.job_id, "step_id": want.step_id, "found": True,
                    "deferred": False, "text": "", "reset": False, "cursor": want.cursor,
                    "complete": True, "log_chars": log_chars,
                }
            )
            continue
        if read_any and (budget <= 0 or read_chars >= MAX_LOG_READ_CHARS):
            out.append(
                {
                    "job_id": want.job_id, "step_id": want.step_id, "found": True,
                    "deferred": True, "text": "", "reset": False,
                    "cursor": want.cursor if cursor is not None else None,
                    "complete": False, "log_chars": None,
                }
            )
            continue
        stored = svc.db.get_step_log(row["id"], want.job_id, want.step_id)
        if stored is None:
            out.append(_not_found(want))
            continue
        read_any = True
        raw = stored["log_text"]
        read_chars += len(raw)
        update = step_update(
            signer,
            run_id=row["id"],
            job_id=want.job_id,
            step_id=want.step_id,
            # The whole log, masked again every time: never mask only the new part.
            masked=masker.mask(raw),
            log_chars=len(raw),
            cleared=_is_cleared(row["status"], raw),
            masker_tag=masker_tag,
            cursor=cursor,
            budget_bytes=budget,
        )
        budget -= len(update.text.encode("utf-8", "surrogatepass"))
        out.append(
            {
                "job_id": want.job_id, "step_id": want.step_id, "found": True,
                "deferred": False, "text": update.text, "reset": update.reset,
                "cursor": update.cursor, "complete": update.complete,
                "log_chars": update.log_chars,
            }
        )
    return {"run_id": row["id"], "status": row["status"], "steps": out}
