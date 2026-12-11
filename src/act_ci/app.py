"""FastAPI application factory for Act-CI."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from starlette._utils import get_route_path
from starlette.exceptions import HTTPException as StarletteHTTPException

from act_ci import __version__
from act_ci import admin_api
from act_ci.admin_access import AdminAccess
from act_ci.admin_api_routers import ADMIN_API_ROUTERS
from act_ci.admin_auth import AdminLoginRedirect
from act_ci.api_routes import api_router
from act_ci.backup import BackupGate, hold_data_dir_lock
from act_ci.backup_routes import backup_router
from act_ci.config import (
    Settings,
    load_settings,
    validate_published_host_auth,
    validate_scheduler_settings,
)
from act_ci.db import Database
from act_ci.github_integration import GitHubIntegration
from act_ci.github_routes import github_webhook_router
from act_ci.log_cursors import LogCursorSigner
from act_ci.log_reads import LogReadPool
from act_ci.malloc_tuning import tune_malloc
from act_ci.mcp_server import mcp_router
from act_ci.models import ApiError, Principal
from act_ci.queue_policy import QueueControl
from act_ci.run_wait import install_release_signal_handlers, remove_release_signal_handlers
from act_ci.runner import RunnerWorker
from act_ci.schedules import ScheduleRunner
from act_ci.security import AdminSessionSigner, CsrfSigner, LoginRateLimiter, SecretBox
from act_ci.service import CiService
from act_ci.spa import install_spa
from act_ci.ui_routes import ui_router


logger = logging.getLogger(__name__)

DRAIN_SIGNAL_PRINCIPAL = Principal(
    role="admin", token_id=None, token_name="signal", source="admin"
)


def _drain_from_signal(service: CiService, draining: bool) -> None:
    status = service.set_drain_mode(DRAIN_SIGNAL_PRINCIPAL, draining)
    logger.warning(
        "Drain mode %s by signal (%d active runs, %d queued)",
        "on" if draining else "off",
        status.active_runs,
        status.queued_runs,
    )


def install_drain_signal_handlers(service: CiService) -> list[signal.Signals]:
    """SIGUSR1 turns drain mode on and SIGUSR2 turns it off (for example `docker compose kill -s SIGUSR1`)."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return []
    installed: list[signal.Signals] = []
    for sig, draining in ((signal.SIGUSR1, True), (signal.SIGUSR2, False)):
        try:
            loop.add_signal_handler(sig, _drain_from_signal, service, draining)
        except (NotImplementedError, RuntimeError, ValueError):
            # Not the main thread (for example in tests), or not supported here.
            continue
        installed.append(sig)
    return installed


