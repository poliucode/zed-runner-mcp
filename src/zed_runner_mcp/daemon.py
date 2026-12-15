"""Authenticated loopback HTTP daemon for shared runner state."""

import argparse
import asyncio
import os
import re
import secrets
import socket
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, TypeVar

import uvicorn
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from . import __version__
from ._ipc import DaemonEndpoint, FileLock, remove_owned_endpoint, resolve_state_dir, write_endpoint
from .config import build_zed_debug_attach_config, load_workspace_services, validate_workspace_path
from .logs import LogHub, redact_secrets
from .models import (
    AuditEvent,
    DaemonStatus,
    PanelSnapshot,
    PanelSummary,
    PanelWorkspaceSnapshot,
    RunMode,
    ServiceRuntimeState,
    ServiceSpec,
)
from .process_manager import ProcessSupervisor, enrich_state
from .zed_bridge import discover_zed_workspaces, inspect_zed_config, open_in_zed, read_zed_logs

_JSON = TypeAdapter(Any)
_InputT = TypeVar("_InputT", bound=BaseModel)


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class _Workspace(_Input):
    workspace_path: str = Field(min_length=1)
    strict_allowlist: bool = False


class _Status(_Workspace):
    service_id: str | None = None


class _PanelSnapshot(_Input):
    workspace_path: str | None = None
    include_zed: bool = True
    limit: int = Field(default=30, ge=0, le=100)
    strict_allowlist: bool = False


class _Service(_Workspace):
    service_id: str = Field(min_length=1)


class _Control(_Service):
    caller: str = Field(default="local", min_length=1, max_length=128)
    agent_control: bool = False
    idempotency_key: str | None = Field(default=None, max_length=256)


class _Start(_Control):
    mode: RunMode | None = None
    wait_timeout_sec: float = Field(default=20.0, ge=0)


class _Stop(_Control):
    force: bool = False


class _LogRequest(_Service):
    run_id: str = "current"
    strip_ansi: bool = True
    redact: bool = True


class _ReadLog(_LogRequest):
    cursor: int | None = Field(default=None, ge=0)
    tail_lines: int = Field(default=100, ge=0)
    max_bytes: int = Field(default=32768, ge=0)
    mode: Literal["raw", "errors"] = "raw"


class _SearchLog(_LogRequest):
    query: str
    context_lines: int = Field(default=2, ge=0)
    max_matches: int = Field(default=50, ge=0)


class _ZedLog(_Input):
    tail_lines: int = Field(default=100, ge=0)
    level: str | None = None
    query: str | None = None
    max_bytes: int = Field(default=32768, ge=0)


class _ZedOpen(_Input):
    target_path: str = Field(min_length=1)
    line: int | None = Field(default=None, ge=1)


