import asyncio
import json
import sys
import tomllib
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from zed_runner_mcp import server
from zed_runner_mcp.cli import main_cli, main_mcp
from zed_runner_mcp.client import DaemonClient


async def _cli(*args: str, expected_code: int = 0, cwd: Path | None = None) -> str:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "zed_runner_mcp.cli",
        *args,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=25)
    assert process.returncode == expected_code, stderr.decode(errors="replace")
    return stdout.decode(errors="replace")


@pytest.mark.parametrize("client", ["antigravity", "codex", "claude", "zed", "generic"])
def test_snippets(client: str, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    def parse() -> dict:
        text = capsys.readouterr().out
        if client == "codex":
            return tomllib.loads(text)["mcp_servers"]["zed-runner-mcp"]
        key = "context_servers" if client == "zed" else "mcpServers"
        return json.loads(text)[key]["zed-runner-mcp"]

    assert main_cli(["snippet", "--client", client]) == 0
    default = parse()
    assert default["command"] == "uvx" and default["args"] == ["zed-runner-mcp"]
    if client == "claude":
        assert default["type"] == "stdio"

    assert main_cli(["snippet", "--client", client, "--local"]) == 0
    configured = parse()
    assert Path(configured["command"]).stem == "zed-runner-mcp" and configured["args"] == []
    local = tmp_path / "path with spaces" / "runner executable.exe"
    assert main_cli(["snippet", "--client", client, "--executable", str(local)]) == 0
    override = parse()
    assert override["command"] == str(local.resolve()) and override["args"] == []


async def test_doctor_does_not_start_daemon(runner: Any) -> None:
    output = await _cli("doctor")
    for label in (
        "Python",
        "Runner state directory",
        "Zed settings",
        "Zed workspace database",
        "Zed log",
        "Zed CLI",
        "Daemon",
    ):
        assert label in output
    assert "stopped" in output
    assert not await runner.client.is_running()
    assert "missing" in await _cli("doctor", "--strict", expected_code=1)


async def test_cli_daemon_and_service_commands(runner: Any) -> None:
    assert "stopped" in await _cli("daemon", "status", expected_code=1)
    first, second = await asyncio.gather(_cli("daemon", "start"), _cli("daemon", "start"))
    assert json.loads(first)["pid"] == json.loads(second)["pid"]
    status = json.loads(await _cli("daemon", "status"))
    assert status["pid"] == json.loads(first)["pid"]

    args = (runner.service_id, "--workspace", str(runner.workspace))
    start = json.loads(await _cli("start", *args, "--mode", "debug", "--wait", "8"))
    assert start["status"] == "ready"
    current = json.loads(await _cli("status", *args))
    assert current["current_run"]["run_id"] == start["run_id"]
    assert current["current_run"]["mode"] == "debug"
    listed = json.loads(
        await _cli("status", "--workspace", runner.workspace.name, cwd=runner.workspace.parent)
    )
    assert listed[0]["spec"]["id"] == runner.service_id
    assert "READY debug" in await _cli("logs", *args, "--tail", "10")
    assert "ERROR sample token=[REDACTED]" in await _cli("logs", *args, "--errors")
    restart = json.loads(await _cli("restart", *args, "--wait", "8"))
    assert restart["run_id"] != start["run_id"] and restart["status"] == "ready"
    assert "READY debug" in await _cli("logs", *args, "--run", "previous")
    stopped = json.loads(await _cli("stop", *args, "--force"))
    assert stopped["status"] == "stopped"
    assert "Daemon stopped." in await _cli("daemon", "stop")
    assert not await runner.client.is_running()


async def test_open_log_passes_active_path_to_zed(
    runner: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    start = await runner.client.start_service(runner.workspace, runner.service_id)

    async def fake_open(self: DaemonClient, target_path: str, line: int | None = None) -> dict:
        return {"path": target_path, "line": line}

    monkeypatch.setattr(DaemonClient, "open_in_zed", fake_open)
    status = await asyncio.to_thread(
        main_cli,
        ["open-log", runner.service_id, "--workspace", str(runner.workspace)],
    )
    opened = json.loads(capsys.readouterr().out)
    assert status == 0 and Path(opened["path"]).stem == start["run_id"]


def test_main_mcp_passes_transport_options(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    instance = Mock()
    factory = Mock(return_value=instance)
    monkeypatch.setattr(server, "create_mcp_server", factory)
    roots = [tmp_path / "one", tmp_path / "two", tmp_path / "three"]
    assert (
        main_mcp(
            [
                "--transport",
                "streamable-http",
                "--host",
                "127.0.0.1",
                "--port",
                "9001",
                "--allowed-roots",
                f"{roots[0]},{roots[1]}",
                "--allowed-roots",
                str(roots[2]),
                "--read-only",
                "--strict-allowlist",
                "--state-dir",
                str(tmp_path),
            ]
        )
        == 0
    )
    factory.assert_called_once_with(
        state_dir=tmp_path,
        allowed_roots=roots,
        read_only=True,
        strict_allowlist=True,
    )
    instance.run.assert_called_once_with(transport="streamable-http", host="127.0.0.1", port=9001)
    instance.run.reset_mock()
    assert main_mcp(["--transport", "stdio"]) == 0
    instance.run.assert_called_once_with(transport="stdio")
