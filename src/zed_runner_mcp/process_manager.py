"""Async workspace service lifecycle and process recovery."""

import asyncio
import errno
import json
import locale
import os
import re
import socket
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, TypedDict
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import psutil
from pydantic import ValidationError

from ._ipc import atomic_replace
from ._process_tree import ProcessTree, matching_process, spawn_tree
from .config import (
    detect_spring_context_path,
    load_workspace_services,
    normalize_base_path,
    validate_workspace_path,
)
from .logs import LogHub, redact_secrets, strip_ansi
from .models import (
    AuditEvent,
    HookCommand,
    ListeningPort,
    OperationRecord,
    OperationStatus,
    ReadyCheckSpec,
    RunMode,
    RunRecord,
    ServiceEndpoint,
    ServiceRuntimeState,
    ServiceSpec,
    ServiceStatus,
)

_Key = tuple[Path, str]
_LIVE = {ServiceStatus.STARTING, ServiceStatus.RUNNING, ServiceStatus.READY, ServiceStatus.STOPPING}

_ENDPOINT_LIVE = {ServiceStatus.RUNNING, ServiceStatus.READY}
_PORT_ROLE_PRIORITY = {"service": 0, "other": 1, "debug": 2}
_STARTUP_URL = re.compile(r"\b(?:Local:\s+|running on\s+|listening on\s+)(https?://\S+)", re.I)
_TOMCAT_STARTED = re.compile(
    r"\bTomcat started on port(?:\(s\))?:?\s+(\d+)"
    r"(?:.*?\bwith context path '([^']*)')?",
    re.I,
)
_URL_ORIGIN = re.compile(r"^[a-z][a-z0-9+.-]*://[^/?#]*", re.I)
_UNBRACKETED_WILDCARD = re.compile(r"^(https?://)::(?=[:/?#]|$)", re.I)
_WILDCARD_HOSTS = {"0.0.0.0", "::"}


class OperationResult(TypedDict):
    status: ServiceStatus
    operation_id: str
    run_id: str | None
    log_tail: str


@dataclass
class _Run:
    record: RunRecord
    spec: ServiceSpec
    startup: asyncio.Future[ServiceStatus]
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    tree: ProcessTree | None = None
    pump: asyncio.Task[None] | None = None
    log_regex: re.Pattern[str] | None = None
    log_ready: bool = False
    timed_out: bool = False
    finishing: bool = False
    force_stop: bool = False


def _decode_output(chunk: bytes, encoding: str) -> str:
    if encoding.lower() != "auto":
        return chunk.decode(encoding, errors="replace")
    try:
        return chunk.decode("utf-8")
    except UnicodeDecodeError:
        fallback = "gbk" if os.name == "nt" else locale.getpreferredencoding(False)
        with suppress(LookupError, UnicodeError):
            return chunk.decode(fallback, errors="replace")
        return chunk.decode("utf-8", errors="replace")


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _key(workspace: Path, service_id: str) -> _Key:
    return Path(os.path.normcase(workspace)), service_id


def _dependency_order(service: ServiceSpec, services: list[ServiceSpec]) -> list[ServiceSpec]:
    catalog = {item.id: item for item in services}
    catalog[service.id] = service
    visiting: list[str] = []
    seen: set[str] = set()
    ordered: list[ServiceSpec] = []

    def visit(item: ServiceSpec) -> None:
        if item.id in visiting:
            cycle = visiting[visiting.index(item.id) :] + [item.id]
            raise ValueError(f"Service dependency cycle: {' -> '.join(cycle)}")
        if item.id in seen:
            return
        visiting.append(item.id)
        for dependency in item.depends_on:
            if dependency not in catalog:
                raise ValueError(f"Unknown dependency {dependency!r} for {item.id!r}")
            visit(catalog[dependency])
        visiting.pop()
        seen.add(item.id)
        ordered.append(item)

    visit(service)
    return ordered[:-1]


