import asyncio
import os
import sys
from typing import Any

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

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
}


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
