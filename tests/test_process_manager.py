import asyncio
import json
import locale
import os
import socket
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from textwrap import dedent

import psutil
import pytest

from zed_runner_mcp.logs import LogHub
from zed_runner_mcp.models import (
    DebugSpec,
    ListeningPort,
    ReadyCheckSpec,
    ServiceRuntimeState,
    ServiceSpec,
    ServiceStatus,
)
from zed_runner_mcp.process_manager import (
    ProcessSupervisor,
    collect_listening_ports,
    derive_service_endpoints,
    enrich_state,
)

_IDLE = "import time; time.sleep(60)"


@pytest.fixture
async def supervisor(tmp_path: Path) -> AsyncIterator[ProcessSupervisor]:
    state_dir = tmp_path / "state"
    supervisor = ProcessSupervisor(state_dir, LogHub(state_dir))
    try:
        yield supervisor
    finally:
        await supervisor.close()


def _service(service_id: str, code: str = _IDLE, **kwargs) -> ServiceSpec:
    return ServiceSpec(
        id=service_id,
        label=service_id,
        command=sys.executable,
        args=["-u", "-c", dedent(code)],
        graceful_timeout_sec=0.2,
        **kwargs,
    )


async def _until(predicate: Callable[[], bool], timeout: float = 8) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.025)


def _gone(process: psutil.Process) -> bool:
    try:
        return not process.is_running() or process.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


@pytest.mark.parametrize("check_type", ["http", "tcp", "log", "all"])
async def test_real_readiness_probes(
    tmp_path: Path,
    supervisor: ProcessSupervisor,
    check_type: str,
) -> None:
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    check = ReadyCheckSpec(timeout_sec=6, interval_sec=0.05)
    if check_type in {"http", "all"}:
        check.http_url = f"http://127.0.0.1:{port}/health"
        check.http_status = 201
        check.http_json_field = "health.ready"
        check.http_json_value = True
    if check_type in {"tcp", "all"}:
        check.tcp_port = port
    if check_type in {"log", "all"}:
        check.log_regex = r"boot\s+complete"
    script = f"""
        import http.server
        import socketserver
        import sys
        import time

        class Server(http.server.HTTPServer):
            def server_bind(self):
                socketserver.TCPServer.server_bind(self)
                self.server_name = "127.0.0.1"
                self.server_port = self.server_address[1]

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(201)
                self.end_headers()
                self.wfile.write(b'{{"health": {{"ready": true}}}}')

        print("initializing", file=sys.stderr)
        time.sleep(0.25)
        server = Server(("127.0.0.1", {port}), Handler)
        print("boot complete")
        server.serve_forever()
    """
    service = _service("api", script, ready_check=check, mirror_log_to_zed=True)
    pending = await supervisor.start(tmp_path, service, caller="agent", wait_timeout_sec=0.05)
    assert pending["status"] == ServiceStatus.STARTING
    operation_id = pending["operation_id"]
    await _until(lambda: supervisor.get_operation(operation_id).status != "running")
    operation = supervisor.get_operation(operation_id)
    assert operation.status == "succeeded", operation.message
    assert "initializing" in operation.log_tail and "boot complete" in operation.log_tail
    state = supervisor.get_state(tmp_path, service.id)
    assert state.status == ServiceStatus.READY
    assert (tmp_path / ".zed" / "logs" / "api.log").is_file()
    process = psutil.Process(state.current_run.pid)
    assert (await supervisor.stop(tmp_path, service))["status"] == ServiceStatus.STOPPED
    await _until(lambda: _gone(process))


