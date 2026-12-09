"""Streamable HTTP Model Context Protocol (MCP) server endpoint (/mcp)."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from act_ci import __version__
from act_ci.log_reads import LogReadPool, encode_json, iter_json
from act_ci.models import (
    ApiError,
    Principal,
    RegisterRepoRequest,
    SetResourceLimitsRequest,
    SetDrainRequest,
    TriggerRunRequest,
)
from act_ci.run_wait import DEFAULT_WAIT_SECONDS, wait_for_disconnect
from act_ci.schedules import list_schedules
from act_ci.service import CiService

mcp_router = APIRouter(tags=["mcp"])

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"

# Complete MCP tool catalog.
# Notice: tools/list filters this list by the caller's role, while actual authorization
# is strictly enforced inside CiService (the API/service layer), never merely in MCP.
MCP_TOOLS_SPEC: tuple[dict[str, Any], ...] = (
    {
        "name": "list_repos",
        "min_roles": ("operator", "viewer"),
        "definition": {
            "name": "list_repos",
            "description": "List configured repositories (metadata only; never includes credentials or secrets).",
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
    },
    {
        "name": "register_repo",
        "min_roles": ("operator",),
        "definition": {
            "name": "register_repo",
            "description": (
                "Register a Git repository so its workflows can be run with trigger_run. "
                "By default the repository inherits the account-wide Git credential "
                "(configure it once in Act-CI settings), so no token is needed here. "
                "Never pass API keys or workflow secrets through this tool: ask the operator "
                "to add them in the Act-CI UI. Idempotent: re-registering the same name and "
                "git_url returns the existing repository."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Short slug used by trigger_run (e.g. my-service).",
                    },
                    "git_url": {
                        "type": "string",
                        "description": "Clone URL, e.g. https://github.com/owner/repo.git or git@github.com:owner/repo.git.",
                    },
                    "credential_type": {
                        "type": "string",
                        "enum": ["global", "none", "token", "deploy_key"],
                        "default": "global",
                        "description": "Use 'global' to reuse the account-wide Git credential.",
                    },
                    "credential_value": {
                        "type": "string",
                        "description": "Only for credential_type token/deploy_key. Prefer 'global'.",
                    },
                    "default_image": {
                        "type": "string",
                        "default": "catthehacker/ubuntu:act-22.04",
                        "description": "Container image mapped to ubuntu-* runner labels.",
                    },
                    "timeout_seconds": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 86400,
                        "default": 1800,
                    },
                },
                "required": ["name", "git_url"],
                "additionalProperties": False,
            },
        },
    },
    {
        "name": "get_resource_limits",
        "min_roles": ("operator", "viewer"),
        "definition": {
            "name": "get_resource_limits",
            "description": (
                "Show a repository's default RAM and CPU limits, its per-workflow limits, and the "
                "server's budget and defaults. A run uses the first limit set in this order: "
                "trigger_run's ram_mb/cpus, the workflow's limit, the repository's default, "
                "then the server default."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Configured repository name."},
                },
                "required": ["repo"],
                "additionalProperties": False,
            },
        },
    },
    {
        "name": "set_resource_limits",
        "min_roles": ("operator",),
        "definition": {
            "name": "set_resource_limits",
            "description": (
                "Set or clear a repository's default RAM and CPU limits, or one workflow's limits. "
                "Both values are replaced: leave one out or pass null to clear it. Clearing both "
                "for a workflow makes it use the repository's defaults again. Limits must fit the "
                "server's budget."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Configured repository name."},
                    "workflow": {
                        "type": "string",
                        "description": "Workflow file (e.g. .github/workflows/ci.yml). Leave out to set the repository's defaults.",
                    },
                    "ram_mb": {
                        "type": ["integer", "null"],
                        "minimum": 64,
                        "maximum": 1048576,
                        "description": "RAM limit in MiB, or null to clear it.",
                    },
                    "cpus": {
                        "type": ["number", "null"],
                        "exclusiveMinimum": 0,
                        "maximum": 256,
                        "description": "CPU core limit, or null to clear it.",
                    },
                },
                "required": ["repo"],
                "additionalProperties": False,
            },
        },
    },
    {
        "name": "list_recent_runs",
        "min_roles": ("operator", "viewer"),
        "definition": {
            "name": "list_recent_runs",
            "description": "List recent CI runs (including queue wait_reason and resource limits/usage), optionally filtered by repository name or status.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Filter by repository name.",
                    },
                    "status": {
                        "type": "string",
                        "enum": [
                            "queued",
                            "running",
                            "passed",
                            "failed",
                            "cancelled",
                            "timed_out",
                        ],
                        "description": "Filter by run status.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 200,
                        "default": 25,
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "name": "get_run_status",
        "min_roles": ("operator", "viewer"),
        "definition": {
            "name": "get_run_status",
            "description": "Get the current status, queue wait_reason, commit SHA, exit code, timestamps, and resource limits/usage (slot, RAM/CPU, OOM status, sampled peak RAM per container) of a CI run.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "string",
                        "description": "The run identifier (e.g. run_...).",
                    }
                },
                "required": ["run_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "name": "get_run_log",
        "min_roles": ("operator", "viewer"),
        "definition": {
            "name": "get_run_log",
            "description": "Get structured job and step logs, with each step's duration_seconds, for a CI run. Viewers can read logs of non-private runs only.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "string",
                        "description": "The run identifier (e.g. run_...).",
                    }
                },
                "required": ["run_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "name": "wait_for_run",
        "min_roles": ("operator", "viewer"),
        "definition": {
            "name": "wait_for_run",
            "description": (
                "Wait until a CI run finishes or timeout_seconds pass, then return its status, "
                "conclusion, duration and failed jobs and steps. Use this instead of calling "
                "get_run_status again and again. If timed_out is true, call it again. If "
                "wait_ended is 'too_many_waiters', 'draining' or 'shutting_down', it returned "
                "without waiting: check again later."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "string",
                        "description": "The run identifier (e.g. run_...).",
                    },
                    "timeout_seconds": {
                        "type": "number",
                        "minimum": 0,
                        "default": DEFAULT_WAIT_SECONDS,
                        "description": (
                            f"How long to wait (default {DEFAULT_WAIT_SECONDS}). Larger values "
                            "are lowered to the server's maximum (300 unless changed). Many MCP "
                            "clients stop a tool call after 60-120 seconds, so stay below yours."
                        ),
                    },
                },
                "required": ["run_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "name": "get_run_failures",
        "min_roles": ("operator", "viewer"),
        "definition": {
            "name": "get_run_failures",
            "description": (
                "Get a CI run's failed tests in one small answer: job, step, test name, file "
                "and line if known, and a short error. Read from the step logs: go test -json, "
                "JUnit XML and Playwright JSON printed to the log, and go test, pytest, "
                "Playwright, Jest, Vitest and cargo test output, and from test reports the "
                "run kept as artifacts. Failed steps with no "
                "recognised tests get the last lines of their log instead. Use this before "
                "get_run_log. Viewers can read non-private runs only."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "string",
                        "description": "The run identifier (e.g. run_...).",
                    }
                },
                "required": ["run_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "name": "list_run_artifacts",
        "min_roles": ("operator", "viewer"),
        "definition": {
            "name": "list_run_artifacts",
            "description": (
                "List the files a CI run uploaded with actions/upload-artifact and Act-CI kept, "
                "with sizes, whether a size limit cut them, when they expire, and a download_url "
                "for each. The files aren't returned here: download a file with an HTTP GET of "
                "its download_url on this server, sending the same bearer token. Viewers can "
                "list artifacts of non-private runs only."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "string",
                        "description": "The run identifier (e.g. run_...).",
                    }
                },
                "required": ["run_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "name": "trigger_run",
        "min_roles": ("operator",),
        "definition": {
            "name": "trigger_run",
            "description": "Queue a new CI run for a repository at a branch, tag, or commit SHA, with optional overlay files or replacement workflow.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Configured repository name.",
                    },
                    "ref": {
                        "type": "string",
                        "default": "HEAD",
                        "description": "Branch, tag, or commit SHA to check out.",
                    },
                    "workflow": {
                        "type": "string",
                        "description": "Optional relative path to workflow file (e.g. .github/workflows/ci.yml).",
                    },
                    "event": {
                        "type": "string",
                        "description": "Optional GitHub Actions event name (e.g. push, workflow_dispatch).",
                    },
                    "overlay": {
                        "type": "object",
                        "additionalProperties": {"type": "string"},
                        "description": "Optional map of workspace-relative file paths to UTF-8 text contents overlaid onto checkout.",
                    },
                    "replacement_workflow": {
                        "type": "string",
                        "description": "Optional full YAML workflow text to run instead of the repo's .github/workflows.",
                    },
                    "private": {
                        "type": "boolean",
                        "default": False,
                        "description": "When true, run logs and overlay contents are hidden from viewer tokens.",
                    },
                    "callback_url": {
                        "type": "string",
                        "description": "Optional HTTP(S) URL to POST {run_id, status} when the run finishes.",
                    },
                    "group": {
                        "type": "string",
                        "description": (
                            "Optional per-repository concurrency group name (e.g. 'pr-42'). If the "
                            "repository cancels outdated branch runs, it defaults to the branch name; "
                            "an empty string turns that off for this run."
                        ),
                    },
                    "cancel_outdated": {
                        "type": "boolean",
                        "description": (
                            "When true (requires group), cancels older queued or running runs in the same "
                            "repository and group. Not for deployments: cancelling does not undo side effects "
                            "already performed. Defaults to false, or to true on branches of repositories "
                            "that cancel outdated branch runs; false turns that off for this run."
                        ),
                    },
                    "ram_mb": {
                        "type": "integer",
                        "minimum": 64,
                        "maximum": 1048576,
                        "description": "Optional RAM limit in MiB for this run (up to the server budget).",
                    },
                    "cpus": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                        "maximum": 256,
                        "description": "Optional CPU core limit for this run (up to the server budget).",
                    },
                    "job": {
                        "type": "string",
                        "maxLength": 100,
                        "pattern": "^[A-Za-z_][A-Za-z0-9_-]*$",
                        "description": (
                            "Optional job ID to run instead of every job (jobs it needs also run). "
                            "The run is marked partial: a pass only covers that job."
                        ),
                    },
                    "reuse": {
                        "type": "boolean",
                        "default": True,
                        "description": (
                            "Only matters if the repository reuses recent passing results (off by "
                            "default). Set to false to always run, e.g. for anything that deploys."
                        ),
                    },
                },
                "required": ["repo"],
                "additionalProperties": False,
            },
        },
    },
    {
        "name": "cancel_run",
        "min_roles": ("operator",),
        "definition": {
            "name": "cancel_run",
            "description": "Cancel a queued or running CI run and stop its containers.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "string",
                        "description": "The run identifier to cancel.",
                    }
                },
                "required": ["run_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "name": "rerun_failed_jobs",
        "min_roles": ("operator",),
        "definition": {
            "name": "rerun_failed_jobs",
            "description": (
                "Rerun only the failed jobs of a finished run, at the same commit, with the same "
                "workflow, event and settings. Queues one partial run per failed job (jobs it "
                "needs run too); each links back with rerun_of_run_id. Fork pull request runs "
                "can't be rerun."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "string",
                        "description": "The finished run whose failed jobs to rerun.",
                    }
                },
                "required": ["run_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "name": "get_queue_status",
        "min_roles": ("operator", "viewer"),
        "definition": {
            "name": "get_queue_status",
            "description": (
                "Show whether Act-CI is draining, how many runs are active and queued, and "
                "whether it's safe to restart (draining and no active runs)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
    },
    {
        "name": "set_drain_mode",
        "min_roles": ("operator",),
        "definition": {
            "name": "set_drain_mode",
            "description": (
                "Turn drain mode on or off. While draining, no new runs start, active runs "
                "finish and queued runs stay queued. A restart also ends drain mode."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "draining": {
                        "type": "boolean",
                        "description": "True to stop starting new runs, false to continue the queue.",
                    }
                },
                "required": ["draining"],
                "additionalProperties": False,
            },
        },
    },
    {
        "name": "list_schedules",
        "min_roles": ("operator",),
        "definition": {
            "name": "list_schedules",
            "description": (
                "List scheduled runs: repository, cron expression (5 fields, UTC), ref, "
                "workflow, whether it's on, and the next and last run. Admins add and change "
                "schedules in the web UI."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Only this configured repository's schedules.",
                    },
                },
                "additionalProperties": False,
            },
        },
    },
)

ALL_MCP_TOOL_NAMES: tuple[str, ...] = tuple(t["name"] for t in MCP_TOOLS_SPEC)


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(
    req_id: Any, code: int, message: str, data: Any | None = None
) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _dispatch_tool_call(
    svc: CiService,
    principal: Principal,
    tool_name: str,
    arguments: dict[str, Any],
) -> Any:
    """Thin wrapper over CiService methods — all RBAC is enforced in CiService."""
    if tool_name == "list_repos":
        repos = svc.list_repos(principal)
        return [r.model_dump() for r in repos]

    if tool_name == "register_repo":
        try:
            req = RegisterRepoRequest(**arguments)
        except Exception as exc:
            svc.record_protocol_call(principal, "repos.register", "invalid_request:schema")
            raise ApiError(422, f"Invalid register_repo arguments: {exc}", "invalid_request") from exc
        repo = svc.register_repo(principal, req)
        return repo.model_dump()

    if tool_name == "get_resource_limits":
        return svc.get_resource_limits(principal, str(arguments.get("repo") or "")).model_dump()

    if tool_name == "set_resource_limits":
        args = dict(arguments)
        repo = str(args.pop("repo", "") or "")
        try:
            req = SetResourceLimitsRequest.model_validate(args, strict=False)
            unknown = set(args) - set(SetResourceLimitsRequest.model_fields)
            if unknown:
                raise ValueError(f"unknown arguments: {sorted(unknown)}")
        except Exception as exc:
            svc.record_protocol_call(principal, "repos.limits.set", "invalid_request:schema")
            raise ApiError(
                422, f"Invalid set_resource_limits arguments: {exc}", "invalid_request"
            ) from exc
        return svc.set_resource_limits(principal, repo, req).model_dump()

    if tool_name == "list_recent_runs":
        runs = svc.list_runs(
            principal,
            repo=arguments.get("repo"),
            status=arguments.get("status"),
            limit=int(arguments.get("limit", 25)),
        )
        return [r.model_dump(exclude_none=True) for r in runs]

    if tool_name == "get_run_status":
        run_id = str(arguments.get("run_id") or "").strip()
        if not run_id:
            svc.record_protocol_call(principal, "runs.get", "invalid_request:missing_run_id")
            raise ApiError(422, "run_id is required", "invalid_request")
        run = svc.get_run_status(principal, run_id)
        return run.model_dump(exclude_none=True)

    if tool_name == "get_run_log":
        run_id = str(arguments.get("run_id") or "").strip()
        if not run_id:
            svc.record_protocol_call(principal, "runs.logs", "invalid_request:missing_run_id")
            raise ApiError(422, "run_id is required", "invalid_request")
        logs = svc.get_run_logs(principal, run_id)
        return logs.model_dump()

    if tool_name == "get_run_failures":
        run_id = str(arguments.get("run_id") or "").strip()
        if not run_id:
            svc.record_protocol_call(principal, "runs.failures", "invalid_request:missing_run_id")
            raise ApiError(422, "run_id is required", "invalid_request")
        return svc.get_run_failures(principal, run_id).model_dump()

    if tool_name == "list_run_artifacts":
        run_id = str(arguments.get("run_id") or "").strip()
        if not run_id:
            svc.record_protocol_call(principal, "runs.artifacts", "invalid_request:missing_run_id")
            raise ApiError(422, "run_id is required", "invalid_request")
        return svc.list_run_artifacts(principal, run_id).model_dump()

    if tool_name == "trigger_run":
        try:
            req = TriggerRunRequest(**arguments)
        except Exception as exc:
            svc.record_protocol_call(principal, "runs.trigger", "invalid_request:schema")
            raise ApiError(422, f"Invalid trigger_run arguments: {exc}", "invalid_request") from exc
        run = svc.trigger_run(principal, req)
        return run.model_dump(exclude_none=True)

    if tool_name == "cancel_run":
        run_id = str(arguments.get("run_id") or "").strip()
        if not run_id:
            svc.record_protocol_call(principal, "runs.cancel", "invalid_request:missing_run_id")
            raise ApiError(422, "run_id is required", "invalid_request")
        run = svc.cancel_run(principal, run_id)
        return run.model_dump(exclude_none=True)

    if tool_name == "rerun_failed_jobs":
        run_id = str(arguments.get("run_id") or "").strip()
        if not run_id:
            svc.record_protocol_call(principal, "runs.rerun_failed", "invalid_request:missing_run_id")
            raise ApiError(422, "run_id is required", "invalid_request")
        return svc.rerun_failed_jobs(principal, run_id).model_dump(exclude_none=True)

    if tool_name == "get_queue_status":
        return svc.queue_status(principal).model_dump()

    if tool_name == "set_drain_mode":
        try:
            drain_req = SetDrainRequest(**arguments)
        except Exception as exc:
            svc.record_protocol_call(principal, "queue.drain", "invalid_request:schema")
            raise ApiError(422, f"Invalid set_drain_mode arguments: {exc}", "invalid_request") from exc
        return svc.set_drain_mode(principal, drain_req.draining).model_dump()

    if tool_name == "list_schedules":
        repo_arg = arguments.get("repo")
        return [
            v.model_dump()
            for v in list_schedules(svc, principal, str(repo_arg) if repo_arg else None)
        ]

    svc.record_protocol_call(principal, f"mcp.tools.unknown:{tool_name}", "not_found")
    raise ApiError(404, f"Unknown MCP tool '{tool_name}'", "not_found")


def _handle_single_rpc(
    svc: CiService,
    principal: Principal,
    msg: Any,
) -> dict[str, Any] | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        svc.record_protocol_call(principal, "mcp.invalid_request", "invalid_request")
        return _jsonrpc_error(None, -32600, "Invalid JSON-RPC 2.0 request")

    method = msg.get("method")
    req_id = msg.get("id")
    is_notification = "id" not in msg
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    if not isinstance(method, str) or not method:
        svc.record_protocol_call(principal, "mcp.invalid_method", "invalid_request")
        return _jsonrpc_error(req_id, -32600, "Missing method")

    if method == "initialize":
        requested_ver = str(params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION)
        negotiated = (
            requested_ver
            if requested_ver in SUPPORTED_PROTOCOL_VERSIONS
            else DEFAULT_PROTOCOL_VERSION
        )
        svc.record_protocol_call(principal, "mcp.initialize", "ok")
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "act-ci", "version": __version__},
            },
        )

    if method in ("notifications/initialized", "notifications/cancelled"):
        svc.record_protocol_call(principal, f"mcp.{method}", "ok")
        return None

    if method == "ping":
        svc.record_protocol_call(principal, "mcp.ping", "ok")
        return _jsonrpc_result(req_id, {})

    if method == "tools/list":
        visible_tools = [
            item["definition"]
            for item in MCP_TOOLS_SPEC
            if principal.role in item["min_roles"]
        ]
        svc.record_protocol_call(principal, "mcp.tools.list", "ok")
        return _jsonrpc_result(req_id, {"tools": visible_tools})

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            svc.record_protocol_call(
                principal, f"mcp.tools.call:{tool_name}", "invalid_request:arguments"
            )
            return _jsonrpc_error(req_id, -32602, "Tool arguments must be an object")

        try:
            payload = _dispatch_tool_call(svc, principal, tool_name, arguments)
            serialized = "".join(iter_json(payload, indent=2, ensure_ascii=True))
            return _jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": serialized}],
                    "structuredContent": {"result": payload}
                    if isinstance(payload, list)
                    else payload,
                    "isError": False,
                },
            )
        except ApiError as exc:
            # Map domain/RBAC errors into clean JSON-RPC or MCP tool errors
            rpc_code = {
                401: -32001,
                403: -32003,
                404: -32004,
                422: -32602,
            }.get(exc.status_code, -32000)
            return _jsonrpc_error(
                req_id,
                rpc_code,
                exc.detail,
                {"http_status": exc.status_code},
            )

    svc.record_protocol_call(principal, f"mcp.unknown:{method}", "method_not_found")
    if is_notification:
        return None
    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")


def _reads_logs(msg: Any) -> bool:
    if not isinstance(msg, dict) or msg.get("method") != "tools/call":
        return False
    params = msg.get("params")
    return isinstance(params, dict) and params.get("name") in ("get_run_log", "get_run_failures")


def _encoded_rpc_response(
    svc: CiService, principal: Principal, msg: Any
) -> bytes | None:
    resp = _handle_single_rpc(svc, principal, msg)
    return None if resp is None else encode_json(resp)


def _waits_for_run(msg: Any) -> bool:
    if not isinstance(msg, dict) or msg.get("method") != "tools/call":
        return False
    params = msg.get("params")
    return isinstance(params, dict) and params.get("name") == "wait_for_run"


async def _wait_for_run_rpc(
    svc: CiService, principal: Principal, msg: dict[str, Any], request: Request | None
) -> dict[str, Any]:
    """wait_for_run waits on the event loop, so it can't go through _dispatch_tool_call."""
    req_id = msg.get("id")
    arguments = msg["params"].get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        svc.record_protocol_call(
            principal, "mcp.tools.call:wait_for_run", "invalid_request:arguments"
        )
        return _jsonrpc_error(req_id, -32602, "Tool arguments must be an object")
    try:
        unknown = set(arguments) - {"run_id", "timeout_seconds"}
        if unknown:
            svc.record_protocol_call(principal, "runs.wait", "invalid_request:schema")
            raise ApiError(
                422, f"Invalid wait_for_run arguments: {sorted(unknown)}", "invalid_request"
            )
        run_id = str(arguments.get("run_id") or "").strip()
        if not run_id:
            svc.record_protocol_call(principal, "runs.wait", "invalid_request:missing_run_id")
            raise ApiError(422, "run_id is required", "invalid_request")
        result = await svc.wait_for_run(
            principal,
            run_id,
            arguments.get("timeout_seconds"),
            disconnected=(lambda: wait_for_disconnect(request.receive)) if request else None,
        )
    except ApiError as exc:
        rpc_code = {401: -32001, 403: -32003, 404: -32004, 422: -32602}.get(
            exc.status_code, -32000
        )
        return _jsonrpc_error(req_id, rpc_code, exc.detail, {"http_status": exc.status_code})
    payload = result.model_dump()
    return _jsonrpc_result(
        req_id,
        {
            "content": [{"type": "text", "text": json.dumps(payload, indent=2)}],
            "structuredContent": payload,
            "isError": False,
        },
    )