def _port_conflicts(ports: set[int]) -> list[dict[str, Any]]:
    if not ports:
        return []
    conflicts: dict[int, list[dict[str, Any]]] = {}

    def record_listeners(connections: list[Any], process: psutil.Process | None = None) -> None:
        for connection in connections:
            if connection.status != psutil.CONN_LISTEN or not connection.laddr:
                continue
            port = connection.laddr.port
            if port not in ports:
                continue
            pid = process.pid if process is not None else connection.pid
            name = process.info["name"] if process is not None else None
            if process is None and pid is not None:
                with suppress(psutil.Error, OSError):
                    name = psutil.Process(pid).name()
            conflicts.setdefault(port, []).append(
                {"port": port, "host": connection.laddr.ip, "pid": pid, "name": name}
            )

    try:
        connections = psutil.net_connections(kind="tcp")
    except (psutil.Error, OSError):
        # macOS restricts the system-wide query, but exposes sockets owned by the caller.
        for process in psutil.process_iter(["pid", "name"]):
            with suppress(psutil.AccessDenied, psutil.NoSuchProcess, OSError):
                record_listeners(process.net_connections(kind="tcp"), process)
    else:
        record_listeners(connections)

    addresses = (
        (socket.AF_INET, "127.0.0.1"),
        (socket.AF_INET, "0.0.0.0"),
        (socket.AF_INET6, "::"),
    )
    for port in sorted(ports - conflicts.keys()):
        for family, host in addresses:
            try:
                listener = socket.socket(family)
            except OSError:
                continue
            with listener:
                try:
                    if family == socket.AF_INET6:
                        listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                    if os.name == "nt":
                        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                    listener.bind((host, port))
                except OSError as error:
                    # Unsupported address families do not indicate a conflict.
                    if error.errno in {errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL, 10047, 10049}:
                        continue
                    conflicts[port] = [{"port": port, "host": host, "pid": None, "name": None}]
                    break
    return [item for port in sorted(conflicts) for item in conflicts[port]]


async def _ready_probe(
    check: ReadyCheckSpec,
    client: httpx.AsyncClient,
    *,
    log_ready: bool,
) -> bool:
    if check.log_regex is not None and not log_ready:
        return False
    if check.tcp_port is not None:
        _, writer = await asyncio.open_connection(check.tcp_host, check.tcp_port)
        writer.close()
        await writer.wait_closed()
    if check.http_url is None:
        return True

    response = await client.get(check.http_url)
    if response.status_code != check.http_status:
        return False
    if check.http_json_field is None:
        return True
    value = response.json()
    for component in check.http_json_field.split("."):
        if not isinstance(value, dict) or component not in value:
            return False
        value = value[component]
    return value == check.http_json_value


def _configured_ports(spec: ServiceSpec) -> list[int]:
    if spec.ready_check and spec.ready_check.tcp_port is not None:
        return [*spec.ports, spec.ready_check.tcp_port]
    return spec.ports


def collect_listening_ports(
    pid: int | None, spec: ServiceSpec, mode: RunMode = "run"
) -> list[ListeningPort]:
    """Inspect TCP listeners owned by a service process and its descendants."""
    if pid is None:
        return []
    try:
        proc = psutil.Process(pid)
    except (psutil.Error, OSError):
        return []

    processes = [proc]
    with suppress(psutil.Error, OSError):
        processes.extend(proc.children(recursive=True))

    configured = set(_configured_ports(spec))
    # A configured debug port can be open even when the service was launched in run mode.
    debug_port = spec.debug.port if spec.debug else None
    listeners: dict[int, ListeningPort] = {}
    address_priorities: dict[int, int] = {}
    for process in processes:
        try:
            connections = process.net_connections(kind="tcp")
        except (psutil.Error, OSError):
            continue
        process_name = None
        with suppress(psutil.Error, OSError):
            process_name = process.name()
        for conn in connections:
            if conn.status != psutil.CONN_LISTEN or not conn.laddr:
                continue
            host, port = conn.laddr
            if host == "127.0.0.1":
                priority = 0
            elif host == "0.0.0.0":
                priority = 1
            else:
                priority = 2 if conn.family == socket.AF_INET else 3
            if priority >= address_priorities.get(port, 4):
                continue
            if port == debug_port:
                role = "debug"
            elif port in configured:
                role = "service"
            else:
                role = "other"
            listeners[port] = ListeningPort(
                port=port, host=host, pid=process.pid, process_name=process_name, role=role
            )
            address_priorities[port] = priority
    return sorted(listeners.values(), key=lambda item: (_PORT_ROLE_PRIORITY[item.role], item.port))


