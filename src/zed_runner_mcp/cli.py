"""Command-line entry points for the MCP server and shared daemon client."""

import argparse
import asyncio
import ctypes
import json
import math
import os
import re
import shutil
import sys
import unicodedata
import webbrowser
from pathlib import Path
from textwrap import shorten
from typing import Any

from pydantic import TypeAdapter

from . import __version__
from .client import DaemonClient, DaemonError, resolve_state_dir
from .init_project import init_workspace
from .models import PanelScope, ServiceRuntimeState, ServiceStatus
from .zed_bridge import detect_zed_paths

_JSON = TypeAdapter(Any)
_CLIENTS = ("antigravity", "codex", "claude", "zed", "generic")


def main_mcp(argv: list[str] | None = None) -> int:
    """Run the MCP server over stdio or Streamable HTTP."""
    from .server import create_mcp_server

    parser = argparse.ArgumentParser(prog="zed-runner-mcp")
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--allowed-roots", action="append")
    parser.add_argument("--read-only", action="store_true")
    parser.add_argument("--strict-allowlist", action="store_true")
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--version", action="version", version=__version__)
    options = parser.parse_args(argv)
    if not 0 <= options.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    roots = None
    if options.allowed_roots is not None:
        roots = [
            Path(item.strip())
            for group in options.allowed_roots
            for item in re.split(rf"[,{re.escape(os.pathsep)}]", group)
            if item.strip()
        ]
    mcp = create_mcp_server(
        state_dir=options.state_dir,
        allowed_roots=roots,
        read_only=options.read_only,
        strict_allowlist=options.strict_allowlist,
    )
    try:
        if options.transport == "stdio":
            mcp.run(transport="stdio")
        else:
            mcp.run(transport="streamable-http", host=options.host, port=options.port)
    except KeyboardInterrupt:
        return 130
    return 0


def _cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="zed-runner")
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    daemon = commands.add_parser("daemon", help="Manage the shared daemon")
    daemon.add_argument("action", choices=("start", "stop", "status"))
    daemon.add_argument("--state-dir", type=Path, default=argparse.SUPPRESS)
    doctor = commands.add_parser("doctor", help="Check local paths and daemon health")
    doctor.add_argument("--strict", action="store_true")
    snippet = commands.add_parser("snippet", help="Print an MCP configuration snippet")
    snippet.add_argument("--client", choices=_CLIENTS, default="generic")
    local = snippet.add_mutually_exclusive_group()
    local.add_argument("--local", action="store_true", help="Use the installed executable")
    local.add_argument("--executable", type=Path, help="Use the specified MCP executable path")

    init = commands.add_parser("init", help="Scaffold workspace tasks and runner configuration")
    init.add_argument("--workspace", type=Path, default=Path.cwd())
    init.add_argument("--force", action="store_true")
    init.add_argument("--dry-run", action="store_true")

    ui = commands.add_parser("ui", help="Open the local dashboard")
    ui.add_argument("--workspace", type=Path)
    ui.add_argument("--all", action="store_true")
    ui.add_argument("--no-open", action="store_true")

    watch = commands.add_parser("watch", help="Display workspace services and recent logs")
    watch.add_argument("--workspace", type=Path, default=Path.cwd())
    watch.add_argument("--service", metavar="ID")
    watch.add_argument("--interval", type=float, default=1.0, metavar="SEC")
    watch.add_argument("--tail", type=int, default=None, metavar="N")
    watch.add_argument("--once", action="store_true")

    for command in ("status", "start", "stop", "restart", "logs", "open-log"):
        service = commands.add_parser(command)
        service.add_argument("--workspace", type=Path, default=Path.cwd())
        service.add_argument("service_id", nargs="?" if command == "status" else None)
        if command in {"start", "restart"}:
            service.add_argument("--mode", choices=("run", "debug"), default=None)
            service.add_argument("--wait", type=float, default=20.0, metavar="SEC")
        if command == "stop":
            service.add_argument("--force", action="store_true")
        if command == "logs":
            service.add_argument("-f", "--follow", action="store_true")
            service.add_argument("--errors", action="store_true")
            service.add_argument("--tail", type=int, default=100, metavar="N")
            service.add_argument("--run", default="current")
    return parser


