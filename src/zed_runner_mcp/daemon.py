"""Authenticated loopback HTTP daemon for shared runner state."""

import argparse
import asyncio
import os
import re
import secrets
import socket
import webbrowser
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, TypeVar
from urllib.parse import urlencode

import uvicorn
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from . import __version__
from ._ipc import DaemonEndpoint, FileLock, remove_owned_endpoint, resolve_state_dir, write_endpoint
from ._panel_assets import load_panel_html, prepare_http_panel_html, validate_panel_url
from .config import build_zed_debug_attach_config, load_workspace_services, validate_workspace_path
from .logs import LogHub, redact_secrets
from .models import (
    AuditEvent,
    DaemonStatus,
    PanelScope,
    PanelSnapshot,
    PanelSummary,
    PanelWorkspaceBrief,
    PanelWorkspaceSnapshot,
    RunMode,
    ServiceRuntimeState,
    ServiceSpec,
    ServiceStatus,
    WebUiTicket,
)
from .process_manager import ProcessSupervisor, enrich_state
from .zed_bridge import discover_zed_workspaces, inspect_zed_config, open_in_zed, read_zed_logs

_JSON = TypeAdapter(Any)
_InputT = TypeVar("_InputT", bound=BaseModel)
_ExpiringT = TypeVar("_ExpiringT", bound="_WebAccess | _PendingTicket")
_TICKET_TTL = 60
_SESSION_TTL = 24 * 60 * 60
_UI_COOKIE = "zed_runner_ui"
_PRIVATE_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class _Workspace(_Input):
    workspace_path: str = Field(min_length=1)
    strict_allowlist: bool = False


class _Status(_Workspace):
    service_id: str | None = None


class _WebSnapshot(_Input):
    workspace_path: str | None = None
    scope: PanelScope = "all"
    include_zed: bool = True


class _PanelSnapshot(_WebSnapshot):
    context_paths: list[str] = Field(default_factory=list)
    limit: int = Field(default=30, ge=0, le=100)
    strict_allowlist: bool = False


class _UiTicket(_Input):
    workspace_path: str | None = None
    scope: PanelScope = "focused"
    read_only: bool = False
    strict_allowlist: bool = False
    allowed_roots: list[str] | None = None


@dataclass(frozen=True)
class _WebAccess:
    expires_at: float
    workspace_path: str | None
    read_only: bool
    strict_allowlist: bool
    allowed_roots: list[Path] | None


@dataclass(frozen=True)
class _PendingTicket:
    expires_at: float
    options: _UiTicket
    allowed_roots: list[Path] | None


class _ServiceTarget(_Input):
    workspace_path: str = Field(min_length=1)
    service_id: str = Field(min_length=1)


class _WebAction(_ServiceTarget):
    action: Literal["start", "debug", "restart", "stop"]
    force: bool = False


class _WebLogs(_ServiceTarget):
    run_id: str = "current"
    cursor: int | None = Field(default=None, ge=0)
    tail_lines: int = Field(default=120, ge=0)
    mode: Literal["raw", "errors"] = "raw"


class _WebUrl(_Input):
    url: str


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


def _store_expiring(
    entries: dict[str, _ExpiringT], key: str, value: _ExpiringT, now: float, limit: int
) -> None:
    for expired in [key for key, item in entries.items() if item.expires_at <= now]:
        del entries[expired]
    if len(entries) >= limit:
        del entries[next(iter(entries))]
    entries[key] = value


def _config_flags(path: Path) -> tuple[bool, bool]:
    config = path / ".zed"
    return (config / "tasks.json").is_file(), (config / "runner.toml").is_file()


def _find_config_ancestor(path: Path) -> Path | None:
    home = Path.home().resolve()
    for parent in path.parents[:8]:
        if parent == parent.parent or parent == home:
            break
        if any(_config_flags(parent)):
            return parent
    return None


def _check_allowed_path(path: Path, allowed_roots: list[Path] | None) -> bool:
    return allowed_roots is None or any(path.is_relative_to(root) for root in allowed_roots)