async def test_collects_real_child_listeners(
    tmp_path: Path, supervisor: ProcessSupervisor
) -> None:
    script = dedent("""
        import json
        import os
        import socket
        import time

        sockets = [socket.socket() for _ in range(3)]
        for listener in sockets:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
        print("READY " + json.dumps([os.getpid(), *[s.getsockname()[1] for s in sockets]]))
        time.sleep(60)
    """)
    service = _service(
        "api",
        "import subprocess, sys\n"
        f"subprocess.run([sys.executable, '-u', '-c', {script!r}], check=True)\n",
        ready_check=ReadyCheckSpec(log_regex="^READY", interval_sec=0.05),
    )
    result = await supervisor.start(tmp_path, service, wait_timeout_sec=8)
    assert result["status"] == ServiceStatus.READY, result
    child, service_port, debug_port, other_port = json.loads(
        result["log_tail"].split("READY ", 1)[1]
    )
    service.ready_check.tcp_port = service_port
    service.debug = DebugSpec(port=debug_port)
    state = supervisor.get_state(tmp_path, service.id)

    if sys.platform == "darwin":
        try:
            psutil.Process(child).net_connections(kind="tcp")
        except psutil.AccessDenied:
            pytest.skip("OS denied access to subprocess socket information")
    assert collect_listening_ports(None, service) == []
    ports = collect_listening_ports(state.current_run.pid, service, mode="debug")
    assert [(item.port, item.role) for item in ports] == [
        (service_port, "service"),
        (other_port, "other"),
        (debug_port, "debug"),
    ]
    assert all(item.host == "127.0.0.1" and item.pid == child for item in ports)
    assert all(item.process_name for item in ports)


def test_derive_endpoints_follows_priority_and_merges_duplicate_liveness() -> None:
    service = _service(
        "api",
        base_path=" app/ ",
        ports=[8080, 8081],
        urls=["HTTP://LOCALHOST:8080/app", "https://example.test/docs"],
        ready_check=ReadyCheckSpec(http_url="http://[::]:8080/health", tcp_port=8082),
    )
    listeners = [
        ListeningPort(port=8080, host="127.0.0.1"),
        ListeningPort(port=8083, host="0.0.0.0", role="other"),
        ListeningPort(port=9229, host="127.0.0.1", role="debug"),
    ]
    endpoints = derive_service_endpoints(
        service,
        ServiceStatus.STARTING,
        listeners,
        ["http://localhost:8080/App", "http://localhost:8083/app"],
        detected_base_path="/ignored",
    )
    assert [(ep.url, ep.source, ep.label, ep.live) for ep in endpoints] == [
        ("HTTP://LOCALHOST:8080/app", "config", "Service", True),
        ("https://example.test/docs", "config", "Service", False),
        ("http://localhost:8083/app", "config", "Service", True),
        ("http://localhost:8080/health", "ready_check", "Health", False),
        ("http://localhost:8080/App", "log", "Detected", False),
        ("http://localhost:8081/app", "config", "Service", False),
        ("http://localhost:8082/app", "config", "Service", False),
    ]
    assert endpoints[0].port == 8080 and endpoints[1].port is None

    service.urls = []
    ready = derive_service_endpoints(
        service, ServiceStatus.READY, listeners, ["https://example.test/live"]
    )
    assert ready[0].url == "http://localhost:8080/app"
    assert next(ep for ep in ready if ep.label == "Health").live
    assert next(ep for ep in ready if ep.source == "log").live
    assert not next(ep for ep in ready if ep.port == 8081).live


def test_enrich_state_detects_spring_context_without_mutating_snapshot(tmp_path: Path) -> None:
    resources = tmp_path / "src" / "main" / "resources"
    resources.mkdir(parents=True)
    (resources / "application.properties").write_text(
        "server.servlet.context-path=/app\n", encoding="utf-8"
    )
    state = ServiceRuntimeState(spec=_service("api", cwd=str(tmp_path), ports=[8080]))
    (endpoint,) = enrich_state(state).endpoints
    assert (endpoint.url, endpoint.source, endpoint.live) == (
        "http://localhost:8080/app", "framework", False,
    )
    assert state.endpoints == [] and state.spec.base_path is None

    state.spec.base_path = "/"
    (endpoint,) = enrich_state(state).endpoints
    assert (endpoint.url, endpoint.source) == ("http://localhost:8080", "config")


