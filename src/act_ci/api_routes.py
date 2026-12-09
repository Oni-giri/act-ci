"""Bearer-authenticated REST API routes (/api/v1/*)."""

from __future__ import annotations

from fastapi import APIRouter, Query, Request, Response
from starlette.concurrency import run_in_threadpool

from act_ci.artifacts import download_response
from act_ci.log_reads import json_response
from act_ci.models import (
    Principal,
    QueueStatusView,
    RegisterRepoRequest,
    RepoPublicView,
    ResourceLimitsView,
    RunArtifactsView,
    RunLogsResponse,
    RunPublicView,
    SetResourceLimitsRequest,
    SetDrainRequest,
    TriggerRunRequest,
)
from act_ci.service import CiService

api_router = APIRouter(prefix="/api/v1", tags=["api"])


def _svc(request: Request) -> CiService:
    return request.app.state.service


@api_router.get("/repos", response_model=list[RepoPublicView])
async def api_list_repos(request: Request) -> list[RepoPublicView]:
    svc = _svc(request)
    principal = svc.authenticate_bearer(
        request.headers.get("authorization"),
        source="api",
        attempted_action="repos.list",
    )
    return svc.list_repos(principal)


@api_router.post("/repos", response_model=RepoPublicView, status_code=201)
async def api_register_repo(
    payload: RegisterRepoRequest,
    request: Request,
) -> RepoPublicView:
    svc = _svc(request)
    principal = svc.authenticate_bearer(
        request.headers.get("authorization"),
        source="api",
        attempted_action="repos.register",
        repo_name=payload.name,
    )
    return svc.register_repo(principal, payload)


@api_router.get("/repos/{repo}/limits", response_model=ResourceLimitsView)
async def api_get_resource_limits(repo: str, request: Request) -> ResourceLimitsView:
    svc = _svc(request)
    principal = svc.authenticate_bearer(
        request.headers.get("authorization"),
        source="api",
        attempted_action="repos.limits.get",
        repo_name=repo,
    )
    return svc.get_resource_limits(principal, repo)


@api_router.put("/repos/{repo}/limits", response_model=ResourceLimitsView)
async def api_set_resource_limits(
    repo: str,
    payload: SetResourceLimitsRequest,
    request: Request,
) -> ResourceLimitsView:
    svc = _svc(request)
    principal = svc.authenticate_bearer(
        request.headers.get("authorization"),
        source="api",
        attempted_action="repos.limits.set",
        repo_name=repo,
    )
    return svc.set_resource_limits(principal, repo, payload)


@api_router.post("/runs", response_model=RunPublicView, status_code=201)
async def api_trigger_run(
    payload: TriggerRunRequest,
    request: Request,
) -> RunPublicView:
    svc = _svc(request)
    principal = svc.authenticate_bearer(
        request.headers.get("authorization"),
        source="api",
        attempted_action="runs.trigger",
        repo_name=payload.repo,
    )
    return svc.trigger_run(principal, payload)


@api_router.get("/runs", response_model=list[RunPublicView])
async def api_list_runs(
    request: Request,
    repo: str | None = Query(default=None),
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
) -> list[RunPublicView]:
    svc = _svc(request)
    principal = svc.authenticate_bearer(
        request.headers.get("authorization"),
        source="api",
        attempted_action="runs.list",
        repo_name=repo,
    )
    return svc.list_runs(principal, repo=repo, status=status, limit=limit)


@api_router.get("/runs/{run_id}", response_model=RunPublicView)
async def api_get_run(run_id: str, request: Request) -> RunPublicView:
    svc = _svc(request)
    principal = svc.authenticate_bearer(
        request.headers.get("authorization"),
        source="api",
        attempted_action="runs.get",
        run_id=run_id,
    )
    return svc.get_run_status(principal, run_id)


@api_router.get("/runs/{run_id}/logs", response_model=RunLogsResponse)
async def api_get_run_logs(run_id: str, request: Request) -> Response:
    svc = _svc(request)
    principal = svc.authenticate_bearer(
        request.headers.get("authorization"),
        source="api",
        attempted_action="runs.logs",
        run_id=run_id,
    )
    return await request.app.state.log_reads.run(_run_logs_response, svc, principal, run_id)


def _run_logs_response(svc: CiService, principal: Principal, run_id: str) -> Response:
    # Return a finished response: FastAPI would encode a model on the event loop.
    return json_response(svc.get_run_logs(principal, run_id).model_dump())


@api_router.get("/runs/{run_id}/artifacts", response_model=RunArtifactsView)
async def api_list_run_artifacts(run_id: str, request: Request) -> RunArtifactsView:
    svc = _svc(request)
    principal = svc.authenticate_bearer(
        request.headers.get("authorization"),
        source="api",
        attempted_action="runs.artifacts",
        run_id=run_id,
    )
    return svc.list_run_artifacts(principal, run_id)


@api_router.get("/runs/{run_id}/artifacts/{file_id}")
async def api_download_run_artifact(run_id: str, file_id: int, request: Request) -> Response:
    svc = _svc(request)
    principal = svc.authenticate_bearer(
        request.headers.get("authorization"),
        source="api",
        attempted_action="runs.artifacts.download",
        run_id=run_id,
    )
    kept, handle = await run_in_threadpool(svc.open_run_artifact, principal, run_id, file_id)
    return download_response(kept, handle)


@api_router.post("/runs/{run_id}/cancel", response_model=RunPublicView)
async def api_cancel_run(run_id: str, request: Request) -> RunPublicView:
    svc = _svc(request)
    principal = svc.authenticate_bearer(
        request.headers.get("authorization"),
        source="api",
        attempted_action="runs.cancel",
        run_id=run_id,
    )
    return svc.cancel_run(principal, run_id)


@api_router.get("/queue", response_model=QueueStatusView)
async def api_queue_status(request: Request) -> QueueStatusView:
    svc = _svc(request)
    principal = svc.authenticate_bearer(
        request.headers.get("authorization"),
        source="api",
        attempted_action="queue.status",
    )
    return svc.queue_status(principal)


@api_router.post("/queue/drain", response_model=QueueStatusView)
async def api_set_drain_mode(payload: SetDrainRequest, request: Request) -> QueueStatusView:
    svc = _svc(request)
    principal = svc.authenticate_bearer(
        request.headers.get("authorization"),
        source="api",
        attempted_action="queue.drain",
    )
    return svc.set_drain_mode(principal, payload.draining)
