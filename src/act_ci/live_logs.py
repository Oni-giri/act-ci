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
from typing import Any, Iterator

from markupsafe import Markup, escape

from act_ci.db import LOG_CLEARED_PREFIX
from act_ci.failed_tests import failures_text
from act_ci.log_cursors import LogCursorSigner, can_skip, full_cursor, step_update
from act_ci.log_reads import text_pieces
from act_ci.models import NotFoundError, Principal
from act_ci.security import SecretMasker
from act_ci.service import CiService, RunLogsRead, compute_duration_seconds, job_status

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


def page_cursors(
    signer: LogCursorSigner, read: RunLogsRead
) -> dict[tuple[str, str], dict[str, Any]]:
    """A complete cursor (and ``log_chars``) per step of an active run, from the same read the
    run page shows, so the page's first update sends only new text. Finished runs aren't
    polled: no cursors."""
    row = read.run
    if row["status"] not in ACTIVE_RUN_STATUSES:
        return {}
    masker_tag = signer.masker_tag(read.masker.fingerprint())
    masked = {
        (step.job_id, step.step_id): step.log for job in read.logs.jobs for step in job.steps
    }
    cursors: dict[tuple[str, str], dict[str, Any]] = {}
    for stored in read.stored_steps:
        key = (stored["job_id"], stored["step_id"])
        if "\0" in masked[key]:
            # HTML can't hold a NUL character (the parser drops it), so the page's text would
            # differ from what the cursor covers: no cursor, and the page loads the step.
            continue
        cursor = full_cursor(
            signer,
            run_id=row["id"],
            job_id=key[0],
            step_id=key[1],
            masked=masked[key],
            log_chars=len(stored["log_text"]),
            cleared=_is_cleared(row["status"], stored["log_text"]),
            masker_tag=masker_tag,
        )
        cursors[key] = {"cursor": cursor, "log_chars": len(stored["log_text"])}
    return cursors


def page_log_pieces(text: str) -> Iterator[Markup]:
    """A step's log for the page's ``<pre>``, escaped, with each carriage return as ``&#13;``.

    The HTML parser turns a literal CR (and CRLF) into LF, but keeps a CR written as a character
    reference, so the page starts from exactly the text its cursor covers. (The template also
    puts a newline right after ``<pre>``, which the parser drops instead of the log's own.)"""
    for piece in text_pieces(text):
        yield Markup(str(escape(piece)).replace("\r", "&#13;"))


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
