import asyncio
import json
import os
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from zed_runner_mcp import cli, client, server
from zed_runner_mcp.cli import main_cli, main_mcp
from zed_runner_mcp.client import DaemonClient
from zed_runner_mcp.models import WebUiTicket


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
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if os.name == "nt" and pythonw.is_file():
        assert configured["command"] == str(pythonw)
        assert configured["args"] == ["-m", "zed_runner_mcp"]
    else:
        assert Path(configured["command"]).stem == "zed-runner-mcp" and configured["args"] == []
    local = tmp_path / "path with spaces" / "runner executable.exe"
    assert main_cli(["snippet", "--client", client, "--executable", str(local)]) == 0
    override = parse()
    assert override["command"] == str(local.resolve()) and override["args"] == []


@pytest.mark.parametrize(
    ("platform", "has_pythonw"), [("nt", True), ("nt", False), ("posix", True)]
)
def test_local_snippet_prefers_pythonw_on_windows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    platform: str,
    has_pythonw: bool,
) -> None:
    executable = tmp_path / "python.exe"
    pythonw = tmp_path / "pythonw.exe"
    launcher = tmp_path / ("zed-runner-mcp.exe" if platform == "nt" else "zed-runner-mcp")
    launcher.touch()
    if has_pythonw:
        pythonw.touch()
    monkeypatch.setattr(cli, "os", SimpleNamespace(name=platform))
    monkeypatch.setattr(cli.sys, "executable", str(executable))

    assert main_cli(["snippet", "--local"]) == 0
    snippet = json.loads(capsys.readouterr().out)["mcpServers"]["zed-runner-mcp"]
    if platform == "nt" and has_pythonw:
        assert snippet == {"command": str(pythonw), "args": ["-m", "zed_runner_mcp"]}
    else:
        assert snippet == {"command": str(launcher), "args": []}


