import asyncio
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.shared.memory import create_client_server_memory_streams
from mcp.types import CallToolResult, ListRootsResult, Root

from zed_runner_mcp import server
from zed_runner_mcp.client import DaemonClient, DaemonError
from zed_runner_mcp.models import (
    DaemonStatus,
    ListeningPort,
    PanelSnapshot,
    PanelSummary,
    PanelWorkspaceBrief,
    PanelWorkspaceSnapshot,
    ServiceRuntimeState,
    ServiceSpec,
    ServiceStatus,
    WebUiTicket,
)
from zed_runner_mcp.server import create_mcp_server

_TOOLS = {
    "discover_workspaces",
    "list_services",
    "get_service_status",
    "start_service",
    "stop_service",
    "restart_service",
    "get_operation",
    "read_service_logs",
    "search_service_logs",
    "generate_zed_debug_config",
    "read_zed_logs",
    "inspect_zed_config",
    "open_in_zed",
    "daemon_health",
    "open_runner_panel",
    "app_panel_snapshot",
    "app_service_action",
    "app_read_logs",
    "app_open_in_zed",
    "app_open_url",
}

_PANEL_URI = "ui://zed-runner/panel.html"


async def _call(mcp: MCPServer, tool: str, **arguments: Any) -> Any:
    result = await mcp.call_tool(tool, arguments)
    data = result.structured_content
    assert data is not None, result
    return data["result"] if list(data) == ["result"] else data


async def test_mcp_service_lifecycle_logs_and_zed_diagnostics(runner: Any) -> None:
    mcp = create_mcp_server(allowed_roots=[runner.workspace], strict_allowlist=True)
    assert {tool.name for tool in await mcp.list_tools()} == _TOOLS
    workspace = {"workspace_path": str(runner.workspace)}
    service = {**workspace, "service_id": runner.service_id}
    listed = await _call(mcp, "list_services", **workspace)
    assert listed[0]["id"] == runner.service_id and listed[0]["allow_agent_control"]
    assert listed[0]["env"] == {
        "RUNNER_FILE_TOKEN": "[REDACTED]",
        "RUNNER_TASK_TOKEN": "[REDACTED]",
        "RUNNER_CONFIG_TOKEN": "[REDACTED]",
    }
    start = await _call(mcp, "start_service", **service, wait_timeout_sec=8)
    assert start["status"] == "ready", start
    operation = await _call(mcp, "get_operation", operation_id=start["operation_id"])
    assert operation["status"] == "succeeded"
    status = await _call(mcp, "get_service_status", **service)
    assert status["current_run"]["run_id"] == start["run_id"]
    assert status["spec"]["env"] == listed[0]["env"]
    statuses = await _call(mcp, "get_service_status", **workspace)
    assert statuses[0]["status"] == "ready"

    initial = await _call(mcp, "read_service_logs", **service)
    assert "READY run" in initial["text"]
    assert "demo-log-secret" not in initial["text"]
    (runner.workspace / "emit").touch()
    async with asyncio.timeout(5):
        while True:
            page = await _call(mcp, "read_service_logs", **service, cursor=initial["next_cursor"])
            if page["lines"]:
                break
            await asyncio.sleep(0.05)
    assert page["lines"] == ["new incremental line"]
    assert page["next_cursor"] > initial["next_cursor"]
    errors = await _call(mcp, "read_service_logs", **service, mode="errors")
    assert "ERROR sample token=[REDACTED]" in errors["lines"]
    search = await _call(mcp, "search_service_logs", **service, query="incremental")
    assert search[0]["line"] == "new incremental line"
    debug = await _call(mcp, "generate_zed_debug_config", **service)
    assert debug["adapter"] == "Debugpy" and debug["request"] == "attach"
    zed_logs = await _call(mcp, "read_zed_logs", level="error")
    assert "real-zed-log-secret" not in zed_logs["text"]
    assert zed_logs["lines"][0].endswith("token=[REDACTED]")
    zed_config = await _call(mcp, "inspect_zed_config")
    assert zed_config["context_servers"][0]["redacted_env"] == {"TOKEN": "[REDACTED]"}
    assert zed_config["agent_servers"]["demo"]["headers"] == {"Cookie": "[REDACTED]"}
    assert (await _call(mcp, "daemon_health"))["active_services"] == 1
    assert (await _call(mcp, "discover_workspaces", include_zed=False))[0]["paths"] == [
        str(runner.workspace)
    ]

    restart = await _call(mcp, "restart_service", **service, mode="debug", wait_timeout_sec=8)
    assert restart["status"] == "ready" and restart["run_id"] != start["run_id"]
    previous = await _call(mcp, "read_service_logs", **service, run_id="previous")
    assert previous["run_id"] == start["run_id"]
    stopped = await _call(mcp, "stop_service", **service, force=True)
    assert stopped["status"] == "stopped"