def _print_json(data: Any) -> None:
    print(json.dumps(_JSON.dump_python(data, mode="json"), ensure_ascii=True, indent=2))


def _snippet(client: str, *, local: bool, executable: Path | None) -> None:
    command, args = "uvx", ["zed-runner-mcp"]
    if executable is not None:
        command, args = str(executable.expanduser().resolve()), []
    elif local:
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        if os.name == "nt" and pythonw.is_file():
            command, args = str(pythonw), ["-m", "zed_runner_mcp"]
        else:
            name = "zed-runner-mcp.exe" if os.name == "nt" else "zed-runner-mcp"
            installed = pythonw.with_name(name)
            command = str(installed) if installed.is_file() else (shutil.which(name) or name)
            args = []
    if client == "codex":
        print("[mcp_servers.zed-runner-mcp]")
        print(f"command = {json.dumps(command, ensure_ascii=False)}")
        print(f"args = {json.dumps(args, ensure_ascii=False)}")
        return
    key = "context_servers" if client == "zed" else "mcpServers"
    config = {"command": command, "args": args}
    if client == "claude":
        config["type"] = "stdio"
    _print_json({key: {"zed-runner-mcp": config}})


async def _doctor(state_dir: Path, *, strict: bool) -> int:
    client = DaemonClient(state_dir)
    print(f"Python {sys.version.split()[0]}")
    parent = next((item for item in (state_dir, *state_dir.parents) if item.exists()), None)
    usable = sys.version_info >= (3, 11) and parent is not None and parent.is_dir()
    usable = usable and os.access(parent, os.W_OK)
    print(f"Runner state directory  {state_dir} ({'available' if usable else 'unavailable'})")

    paths = detect_zed_paths()
    settings = paths["config_dir"] / "settings.json"
    databases = [
        paths["data_dir"] / "db" / f"0-{channel}" / "db.sqlite"
        for channel in ("stable", "preview", "nightly")
    ]
    found = [str(path) for path in databases if path.is_file()]
    log = paths["log_file"]
    cli = paths["cli_path"]
    print(f"Zed settings  {settings} ({'found' if settings.is_file() else 'missing'})")
    print(f"Zed workspace database  {', '.join(found) if found else 'missing'}")
    print(f"Zed log  {log} ({'found' if log.is_file() else 'missing'})")
    print(f"Zed CLI  {cli if cli is not None and cli.is_file() else 'missing'}")
    status = await client.get_daemon_status()
    if status is None:
        print("Daemon  stopped")
    else:
        print(f"Daemon  {status.host}:{status.port} (PID {status.pid})")
    zed_ok = (
        settings.is_file() and bool(found) and log.is_file() and cli is not None and cli.is_file()
    )
    return 0 if usable and (zed_ok or not strict) else 1


async def _daemon_command(client: DaemonClient, action: str) -> int:
    if action == "stop":
        stopped = await client.shutdown_daemon()
        print("Daemon stopped." if stopped else "Daemon is already stopped.")
        return 0
    status = await (client.ensure_running() if action == "start" else client.get_daemon_status())
    if status is None:
        print("Daemon is stopped.")
        return 1
    _print_json(status)
    return 0


async def _show_logs(client: DaemonClient, options: argparse.Namespace) -> int:
    mode = "errors" if options.errors else "raw"
    result = await client.read_service_logs(
        options.workspace,
        options.service_id,
        run_id=options.run,
        tail_lines=options.tail,
        mode=mode,
    )
    if result.lines:
        print(result.text, flush=True)
    while options.follow:
        await asyncio.sleep(0.25)
        update = await client.read_service_logs(
            options.workspace,
            options.service_id,
            run_id=options.run,
            cursor=result.next_cursor,
            mode=mode,
        )
        if update.run_id != result.run_id:
            update = await client.read_service_logs(
                options.workspace,
                options.service_id,
                run_id=update.run_id,
                mode=mode,
            )
        if update.lines:
            print(update.text, flush=True)
        result = update
    return 0