def _web_path(value: str, allowed_roots: list[Path] | None) -> Path:
    path = Path(value).expanduser().resolve()
    if not _check_allowed_path(path, allowed_roots):
        raise PermissionError("Path is outside the allowed roots")
    return path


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
        self._ui_hosts = {f"127.0.0.1:{endpoint.port}", f"localhost:{endpoint.port}"}
        self._ui_origins = {f"http://{host}" for host in self._ui_hosts}
        self._web_tickets: dict[str, _PendingTicket] = {}
        self._web_sessions: dict[str, _WebAccess] = {}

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
                Route("/ui/ticket", self.ui_ticket, methods=["POST"]),
                Route("/ui/auth", self.ui_auth),
                Route("/ui", self.ui_panel),
                Route("/ui/api/snapshot", self.web_snapshot, methods=["POST"]),
                Route("/ui/api/action", self.web_action, methods=["POST"]),
                Route("/ui/api/logs", self.web_logs, methods=["POST"]),
                Route("/ui/api/open-zed", self.web_open_zed, methods=["POST"]),
                Route("/ui/api/open-url", self.web_open_url, methods=["POST"]),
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
            path = request.scope["path"]
            if (path == "/ui" or path.startswith("/ui/")) and path != "/ui/ticket":
                return await self.authorize_ui(request, call_next)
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

    async def authorize_ui(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        hosts = request.headers.getlist("host")
        if len(hosts) != 1 or hosts[0].lower() not in self._ui_hosts:
            return _response({"detail": "Invalid Host"}, 403)
        if request.scope["path"].startswith("/ui/api/"):
            if request.method != "POST":
                return JSONResponse(
                    {"detail": "Method Not Allowed"}, status_code=405, headers={"Allow": "POST"}
                )
            origins = request.headers.getlist("origin")
            if (
                len(origins) != 1
                or origins[0].lower() not in self._ui_origins
                or request.headers.getlist("x-zed-runner-ui") != ["1"]
            ):
                return _response({"detail": "Invalid UI request"}, 403)
            token = request.cookies.get(_UI_COOKIE, "")
            session = self._web_sessions.get(token)
            if session is not None and session.expires_at <= asyncio.get_running_loop().time():
                del self._web_sessions[token]
                session = None
            if session is None:
                return _response({"detail": "Session expired"}, 401)
            request.state.web_session = session
        return await call_next(request)

    async def ui_ticket(self, request: Request) -> JSONResponse:
        options = await _payload(request, _UiTicket)
        roots = None if options.allowed_roots is None else [
            Path(path).expanduser().resolve() for path in options.allowed_roots
        ]
        if options.workspace_path is not None:
            path = _web_path(options.workspace_path, roots)
            options.workspace_path = str(validate_workspace_path(path))
        token = secrets.token_urlsafe(24)
        now = asyncio.get_running_loop().time()
        _store_expiring(
            self._web_tickets, token, _PendingTicket(now + _TICKET_TTL, options, roots), now, 128
        )
        ui_url = f"{self.endpoint.url}/ui"
        return JSONResponse(
            WebUiTicket(
                ticket=token,
                url=f"{ui_url}/auth?ticket={token}",
                ui_url=ui_url,
                expires_in_sec=_TICKET_TTL,
                workspace_path=options.workspace_path,
                scope=options.scope,
            ).model_dump(mode="json"),
            headers=_PRIVATE_HEADERS,
        )

    async def ui_auth(self, request: Request) -> Response:
        ticket = self._web_tickets.pop(request.query_params.get("ticket", ""), None)
        now = asyncio.get_running_loop().time()
        if ticket is None or ticket.expires_at <= now:
            return HTMLResponse(
                "<!doctype html><html lang='en'><meta charset='utf-8'>"
                "<title>Zed Runner</title><h1>Zed Runner link expired</h1>"
                "<p>Run <code>zed-runner ui</code> or <code>open_runner_panel</code> "
                "to get a new link.</p></html>",
                status_code=401,
                headers=_PRIVATE_HEADERS,
            )

        options = ticket.options
        token = secrets.token_urlsafe(32)
        session = _WebAccess(
            expires_at=now + _SESSION_TTL,
            workspace_path=options.workspace_path,
            read_only=options.read_only,
            strict_allowlist=options.strict_allowlist,
            allowed_roots=ticket.allowed_roots,
        )
        _store_expiring(self._web_sessions, token, session, now, 64)
        query = {"scope": options.scope}
        if options.workspace_path is not None:
            query["workspace"] = options.workspace_path
        response = RedirectResponse(f"/ui?{urlencode(query)}", 302, headers=_PRIVATE_HEADERS)
        response.set_cookie(
            _UI_COOKIE, token, max_age=_SESSION_TTL, httponly=True, samesite="lax", path="/ui"
        )
        return response

    async def ui_panel(self, request: Request) -> HTMLResponse:
        html, csp = prepare_http_panel_html(load_panel_html())
        return HTMLResponse(html, headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "same-origin",
            "Content-Security-Policy": csp,
        })

    async def web_snapshot(self, request: Request) -> JSONResponse:
        session: _WebAccess = request.state.web_session
        options = await _payload(request, _WebSnapshot)
        snapshot = await self.build_panel_snapshot(
            _PanelSnapshot(
                **options.model_dump(),
                context_paths=[session.workspace_path] if session.workspace_path else [],
                strict_allowlist=session.strict_allowlist,
            ),
            allowed_roots=session.allowed_roots,
            read_only=session.read_only,
        )
        return _response(snapshot)

    async def web_action(self, request: Request) -> JSONResponse:
        session: _WebAccess = request.state.web_session
        if session.read_only:
            raise PermissionError("Service actions are disabled in read-only mode")
        options = await _payload(request, _WebAction)
        workspace = _web_path(options.workspace_path, session.allowed_roots)
        control = {
            "workspace_path": str(workspace),
            "service_id": options.service_id,
            "strict_allowlist": session.strict_allowlist,
            "agent_control": True,
            "caller": "web-panel",
        }
        if options.action == "stop":
            return await self.stop(_Stop(**control, force=options.force))
        restart = options.action == "restart"
        mode = None if restart else "debug" if options.action == "debug" else "run"
        if mode == "debug":
            state = self.supervisor.get_state(workspace, options.service_id)
            restart = state is not None and state.current_run is not None
        return await self.start_or_restart(
            _Start(**control, mode=mode, wait_timeout_sec=2.0), restart=restart
        )

    async def web_logs(self, request: Request) -> JSONResponse:
        session: _WebAccess = request.state.web_session
        options = await _payload(request, _WebLogs)
        path = _web_path(options.workspace_path, session.allowed_roots)
        return await self.read_log_page(_ReadLog(
            **options.model_dump(exclude={"workspace_path"}),
            workspace_path=str(path),
            strict_allowlist=session.strict_allowlist,
        ))

    async def web_open_zed(self, request: Request) -> JSONResponse:
        session: _WebAccess = request.state.web_session
        options = await _payload(request, _ZedOpen)
        target = _web_path(options.target_path, session.allowed_roots)
        return _response(await asyncio.to_thread(open_in_zed, target, options.line))

    async def web_open_url(self, request: Request) -> JSONResponse:
        options = await _payload(request, _WebUrl)
        validate_panel_url(options.url)
        if not await asyncio.to_thread(webbrowser.open, options.url, 2):
            raise ValueError("The default browser could not open the service URL.")
        return _response({"url": options.url, "opened": True})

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
        self, supervised: list[ServiceRuntimeState], services: list[ServiceSpec]
    ) -> dict[str, ServiceRuntimeState]:
        states = {state.spec.id: state for state in supervised}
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
        states = self.workspace_states(self.supervisor.get_states(workspace), services)
        if options.service_id is not None:
            if options.service_id not in states:
                raise HTTPException(404, f"Unknown service {options.service_id!r}")
            return _response(await asyncio.to_thread(enrich_state, states[options.service_id]))
        return _response(await self.enriched_states(list(states.values())))

    async def panel_snapshot(self, request: Request) -> JSONResponse:
        return _response(await self.build_panel_snapshot(await _payload(request, _PanelSnapshot)))

    async def build_panel_snapshot(
        self,
        options: _PanelSnapshot,
        *,
        allowed_roots: list[Path] | None = None,
        read_only: bool = False,
    ) -> PanelSnapshot:
        active: dict[Path, str] = {}
        for path in sorted(self.supervisor.active_workspaces()):
            with suppress(OSError, ValueError, RuntimeError):
                resolved = path.resolve()
                if _check_allowed_path(resolved, allowed_roots):
                    active[resolved] = "runner"

        known = active.copy()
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
                        if not _check_allowed_path(resolved, allowed_roots):
                            continue
                        if known.get(resolved, "runner") == "runner" and (
                            resolved in active or any(_config_flags(resolved))
                        ):
                            known[resolved] = info.channel

        explicit_root = None
        if options.workspace_path is not None:
            path = _web_path(options.workspace_path, allowed_roots)
            explicit_root = validate_workspace_path(path)
        context_roots: dict[Path, None] = {}
        for raw_path in options.context_paths:
            with suppress(OSError, ValueError, RuntimeError):
                path = _web_path(raw_path, allowed_roots)
                context_roots[validate_workspace_path(path)] = None

        hints = dict(context_roots)
        if explicit_root is not None:
            hints[explicit_root] = None
        direct_matches: dict[Path, Path] = {}
        for path in hints:
            if path in known or any(_config_flags(path)):
                direct_matches[path] = path
            elif (ancestor := _find_config_ancestor(path)) is not None and _check_allowed_path(
                ancestor, allowed_roots
            ):
                direct_matches[path] = ancestor
        known_paths = dict.fromkeys([*known, *direct_matches.values()])

        def match(path: Path) -> list[Path]:
            if path in direct_matches:
                return [direct_matches[path]]
            descendants = [candidate for candidate in known_paths if candidate.is_relative_to(path)]
            return descendants or [path]

        explicit = match(explicit_root) if explicit_root is not None else []
        context_targets = dict.fromkeys(target for path in context_roots for target in match(path))
        candidates = dict.fromkeys([*active, *explicit, *context_targets, *known])

        scope = options.scope
        if scope == "focused":
            selected = set(explicit or context_targets or (active if len(active) == 1 else ()))
            if not selected:
                scope = "all"
        if scope == "all":
            selected = set(candidates)

        workspaces = []
        index = []
        for path in candidates:
            has_tasks_json, has_runner_toml = _config_flags(path)
            channel = known.get(path, "runner")
            name = path.name or str(path)
            supervised = self.supervisor.get_states(path)
            brief = PanelWorkspaceBrief(
                workspace_path=str(path),
                name=name,
                channel=channel,
                has_tasks_json=has_tasks_json,
                has_runner_toml=has_runner_toml,
                in_context=path in context_targets,
                active_count=sum(state.current_run is not None for state in supervised),
                running_count=sum(
                    state.status in (ServiceStatus.RUNNING, ServiceStatus.READY)
                    for state in supervised
                ),
                failed_count=sum(state.status == ServiceStatus.FAILED for state in supervised),
            )
            index.append(brief)
            if path not in selected:
                continue
            try:
                services = []
                if has_tasks_json or has_runner_toml:
                    services = await asyncio.to_thread(
                        load_workspace_services, path, strict_allowlist=options.strict_allowlist
                    )
            except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
                continue
            workspace_states = self.workspace_states(supervised, services)
            states = await self.enriched_states(list(workspace_states.values()))
            brief.total_count = len(states)
            workspaces.append(
                PanelWorkspaceSnapshot(
                    workspace_path=str(path),
                    name=name,
                    channel=channel,
                    has_tasks_json=has_tasks_json,
                    has_runner_toml=has_runner_toml,
                    services=states,
                )
            )

        return PanelSnapshot(
            daemon=self.daemon_status(),
            generated_at=datetime.now(UTC).isoformat(),
            summary=PanelSummary(),
            read_only=read_only,
            scope=scope,
            context_workspaces=[str(path) for path in context_roots],
        ).with_workspaces(workspaces, index)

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
        return await self.stop(await _payload(request, _Stop))

    async def stop(self, options: _Stop) -> JSONResponse:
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
        return await self.read_log_page(await _payload(request, _ReadLog))

    async def read_log_page(self, options: _ReadLog) -> JSONResponse:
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


def run_daemon(
    state_dir: Path, *, port: int | None = None, idle_timeout_sec: float = 1800.0
) -> int:
    """Run one loopback daemon, holding its instance lock for its lifetime."""
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    instance = FileLock(state_dir / "daemon.instance.lock")
    if not instance.try_acquire():
        return 0
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            if port is None:
                preferred = 0
                with suppress(ValueError):
                    preferred = int(os.getenv("ZED_RUNNER_PORT", "0"))
                if 1 <= preferred <= 65535:
                    try:
                        listener.bind(("127.0.0.1", preferred))
                    except OSError:
                        listener.bind(("127.0.0.1", 0))
                else:
                    listener.bind(("127.0.0.1", 0))
            else:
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
    parser.add_argument("--port", type=int)
    parser.add_argument(
        "--idle-timeout", type=float, default=os.getenv("ZED_RUNNER_IDLE_TIMEOUT", "1800")
    )
    options = parser.parse_args(argv)
    if options.port is not None and not 0 <= options.port <= 65535:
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