async def test_detects_and_bounds_startup_urls(
    tmp_path: Path, supervisor: ProcessSupervisor
) -> None:
    service = _service(
        "api",
        """
        import time

        print(" A request mentioned https://example.test/ignored")
        print("  \\x1b[32mLocal: http://0.0.0.0:5173/\\x1b[0m  ")
        print("Server running on http://127.0.0.1:5173/")
        print("Server listening on http://[::]:3000/demo")
        print("Server listening on http://:::3001/demo")
        print("Tomcat started on port(s): 8080 (http) with context path '/app/'")
        print("Tomcat started on port 8081 (http)")
        for index in range(12):
            print(f"Local: http://localhost:8000/{index}")
        print("READY")
        time.sleep(60)
        """,
        ready_check=ReadyCheckSpec(log_regex="^READY", interval_sec=0.05),
        url_host="dev.local",
    )
    result = await supervisor.start(tmp_path, service, wait_timeout_sec=8)
    assert result["status"] == ServiceStatus.READY, result
    expected = [
        "http://dev.local:5173/",
        "http://dev.local:3000/demo",
        "http://dev.local:3001/demo",
        "http://dev.local:8080/app",
        "http://dev.local:8081",
        *(f"http://localhost:8000/{index}" for index in range(5)),
    ]
    active = supervisor.get_state(tmp_path, service.id)
    assert active.current_run.detected_urls == expected
    assert all(ep.live for ep in enrich_state(active).endpoints)

    await supervisor.stop(tmp_path, service)
    stopped = enrich_state(supervisor.get_state(tmp_path, service.id))
    assert stopped.listening_ports == []
    assert [ep.url for ep in stopped.endpoints] == expected
    assert all(ep.source == "log" and not ep.live for ep in stopped.endpoints)


async def test_stop_kills_parent_and_grandchild(
    tmp_path: Path,
    supervisor: ProcessSupervisor,
) -> None:
    script = """
        import os
        import signal
        import subprocess
        import sys
        import time

        sig = signal.SIGBREAK if os.name == "nt" else signal.SIGTERM
        signal.signal(sig, signal.SIG_IGN)
        grandchild = subprocess.Popen([
            sys.executable, "-u", "-c",
            "import os, signal, time;"
            "signal.signal(signal.SIGBREAK if os.name == 'nt' else signal.SIGTERM, signal.SIG_IGN);"
            "print('grandchild', os.getpid(), flush=True); time.sleep(60)"
        ])
        time.sleep(60)
    """
    service = _service("tree", script, ready_check=ReadyCheckSpec(log_regex=r"grandchild \d+"))
    result = await supervisor.start(tmp_path, service, wait_timeout_sec=8)
    assert result["status"] == ServiceStatus.READY, result
    managed = supervisor.get_state(tmp_path, service.id).current_run
    parent = psutil.Process(managed.pid)
    grandchild = psutil.Process(int(result["log_tail"].split()[-1]))
    try:
        assert grandchild.pid in {child.pid for child in parent.children(recursive=True)}
        stopped = await supervisor.stop(tmp_path, service)
        assert stopped["status"] == ServiceStatus.STOPPED
        await _until(lambda: _gone(parent) and _gone(grandchild))
    finally:
        if not _gone(grandchild):
            grandchild.kill()


async def test_restart_and_idempotency(
    tmp_path: Path,
    supervisor: ProcessSupervisor,
) -> None:
    service = _service("server")
    first, duplicate = await asyncio.gather(
        supervisor.start(tmp_path, service, idempotency_key="launch"),
        supervisor.start(tmp_path, service, idempotency_key="launch"),
    )
    assert first == duplicate and first["status"] == ServiceStatus.RUNNING
    original = psutil.Process(supervisor.get_state(tmp_path, service.id).current_run.pid)
    restarted = await supervisor.restart(tmp_path, service, idempotency_key="restart")
    assert restarted["status"] == ServiceStatus.RUNNING
    assert restarted["run_id"] != first["run_id"]
    assert await supervisor.restart(tmp_path, service, idempotency_key="restart") == restarted
    await _until(lambda: _gone(original))
    audit = (supervisor.state_dir / "audit.jsonl").read_text(encoding="utf-8")
    assert [json.loads(line)["action"] for line in audit.splitlines()] == ["start", "restart"]


async def test_hook_failure_prevents_process_start(
    tmp_path: Path,
    supervisor: ProcessSupervisor,
) -> None:
    hook = "print('hook token=private'); raise SystemExit(9)"
    service = _service(
        "blocked",
        "from pathlib import Path; Path('must-not-start').touch()",
        before_start=[[sys.executable, "-u", "-c", hook]],
    )
    result = await supervisor.start(tmp_path, service, wait_timeout_sec=8)
    assert result["status"] == ServiceStatus.FAILED
    operation = supervisor.get_operation(result["operation_id"])
    assert operation.status == "failed" and "before_start" in operation.message
    assert "code 9" in operation.message
    assert "hook token=[REDACTED]" in result["log_tail"]
    assert not (tmp_path / "must-not-start").exists()
    assert supervisor.get_state(tmp_path, service.id).last_run.pid is None