def _status_row(state: ServiceRuntimeState) -> tuple[str, ...]:
    run = state.current_run or state.last_run
    ports = set(state.spec.ports)
    if state.spec.ready_check and state.spec.ready_check.tcp_port is not None:
        ports.add(state.spec.ready_check.tcp_port)
    if run and run.mode == "debug" and state.spec.debug and state.spec.debug.port is not None:
        ports.add(state.spec.debug.port)
    return (
        state.spec.id,
        state.status.value,
        run.mode if run else "-",
        str(run.pid) if run and run.pid is not None else "-",
        ",".join(map(str, sorted(ports))) or "-",
        shorten(run.caller, width=24, placeholder="...") if run else "-",
        shorten(run.error, width=80, placeholder="...") if run and run.error else "-",
    )


def _enable_windows_vt() -> None:
    """Enable ANSI/VT escape processing on Windows consoles when available."""
    if os.name != "nt":
        return
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        if not handle or handle == -1:
            return
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except OSError:
        pass


def _char_width(char: str) -> int:
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1


def _clip_line(text: str, max_cols: int) -> str:
    """Clip a single line to at most ``max_cols`` terminal display columns."""
    clean = text.replace("\t", "    ").replace("\r", "")
    if max_cols <= 0:
        return ""
    total = sum(_char_width(ch) for ch in clean)
    if total <= max_cols:
        return clean
    target = max_cols - 3 if max_cols >= 4 else max_cols
    width = 0
    out: list[str] = []
    for ch in clean:
        w = _char_width(ch)
        if width + w > target:
            break
        out.append(ch)
        width += w
    return "".join(out) + ("..." if max_cols >= 4 else "")