@pytest.mark.parametrize("denied", [False, True])
def test_windows_daemon_spawn_breakaway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, denied: bool
) -> None:
    process = Mock()
    popen = Mock(return_value=process, side_effect=[PermissionError, process] if denied else None)
    startup = SimpleNamespace(dwFlags=0, wShowWindow=1)
    subprocess = SimpleNamespace(
        CREATE_NO_WINDOW=1,
        CREATE_NEW_PROCESS_GROUP=2,
        CREATE_BREAKAWAY_FROM_JOB=4,
        STARTF_USESHOWWINDOW=8,
        SW_HIDE=0,
        DEVNULL=-3,
        STARTUPINFO=lambda: startup,
        Popen=popen,
    )
    monkeypatch.setattr(client, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(client, "subprocess", subprocess)
    monkeypatch.setattr(client, "Thread", Mock())
    assert client._spawn_daemon(tmp_path) is process
    assert startup.dwFlags == 8 and startup.wShowWindow == 0
    assert [call.kwargs["creationflags"] for call in popen.call_args_list] == (
        [7, 3] if denied else [7]
    )
    assert all(call.kwargs["startupinfo"] is startup for call in popen.call_args_list)


async def test_cli_init_dry_run_and_write(tmp_path: Path) -> None:
    (tmp_path / "main.py").write_text("print('hello')\n", encoding="utf-8")
    args = ("init", "--workspace", str(tmp_path))
    plan = json.loads(await _cli(*args, "--dry-run"))
    assert plan["dry_run"] and plan["files"][".zed/tasks.json"]["status"] == "created"
    assert ".zed/logs/" in plan["gitignore_note"]
    assert not (tmp_path / ".zed").exists()
    written = json.loads(await _cli(*args))
    assert written["files"][".zed/runner.toml"]["status"] == "created"
    tasks = tmp_path / ".zed" / "tasks.json"
    assert tasks.read_text(encoding="utf-8") == plan["files"][".zed/tasks.json"]["content"]
    repeated = json.loads(await _cli(*args, "--force"))
    assert repeated["files"][".zed/tasks.json"]["status"] == "overwritten"


async def test_cli_watch_once_for_live_and_stopped_service(runner: Any) -> None:
    client = runner.client
    args = ("watch", "--workspace", str(runner.workspace), "--once", "--tail", "1")
    blank = await _cli(*args)
    assert "stopped" in blank and "No logs yet." in blank

    await client.start_service(runner.workspace, runner.service_id, caller="cli")
    snapshot = await _cli(*args)
    header = snapshot.splitlines()[0]
    assert header.split() == ["SERVICE", "STATUS", "MODE", "PID", "PORTS", "CALLER", "ERROR"]
    assert runner.service_id in snapshot and "ready" in snapshot and "cli" in snapshot
    assert snapshot.splitlines()[-1] == "READY run"
    assert "\x1b" not in snapshot

    await client.stop_service(runner.workspace, runner.service_id, force=True)
    stopped = await _cli(*args, "--service", runner.service_id)
    assert "stopped" in stopped and stopped.splitlines()[-1] == "READY run"


def test_cli_watch_refreshes_on_a_tty_and_exits_on_interrupt(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    from zed_runner_mcp.models import LogReadResult, ServiceRuntimeState, ServiceSpec, ServiceStatus

    spec = ServiceSpec(id="api", label="API", command="python")
    state = ServiceRuntimeState(spec=spec, status=ServiceStatus.READY)
    log_v1 = LogReadResult(
        run_id="r1",
        log_path="r1.log",
        lines=["line 1", "中文日志超出屏幕宽度的测试行" * 4],
        text="",
        next_cursor=1,
        total_lines=2,
        truncated=False,
        mode="raw",
    )
    log_v2 = LogReadResult(
        run_id="r1",
        log_path="r1.log",
        lines=["line 1", "line 2", "line 3", "line 4", "line 5"],
        text="",
        next_cursor=2,
        total_lines=5,
        truncated=False,
        mode="raw",
    )
    monkeypatch.setattr(cli.DaemonClient, "get_service_status", AsyncMock(return_value=[state]))
    monkeypatch.setattr(
        cli.DaemonClient,
        "read_service_logs",
        AsyncMock(side_effect=[log_v1, log_v1, log_v2]),
    )
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(cli.shutil, "get_terminal_size", lambda **_kw: os.terminal_size((40, 7)))
    sleep = AsyncMock(side_effect=[None, None, KeyboardInterrupt])
    monkeypatch.setattr(cli.asyncio, "sleep", sleep)

    assert main_cli(["watch", "--interval", "0.25", "--tail", "100"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("\x1b[?1049h\x1b[?25l")
    assert out.endswith("\x1b[?25h\x1b[?1049l")
    # 3 ticks, but tick 2 was identical to tick 1, so only 2 frames were drawn.
    assert out.count("\x1b[H") == 2
    assert "..." in out
    # Terminal height is 7 rows; header takes 4 rows, so at most 3 log rows were drawn.
    last_frame = out.split("\x1b[H")[-1]
    assert last_frame.count("\n") <= 6
    assert [call.args for call in sleep.await_args_list] == [(0.25,), (0.25,), (0.25,)]


@pytest.mark.parametrize(
    ("tty", "once", "budgets"),
    [(True, False, [24, 5]), (True, True, [20]), (False, False, [20, 20])],
)
def test_cli_watch_automatically_sizes_tail(
    monkeypatch: pytest.MonkeyPatch, tty: bool, once: bool, budgets: list[int]
) -> None:
    from zed_runner_mcp.models import ServiceRuntimeState, ServiceSpec

    state = ServiceRuntimeState(spec=ServiceSpec(id="api", label="API", command="python"))
    read_logs = AsyncMock(return_value=SimpleNamespace(lines=["a log line"]))
    monkeypatch.setattr(cli.DaemonClient, "get_service_status", AsyncMock(return_value=[state]))
    monkeypatch.setattr(cli.DaemonClient, "read_service_logs", read_logs)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: tty)
    size = Mock(side_effect=[os.terminal_size((120, 30)), os.terminal_size((120, 8))])
    monkeypatch.setattr(cli, "shutil", SimpleNamespace(get_terminal_size=size))
    monkeypatch.setattr(cli.asyncio, "sleep", AsyncMock(side_effect=[None, KeyboardInterrupt]))

    assert main_cli(["watch", *(["--once"] if once else [])]) == 0
    assert [call.kwargs["tail_lines"] for call in read_logs.await_args_list] == budgets
    assert size.call_count == (len(budgets) if tty and not once else 0)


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
    state_dir = str(runner.state_dir)
    first, second = await asyncio.gather(
        _cli("daemon", "start", "--state-dir", state_dir),
        _cli("--state-dir", state_dir, "daemon", "start"),
    )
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


@pytest.mark.parametrize(
    ("mode", "expected_scope", "opens"),
    [("explicit", "focused", True), ("ancestor", "focused", False), ("fresh", "all", True),
     ("all", "all", False)],
)
def test_cli_ui_ticket_options_and_browser(
    mode: str, expected_scope: str, opens: bool, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture,
) -> None:
    project = tmp_path / "project"
    (project / ".zed").mkdir(parents=True)
    subdir = project / "src"
    subdir.mkdir()
    monkeypatch.chdir(subdir if mode in {"all", "ancestor"} else tmp_path)
    options = ["ui"]
    if mode in {"explicit", "all"}:
        options += ["--workspace", str(project)]
    if mode == "all":
        options.append("--all")
    if not opens:
        options.append("--no-open")

    ticket = WebUiTicket(
        ticket="sample", url="http://127.0.0.1:1234/ui/auth?ticket=sample",
        ui_url="http://127.0.0.1:1234/ui", scope=expected_scope,
    )
    create_ticket = AsyncMock(return_value=ticket)
    monkeypatch.setattr(DaemonClient, "create_ui_ticket", create_ticket)
    browser = Mock(return_value=True)
    monkeypatch.setattr(cli.webbrowser, "open", browser)
    assert main_cli(options) == 0
    workspace = {"explicit": project, "ancestor": subdir}.get(mode)
    create_ticket.assert_awaited_once_with(workspace_path=workspace, scope=expected_scope)
    assert json.loads(capsys.readouterr().out) == ticket.model_dump(mode="json")
    if opens:
        browser.assert_called_once_with(ticket.url)
    else:
        browser.assert_not_called()