async def test_dependency_order_and_cycle(
    tmp_path: Path,
    supervisor: ProcessSupervisor,
) -> None:
    def writing(service_id: str, depends_on: list[str]) -> ServiceSpec:
        return _service(
            service_id,
            f'''
            import time
            with open("order.txt", "a", encoding="utf-8") as stream:
                stream.write("{service_id}\\n")
            print("READY")
            time.sleep(60)
            ''',
            depends_on=depends_on,
            ready_check=ReadyCheckSpec(log_regex="READY", interval_sec=0.05),
        )

    leaf = writing("leaf", [])
    middle = writing("middle", ["leaf"])
    root = writing("root", ["middle", "leaf"])
    result = await supervisor.start(tmp_path, root, services=[middle, leaf], wait_timeout_sec=8)
    assert result["status"] == ServiceStatus.READY, result
    assert (tmp_path / "order.txt").read_text(encoding="utf-8").splitlines() == [
        "leaf",
        "middle",
        "root",
    ]
    cyclic_leaf = leaf.model_copy(update={"depends_on": ["root"]})
    with pytest.raises(ValueError, match="root -> middle -> leaf -> root"):
        await supervisor.start(tmp_path, root, services=[middle, cyclic_leaf])


async def test_recovery_validates_create_time(
    tmp_path: Path,
    supervisor: ProcessSupervisor,
) -> None:
    service = _service("recoverable")
    result = await supervisor.start(tmp_path, service)
    assert result["status"] == ServiceStatus.RUNNING
    original_state = supervisor.state_dir / "state.json"
    (valid,) = json.loads(original_state.read_text(encoding="utf-8"))
    identity = psutil.Process(valid["pid"])
    assert valid["create_time"] == identity.create_time()

    new_state = tmp_path / "recovered"
    recovered = ProcessSupervisor(new_state, LogHub(new_state))
    reused = {
        **valid,
        "pid": os.getpid(),
        "create_time": psutil.Process().create_time() - 60,
        "run_id": "reused-pid",
        "service_id": "stale",
    }
    (new_state / "state.json").write_text(json.dumps([reused, valid]), encoding="utf-8")
    try:
        runs = await recovered.recover()
        assert [run.run_id for run in runs] == [result["run_id"]]
        assert recovered.get_state(tmp_path, "stale") is None
        assert recovered.get_state(tmp_path, service.id).current_run.pid == identity.pid
    finally:
        await recovered.close()
    await _until(lambda: _gone(identity))


@pytest.mark.parametrize("lookup", ["system", "process", "bind"])
async def test_port_conflict_reports_owner_without_killing_process(
    tmp_path: Path,
    supervisor: ProcessSupervisor,
    monkeypatch: pytest.MonkeyPatch,
    lookup: str,
) -> None:
    def deny_connections(*args, **kwargs):
        raise psutil.AccessDenied

    if lookup in {"process", "bind"}:
        monkeypatch.setattr(psutil, "net_connections", deny_connections)
    if lookup == "bind":
        monkeypatch.setattr(psutil.Process, "net_connections", deny_connections)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        service = _service("conflict", ports=[port])
        result = await supervisor.start(tmp_path, service, wait_timeout_sec=8)
        state = supervisor.get_state(tmp_path, service.id)
        assert result["status"] == ServiceStatus.FAILED
        (conflict,) = state.port_conflicts
        assert conflict["port"] == port and conflict["host"] == "127.0.0.1"
        if lookup == "bind":
            assert conflict["pid"] is None and conflict["name"] is None
        else:
            assert conflict["pid"] == os.getpid()
            assert conflict["name"] == psutil.Process().name()
        assert state.last_run.pid is None
        assert listener.getsockname()[1] == port