# A batch runs its items one after another, so it's limited: at most this many items, and at
# most one wait_for_run, so one request never waits longer than ACT_CI_RUN_WAIT_MAX_SECONDS.
MAX_BATCH_ITEMS = 100
MAX_WAITS_PER_BATCH = 1


async def _handle_rpc(
    svc: CiService,
    principal: Principal,
    log_reads: LogReadPool,
    msg: Any,
    request: Request | None = None,
) -> bytes | None:
    """Handle one message and return its encoded response.

    Only log reads use a worker thread. Other tools stay on the event loop, because starting
    and cancelling runs sets the scheduler's asyncio events, which aren't thread-safe.
    wait_for_run waits on the event loop without a thread.
    """
    if _waits_for_run(msg) and msg.get("jsonrpc") == "2.0":
        if "id" not in msg:
            # A notification gets no answer, so waiting would only hold the connection.
            svc.record_protocol_call(principal, "runs.wait", "invalid_request:notification")
            return None
        return encode_json(await _wait_for_run_rpc(svc, principal, msg, request))
    if _reads_logs(msg):
        return await log_reads.run(_encoded_rpc_response, svc, principal, msg)
    return _encoded_rpc_response(svc, principal, msg)


@mcp_router.post("/mcp")
async def mcp_post_endpoint(request: Request) -> Response:
    svc: CiService = request.app.state.service
    log_reads: LogReadPool = request.app.state.log_reads

    # Peek action label for unauthenticated audit visibility if JSON is readable
    raw_body = await request.body()
    attempted_action = "mcp.request"
    parsed_body: Any = None
    parse_error = False
    try:
        parsed_body = json.loads(raw_body.decode("utf-8"))
        if isinstance(parsed_body, dict) and isinstance(parsed_body.get("method"), str):
            m = parsed_body["method"]
            if m == "tools/call" and isinstance(parsed_body.get("params"), dict):
                tname = parsed_body["params"].get("name")
                attempted_action = f"mcp.tools.call:{tname}" if tname else "mcp.tools.call"
            else:
                attempted_action = f"mcp.{m}"
    except Exception:
        parse_error = True

    principal = svc.authenticate_bearer(
        request.headers.get("authorization"),
        source="mcp",
        attempted_action=attempted_action,
    )

    if parse_error:
        svc.record_protocol_call(principal, "mcp.parse_error", "parse_error")
        return JSONResponse(
            status_code=400,
            content=_jsonrpc_error(None, -32700, "Parse error: invalid JSON"),
        )

    if isinstance(parsed_body, list):
        if not parsed_body:
            svc.record_protocol_call(principal, "mcp.empty_batch", "invalid_request")
            return JSONResponse(
                status_code=400,
                content=_jsonrpc_error(None, -32600, "Empty JSON-RPC batch"),
            )
        if len(parsed_body) > MAX_BATCH_ITEMS:
            svc.record_protocol_call(principal, "mcp.batch_too_large", "invalid_request")
            return JSONResponse(
                status_code=400,
                content=_jsonrpc_error(
                    None, -32600, f"A JSON-RPC batch can hold at most {MAX_BATCH_ITEMS} calls"
                ),
            )
        responses = []
        waits = 0
        for item in parsed_body:  # one at a time, so results and side effects stay in order
            if _waits_for_run(item):
                waits += 1
                if waits > MAX_WAITS_PER_BATCH:
                    svc.record_protocol_call(principal, "runs.wait", "invalid_request:batch")
                    if isinstance(item, dict) and "id" in item:
                        responses.append(
                            encode_json(
                                _jsonrpc_error(
                                    item.get("id"),
                                    -32600,
                                    "Only one wait_for_run call per batch: send the others "
                                    "separately",
                                )
                            )
                        )
                    continue
            resp = await _handle_rpc(svc, principal, log_reads, item, request)
            if resp is not None:
                responses.append(resp)
        if not responses:
            return Response(status_code=202)
        return Response(
            content=b"[" + b",".join(responses) + b"]", media_type="application/json"
        )

    resp = await _handle_rpc(svc, principal, log_reads, parsed_body, request)
    if resp is None:
        return Response(status_code=202)
    return Response(content=resp, media_type="application/json")


@mcp_router.get("/mcp")
async def mcp_get_endpoint(request: Request) -> Response:
    """Per Streamable HTTP MCP spec, GET /mcp authenticates the token and returns 405 if standalone SSE stream is not offered."""
    svc: CiService = request.app.state.service
    principal = svc.authenticate_bearer(
        request.headers.get("authorization"),
        source="mcp",
        attempted_action="mcp.sse_probe",
    )
    svc.record_protocol_call(principal, "mcp.sse_probe", "method_not_allowed")
    return JSONResponse(
        status_code=405,
        headers={"Allow": "POST"},
        content={"detail": "Use HTTP POST /mcp with JSON-RPC 2.0 messages"},
    )