def _response(data: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(_JSON.dump_python(data, mode="json"), status_code=status)


async def _payload(request: Request, schema: type[_InputT]) -> _InputT:
    return schema.model_validate(await request.json())


async def _request_error(request: Request, error: Exception) -> JSONResponse:
    if isinstance(error, HTTPException):
        return _response({"detail": error.detail}, error.status_code)
    if isinstance(error, ValidationError):
        issues = error.errors(include_input=False, include_context=False, include_url=False)
        detail = ". ".join(
            f"{'.'.join(str(part) for part in issue['loc'])}: {issue['msg']}" for issue in issues
        )
        return _response({"detail": detail}, 422)
    if isinstance(error, PermissionError):
        status = 403
    elif isinstance(error, FileNotFoundError):
        status = 404
    else:
        status = 400
    return _response({"detail": redact_secrets(str(error))}, status)


def _safe_spec(spec: ServiceSpec) -> ServiceSpec:
    debug = spec.debug
    if debug is not None:
        debug = debug.model_copy(update={"extra_env": dict.fromkeys(debug.extra_env, "[REDACTED]")})
    return spec.model_copy(update={"env": dict.fromkeys(spec.env, "[REDACTED]"), "debug": debug})


def _select_service(services: list[ServiceSpec], service_id: str) -> ServiceSpec:
    for service in services:
        if service.id == service_id:
            return service
    raise HTTPException(404, f"Unknown service {service_id!r}")


class _Daemon:
    def __init__(self, endpoint: DaemonEndpoint, idle_timeout: float) -> None:
        self.endpoint = endpoint
        self.idle_timeout = idle_timeout
        self.logs = LogHub(endpoint.state_dir)
        self.supervisor = ProcessSupervisor(endpoint.state_dir, self.logs)
        self.server: uvicorn.Server
        self.last_request = 0.0
        self.in_flight = 0
        self.authorization = endpoint.headers["Authorization"].encode("ascii")

    def application(self) -> Starlette:
        app = Starlette(
            lifespan=self.lifespan,
            routes=[
                Route("/health", self.health),
                Route("/shutdown", self.shutdown, methods=["POST"]),
                Route("/audit", self.audit),
                Route("/workspaces", self.workspaces),
                Route("/services/list", self.list_services, methods=["POST"]),
                Route("/services/status", self.service_status, methods=["POST"]),
                Route("/panel/snapshot", self.panel_snapshot, methods=["POST"]),
                Route("/services/start", self.start_service, methods=["POST"]),
                Route("/services/stop", self.stop_service, methods=["POST"]),
                Route("/services/restart", self.restart_service, methods=["POST"]),
                Route("/operations/{operation_id}", self.operation),
                Route("/logs/read", self.read_logs, methods=["POST"]),
                Route("/logs/search", self.search_logs, methods=["POST"]),
                Route("/zed/debug-config", self.debug_config, methods=["POST"]),
                Route("/zed/logs", self.zed_logs, methods=["POST"]),
                Route("/zed/config", self.zed_config),
                Route("/zed/open", self.zed_open, methods=["POST"]),
            ],
            exception_handlers={
                error: _request_error
                for error in (
                    HTTPException,
                    ValidationError,
                    ValueError,
                    re.error,
                    PermissionError,
                    FileNotFoundError,
                    NotADirectoryError,
                )
            },
        )
        app.add_middleware(BaseHTTPMiddleware, dispatch=self.authorize)
        return app

    @asynccontextmanager
    async def lifespan(self, app: Starlette) -> AsyncIterator[None]:
        watchdog = None
        try:
            await self.supervisor.recover()
            write_endpoint(self.endpoint)
            self.last_request = asyncio.get_running_loop().time()
            if self.idle_timeout:
                watchdog = asyncio.create_task(self.watch_idle())
            yield
        finally:
            if watchdog is not None:
                watchdog.cancel()
                with suppress(asyncio.CancelledError):
                    await watchdog
            try:
                await self.supervisor.close()
            finally:
                remove_owned_endpoint(self.endpoint)

    async def watch_idle(self) -> None:
        loop = asyncio.get_running_loop()
        while not self.server.should_exit:
            await asyncio.sleep(min(1.0, self.idle_timeout / 4))
            if (
                self.in_flight == 0
                and self.supervisor.active_service_count == 0
                and loop.time() - self.last_request >= self.idle_timeout
            ):
                self.server.should_exit = True

    async def authorize(
        self,
        request: Request,
        call_next: RequestResponseEndpoint,
    ) -> Response:
        loop = asyncio.get_running_loop()
        self.in_flight += 1
        self.last_request = loop.time()
        try:
            received = request.headers.get("Authorization", "").encode("latin-1")
            if not secrets.compare_digest(received, self.authorization):
                return JSONResponse(
                    {"detail": "Unauthorized"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
            return await call_next(request)
        finally:
            self.in_flight -= 1
            self.last_request = loop.time()

    def daemon_status(self) -> DaemonStatus:
        return DaemonStatus(
            pid=self.endpoint.pid,
            host=self.endpoint.host,
            port=self.endpoint.port,
            started_at=self.endpoint.started_at,
            version=self.endpoint.version,
            active_services=self.supervisor.active_service_count,
        )

    async def health(self, request: Request) -> JSONResponse:
        return _response(self.daemon_status())

    async def shutdown(self, request: Request) -> JSONResponse:
        self.server.should_exit = True
        return _response({"status": "shutting_down"})

    async def audit(self, request: Request) -> JSONResponse:
        limit = int(request.query_params.get("limit", "100"))
        if not 0 <= limit <= 10_000:
            raise ValueError("Audit limit must be between 0 and 10000")
        path = self.endpoint.state_dir / "audit.jsonl"
        entries = []
        if limit and path.is_file():
            with path.open(encoding="utf-8") as stream:
                for line in reversed(deque(stream, maxlen=limit)):
                    with suppress(ValidationError):
                        entries.append(AuditEvent.model_validate_json(line))
        return _response(entries)

    async def workspaces(self, request: Request) -> JSONResponse:
        limit = int(request.query_params.get("limit", "30"))
        if not 0 <= limit <= 10_000:
            raise ValueError("Workspace limit must be between 0 and 10000")
        include_zed = TypeAdapter(bool).validate_python(
            request.query_params.get("include_zed", True)
        )
        zed = await asyncio.to_thread(discover_zed_workspaces, limit) if include_zed else []
        active = []
        matched: set[int] = set()
        for path in sorted(self.supervisor.active_workspaces()):
            existing = next(
                (
                    (index, info)
                    for index, info in enumerate(zed)
                    if any(Path(item) == path for item in info.paths)
                ),
                None,
            )
            if existing is not None:
                index, info = existing
                if index not in matched:
                    active.append(info)
                    matched.add(index)
            else:
                active.append(
                    {
                        "workspace_id": None,
                        "paths": [str(path)],
                        "channel": "runner",
                        "timestamp": None,
                        "trusted": None,
                        "has_tasks_json": (path / ".zed" / "tasks.json").is_file(),
                        "has_runner_toml": (path / ".zed" / "runner.toml").is_file(),
                    }
                )
        return _response(
            (active + [info for i, info in enumerate(zed) if i not in matched])[:limit]
        )

    @staticmethod
    async def catalog(options: _Workspace) -> tuple[Path, list[ServiceSpec]]:
        workspace = validate_workspace_path(options.workspace_path)
        services = await asyncio.to_thread(
            load_workspace_services,
            workspace,
            strict_allowlist=options.strict_allowlist,
        )
        return workspace, services

    async def list_services(self, request: Request) -> JSONResponse:
        _, services = await self.catalog(await _payload(request, _Workspace))
        return _response([_safe_spec(spec) for spec in services])

    def workspace_states(
        self, workspace: Path, services: list[ServiceSpec]
    ) -> dict[str, ServiceRuntimeState]:
        states = {state.spec.id: state for state in self.supervisor.get_states(workspace)}
        for spec in services:
            if spec.id in states:
                states[spec.id].spec = spec
            else:
                states[spec.id] = ServiceRuntimeState(spec=spec)
        for state in states.values():
            state.spec = _safe_spec(state.spec)
        return states

    @staticmethod
    async def enriched_states(states: list[ServiceRuntimeState]) -> list[ServiceRuntimeState]:
        return await asyncio.to_thread(lambda: [enrich_state(state) for state in states])

    async def service_status(self, request: Request) -> JSONResponse:
        options = await _payload(request, _Status)
        workspace, services = await self.catalog(options)
        states = self.workspace_states(workspace, services)
        if options.service_id is not None:
            if options.service_id not in states:
                raise HTTPException(404, f"Unknown service {options.service_id!r}")
            return _response(await asyncio.to_thread(enrich_state, states[options.service_id]))
        return _response(await self.enriched_states(list(states.values())))

    async def panel_snapshot(self, request: Request) -> JSONResponse:
        options = await _payload(request, _PanelSnapshot)
        active: dict[Path, Path] = {}
        for path in sorted(self.supervisor.active_workspaces()):
            with suppress(OSError, ValueError, RuntimeError):
                resolved = path.resolve()
                active[Path(os.path.normcase(resolved))] = resolved

        candidates = {key: (path, "runner") for key, path in active.items()}
        explicit = None
        if options.workspace_path is not None:
            path = validate_workspace_path(options.workspace_path)
            explicit = Path(os.path.normcase(path))
            candidates.setdefault(explicit, (path, "runner"))

        if options.include_zed and options.limit:
            zed = []
            with suppress(OSError, ValueError, RuntimeError):
                zed = await asyncio.to_thread(discover_zed_workspaces, options.limit)
            for info in zed:
                for raw_path in info.paths:
                    path = Path(raw_path)
                    if not path.is_absolute():
                        continue
                    with suppress(OSError, ValueError, RuntimeError):
                        resolved = path.resolve()
                        key = Path(os.path.normcase(resolved))
                        if key not in active and not (info.has_tasks_json or info.has_runner_toml):
                            continue
                        if key not in candidates or candidates[key][1] == "runner":
                            candidates[key] = (resolved, info.channel)

        workspaces = []
        for key, (path, channel) in candidates.items():
            try:
                has_tasks_json = (path / ".zed" / "tasks.json").is_file()
                has_runner_toml = (path / ".zed" / "runner.toml").is_file()
                configured = has_tasks_json or has_runner_toml
                if key not in active and key != explicit and not configured:
                    continue
                services = await asyncio.to_thread(
                    load_workspace_services, path, strict_allowlist=options.strict_allowlist
                )
            except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
                continue
            workspace_states = self.workspace_states(path, services)
            states = await self.enriched_states(list(workspace_states.values()))
            workspaces.append(
                PanelWorkspaceSnapshot(
                    workspace_path=str(path),
                    name=path.name or str(path),
                    channel=channel,
                    has_tasks_json=has_tasks_json,
                    has_runner_toml=has_runner_toml,
                    services=states,
                )
            )

        return _response(
            PanelSnapshot(
                daemon=self.daemon_status(),
                generated_at=datetime.now(UTC).isoformat(),
                summary=PanelSummary.from_workspaces(workspaces),
                workspaces=workspaces,
            )
        )

    async def start_service(self, request: Request) -> JSONResponse:
        return await self.start_or_restart(await _payload(request, _Start), restart=False)

    async def restart_service(self, request: Request) -> JSONResponse:
        return await self.start_or_restart(await _payload(request, _Start), restart=True)

    async def start_or_restart(self, options: _Start, *, restart: bool) -> JSONResponse:
        workspace, services = await self.catalog(options)
        spec = _select_service(services, options.service_id)
        command = self.supervisor.restart if restart else self.supervisor.start
        mode = options.mode
        if restart and mode is None:
            state = self.supervisor.get_state(workspace, spec.id)
            if state and (run := state.current_run or state.last_run):
                mode = run.mode
        return _response(
            await command(
                workspace,
                spec,
                services=services,
                mode=mode or "run",
                caller=options.caller,
                idempotency_key=options.idempotency_key,
                wait_timeout_sec=options.wait_timeout_sec,
                agent_control=options.agent_control or options.strict_allowlist,
            )
        )

    async def stop_service(self, request: Request) -> JSONResponse:
        options = await _payload(request, _Stop)
        workspace, services = await self.catalog(options)
        state = self.supervisor.get_state(workspace, options.service_id)
        spec = next((item for item in services if item.id == options.service_id), None)
        if spec is None:
            if state is None:
                raise HTTPException(404, f"Unknown service {options.service_id!r}")
            spec = state.spec
            if options.strict_allowlist:
                spec = spec.model_copy(update={"allow_agent_control": False})
        return _response(
            await self.supervisor.stop(
                workspace,
                spec,
                caller=options.caller,
                force=options.force,
                idempotency_key=options.idempotency_key,
                agent_control=options.agent_control or options.strict_allowlist,
            )
        )

    async def operation(self, request: Request) -> JSONResponse:
        operation = self.supervisor.get_operation(request.path_params["operation_id"])
        if operation is None:
            raise HTTPException(404, "Unknown operation")
        return _response(operation)

    def resolve_log(self, options: _LogRequest) -> tuple[Path, ServiceSpec | None]:
        workspace = validate_workspace_path(options.workspace_path)
        selector = options.run_id
        state = self.supervisor.get_state(workspace, options.service_id)
        if state is not None:
            if selector == "current" and (record := state.current_run or state.last_run):
                selector = record.run_id
            elif selector == "previous" and state.last_run and state.current_run:
                selector = state.last_run.run_id
        path = self.logs.find_log(workspace, options.service_id, selector)
        return path, state.spec if state is not None else None

    async def read_logs(self, request: Request) -> JSONResponse:
        options = await _payload(request, _ReadLog)
        path, spec = self.resolve_log(options)
        error_regex = spec.error_regex if spec is not None else None
        if options.mode == "errors" and error_regex is None:
            # Archived logs remain readable even if their service configuration has changed.
            with suppress(OSError, ValueError):
                _, services = await self.catalog(options)
                spec = next((item for item in services if item.id == options.service_id), None)
                if spec is not None:
                    error_regex = spec.error_regex
        return _response(
            await asyncio.to_thread(
                self.logs.read_logs,
                path,
                run_id=path.stem,
                cursor=options.cursor,
                tail_lines=options.tail_lines,
                max_bytes=options.max_bytes,
                mode=options.mode,
                error_regex=error_regex,
                strip_ansi_codes=options.strip_ansi,
                redact=options.redact,
            )
        )

    async def search_logs(self, request: Request) -> JSONResponse:
        options = await _payload(request, _SearchLog)
        path, _ = self.resolve_log(options)
        return _response(
            await asyncio.to_thread(
                self.logs.search_logs,
                path,
                options.query,
                context_lines=options.context_lines,
                max_matches=options.max_matches,
                strip_ansi_codes=options.strip_ansi,
                redact=options.redact,
            )
        )

    async def debug_config(self, request: Request) -> JSONResponse:
        options = await _payload(request, _Service)
        _, services = await self.catalog(options)
        return _response(
            build_zed_debug_attach_config(_select_service(services, options.service_id))
        )

    async def zed_logs(self, request: Request) -> JSONResponse:
        options = await _payload(request, _ZedLog)
        return _response(await asyncio.to_thread(read_zed_logs, **options.model_dump()))

    async def zed_config(self, request: Request) -> JSONResponse:
        return _response(await asyncio.to_thread(inspect_zed_config))

    async def zed_open(self, request: Request) -> JSONResponse:
        options = await _payload(request, _ZedOpen)
        return _response(await asyncio.to_thread(open_in_zed, options.target_path, options.line))


def run_daemon(state_dir: Path, *, port: int = 0, idle_timeout_sec: float = 1800.0) -> int:
    """Run one loopback daemon, holding its instance lock for its lifetime."""
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    instance = FileLock(state_dir / "daemon.instance.lock")
    if not instance.try_acquire():
        return 0
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", port))
            record = DaemonEndpoint(
                port=listener.getsockname()[1],
                pid=os.getpid(),
                state_dir=state_dir,
                token=secrets.token_urlsafe(32),
                version=__version__,
                started_at=datetime.now(UTC).isoformat(),
            )
            daemon = _Daemon(record, idle_timeout_sec)
            daemon.server = uvicorn.Server(
                uvicorn.Config(
                    daemon.application(),
                    access_log=False,
                    proxy_headers=False,
                    log_level="warning",
                    ws="none",
                    lifespan="on",
                    timeout_graceful_shutdown=5,
                )
            )
            # The default Windows asyncio loop supports subprocess pipes.
            asyncio.run(daemon.server.serve(sockets=[listener]))
            return 0 if daemon.server.started else 1
    finally:
        instance.release()


def main(argv: list[str] | None = None) -> int:
    """Run the daemon entry point."""
    parser = argparse.ArgumentParser(prog="python -m zed_runner_mcp.daemon")
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument(
        "--idle-timeout", type=float, default=os.getenv("ZED_RUNNER_IDLE_TIMEOUT", "1800")
    )
    options = parser.parse_args(argv)
    if not 0 <= options.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    if not 0 <= options.idle_timeout < float("inf"):
        parser.error("--idle-timeout must be a finite nonnegative number")
    try:
        return run_daemon(
            resolve_state_dir(options.state_dir),
            port=options.port,
            idle_timeout_sec=options.idle_timeout,
        )
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