@pytest.mark.skipif(os.name != "nt", reason="Windows batch executable lookup")
async def test_windows_service_can_start_a_batch_shim_from_path(
    tmp_path: Path,
    supervisor: ProcessSupervisor,
) -> None:
    (tmp_path / "zed-runner-test-shim.cmd").write_text(
        '@echo off\n"%RUNNER_TEST_PYTHON%" -u -c "import time; print(\'READY\'); time.sleep(60)"\n',
        encoding="ascii",
    )
    service = ServiceSpec(
        id="batch",
        label="Batch",
        command="zed-runner-test-shim",
        env={
            "PATH": os.pathsep.join([str(tmp_path), os.environ["PATH"]]),
            "RUNNER_TEST_PYTHON": sys.executable,
        },
        ready_check=ReadyCheckSpec(log_regex=r"^READY"),
    )
    result = await supervisor.start(tmp_path, service, wait_timeout_sec=8)
    assert result["status"] == ServiceStatus.READY, result
    assert (await supervisor.stop(tmp_path, service, force=True))["status"] == ServiceStatus.STOPPED


async def test_auto_encoding_decodes_gbk_output(
    tmp_path: Path,
    supervisor: ProcessSupervisor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Exercise the locale fallback on POSIX runners as well as Windows's GBK fallback.
    monkeypatch.setattr(locale, "getpreferredencoding", lambda _do_setlocale: "gbk")
    line = "\u4e2d\u6587\u65e5\u5fd7"
    output = (line + "\n").encode("gbk")
    script = f"import sys, time; sys.stdout.buffer.write({output!r}); time.sleep(60)"
    service = _service(
        "encoded", script, encoding="auto", ready_check=ReadyCheckSpec(log_regex=line)
    )
    result = await supervisor.start(tmp_path, service, wait_timeout_sec=8)
    assert result["status"] == ServiceStatus.READY, result
    assert result["log_tail"] == line


async def test_debug_environment_and_readiness_timeout(
    tmp_path: Path,
    supervisor: ProcessSupervisor,
) -> None:
    service = _service(
        "debug",
        """
        import os
        import sys
        import time
        print("mode=" + os.environ["RUNNER_MODE"] + " args=" + ",".join(sys.argv[1:]))
        time.sleep(60)
        """,
        env={"RUNNER_MODE": "run"},
        debug=DebugSpec(extra_args=["debug-arg"], extra_env={"RUNNER_MODE": "debug"}),
        ready_check=ReadyCheckSpec(log_regex="never ready", timeout_sec=0.5, interval_sec=0.05),
    )
    result = await supervisor.start(tmp_path, service, mode="debug", wait_timeout_sec=8)
    operation = supervisor.get_operation(result["operation_id"])
    assert result["status"] == ServiceStatus.FAILED
    assert operation.status == "timeout"
    assert "mode=debug args=debug-arg" in result["log_tail"]


async def test_allow_concurrent_runs_and_stop_during_start(
    tmp_path: Path,
    supervisor: ProcessSupervisor,
) -> None:
    service = _service(
        "parallel",
        allow_concurrent_runs=True,
        ready_check=ReadyCheckSpec(log_regex="never ready", timeout_sec=10),
    )
    first, second = await asyncio.gather(
        *[supervisor.start(tmp_path, service, wait_timeout_sec=0.3) for _ in range(2)]
    )
    assert first["status"] == second["status"] == ServiceStatus.STARTING
    assert first["run_id"] and second["run_id"] and first["run_id"] != second["run_id"]
    assert (await supervisor.stop(tmp_path, service))["status"] == ServiceStatus.STOPPED
    assert supervisor.get_state(tmp_path, service.id).current_run is None
    assert json.loads((supervisor.state_dir / "state.json").read_text()) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows CTRL_BREAK_EVENT")
def test_signal_windows_falls_back_on_system_error() -> None:
    from zed_runner_mcp._process_tree import ProcessTree

    called = {"terminate": 0}

    class FakeChild:
        def send_signal(self, _sig: int) -> None:
            raise SystemError("<built-in function kill> returned a result with an exception set")

    class FakeIdentity:
        def terminate(self) -> None:
            called["terminate"] += 1

    tree = ProcessTree(identity=FakeIdentity(), child=FakeChild())  # type: ignore[arg-type]
    tree._signal_windows()
    assert called["terminate"] == 1