async def test_mcp_read_only_and_workspace_roots(runner: Any) -> None:
    mcp = create_mcp_server(read_only=True, allowed_roots=[runner.workspace])
    service = {"workspace_path": str(runner.workspace), "service_id": runner.service_id}
    for tool in ("start_service", "stop_service", "restart_service"):
        with pytest.raises(ToolError, match="read-only"):
            await _call(mcp, tool, **service)
    outside = runner.workspace.parent / "outside"
    outside.mkdir()
    with pytest.raises(ToolError, match="outside the allowed roots"):
        await _call(mcp, "list_services", workspace_path=str(outside))
    with pytest.raises(ToolError, match="outside the allowed roots"):
        await _call(mcp, "open_in_zed", target_path=str(outside / "outside.txt"))
    assert not await runner.client.is_running()


async def test_strict_allowlist_cannot_be_bypassed_with_caller(runner: Any) -> None:
    (runner.workspace / ".zed" / "runner.toml").unlink()
    mcp = create_mcp_server(strict_allowlist=True)
    with pytest.raises(ToolError, match="Agent control is disabled"):
        await _call(
            mcp,
            "start_service",
            workspace_path=str(runner.workspace),
            service_id=runner.service_id,
            caller="local",
        )


async def test_panel_resource(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    override = tmp_path / "panel.html"
    html = "<!doctype html><title>Zed Runner fixture</title>"
    override.write_text(html, encoding="utf-8")
    monkeypatch.setenv("ZED_RUNNER_APP_HTML", str(override))

    mcp = create_mcp_server()
    (resource,) = [
        resource for resource in await mcp.list_resources() if str(resource.uri) == _PANEL_URI
    ]
    assert resource.mime_type == "text/html;profile=mcp-app"
    assert resource.meta == {"ui": {"prefersBorder": False}}
    (contents,) = await mcp.read_resource(_PANEL_URI)
    assert contents.content == html

    monkeypatch.setenv("ZED_RUNNER_APP_HTML", str(tmp_path / "missing.html"))
    packaged = Path(server.__file__).with_name("assets") / "panel.html"
    if packaged.is_file():
        (contents,) = await mcp.read_resource(_PANEL_URI)
        assert contents.content == packaged.read_text(encoding="utf-8")
        assert "<!doctype html>" in contents.content.lower()
        assert "default-src 'none'" in contents.content
    else:
        with pytest.raises(ResourceError, match="npm run build"):
            await mcp.read_resource(_PANEL_URI)


async def test_panel_entrypoints_and_visible_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "visible"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    snapshot = PanelSnapshot(
        daemon=DaemonStatus(
            pid=100, host="127.0.0.1", port=1234, started_at="2026-01-01T00:00:00Z",
            version="0.1.0", active_services=0,
        ),
        generated_at="2026-01-01T00:00:00Z",
        summary=PanelSummary(total=2, workspaces_total=2),
        scope="focused",
        workspace_index=[
            PanelWorkspaceBrief(workspace_path=str(outside), name=outside.name, active_count=1)
        ],
        context_workspaces=[str(root), str(outside)],
        other_active_workspaces=1,
        other_active_services=1,
        workspaces=[
            PanelWorkspaceSnapshot(
                name=path.name,
                workspace_path=str(path),
                services=[
                    ServiceRuntimeState(
                        spec=ServiceSpec(id="api", label="API", command="python"),
                        status=state,
                        listening_ports=[ListeningPort(port=8080, host="127.0.0.1")],
                    )
                ],
            )
            for path, state in ((root, ServiceStatus.READY), (outside, ServiceStatus.FAILED))
        ],
    )
    get_snapshot = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(DaemonClient, "get_panel_snapshot", get_snapshot)
    monkeypatch.setattr(
        DaemonClient, "create_ui_ticket", AsyncMock(side_effect=DaemonError("offline"))
    )
    mcp = create_mcp_server(allowed_roots=[root], read_only=True, strict_allowlist=True)
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    assert set(tools) == _TOOLS
    opener = tools["open_runner_panel"]
    assert opener.title == "Zed Runner"
    assert "ctx" not in opener.input_schema["properties"]
    assert "ctx" not in tools["app_panel_snapshot"].input_schema["properties"]
    assert opener.meta["ui"]["resourceUri"] == _PANEL_URI
    assert opener.meta["com.google.antigravity/ui"]["entrypoints"] == [
        {"type": "aux_pane", "title": "Zed Runner", "hideFloatingComposer": True},
        {"type": "global", "title": "Zed Runner"},
    ]
    for name, tool in tools.items():
        if name.startswith("app_"):
            assert tool.meta["ui"]["visibility"] == ["app"]

    result = await mcp.call_tool("open_runner_panel", {})
    assert isinstance(result, CallToolResult) and "Zed Runner" in result.content[0].text
    view = PanelSnapshot.model_validate(result.structured_content)
    assert view.read_only
    assert view.focused_workspace == str(root)
    assert view.context_workspaces == [str(root)]
    assert view.workspace_index == []
    assert view.other_active_workspaces == view.other_active_services == 0
    assert [ws.workspace_path for ws in view.workspaces] == [str(root)]
    assert view.summary == PanelSummary(
        total=1, ready=1, workspaces_total=1, listening_ports_total=1
    )
    get_snapshot.assert_awaited_once_with(
        workspace_path=None, context_paths=[], scope="focused", include_zed=True,
        strict_allowlist=True,
    )
    filtered = await _call(mcp, "app_panel_snapshot", workspace_path=str(root), include_zed=False)
    assert PanelSnapshot.model_validate(filtered) == view
    get_snapshot.assert_awaited_with(
        workspace_path=root.resolve(), context_paths=[root.resolve()], scope="focused",
        include_zed=False, strict_allowlist=True,
    )
    with pytest.raises(ToolError, match="outside the allowed roots"):
        await _call(mcp, "app_panel_snapshot", workspace_path=str(outside))
    assert snapshot.summary.total == 2 and not snapshot.read_only


async def test_panel_action_and_open_zed_enforce_workspace_and_mutation_limits(
    tmp_path: Path,
) -> None:
    root = tmp_path / "inside"
    root.mkdir()
    restricted = create_mcp_server(read_only=True, allowed_roots=[root])
    for action in ("start", "debug", "restart", "stop"):
        with pytest.raises(ToolError, match="read-only"):
            await _call(
                restricted, "app_service_action", workspace_path=str(root),
                service_id="api", action=action,
            )
    mcp = create_mcp_server(allowed_roots=[root])
    with pytest.raises(ToolError, match="outside the allowed roots"):
        await _call(
            mcp,
            "app_service_action",
            workspace_path=str(tmp_path),
            service_id="api",
            action="start",
        )
    with pytest.raises(ToolError, match="outside the allowed roots"):
        await _call(mcp, "app_open_in_zed", target_path=str(tmp_path / "outside.log"))


async def test_panel_debug_action_switches_mode_and_reads_redacted_logs(runner: Any) -> None:
    mcp = create_mcp_server(allowed_roots=[runner.workspace], strict_allowlist=True)
    service = {"workspace_path": str(runner.workspace), "service_id": runner.service_id}
    started = await _call(mcp, "app_service_action", **service, action="start")
    debug = await _call(mcp, "app_service_action", **service, action="debug")
    assert started["run_id"] != debug["run_id"]
    state = await _call(mcp, "get_service_status", **service)
    assert state["current_run"]["mode"] == "debug"
    assert state["current_run"]["caller"] == "antigravity-panel"
    logs = await _call(mcp, "app_read_logs", **service, run_id=started["run_id"], mode="errors")
    assert "ERROR sample token=[REDACTED]" in logs["lines"]
    stopped = await _call(mcp, "app_service_action", **service, action="stop", force=True)
    assert stopped["status"] == "stopped"


@pytest.mark.parametrize(
    "url",
    ["file:///etc/passwd", "javascript:alert(1)", "", "http://", "http://[::",
     "http://localhost/contains space", "http://localhost/\tcontrol"],
)
async def test_panel_open_url_rejects_invalid_urls(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = Mock()
    monkeypatch.setattr(server.webbrowser, "open", browser)
    with pytest.raises(ToolError, match="Expected an HTTP or HTTPS URL"):
        await _call(create_mcp_server(), "app_open_url", url=url)
    browser.assert_not_called()


async def test_panel_open_url_opens_http_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    browser = Mock(return_value=True)
    monkeypatch.setattr(server.webbrowser, "open", browser)
    url = "http://localhost:8080/demo"
    assert await _call(create_mcp_server(), "app_open_url", url=url) == {"url": url, "opened": True}
    browser.assert_called_once_with(url, 2)


async def test_mcp_stdio_connects_to_shared_daemon_with_clean_protocol_output(runner: Any) -> None:
    # Some Windows stdio launchers own all descendants for the session lifetime.
    daemon = await runner.client.ensure_running()
    parameters = StdioServerParameters(
        command=sys.executable,
        env=dict(os.environ),
        args=["-c", "from zed_runner_mcp.cli import main_mcp; raise SystemExit(main_mcp())"],
    )
    async with (
        asyncio.timeout(25),
        stdio_client(parameters) as (reader, writer),
        ClientSession(reader, writer) as session,
    ):
        await session.initialize()
        tools = await session.list_tools()
        assert {tool.name for tool in tools.tools} == _TOOLS
        result = await session.call_tool("daemon_health", {})
        assert result.structured_content["host"] == "127.0.0.1"
        assert result.structured_content["pid"] == daemon.pid
    assert await runner.client.get_daemon_status() == daemon


@asynccontextmanager
async def _connected_mcp(mcp: MCPServer, **client_options):
    lowlevel = mcp._lowlevel_server
    async with (
        create_client_server_memory_streams() as (client_streams, server_streams),
        asyncio.TaskGroup() as group,
    ):
        server_task = group.create_task(lowlevel.run(
            *server_streams, lowlevel.create_initialization_options(), raise_exceptions=True
        ))
        try:
            async with ClientSession(*client_streams, **client_options) as session:
                await session.initialize()
                yield session
        finally:
            server_task.cancel()


async def test_panel_mcp_roots_precedence_and_session_sticky_workspaces(
    runner: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sticky = runner.workspace
    other = tmp_path / "another workspace"
    other.mkdir()
    outside = tmp_path / "outside allowed roots"
    outside.mkdir()
    root = tmp_path / "root with spaces"
    (root / ".zed").mkdir(parents=True)
    (root / ".zed" / "tasks.json").write_text("[]", encoding="utf-8")
    mcp = create_mcp_server(allowed_roots=[sticky, other, root])
    roots = AsyncMock(return_value=ListRootsResult(roots=[
        Root(uri=outside.as_uri()),
        Root(uri=root.as_uri()),
        Root(uri=root.as_uri()),
    ]))

    async def panel(client: ClientSession, **options) -> PanelSnapshot:
        result = await client.call_tool("app_panel_snapshot", {"include_zed": False, **options})
        assert not result.is_error, result
        return PanelSnapshot.model_validate(result.structured_content)

    async with (
        asyncio.timeout(20),
        _connected_mcp(mcp, list_roots_callback=roots) as first,
        _connected_mcp(mcp) as second,
    ):
        for session, path in ((first, sticky), (second, other)):
            listed = await session.call_tool("list_services", {"workspace_path": str(path)})
            assert not listed.is_error
        explicit = await panel(first, workspace_path=str(other))
        assert explicit.focused_workspace == str(other)
        roots.assert_not_awaited()
        focused = await panel(first)
        assert focused.focused_workspace == str(root)
        assert focused.context_workspaces == [str(root)]
        roots.assert_awaited_once()
        assert (await panel(second)).focused_workspace == str(other)

        roots.return_value = ListRootsResult(roots=[Root(uri=outside.as_uri())])
        assert (await panel(first)).focused_workspace == str(sticky)
        roots.side_effect = RuntimeError("roots unavailable")
        assert (await panel(first)).focused_workspace == str(sticky)

    fallback = await _call(mcp, "app_panel_snapshot", include_zed=False)
    assert fallback["focused_workspace"] == str(other)


@pytest.mark.parametrize("effective_scope", ["focused", "all"])
async def test_open_panel_launches_browser_with_restricted_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, effective_scope: str,
) -> None:
    snapshot = PanelSnapshot(
        daemon=DaemonStatus(
            pid=1, host="127.0.0.1", port=1234, started_at="2026-01-01T00:00:00Z",
            version="0.1.0", active_services=0,
        ),
        scope=effective_scope,
        generated_at="2026-01-01T00:00:00Z",
        summary=PanelSummary(),
        workspaces=[PanelWorkspaceSnapshot(workspace_path=str(tmp_path), name=tmp_path.name)],
    )
    monkeypatch.chdir(tmp_path)
    get_snapshot = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(DaemonClient, "get_panel_snapshot", get_snapshot)
    ticket = WebUiTicket(
        ticket="sample",
        url="http://127.0.0.1:1234/ui/auth?ticket=sample",
        ui_url="http://127.0.0.1:1234/ui",
    )
    create_ticket = AsyncMock(return_value=ticket)
    monkeypatch.setattr(DaemonClient, "create_ui_ticket", create_ticket)
    browser = Mock(return_value=True)
    monkeypatch.setattr(server.webbrowser, "open", browser)
    mcp = create_mcp_server(allowed_roots=[tmp_path], read_only=True, strict_allowlist=True)
    result = await mcp.call_tool("open_runner_panel", {"open_browser": True})
    get_snapshot.assert_awaited_once_with(
        workspace_path=None, context_paths=[tmp_path.resolve()], scope="focused", include_zed=True,
        strict_allowlist=True,
    )
    create_ticket.assert_awaited_once_with(
        workspace_path=str(tmp_path) if effective_scope == "focused" else None,
        scope=effective_scope, read_only=True, strict_allowlist=True,
        allowed_roots=[tmp_path.resolve()],
    )
    browser.assert_called_once_with(ticket.url, 2)
    assert ticket.url in result.content[0].text
    assert ticket.url not in str(result.structured_content)
