"""Command-line entry points for the MCP server and shared daemon client."""

import argparse
import asyncio
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from . import __version__
from .client import DaemonClient, DaemonError, resolve_state_dir
from .models import ServiceStatus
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
    doctor = commands.add_parser("doctor", help="Check local paths and daemon health")
    doctor.add_argument("--strict", action="store_true")
    snippet = commands.add_parser("snippet", help="Print an MCP configuration snippet")
    snippet.add_argument("--client", choices=_CLIENTS, default="generic")
    local = snippet.add_mutually_exclusive_group()
    local.add_argument("--local", action="store_true", help="Use the installed executable")
    local.add_argument("--executable", type=Path, help="Use the specified MCP executable path")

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
        name = "zed-runner-mcp.exe" if os.name == "nt" else "zed-runner-mcp"
        installed = Path(sys.executable).with_name(name)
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


async def _run_cli(options: argparse.Namespace, state_dir: Path) -> int:
    client = DaemonClient(state_dir)
    command = options.command
    if command == "doctor":
        return await _doctor(state_dir, strict=options.strict)
    if command == "daemon":
        return await _daemon_command(client, options.action)
    if command == "status":
        _print_json(await client.get_service_status(options.workspace, options.service_id))
        return 0
    if command == "logs":
        return await _show_logs(client, options)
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
    options = _cli_parser().parse_args(argv)
    if options.command == "snippet":
        _snippet(options.client, local=options.local, executable=options.executable)
        return 0
    try:
        return asyncio.run(_run_cli(options, resolve_state_dir(options.state_dir)))
    except (DaemonError, OSError, ValueError) as error:
        print(f"zed-runner: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main_cli())