def _url_host(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def _rewrite_url_host(url: str, host: str, *, from_log: bool = False) -> str:
    url = _UNBRACKETED_WILDCARD.sub(r"\1[::]", url)
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    netloc = parts.netloc.rsplit("@", 1)[-1] if from_log else parts.netloc
    if parts.hostname in _WILDCARD_HOSTS or (from_log and parts.hostname == "127.0.0.1"):
        userinfo, at, address = netloc.rpartition("@")
        if address.startswith("["):
            port_suffix = address.partition("]")[2]
        else:
            _, colon, port = address.partition(":")
            port_suffix = colon + port
        netloc = f"{userinfo}{at}{_url_host(host)}{port_suffix}"
    return parts._replace(netloc=netloc).geturl() if netloc != parts.netloc else url


def _startup_url(line: str, host: str) -> str | None:
    if match := _STARTUP_URL.search(line):
        return redact_secrets(_rewrite_url_host(match[1], host, from_log=True))
    if match := _TOMCAT_STARTED.search(line):
        port = match[1]
        if len(port) <= 5 and 1 <= int(port) <= 65535:
            return f"http://{_url_host(host)}:{port}{normalize_base_path(match[2])}"
    return None


def _endpoint_port(url: str) -> int | None:
    with suppress(ValueError):
        return urlsplit(url).port or None
    return None


def derive_service_endpoints(
    spec: ServiceSpec,
    status: ServiceStatus,
    listening_ports: list[ListeningPort],
    detected_urls: list[str],
    *,
    detected_base_path: str | None = None,
) -> list[ServiceEndpoint]:
    """Combine configured, observed, and inferred URLs in display order."""
    host = _url_host(spec.url_host)
    base_path = normalize_base_path(
        spec.base_path if spec.base_path is not None else detected_base_path
    )
    inferred_source: Literal["config", "framework", "port"] = "port"
    if spec.base_path:
        inferred_source = "config"
    elif spec.base_path is None and detected_base_path:
        inferred_source = "framework"
    is_live = status in _ENDPOINT_LIVE
    live_ports = {item.port for item in listening_ports}
    live_service_ports = {item.port for item in listening_ports if item.role != "debug"}
    endpoints: dict[str, ServiceEndpoint] = {}

    def add(
        url: str,
        source: Literal["config", "ready_check", "framework", "log", "port"],
        live: bool,
        port: int | None,
        label: str = "Service",
    ) -> None:
        origin = _URL_ORIGIN.match(url)
        key = origin[0].lower() + url[origin.end() :] if origin else url
        if key in endpoints:
            endpoints[key].live |= live
        else:
            endpoints[key] = ServiceEndpoint(
                url=url, port=port, label=label, source=source, live=live
            )

    for url in spec.urls:
        port = _endpoint_port(url)
        add(url, "config", is_live or port in live_ports, port)
    for listener in listening_ports:
        if listener.role != "debug":
            add(f"http://{host}:{listener.port}{base_path}", inferred_source, True, listener.port)
    if spec.ready_check and spec.ready_check.http_url:
        url = _rewrite_url_host(spec.ready_check.http_url, host)
        add(url, "ready_check", is_live, _endpoint_port(url), "Health")
    for url in detected_urls:
        add(url, "log", is_live, _endpoint_port(url), "Detected")
    for port in _configured_ports(spec):
        if not is_live or port not in live_service_ports:
            add(f"http://{host}:{port}{base_path}", inferred_source, False, port)
    return list(endpoints.values())


def enrich_state(state: ServiceRuntimeState) -> ServiceRuntimeState:
    """Add panel metadata to a service snapshot."""
    listening_ports = []
    if state.current_run and state.status in _LIVE:
        run = state.current_run
        listening_ports = collect_listening_ports(run.pid, state.spec, run.mode)
        detected_urls = run.detected_urls
    else:
        detected_urls = state.last_run.detected_urls if state.last_run else []

    base_path = None
    if state.spec.base_path is None and state.spec.cwd is not None:
        cwd = Path(state.spec.cwd)
        with suppress(OSError):
            if cwd.is_dir():
                base_path = detect_spring_context_path(cwd)
    return state.model_copy(
        update={
            "listening_ports": listening_ports,
            "endpoints": derive_service_endpoints(
                state.spec,
                state.status,
                listening_ports,
                detected_urls,
                detected_base_path=base_path,
            ),
        }
    )


class ProcessSupervisor:
    """Start, stop, and recover services in a single asyncio event loop."""

    def __init__(self, state_dir: Path, log_hub: LogHub) -> None:
        self.state_dir = state_dir.resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.log_hub = log_hub
        self._active: dict[_Key, dict[str, _Run]] = {}
        self._last: dict[_Key, RunRecord] = {}
        self._stopped: set[_Key] = set()
        self._specs: dict[_Key, ServiceSpec] = {}
        self._conflicts: dict[_Key, list[dict[str, Any]]] = {}
        self._locks: dict[_Key, asyncio.Lock] = {}
        self._operations: dict[str, OperationRecord] = {}
        self._operation_tasks: dict[str, asyncio.Task[OperationResult]] = {}
        self._idempotency: dict[tuple[_Key, str, str], str] = {}
        self._records: dict[str, RunRecord] = {}
        self._closed = False

    def get_state(self, workspace_path: str | Path, service_id: str) -> ServiceRuntimeState | None:
        """Return a snapshot of the service, exposing the latest active and completed runs."""
        key = _key(Path(workspace_path).resolve(), service_id)
        if key not in self._specs:
            return None
        active = self._active.get(key, {})
        current = active[next(reversed(active))].record if active else None
        last = self._last.get(key)
        status = ServiceStatus.STOPPED
        if current is not None:
            status = current.status
        elif last is not None and key not in self._stopped:
            status = last.status
        return ServiceRuntimeState(
            spec=self._specs[key],
            status=status,
            current_run=current,
            last_run=last,
            port_conflicts=self._conflicts.get(key, []),
        ).model_copy(deep=True)

    def get_states(self, workspace_path: Path) -> list[ServiceRuntimeState]:
        """Return snapshots of known services in one workspace."""
        key_path, _ = _key(workspace_path.resolve(), "")
        return [
            state
            for path, service_id in self._specs
            if path == key_path and (state := self.get_state(path, service_id)) is not None
        ]

    def active_workspaces(self) -> set[Path]:
        """Return workspace paths with at least one active managed service."""
        return {
            Path(next(iter(runs.values())).record.workspace_path)
            for runs in self._active.values()
            if runs
        }

    @property
    def active_service_count(self) -> int:
        """Count services, including those still starting or stopping."""
        return sum(bool(runs) for runs in self._active.values())

    def get_operation(self, operation_id: str) -> OperationRecord | None:
        """Return an operation snapshot including the latest redacted log tail."""
        record = self._operations.get(operation_id)
        if record is None:
            return None
        if record.status in {"pending", "running"}:
            record.log_tail = self._tail(record.run_id)
        return record.model_copy(deep=True)

    async def start(
        self,
        workspace_path: str | Path,
        service: ServiceSpec,
        *,
        services: list[ServiceSpec] | None = None,
        mode: RunMode = "run",
        caller: str = "local",
        idempotency_key: str | None = None,
        wait_timeout_sec: float = 2,
        agent_control: bool = False,
    ) -> OperationResult:
        """Start a service and briefly wait for its initial lifecycle state."""
        return await self._submit(
            "start",
            workspace_path,
            service,
            services,
            mode,
            caller,
            idempotency_key,
            wait_timeout_sec,
            agent_control=agent_control,
        )

    async def stop(
        self,
        workspace_path: str | Path,
        service: ServiceSpec,
        *,
        caller: str = "local",
        idempotency_key: str | None = None,
        force: bool = False,
        agent_control: bool = False,
    ) -> OperationResult:
        """Stop all active runs of the specified service."""
        return await self._submit(
            "stop",
            workspace_path,
            service,
            None,
            "run",
            caller,
            idempotency_key,
            None,
            agent_control=agent_control,
            force=force,
        )

    async def restart(
        self,
        workspace_path: str | Path,
        service: ServiceSpec,
        *,
        services: list[ServiceSpec] | None = None,
        mode: RunMode = "run",
        caller: str = "local",
        idempotency_key: str | None = None,
        wait_timeout_sec: float = 2,
        agent_control: bool = False,
    ) -> OperationResult:
        """Stop the current runs and reserve a fresh run as a single service operation."""
        return await self._submit(
            "restart",
            workspace_path,
            service,
            services,
            mode,
            caller,
            idempotency_key,
            wait_timeout_sec,
            agent_control=agent_control,
        )

    async def _submit(
        self,
        action: str,
        workspace_path: str | Path,
        service: ServiceSpec,
        services: list[ServiceSpec] | None,
        mode: RunMode,
        caller: str,
        idempotency_key: str | None,
        wait: float | None,
        *,
        agent_control: bool,
        force: bool = False,
    ) -> OperationResult:
        if self._closed:
            raise RuntimeError("Process supervisor is closed")
        if wait is not None and wait < 0:
            raise ValueError("wait_timeout_sec must be nonnegative")
        workspace = validate_workspace_path(workspace_path)
        key = _key(workspace, service.id)
        check_control = agent_control or caller == "agent"
        self._check_control(service, check_control)
        dedup = (key, action, idempotency_key) if idempotency_key is not None else None
        existing = self._idempotency.get(dedup) if dedup is not None else None
        if existing is None:
            dependencies = []
            if action != "stop" and service.depends_on:
                catalog = services if services is not None else load_workspace_services(workspace)
                dependencies = _dependency_order(service, catalog)
                for dependency in dependencies:
                    self._check_control(dependency, check_control)
            timestamp = _now()
            operation = OperationRecord(
                operation_id=uuid4().hex,
                action=action,
                workspace_path=str(workspace),
                service_id=service.id,
                created_at=timestamp,
                updated_at=timestamp,
                idempotency_key=idempotency_key,
            )
            self._operations[operation.operation_id] = operation
            task = asyncio.create_task(
                self._execute(operation, workspace, service, dependencies, mode, caller, force)
            )
            self._operation_tasks[operation.operation_id] = task
            if dedup is not None:
                self._idempotency[dedup] = operation.operation_id
        else:
            operation = self._operations[existing]
            task = self._operation_tasks[existing]
        try:
            return await asyncio.wait_for(asyncio.shield(task), wait)
        except TimeoutError:
            return self._result(operation, ServiceStatus.STARTING)

    @staticmethod
    def _check_control(service: ServiceSpec, agent_control: bool) -> None:
        if agent_control and not service.allow_agent_control:
            raise PermissionError(f"Agent control is disabled for service {service.id!r}")

    async def _execute(
        self,
        operation: OperationRecord,
        workspace: Path,
        spec: ServiceSpec,
        dependencies: list[ServiceSpec],
        mode: RunMode,
        caller: str,
        force: bool,
    ) -> OperationResult:
        key = _key(workspace, spec.id)
        operation.status = "running"
        operation.updated_at = _now()
        status, message, outcome = ServiceStatus.FAILED, None, "failed"
        try:
            async with self._locks.setdefault(key, asyncio.Lock()):
                if self._closed:
                    raise RuntimeError("Process supervisor is closed")
                self._specs[key] = spec
                if operation.action in {"stop", "restart"}:
                    operation.run_id = await self._stop_runs(key, force=force)
                if operation.action == "stop":
                    status = ServiceStatus.STOPPED
                    self._stopped.add(key)
                    outcome = "succeeded"
                else:
                    run = self._reserve(workspace, spec, dependencies, mode, caller)
                    operation.run_id = run.record.run_id
            if operation.action != "stop":
                status = await run.startup
                message = run.record.error
                if status in {ServiceStatus.READY, ServiceStatus.RUNNING}:
                    outcome = "succeeded"
                elif run.timed_out:
                    outcome = "timeout"
                elif status == ServiceStatus.STOPPED:
                    message = "Startup stopped"
        except Exception as error:
            message = redact_secrets(str(error))
        self._complete_operation(operation, outcome, caller, message)
        return self._result(operation, status)

    def _reserve(
        self,
        workspace: Path,
        spec: ServiceSpec,
        dependencies: list[ServiceSpec],
        mode: RunMode,
        caller: str,
        *,
        reuse: bool = False,
    ) -> _Run:
        key = _key(workspace, spec.id)
        self._specs[key] = spec
        active = self._active.setdefault(key, {})
        if active and (reuse or not spec.allow_concurrent_runs):
            return active[next(reversed(active))]
        run_id = uuid4().hex
        log_path, mirror_path = self.log_hub.create_log(
            workspace,
            spec.id,
            run_id,
            mirror=spec.mirror_log_to_zed,
        )
        record = RunRecord(
            run_id=run_id,
            workspace_path=str(workspace),
            service_id=spec.id,
            mode=mode,
            started_at=_now(),
            log_path=str(log_path),
            mirror_log_path=str(mirror_path) if mirror_path else None,
            caller=caller,
        )
        run = _Run(record, spec, asyncio.get_running_loop().create_future())
        self._records[run_id] = record
        self._stopped.discard(key)
        active[run_id] = run
        run.task = asyncio.create_task(self._run(key, run, dependencies))
        return run

    async def _run(self, key: _Key, run: _Run, dependencies: list[ServiceSpec]) -> None:
        run.entered.set()
        record, spec = run.record, run.spec
        workspace = Path(record.workspace_path)
        status = ServiceStatus.FAILED
        try:
            for dependency in dependencies:
                dep_key = _key(workspace, dependency.id)
                async with self._locks.setdefault(dep_key, asyncio.Lock()):
                    if self._closed:
                        raise RuntimeError("Process supervisor is closed")
                    prerequisite = self._reserve(
                        workspace,
                        dependency,
                        [],
                        "run",
                        record.caller,
                        reuse=True,
                    )
                dep_status = await asyncio.shield(prerequisite.startup)
                if dep_status not in {ServiceStatus.RUNNING, ServiceStatus.READY}:
                    raise RuntimeError(f"Dependency {dependency.id!r} failed to start")

            args = list(spec.args)
            env = {**os.environ, **spec.env}
            ports = set(spec.ports)
            if record.mode == "debug" and spec.debug is not None:
                args.extend(spec.debug.extra_args)
                env.update(spec.debug.extra_env)
                if spec.debug.port is not None:
                    ports.add(spec.debug.port)
            cwd = spec.cwd or str(workspace)
            if not Path(cwd).is_absolute():
                cwd = str(workspace / cwd)
            conflicts = await asyncio.to_thread(_port_conflicts, ports)
            self._conflicts[key] = conflicts
            if conflicts:
                ports_text = ", ".join(str(port) for port in sorted({x["port"] for x in conflicts}))
                raise RuntimeError(f"Port conflict: {ports_text}")

            for hook in spec.before_start:
                await self._run_hook(run, hook, cwd, env)

            check = spec.ready_check
            if check is not None and check.log_regex is not None:
                run.log_regex = re.compile(check.log_regex)
            await self._spawn(run, spec.command, args, cwd, env)
            tree = run.tree
            assert tree is not None
            record.pid, record.create_time = tree.pid, tree.create_time
            self._save_state()
            if check is not None and any(
                value is not None for value in (check.log_regex, check.tcp_port, check.http_url)
            ):
                await self._await_readiness(run, tree, check)
                record.status = ServiceStatus.READY
            else:
                record.status = ServiceStatus.RUNNING
            self._save_state()
            run.startup.set_result(record.status)
            record.exit_code = await tree.wait()
            if record.exit_code in (0, None):
                status = ServiceStatus.STOPPED
            else:
                record.error = f"Process exited with code {record.exit_code}"
        except asyncio.CancelledError:
            status = ServiceStatus.STOPPED
        except TimeoutError:
            run.timed_out = True
            record.error = "Readiness check timed out"
        except Exception as error:
            record.error = redact_secrets(str(error))
        finally:
            await self._finish_run(key, run, status)

    async def _spawn(
        self,
        run: _Run,
        command: str,
        args: list[str],
        cwd: str,
        env: dict[str, str],
        *,
        shell: bool = False,
    ) -> None:
        spawn = asyncio.create_task(spawn_tree(command, args, cwd=cwd, env=env, shell=shell))
        try:
            run.tree = await asyncio.shield(spawn)
        except asyncio.CancelledError:
            # A stop during process creation still owns the eventual child.
            run.tree = await spawn
            self._start_pump(run)
            raise
        self._start_pump(run)

    def _start_pump(self, run: _Run) -> None:
        assert run.tree is not None and run.tree.child is not None
        stream = run.tree.child.stdout
        assert stream is not None
        run.pump = asyncio.create_task(self._pump(run, stream))

    async def _pump(self, run: _Run, stream: asyncio.StreamReader) -> None:
        log_path = Path(run.record.log_path)
        mirror = Path(run.record.mirror_log_path) if run.record.mirror_log_path else None
        while not stream.at_eof():
            try:
                try:
                    chunk = await stream.readuntil(b"\n")
                except asyncio.LimitOverrunError as error:
                    chunk = await stream.readexactly(error.consumed)
            except asyncio.IncompleteReadError as error:
                chunk = error.partial
            except OSError:
                # The Windows proactor can report a broken or reset pipe during exit.
                break
            if not chunk:
                break
            output = _decode_output(chunk, run.spec.encoding)
            log_regex = run.log_regex if not run.log_ready else None
            detected_urls = run.record.detected_urls
            capture_url = run.record.pid is not None and len(detected_urls) < 10
            if log_regex is not None or capture_url:
                line = strip_ansi(output.rstrip("\r\n"))
                if log_regex is not None:
                    run.log_ready = bool(log_regex.search(line))
                if capture_url:
                    url = _startup_url(line.strip(), run.spec.url_host)
                    if url is not None and url not in detected_urls:
                        detected_urls.append(url)
            self.log_hub.append(log_path, output, mirror_path=mirror)

    async def _run_hook(
        self,
        run: _Run,
        hook: str | list[str] | HookCommand,
        cwd: str,
        env: dict[str, str],
    ) -> None:
        if isinstance(hook, str):
            await self._spawn(run, hook, [], cwd, env, shell=True)
        elif isinstance(hook, HookCommand):
            await self._spawn(run, hook.command, hook.args, cwd, env)
        else:
            if not hook:
                raise ValueError("before_start command cannot be empty")
            await self._spawn(run, hook[0], hook[1:], cwd, env)
        assert run.tree is not None
        code = await run.tree.wait()
        await self._release_tree(run, 0)
        if code != 0:
            raise RuntimeError(f"before_start hook exited with code {code}")

    async def _await_readiness(self, run: _Run, tree: ProcessTree, check: ReadyCheckSpec) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + check.timeout_sec
        async with httpx.AsyncClient(trust_env=False) as client:
            while tree.alive:
                if loop.time() >= deadline:
                    raise TimeoutError
                probe_timeout = min(deadline - loop.time(), max(check.interval_sec, 0.25))
                with suppress(httpx.HTTPError, OSError, TimeoutError, ValueError):
                    async with asyncio.timeout(probe_timeout):
                        ready = await _ready_probe(check, client, log_ready=run.log_ready)
                        if ready and tree.alive:
                            return
                await asyncio.sleep(min(check.interval_sec, max(0, deadline - loop.time())))
        run.record.exit_code = await tree.wait()
        raise RuntimeError(f"Process exited before readiness (code {run.record.exit_code})")

    async def _release_tree(self, run: _Run, timeout: float) -> int | None:
        tree = run.tree
        if tree is None:
            return None
        try:
            await tree.stop(timeout)
            return tree.child.returncode if tree.child is not None else None
        finally:
            try:
                if run.pump is not None:
                    with suppress(TimeoutError):
                        await asyncio.wait_for(run.pump, 3)
            finally:
                run.tree = None
                run.pump = None

    async def _finish_run(self, key: _Key, run: _Run, status: ServiceStatus) -> None:
        run.finishing = True
        record = run.record
        try:
            timeout = (
                run.spec.graceful_timeout_sec
                if record.status == ServiceStatus.STOPPING and not run.force_stop
                else 0
            )
            code = await self._release_tree(run, timeout)
            if record.exit_code is None and record.pid is not None:
                record.exit_code = code
        except Exception as error:
            status = ServiceStatus.FAILED
            record.error = redact_secrets(str(error))
        record.status, record.stopped_at = status, _now()
        self._active[key].pop(record.run_id)
        self._last[key] = record
        if not run.startup.done():
            run.startup.set_result(status)
        self._save_state()

    async def _stop_runs(self, key: _Key, *, force: bool = False) -> str | None:
        runs = list(self._active.get(key, {}).values())
        tasks = []
        requested = []
        for run in runs:
            await run.entered.wait()
            if run.task is not None and not run.task.done():
                if not run.finishing and run.record.status != ServiceStatus.STOPPING:
                    run.force_stop = force
                    run.record.status = ServiceStatus.STOPPING
                    run.task.cancel()
                    requested.append(run)
                tasks.append(run.task)
        if tasks:
            await asyncio.gather(*tasks)
        if any(run.record.status == ServiceStatus.FAILED for run in requested):
            raise RuntimeError("Failed to stop every active run")
        return runs[-1].record.run_id if runs else None

    def _result(self, operation: OperationRecord, status: ServiceStatus) -> OperationResult:
        return {
            "status": status,
            "operation_id": operation.operation_id,
            "run_id": operation.run_id,
            "log_tail": self._tail(operation.run_id),
        }

    def _tail(self, run_id: str | None) -> str:
        record = self._records.get(run_id) if run_id is not None else None
        return (
            self.log_hub.read_logs(
                Path(record.log_path),
                run_id=record.run_id,
                tail_lines=20,
                max_bytes=4096,
            ).text
            if record is not None
            else ""
        )

    def _complete_operation(
        self,
        operation: OperationRecord,
        status: OperationStatus,
        caller: str,
        message: str | None,
    ) -> None:
        operation.status, operation.message, operation.updated_at = status, message, _now()
        operation.log_tail = self._tail(operation.run_id)
        event = AuditEvent(
            timestamp=operation.updated_at,
            caller=caller,
            action=operation.action,
            workspace_path=operation.workspace_path,
            service_id=operation.service_id,
            run_id=operation.run_id,
            outcome=status,
            detail=message,
        )
        with (self.state_dir / "audit.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(event.model_dump_json() + "\n")

    def _save_state(self) -> None:
        records = [
            run.record.model_dump(mode="json")
            for runs in self._active.values()
            for run in runs.values()
            if run.record.create_time is not None
        ]
        temporary = self.state_dir / "state.json.tmp"
        temporary.write_text(json.dumps(records), encoding="utf-8")
        atomic_replace(temporary, self.state_dir / "state.json")

    async def recover(self) -> list[RunRecord]:
        """Adopt persisted runs whose live PID and creation time still match."""
        if self._closed:
            raise RuntimeError("Process supervisor is closed")
        if any(self._active.values()):
            raise RuntimeError("Recover persisted state before starting any services")
        state_path = self.state_dir / "state.json"
        if not state_path.is_file():
            return []
        records = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(records, list):
            raise ValueError("Invalid runner state: expected a list of runs")
        recovered: list[RunRecord] = []
        catalog: dict[Path, dict[str, ServiceSpec]] = {}
        for data in records:
            try:
                record = RunRecord.model_validate(data)
                workspace = Path(record.workspace_path).resolve()
            except (ValidationError, OSError, ValueError):
                continue
            identity = matching_process(record.pid, record.create_time)
            if identity is None or record.status not in _LIVE or record.run_id in self._records:
                continue
            if workspace not in catalog:
                catalog[workspace] = {}
                with suppress(OSError, ValueError):
                    catalog[workspace] = {
                        spec.id: spec for spec in load_workspace_services(workspace)
                    }
            spec = catalog[workspace].get(record.service_id)
            if spec is None:
                try:
                    spec = ServiceSpec(
                        id=record.service_id,
                        label=record.service_id,
                        command=identity.name(),
                        allow_agent_control=False,
                    )
                except (psutil.Error, ValidationError):
                    continue
            key = _key(workspace, record.service_id)
            self._specs[key] = spec
            if record.status != ServiceStatus.READY:
                record.status = ServiceStatus.RUNNING
            run = _Run(record, spec, asyncio.get_running_loop().create_future())
            run.startup.set_result(record.status)
            run.tree = ProcessTree(identity)
            self._active.setdefault(key, {})[record.run_id] = run
            self._records[record.run_id] = record
            run.task = asyncio.create_task(self._watch_recovered(key, run))
            recovered.append(record.model_copy(deep=True))
        self._save_state()
        return recovered

    async def _watch_recovered(self, key: _Key, run: _Run) -> None:
        run.entered.set()
        assert run.tree is not None
        try:
            await run.tree.wait()
        except asyncio.CancelledError:
            pass
        finally:
            await self._finish_run(key, run, ServiceStatus.STOPPED)

    async def close(self) -> None:
        """Stop owned processes and wait for pending operations to settle."""
        self._closed = True
        for key in list(self._active):
            async with self._locks.setdefault(key, asyncio.Lock()):
                await self._stop_runs(key)
        if self._operation_tasks:
            await asyncio.gather(*self._operation_tasks.values())
