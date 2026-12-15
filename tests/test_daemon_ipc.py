import asyncio
import json
import os
import sqlite3
from contextlib import closing, suppress
from pathlib import Path
from typing import Any

import httpx
import psutil
import pytest

from zed_runner_mcp.client import DaemonClient, DaemonError, resolve_state_dir
from zed_runner_mcp.models import PanelSnapshot, PanelSummary, ServiceRuntimeState, ServiceStatus


async def _exited(process: psutil.Process) -> None:
    async with asyncio.timeout(12):
        with suppress(psutil.NoSuchProcess):
            while process.is_running() and process.status() != psutil.STATUS_ZOMBIE:
                await asyncio.sleep(0.05)


async def test_lazy_spawn_auth_shared_service_and_shutdown(runner: Any) -> None:
    first = runner.client
    second = DaemonClient(runner.state_dir)
    assert resolve_state_dir() == runner.state_dir
    assert not await first.is_running()
    one, two = await asyncio.gather(first.ensure_running(), second.ensure_running())
    assert one == two
    assert one.host == "127.0.0.1" and one.port > 0
    daemon = psutil.Process(one.pid)
    info_path = runner.state_dir / "daemon.json"
    info = json.loads(info_path.read_text(encoding="utf-8"))
    assert info["pid"] == one.pid and len(info["token"]) >= 43
    if os.name != "nt":
        assert info_path.stat().st_mode & 0o777 == 0o600

    base_url = f"http://{one.host}:{one.port}"
    async with httpx.AsyncClient(base_url=base_url, trust_env=False) as http:
        for method, path in (
            ("GET", "/health"),
            ("POST", "/shutdown"),
            ("GET", "/audit"),
            ("GET", "/workspaces"),
            ("POST", "/services/start"),
            ("POST", "/panel/snapshot"),
            ("POST", "/logs/read"),
            ("POST", "/zed/open"),
            ("GET", "/zed/config"),
        ):
            assert (await http.request(method, path)).status_code == 401
            response = await http.request(method, path, headers={"Authorization": "Bearer wrong"})
            assert response.status_code == 401
        authorized = await http.get("/health", headers={"Authorization": f"Bearer {info['token']}"})
        assert authorized.status_code == 200
        assert "token" not in authorized.json()

    (spec,) = await first.list_services(runner.workspace)
    assert spec.env == {
        "RUNNER_FILE_TOKEN": "[REDACTED]",
        "RUNNER_TASK_TOKEN": "[REDACTED]",
        "RUNNER_CONFIG_TOKEN": "[REDACTED]",
    }
    start = await first.start_service(runner.workspace, runner.service_id, idempotency_key="unique")
    duplicate = await second.start_service(
        runner.workspace,
        runner.service_id,
        idempotency_key="unique",
    )
    assert start == duplicate
    assert start["status"] == ServiceStatus.READY, start
    state = await second.get_service_status(runner.workspace, runner.service_id)
    assert isinstance(state, ServiceRuntimeState) and state.current_run is not None
    child = psutil.Process(state.current_run.pid)
    assert state.current_run.run_id == start["run_id"]
    assert state.spec.env == spec.env
    logs = await second.read_service_logs(runner.workspace, runner.service_id)
    assert "host environment inherited" in logs.lines
    assert "READY run" in logs.lines
    (workspace,) = await second.discover_workspaces(include_zed=False)
    assert workspace.paths == [str(runner.workspace)]
    db = runner.profile / "db" / "0-stable" / "db.sqlite"
    db.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("CREATE TABLE workspaces (workspace_id INTEGER, paths TEXT)")
        connection.executemany(
            "INSERT INTO workspaces VALUES (?, ?)",
            [(7, str(runner.workspace)), (8, str(runner.workspace.parent))],
        )
    combined = await second.discover_workspaces()
    assert [item.workspace_id for item in combined] == [7, 8]
    operation = await first.get_operation(start["operation_id"])
    assert operation.status == "succeeded"
    (audit,) = await second.get_audit(limit=1)
    assert audit.action == "start" and audit.run_id == start["run_id"]

    assert await second.shutdown_daemon()
    await asyncio.gather(_exited(daemon), _exited(child))
    assert not info_path.exists()
    assert not await first.is_running()