def remove_drain_signal_handlers(installed: list[signal.Signals]) -> None:
    if not installed:
        return
    loop = asyncio.get_running_loop()
    for sig in installed:
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
            loop.remove_signal_handler(sig)


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or load_settings()
    # Before the request threads start: they read large logs (see malloc_tuning).
    tune_malloc()
    validate_published_host_auth(cfg)
    validate_scheduler_settings(cfg)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    # Held while the app exists, so `act_ci restore` can tell Act-CI is running.
    data_dir_lock = hold_data_dir_lock(cfg.data_dir)

    db = Database(cfg.db_path)
    secret_box = SecretBox.from_data_dir(cfg.data_dir, env_key=cfg.master_key_env)
    csrf_signer = CsrfSigner(secret_box.derive_csrf_secret(cfg.csrf_secret_env))
    admin_session = (
        AdminSessionSigner(
            secret_box.derive_admin_session_secret(),
            cfg.admin_password_env,
        )
        if cfg.admin_password_env
        else None
    )
    login_limiter = LoginRateLimiter()
    worker = RunnerWorker(db=db, secret_box=secret_box, settings=cfg)
    queue_control = QueueControl()
    worker.queue_control = queue_control
    service = CiService(
        db=db,
        secret_box=secret_box,
        settings=cfg,
        on_run_enqueued=worker.notify_enqueued,
        on_run_cancel_requested=worker.notify_cancel,
        on_run_cancelled_immediately=worker.schedule_callback,
        get_healthy_slots=worker.healthy_slot_ids,
        get_live_available_ram_mb=worker.get_live_available_ram_mb,
        queue_control=queue_control,
        get_busy_slot_count=worker.busy_slot_count,
    )

    service.on_repo_deleted = worker.forget_repo_runner_images
    github = GitHubIntegration(db=db, secret_box=secret_box, settings=cfg, service=service)
    schedules = ScheduleRunner(service)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if cfg.enable_worker:
            await worker.start()
            await github.start()
            await schedules.start()
        app.state.spa.check_at_startup()
        drain_signals = install_drain_signal_handlers(service) if cfg.enable_worker else []
        service.run_waiters.open()
        wait_signals = install_release_signal_handlers(service.run_waiters)
        try:
            yield
        finally:
            service.run_waiters.close()
            remove_release_signal_handlers(wait_signals)
            remove_drain_signal_handlers(drain_signals)
            if cfg.enable_worker:
                await schedules.stop()
                await github.stop()
                await worker.stop()

    app = FastAPI(
        title="Act-CI",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.db = db
    app.state.secret_box = secret_box
    app.state.csrf = csrf_signer
    app.state.admin_session = admin_session
    app.state.admin_access = AdminAccess(cfg.login_proxies)
    app.state.login_limiter = login_limiter
    app.state.worker = worker
    app.state.service = service
    app.state.log_reads = LogReadPool()
    app.state.log_cursors = LogCursorSigner(secret_box.derive_log_cursor_key())
    app.state.github = github
    app.state.schedules = schedules
    app.state.data_dir_lock = data_dir_lock
    app.state.backup_gate = BackupGate()

    @app.exception_handler(AdminLoginRedirect)
    async def handle_admin_login_redirect(
        request: Request, exc: AdminLoginRedirect
    ) -> RedirectResponse:
        return RedirectResponse(url=exc.location, status_code=303)

    @app.exception_handler(ApiError)
    async def handle_api_error(request: Request, exc: ApiError) -> JSONResponse:
        if admin_api.is_admin_api_path(get_route_path(request.scope)):
            return admin_api.api_error_response(exc)
        headers = {"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else None
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
            headers=headers,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # Ensure malformed JSON/body on /api/* still records an audit entry!
        path = request.url.path
        route_path = get_route_path(request.scope)
        if admin_api.is_admin_api_path(route_path):
            return admin_api.validation_error_response(request, exc)
        if route_path.startswith("/api/"):
            auth = request.headers.get("authorization")
            try:
                p = service.authenticate_bearer(
                    auth,
                    source="api",
                    attempted_action=f"api.validation:{request.method}:{path}",
                )
                service.db.append_audit(
                    source="api",
                    token_id=p.token_id,
                    token_name=p.token_name,
                    role=p.role,
                    action=f"api.validation:{request.method}:{path}",
                    result="invalid_request:schema",
                )
            except ApiError as auth_exc:
                headers = (
                    {"WWW-Authenticate": "Bearer"}
                    if auth_exc.status_code == 401
                    else None
                )
                return JSONResponse(
                    status_code=auth_exc.status_code,
                    content={"detail": auth_exc.detail},
                    headers=headers,
                )
        return JSONResponse(
            status_code=422,
            content={"detail": exc.errors()},
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(request: Request, exc: StarletteHTTPException) -> Response:
        if admin_api.is_admin_api_path(get_route_path(request.scope)):
            return admin_api.http_error_response(request, exc)
        if exc.status_code == 404:
            page = await app.state.spa.not_found_page(request)
            if page is not None:
                return page
        return await http_exception_handler(request, exc)

    app.add_middleware(admin_api.SecurityHeadersMiddleware)

    app.include_router(api_router)
    app.include_router(github_webhook_router)
    app.include_router(mcp_router)
    # Before ui_router, whose /ui-assets route would otherwise serve the app's files.
    install_spa(app)
    # Run details: its report, actions and open steps' logs load with the page (ACT-51).
    app.state.spa.add_preload_provider("/runs/:runId", admin_api.run_page_preloads)
    app.include_router(ui_router)
    app.include_router(backup_router)
    for router in ADMIN_API_ROUTERS:
        app.include_router(router)
    # Now that every route is in place: no app page may take another route's URLs.
    app.state.spa.check_pages()
    return app
