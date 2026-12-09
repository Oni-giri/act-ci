"""Admin page to download a backup (ACT-40)."""

from __future__ import annotations

import shutil
import sqlite3
import threading
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool

from act_ci import backup
from act_ci.config import Settings
from act_ci.ui_routes import _render_template, _require_admin_ui, _require_csrf

backup_router = APIRouter(tags=["ui"], dependencies=[Depends(_require_admin_ui)])

ADMIN_ACTOR = "admin-ui"


def _redirect(message: str) -> RedirectResponse:
    return RedirectResponse(url=f"/backup?flash={quote_plus(message)}", status_code=303)


@backup_router.get("/backup", response_class=HTMLResponse)
def ui_backup_page(request: Request, flash: str | None = Query(default=None)) -> HTMLResponse:
    _require_admin_ui(request)
    settings: Settings = request.app.state.settings
    gate: backup.BackupGate = request.app.state.backup_gate
    try:
        db_bytes = settings.db_path.stat().st_size
    except OSError:
        db_bytes = 0
    return _render_template(
        request,
        "backup.html",
        "backup",
        flash=flash,
        key_location=backup.master_key_location(settings.data_dir, settings.master_key_env),
        key_from_env=bool(settings.master_key_env and len(settings.master_key_env.strip()) >= 16),
        key_id=request.app.state.secret_box.key_fingerprint()[:16],
        data_dir=str(settings.data_dir),
        db_bytes=db_bytes,
        busy=gate.busy,
        not_included=backup.NOT_INCLUDED,
    )


class _Cleanup:
    """Deletes the backup's temp folder and frees the gate, once, however the download ends."""

    def __init__(self, work: Path, gate: backup.BackupGate, lease: int | None = None) -> None:
        self._work = work
        self._gate = gate
        self._lease = lease
        self._done = threading.Lock()
        self._finished = False

    def __call__(self) -> None:
        with self._done:
            if self._finished:
                return
            self._finished = True
        try:
            shutil.rmtree(self._work, ignore_errors=True)
        finally:
            self._gate.finish(self._lease)


async def _send_then_delete(archive: Path, cleanup: _Cleanup) -> AsyncIterator[bytes]:
    try:
        with open(archive, "rb") as f:
            while True:
                chunk = await run_in_threadpool(f.read, backup.CHUNK_BYTES)
                if not chunk:
                    break
                yield chunk
    finally:
        cleanup()


class _BackupResponse(StreamingResponse):
    """Cleans up even when the body is never sent, for example when the client went away
    before it started: then the body's generator never runs, so its ``finally`` doesn't either."""

    def __init__(self, archive: Path, cleanup: _Cleanup, **kwargs: Any) -> None:
        super().__init__(_send_then_delete(archive, cleanup), **kwargs)
        self._cleanup = cleanup

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await run_in_threadpool(self._cleanup)


@backup_router.post("/backup/download")
async def ui_backup_download(request: Request, csrf_token: str = Form(default="")) -> Response:
    _require_admin_ui(request)
    _require_csrf(request, csrf_token)
    settings: Settings = request.app.state.settings
    gate: backup.BackupGate = request.app.state.backup_gate
    lease = gate.try_start()
    if lease is None:
        backup.record_backup_event(settings.db_path, ADMIN_ACTOR, "backup.download", "denied:busy")
        return _redirect("A backup is already being made. Try again when it has finished.")
    try:
        work, archive, _manifest = await run_in_threadpool(
            backup.prepare_download, settings.data_dir, env_key=settings.master_key_env
        )
    except (backup.BackupError, OSError, sqlite3.Error) as exc:
        gate.finish(lease)
        backup.record_backup_event(
            settings.db_path, ADMIN_ACTOR, "backup.download", f"error:{exc.__class__.__name__}"
        )
        detail = str(exc) if isinstance(exc, backup.BackupError) else exc.__class__.__name__
        return _redirect(f"The backup failed: {detail}")
    backup.record_backup_event(settings.db_path, ADMIN_ACTOR, "backup.download", "ok")
    return _BackupResponse(
        archive,
        _Cleanup(work, gate, lease),
        media_type="application/gzip",
        headers={
            "Content-Disposition": f'attachment; filename="{archive.name}"',
            "Content-Length": str(archive.stat().st_size),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