async def test_panel_snapshot_aggregates_active_explicit_and_zed_workspaces(runner: Any) -> None:
    client = runner.client
    root = runner.workspace.parent
    (runner.workspace / "demo.py").write_text(
        "import socket, time\n"
        'with socket.socket() as listener:\n'
        '    listener.bind(("127.0.0.1", 0))\n'
        "    listener.listen()\n"
        '    print(f"Local: http://0.0.0.0:{listener.getsockname()[1]}/app")\n'
        '    print("READY")\n'
        "    time.sleep(120)\n",
        encoding="utf-8",
    )
    explicit = root / "explicit"
    recent = root / "recent"
    older = root / "older"
    invalid = root / "invalid"
    ignored = root / "ignored"
    ignored.mkdir()
    for path in (explicit, recent, older, invalid):
        (path / ".zed").mkdir(parents=True)
    (explicit / ".zed" / "tasks.json").write_text(
        '[{"label": "Task", "command": "python"}]', encoding="utf-8"
    )
    for path in (recent, older):
        (path / ".zed" / "runner.toml").write_text(
            '[services.api]\ncommand = "python"\nports = [8080]\nbase_path = "/app"\n',
            encoding="utf-8",
        )
    (invalid / ".zed" / "runner.toml").write_text(
        '[services.api]\ncommand = "python"\ncwd = 5\n', encoding="utf-8"
    )

    db = runner.profile / "db" / "0-stable" / "db.sqlite"
    db.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("CREATE TABLE workspaces (paths TEXT, timestamp TEXT)")
        connection.executemany(
            "INSERT INTO workspaces VALUES (?, ?)",
            [
                (str(path), f"2026-01-{day:02d}")
                for day, path in enumerate(
                    (older, explicit, recent, invalid, runner.workspace / ".." / "workspace",
                     ignored), start=1
                )
            ],
        )

    started = await client.start_service(runner.workspace, runner.service_id)
    assert started["status"] == ServiceStatus.READY, started
    snapshot = await client.get_panel_snapshot(
        workspace_path=explicit, strict_allowlist=True,
    )
    assert [Path(ws.workspace_path) for ws in snapshot.workspaces] == [
        runner.workspace, explicit, recent, older,
    ]
    active, task_workspace, zed_workspace, _ = snapshot.workspaces
    assert active.name == runner.workspace.name
    assert active.channel == "stable" and active.has_tasks_json and active.has_runner_toml
    assert task_workspace.has_tasks_json and not task_workspace.has_runner_toml
    assert not task_workspace.services[0].spec.allow_agent_control
    assert zed_workspace.channel == "stable" and zed_workspace.has_runner_toml
    (state,) = active.services
    assert state.spec.env and set(state.spec.env.values()) == {"[REDACTED]"}
    (url,) = state.current_run.detected_urls
    assert url.startswith("http://localhost:") and url.endswith("/app")
    assert any(endpoint.url == url and endpoint.live for endpoint in state.endpoints)
    assert zed_workspace.services[0].endpoints[0].url == "http://localhost:8080/app"
    assert snapshot.summary == PanelSummary(
        total=4, ready=1, stopped=3, workspaces_total=4, active_workspaces=1,
        listening_ports_total=len(state.listening_ports),
    )
    assert snapshot.daemon.active_services == 1
    assert snapshot.generated_at and not snapshot.read_only

    all_states = await client.get_service_status(runner.workspace)
    single_state = await client.get_service_status(runner.workspace, runner.service_id)
    assert all_states == [single_state] == [state]

    info = json.loads((runner.state_dir / "daemon.json").read_text(encoding="utf-8"))
    async with httpx.AsyncClient(
        base_url=f"http://{snapshot.daemon.host}:{snapshot.daemon.port}",
        headers={"Authorization": f"Bearer {info['token']}"},
        trust_env=False,
    ) as http:
        response = await http.post(
            "/panel/snapshot", json={"workspace_path": str(explicit), "limit": 0}
        )
        assert response.status_code == 200
        raw_snapshot = PanelSnapshot.model_validate(response.json())
        assert [Path(ws.workspace_path) for ws in raw_snapshot.workspaces] == [
            runner.workspace, explicit,
        ]
        assert raw_snapshot.summary.total == 2
        invalid_limit = await http.post("/panel/snapshot", json={"limit": 101})
        assert invalid_limit.status_code == 422

    local = await client.get_panel_snapshot(include_zed=False)
    assert [Path(ws.workspace_path) for ws in local.workspaces] == [runner.workspace]
    assert local.workspaces[0].channel == "runner"


async def test_idle_waits_for_active_service_and_archives_remain(
    runner: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZED_RUNNER_IDLE_TIMEOUT", "0.8")
    client = runner.client
    status = await client.ensure_running()
    daemon = psutil.Process(status.pid)
    start = await client.start_service(runner.workspace, runner.service_id)
    assert start["status"] == ServiceStatus.READY
    state = await client.get_service_status(runner.workspace, runner.service_id)
    assert isinstance(state, ServiceRuntimeState) and state.current_run is not None
    child = psutil.Process(state.current_run.pid)

    await asyncio.sleep(1.15)
    assert daemon.is_running() and child.is_running()
    stopped = await client.stop_service(runner.workspace, runner.service_id, force=True)
    assert stopped["status"] == ServiceStatus.STOPPED
    await asyncio.gather(_exited(daemon), _exited(child))
    assert not (runner.state_dir / "daemon.json").exists()

    monkeypatch.setenv("ZED_RUNNER_IDLE_TIMEOUT", "1800")
    archived = await client.read_service_logs(
        runner.workspace,
        runner.service_id,
        run_id=start["run_id"],
    )
    assert "READY" in archived.text


async def test_error_regex_is_applied_to_active_and_archived_logs(runner: Any) -> None:
    config = runner.workspace / ".zed" / "runner.toml"
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            "[services.demo-api]\n",
            '[services.demo-api]\nerror_regex = "^host environment inherited$"\n',
        ),
        encoding="utf-8",
    )
    client = runner.client
    start = await client.start_service(runner.workspace, runner.service_id)
    assert start["status"] == ServiceStatus.READY
    active = await client.read_service_logs(
        runner.workspace, runner.service_id, mode="errors", tail_lines=1
    )
    assert active.lines == ["host environment inherited"]

    await client.shutdown_daemon()
    archived = await client.read_service_logs(
        runner.workspace, runner.service_id, run_id=start["run_id"], mode="errors", tail_lines=1
    )
    assert archived.lines == active.lines


async def test_bad_metadata_is_replaced_and_log_paths_are_scoped(runner: Any) -> None:
    runner.state_dir.mkdir()
    metadata = runner.state_dir / "daemon.json"
    metadata.write_text('{"host":"not-loopback.example","token":"wrong"}', encoding="utf-8")
    status = await runner.client.ensure_running()
    assert status.host == "127.0.0.1"
    assert json.loads(metadata.read_text(encoding="utf-8"))["token"] != "wrong"
    with pytest.raises(DaemonError) as error:
        await runner.client.read_service_logs(
            runner.workspace,
            runner.service_id,
            run_id=str(Path("..") / "daemon.json"),
        )
    assert error.value.status_code == 400