async def _watch(client: DaemonClient, options: argparse.Namespace) -> int:
    interactive = not options.once and sys.stdout.isatty()
    previous: tuple[int, int, tuple[str, ...]] | None = None
    if interactive:
        _enable_windows_vt()
        sys.stdout.write("\x1b[?1049h\x1b[?25l")
        sys.stdout.flush()
    try:
        while True:
            states = await client.get_service_status(options.workspace)
            assert isinstance(states, list)
            if options.service is not None:
                watched = next(
                    (state for state in states if state.spec.id == options.service), None
                )
                if watched is None:
                    raise ValueError(f"Unknown service {options.service!r}")
            else:
                first = states[0] if states else None
                watched = next((state for state in states if state.current_run), first)

            rows_data = [
                ("SERVICE", "STATUS", "MODE", "PID", "PORTS", "CALLER", "ERROR"),
                *(_status_row(state) for state in states),
            ]
            widths = [max(map(len, column)) for column in zip(*rows_data, strict=True)]
            header_lines = [
                "  ".join(
                    cell.ljust(width) for cell, width in zip(row, widths, strict=True)
                ).rstrip()
                for row in rows_data
            ]
            if watched is None:
                header_lines.extend(["", "No services configured."])
            else:
                header_lines.extend(["", f"Recent logs for {watched.spec.id}"])

            cols, term_rows = (
                shutil.get_terminal_size(fallback=(120, 30)) if interactive else (0, 0)
            )
            log_budget = options.tail
            if log_budget is None:
                log_budget = max(5, term_rows - len(header_lines) - 2) if interactive else 20
            elif interactive:
                log_budget = min(log_budget, max(0, term_rows - len(header_lines)))

            log_lines: list[str] = []
            if watched is not None and (log_budget > 0 or not interactive):
                try:
                    logs = await client.read_service_logs(
                        options.workspace, watched.spec.id, tail_lines=log_budget
                    )
                except DaemonError as error:
                    if error.status_code != 404:
                        raise
                    log_lines = ["No logs yet."]
                else:
                    log_lines = logs.lines or ["No recent logs."]

            lines = [*header_lines, *log_lines]
            if interactive:
                max_cols = max(1, cols - 1)
                rendered = tuple(_clip_line(line, max_cols) for line in lines[:term_rows])
                state_key = (cols, term_rows, rendered)
                if state_key != previous:
                    body = "\n".join(f"{line}\x1b[K" for line in rendered)
                    sys.stdout.write(f"\x1b[H{body}\x1b[J")
                    sys.stdout.flush()
                    previous = state_key
            else:
                rendered = tuple(lines)
                state_key = (0, 0, rendered)
                if options.once or state_key != previous:
                    print("\n".join(rendered), flush=True)
                    previous = state_key

            if options.once:
                return 0
            await asyncio.sleep(options.interval)
    finally:
        if interactive:
            sys.stdout.write("\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()


async def _open_ui(client: DaemonClient, options: argparse.Namespace) -> int:
    workspace = options.workspace if not options.all else None
    if not options.all and workspace is None:
        cwd = Path.cwd()
        if any((path / ".zed").is_dir() for path in (cwd, *cwd.parents)):
            workspace = cwd
    scope: PanelScope = "focused" if workspace is not None else "all"
    ticket = await client.create_ui_ticket(workspace_path=workspace, scope=scope)
    _print_json(ticket)
    if not options.no_open:
        await asyncio.to_thread(webbrowser.open, ticket.url)
    return 0


async def _run_cli(options: argparse.Namespace, state_dir: Path) -> int:
    client = DaemonClient(state_dir)
    command = options.command
    if command == "doctor":
        return await _doctor(state_dir, strict=options.strict)
    if command == "daemon":
        return await _daemon_command(client, options.action)
    if command == "ui":
        return await _open_ui(client, options)
    if command == "status":
        _print_json(await client.get_service_status(options.workspace, options.service_id))
        return 0
    if command == "logs":
        return await _show_logs(client, options)
    if command == "watch":
        return await _watch(client, options)
    if command == "open-log":
        log = await client.read_service_logs(options.workspace, options.service_id, tail_lines=0)
        _print_json(await client.open_in_zed(log.log_path))
        return 0

    if command == "stop":
        result = await client.stop_service(
            options.workspace,
            options.service_id,
            force=options.force,
            caller="cli",
        )
    elif command == "start":
        result = await client.start_service(
            options.workspace,
            options.service_id,
            mode=options.mode or "run",
            wait_timeout_sec=options.wait,
            caller="cli",
        )
    else:
        result = await client.restart_service(
            options.workspace,
            options.service_id,
            mode=options.mode,
            wait_timeout_sec=options.wait,
            caller="cli",
        )
    _print_json(result)
    if result["status"] == ServiceStatus.FAILED:
        operation = await client.get_operation(result["operation_id"])
        if operation.message:
            print(operation.message, file=sys.stderr)
        return 1
    return 0


def main_cli(argv: list[str] | None = None) -> int:
    """Run the human-facing runner command-line client."""
    parser = _cli_parser()
    options = parser.parse_args(argv)
    if options.command == "watch":
        if not math.isfinite(options.interval) or options.interval <= 0:
            parser.error("--interval must be a positive finite number")
        if options.tail is not None and options.tail < 0:
            parser.error("--tail must be nonnegative")
    if options.command == "snippet":
        _snippet(options.client, local=options.local, executable=options.executable)
        return 0
    try:
        if options.command == "init":
            plan = init_workspace(options.workspace, force=options.force, dry_run=options.dry_run)
            _print_json(plan)
            return 0
        return asyncio.run(_run_cli(options, resolve_state_dir(options.state_dir)))
    except (DaemonError, OSError, ValueError) as error:
        print(f"zed-runner: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0 if options.command == "watch" else 130


if __name__ == "__main__":
    raise SystemExit(main_cli())
