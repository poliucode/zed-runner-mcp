"""Typed async client for the per-user runner daemon."""

import asyncio
import os
import re
import subprocess
import sys
from pathlib import Path
from threading import Thread
from typing import Any, Literal

import httpx
import psutil
from pydantic import ValidationError

from ._ipc import DaemonEndpoint, FileLock, read_endpoint
from ._ipc import resolve_state_dir as resolve_state_dir
from .models import (
    AuditEvent,
    DaemonStatus,
    LogReadResult,
    LogSearchMatch,
    OperationRecord,
    PanelScope,
    PanelSnapshot,
    RunMode,
    ServiceRuntimeState,
    ServiceSpec,
    ServiceStatus,
    WebUiTicket,
    ZedWorkspaceInfo,
)
from .process_manager import OperationResult

_STARTUP_SECONDS = 15.0
_POLL_SECONDS = 0.1


class DaemonError(RuntimeError):
    """A daemon transport or API failure."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _operation_result(data: dict[str, Any]) -> OperationResult:
    return {
        "status": ServiceStatus(data["status"]),
        "operation_id": data["operation_id"],
        "run_id": data["run_id"],
        "log_tail": data["log_tail"],
    }


def _absolute_path(path: str | Path) -> str:
    return str(Path(path).expanduser().resolve())


def _daemon_executable() -> str:
    executable = Path(sys.executable)
    if os.name == "nt" and executable.name.lower() == "python.exe":
        windowless = executable.with_name("pythonw.exe")
        if windowless.is_file():
            return str(windowless)
    return str(executable)


def _spawn_daemon(state_dir: Path) -> subprocess.Popen[bytes]:
    command = [_daemon_executable(), "-m", "zed_runner_mcp.daemon", "--state-dir", str(state_dir)]
    options = {
        "cwd": state_dir,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        try:
            process = subprocess.Popen(
                command,
                creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB,
                startupinfo=startupinfo,
                **options,
            )
        except OSError:
            process = subprocess.Popen(
                command, creationflags=flags, startupinfo=startupinfo, **options
            )
    else:
        process = subprocess.Popen(command, start_new_session=True, **options)
    # Reap the detached child if this client process remains alive.
    Thread(target=process.wait, daemon=True, name="zed-runner-daemon-reaper").start()
    return process


class DaemonClient:
    """Discover the local daemon and start it on demand for IPC operations."""

    def __init__(self, state_dir: Path | None = None) -> None:
        self.state_dir = resolve_state_dir(state_dir)

    async def _running(
        self, client: httpx.AsyncClient
    ) -> tuple[DaemonEndpoint, DaemonStatus] | None:
        endpoint = read_endpoint(self.state_dir)
        if endpoint is None:
            return None
        try:
            health = await client.get(
                f"{endpoint.url}/health",
                headers=endpoint.headers,
                timeout=0.75,
            )
            health.raise_for_status()
            status = DaemonStatus.model_validate_json(health.content)
        except (httpx.HTTPError, ValidationError):
            return None
        if (status.pid, status.host, status.port, status.started_at) != (
            endpoint.pid,
            endpoint.host,
            endpoint.port,
            endpoint.started_at,
        ):
            return None
        return endpoint, status

    async def _ensure(self, client: httpx.AsyncClient) -> tuple[DaemonEndpoint, DaemonStatus]:
        if running := await self._running(client):
            return running
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = FileLock(self.state_dir / "daemon.lock")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _STARTUP_SECONDS
        while not lock.try_acquire():
            if running := await self._running(client):
                return running
            if loop.time() >= deadline:
                raise DaemonError("Timed out waiting for the daemon startup lock")
            await asyncio.sleep(_POLL_SECONDS)
        try:
            if running := await self._running(client):
                return running
            process = _spawn_daemon(self.state_dir)
            while loop.time() < deadline:
                if running := await self._running(client):
                    return running
                if process.returncode not in (None, 0):
                    raise DaemonError(f"Daemon exited during startup (code {process.returncode})")
                await asyncio.sleep(_POLL_SECONDS)
            raise DaemonError(f"Daemon did not become healthy in {self.state_dir}")
        finally:
            lock.release()

    async def ensure_running(self) -> DaemonStatus:
        """Return the healthy daemon, starting one if necessary."""
        async with httpx.AsyncClient(trust_env=False) as client:
            _, health = await self._ensure(client)
            return health

    async def get_daemon_status(self) -> DaemonStatus | None:
        """Check an existing daemon without launching one."""
        async with httpx.AsyncClient(trust_env=False) as client:
            running = await self._running(client)
        return running[1] if running is not None else None

    async def is_running(self) -> bool:
        """Check whether an authenticated daemon is reachable."""
        return await self.get_daemon_status() is not None

    async def shutdown_daemon(self) -> bool:
        """Shut down the current daemon, waiting for cleanup without starting a new one."""
        async with httpx.AsyncClient(trust_env=False) as client:
            running = await self._running(client)
            if running is None:
                return False
            endpoint, _ = running
            try:
                process = psutil.Process(endpoint.pid)
            except psutil.NoSuchProcess:
                process = None
            await self._send(client, endpoint, "POST", "/shutdown")
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 60.0
            while loop.time() < deadline:
                if process is None or not process.is_running():
                    return True
                try:
                    if process.status() == psutil.STATUS_ZOMBIE:
                        return True
                except psutil.NoSuchProcess:
                    return True
                await asyncio.sleep(_POLL_SECONDS)
            raise DaemonError("Timed out waiting for graceful daemon shutdown")

    @staticmethod
    async def _send(
        client: httpx.AsyncClient,
        endpoint: DaemonEndpoint,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> Any:
        try:
            response = await client.request(
                method,
                f"{endpoint.url}{path}",
                headers=endpoint.headers,
                json=payload,
                params=params,
                timeout=timeout,
            )
        except httpx.HTTPError as error:
            raise DaemonError(f"Daemon request failed: {error}") from error
        if response.is_error:
            message = f"Daemon returned HTTP {response.status_code}"
            try:
                body = response.json()
                if isinstance(body, dict) and isinstance(body.get("detail"), str):
                    message = body["detail"]
            except ValueError:
                pass
            raise DaemonError(message, status_code=response.status_code)
        try:
            return response.json()
        except ValueError as error:
            raise DaemonError("Daemon returned invalid JSON") from error

    async def _request(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> Any:
        async with httpx.AsyncClient(trust_env=False) as client:
            endpoint, _ = await self._ensure(client)
            return await self._send(
                client,
                endpoint,
                method,
                path,
                payload=payload,
                params=params,
                timeout=timeout,
            )

    async def health(self) -> DaemonStatus:
        """Read daemon health, starting the daemon if necessary."""
        return await self.ensure_running()

    async def get_audit(self, limit: int = 100) -> list[AuditEvent]:
        """Read the most recent audit records in newest-first order."""
        result = await self._request("GET", "/audit", params={"limit": limit})
        return [AuditEvent.model_validate(item) for item in result]

    async def discover_workspaces(
        self,
        *,
        include_zed: bool = True,
        limit: int = 30,
    ) -> list[ZedWorkspaceInfo]:
        """Discover supervised and optionally Zed workspaces."""
        result = await self._request(
            "GET",
            "/workspaces",
            params={"include_zed": include_zed, "limit": limit},
        )
        return [ZedWorkspaceInfo.model_validate(item) for item in result]

    async def get_panel_snapshot(
        self,
        *,
        workspace_path: str | Path | None = None,
        context_paths: list[str | Path] | None = None,
        scope: PanelScope = "all",
        include_zed: bool = True,
        limit: int = 30,
        strict_allowlist: bool = False,
    ) -> PanelSnapshot:
        """Read the panel snapshot across active and discovered workspaces."""
        result = await self._request(
            "POST",
            "/panel/snapshot",
            payload={
                "workspace_path": (
                    _absolute_path(workspace_path) if workspace_path is not None else None
                ),
                "context_paths": [_absolute_path(path) for path in context_paths or []],
                "scope": scope,
                "include_zed": include_zed,
                "limit": limit,
                "strict_allowlist": strict_allowlist,
            },
        )
        return PanelSnapshot.model_validate(result)

    async def create_ui_ticket(
        self,
        *,
        workspace_path: str | Path | None = None,
        scope: PanelScope = "focused",
        read_only: bool = False,
        strict_allowlist: bool = False,
        allowed_roots: list[Path] | None = None,
    ) -> WebUiTicket:
        """Create a short-lived link for a local browser session."""
        result = await self._request(
            "POST",
            "/ui/ticket",
            payload={
                "workspace_path": (
                    _absolute_path(workspace_path) if workspace_path is not None else None
                ),
                "scope": scope,
                "read_only": read_only,
                "strict_allowlist": strict_allowlist,
                "allowed_roots": (
                    [_absolute_path(path) for path in allowed_roots]
                    if allowed_roots is not None else None
                ),
            },
        )
        return WebUiTicket.model_validate(result)

    async def list_services(
        self,
        workspace_path: str | Path,
        *,
        strict_allowlist: bool = False,
    ) -> list[ServiceSpec]:
        """List service definitions with environment values masked by the daemon."""
        result = await self._request(
            "POST",
            "/services/list",
            payload={
                "workspace_path": _absolute_path(workspace_path),
                "strict_allowlist": strict_allowlist,
            },
        )
        return [ServiceSpec.model_validate(item) for item in result]

    async def get_service_status(
        self,
        workspace_path: str | Path,
        service_id: str | None = None,
        *,
        strict_allowlist: bool = False,
    ) -> ServiceRuntimeState | list[ServiceRuntimeState]:
        """Read one service status or all statuses in a workspace."""
        result = await self._request(
            "POST",
            "/services/status",
            payload={
                "workspace_path": _absolute_path(workspace_path),
                "service_id": service_id,
                "strict_allowlist": strict_allowlist,
            },
        )
        if service_id is not None:
            return ServiceRuntimeState.model_validate(result)
        return [ServiceRuntimeState.model_validate(item) for item in result]

    async def _start_or_restart(
        self,
        action: str,
        workspace_path: str | Path,
        service_id: str,
        *,
        mode: RunMode | None,
        wait_timeout_sec: float,
        idempotency_key: str | None,
        caller: str,
        strict_allowlist: bool,
        agent_control: bool,
    ) -> OperationResult:
        result = await self._request(
            "POST",
            f"/services/{action}",
            payload={
                "workspace_path": _absolute_path(workspace_path),
                "service_id": service_id,
                "mode": mode,
                "wait_timeout_sec": wait_timeout_sec,
                "idempotency_key": idempotency_key,
                "caller": caller,
                "strict_allowlist": strict_allowlist,
                "agent_control": agent_control,
            },
            timeout=max(30.0, wait_timeout_sec + 10.0),
        )
        return _operation_result(result)

    async def start_service(
        self,
        workspace_path: str | Path,
        service_id: str,
        *,
        mode: RunMode = "run",
        wait_timeout_sec: float = 20.0,
        idempotency_key: str | None = None,
        caller: str = "local",
        strict_allowlist: bool = False,
        agent_control: bool = False,
    ) -> OperationResult:
        """Start the service, waiting at most the specified time for readiness."""
        return await self._start_or_restart(
            "start",
            workspace_path,
            service_id,
            mode=mode,
            wait_timeout_sec=wait_timeout_sec,
            idempotency_key=idempotency_key,
            caller=caller,
            strict_allowlist=strict_allowlist,
            agent_control=agent_control,
        )

    async def stop_service(
        self,
        workspace_path: str | Path,
        service_id: str,
        *,
        force: bool = False,
        caller: str = "local",
        idempotency_key: str | None = None,
        strict_allowlist: bool = False,
        agent_control: bool = False,
    ) -> OperationResult:
        """Stop a service, optionally skipping its graceful wait."""
        result = await self._request(
            "POST",
            "/services/stop",
            payload={
                "workspace_path": _absolute_path(workspace_path),
                "service_id": service_id,
                "force": force,
                "caller": caller,
                "idempotency_key": idempotency_key,
                "strict_allowlist": strict_allowlist,
                "agent_control": agent_control,
            },
            timeout=120.0,
        )
        return _operation_result(result)

    async def restart_service(
        self,
        workspace_path: str | Path,
        service_id: str,
        *,
        mode: RunMode | None = None,
        wait_timeout_sec: float = 20.0,
        idempotency_key: str | None = None,
        caller: str = "local",
        strict_allowlist: bool = False,
        agent_control: bool = False,
    ) -> OperationResult:
        """Restart a service, inheriting its last mode when no mode is supplied."""
        return await self._start_or_restart(
            "restart",
            workspace_path,
            service_id,
            mode=mode,
            wait_timeout_sec=wait_timeout_sec,
            idempotency_key=idempotency_key,
            caller=caller,
            strict_allowlist=strict_allowlist,
            agent_control=agent_control,
        )

    async def get_operation(self, operation_id: str) -> OperationRecord:
        """Read the current state of a background lifecycle operation."""
        if not re.fullmatch(r"[0-9a-f]{32}", operation_id):
            raise DaemonError("Unknown operation", status_code=404)
        return OperationRecord.model_validate(
            await self._request("GET", f"/operations/{operation_id}")
        )

    async def read_service_logs(
        self,
        workspace_path: str | Path,
        service_id: str,
        *,
        run_id: str = "current",
        cursor: int | None = None,
        tail_lines: int = 100,
        max_bytes: int = 32768,
        mode: Literal["raw", "errors"] = "raw",
        strip_ansi: bool = True,
        redact: bool = True,
    ) -> LogReadResult:
        """Read a tail or a page of service output."""
        result = await self._request(
            "POST",
            "/logs/read",
            payload={
                "workspace_path": _absolute_path(workspace_path),
                "service_id": service_id,
                "run_id": run_id,
                "cursor": cursor,
                "tail_lines": tail_lines,
                "max_bytes": max_bytes,
                "mode": mode,
                "strip_ansi": strip_ansi,
                "redact": redact,
            },
        )
        return LogReadResult.model_validate(result)

    async def search_service_logs(
        self,
        workspace_path: str | Path,
        service_id: str,
        query: str,
        *,
        run_id: str = "current",
        context_lines: int = 2,
        max_matches: int = 50,
        strip_ansi: bool = True,
        redact: bool = True,
    ) -> list[LogSearchMatch]:
        """Find regex matches in a service run log."""
        result = await self._request(
            "POST",
            "/logs/search",
            payload={
                "workspace_path": _absolute_path(workspace_path),
                "service_id": service_id,
                "query": query,
                "run_id": run_id,
                "context_lines": context_lines,
                "max_matches": max_matches,
                "strip_ansi": strip_ansi,
                "redact": redact,
            },
        )
        return [LogSearchMatch.model_validate(item) for item in result]

    async def generate_zed_debug_config(
        self,
        workspace_path: str | Path,
        service_id: str,
    ) -> dict[str, Any]:
        """Build the Zed debugger attach entry for a service."""
        return await self._request(
            "POST",
            "/zed/debug-config",
            payload={
                "workspace_path": _absolute_path(workspace_path),
                "service_id": service_id,
            },
        )

    async def read_zed_logs(
        self,
        tail_lines: int = 100,
        level: str | None = None,
        query: str | None = None,
        max_bytes: int = 32768,
    ) -> LogReadResult:
        """Read a filtered and redacted Zed application log tail."""
        result = await self._request(
            "POST",
            "/zed/logs",
            payload={
                "tail_lines": tail_lines,
                "level": level,
                "query": query,
                "max_bytes": max_bytes,
            },
        )
        return LogReadResult.model_validate(result)

    async def inspect_zed_config(self) -> dict[str, Any]:
        """Read Zed context and agent server settings with secrets masked."""
        return await self._request("GET", "/zed/config")

    async def open_in_zed(self, target_path: str | Path, line: int | None = None) -> dict[str, Any]:
        """Ask the daemon to open a file or directory in Zed."""
        return await self._request(
            "POST",
            "/zed/open",
            payload={
                "target_path": _absolute_path(target_path),
                "line": line,
            },
        )
