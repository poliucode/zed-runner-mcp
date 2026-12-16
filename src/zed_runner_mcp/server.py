"""MCP tools backed by the shared runner daemon."""

import asyncio
import os
import webbrowser
from collections.abc import Awaitable
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal, TypeVar
from urllib.parse import urlsplit
from urllib.request import url2pathname
from weakref import WeakKeyDictionary

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.types import (
    CallToolResult,
    ClientCapabilities,
    ListRootsRequest,
    ListRootsResult,
    RootsCapability,
    TextContent,
)

from . import __version__
from ._panel_assets import load_panel_html, validate_panel_url
from .client import DaemonClient, DaemonError
from .config import validate_workspace_path
from .models import PanelScope, PanelSnapshot, RunMode, ServiceRuntimeState

_T = TypeVar("_T")
_PANEL_URI = "ui://zed-runner/panel.html"
_APP_ONLY = {"ui": {"visibility": ["app"]}}


def _root_directory(uri: str) -> str | None:
    parsed = urlsplit(uri)
    if parsed.scheme != "file" or parsed.query or parsed.fragment:
        return None
    path = parsed.path
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        if os.name != "nt":
            return None
        path = f"//{parsed.netloc}{path}"
    directory = url2pathname(path)
    return directory if Path(directory).is_absolute() else None


def _session(ctx: Context | None) -> Any:
    if ctx is not None:
        with suppress(ValueError):
            return ctx.session
    return None


def _session_key(session: Any) -> Any:
    # The SDK can wrap the same connection in a new ServerSession for each request.
    return getattr(session, "_connection", session)


def _panel_result(data: dict[str, Any], text: str) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=text)], structured_content=data
    )


async def _invoke(operation: Awaitable[_T]) -> _T:
    try:
        return await operation
    except (DaemonError, OSError) as error:
        raise ToolError(str(error)) from error


def create_mcp_server(
    *,
    state_dir: Path | None = None,
    allowed_roots: list[Path] | None = None,
    read_only: bool = False,
    strict_allowlist: bool = False,
) -> MCPServer:
    """Register daemon-backed MCP tools with optional workspace and mutation limits."""
    mcp = MCPServer(
        "zed-runner-mcp",
        version=__version__,
        instructions=(
            "Inspect Zed workspaces and configured services. Start or stop services where allowed, "
            "read output with incremental cursors, and inspect Zed diagnostics. A STARTING service "
            "returns an operation ID that you can poll."
        ),
    )
    client = DaemonClient(state_dir)
    roots = (
        [root.expanduser().resolve() for root in allowed_roots]
        if allowed_roots is not None
        else None
    )

    session_workspaces: WeakKeyDictionary[Any, Path] = WeakKeyDictionary()
    _last_workspace: Path | None = None

    def workspace(path: str | Path) -> Path:
        try:
            return validate_workspace_path(path, roots)
        except (OSError, ValueError) as error:
            raise ToolError(str(error)) from error

    def remember_workspace(path: str, ctx: Context | None) -> Path:
        nonlocal _last_workspace
        target = workspace(path)
        _last_workspace = target
        if (session := _session(ctx)) is not None:
            session_workspaces[_session_key(session)] = target
        return target

    def visible(paths: list[str]) -> bool:
        if roots is None:
            return True
        try:
            for path in paths:
                workspace(path)
        except ToolError:
            return False
        return bool(paths)

    def require_mutation(tool: str) -> None:
        if read_only:
            raise ToolError(f"{tool} is disabled in read-only mode")

    async def _resolve_context_paths(
        workspace_path: str | None, ctx: Context | None
    ) -> list[Path]:
        if workspace_path is not None:
            return [workspace(workspace_path)]

        session = _session(ctx)
        if session is not None:
            result = None
            with suppress(Exception):
                if session.check_client_capability(ClientCapabilities(roots=RootsCapability())):
                    # Keep roots support for clients that still advertise the capability.
                    result = await asyncio.wait_for(
                        session.send_request(ListRootsRequest(), ListRootsResult), timeout=1.5
                    )
            if result is not None:
                context_paths = {}
                for root in result.roots:
                    with suppress(ToolError, OSError, ValueError, RuntimeError):
                        path = _root_directory(str(root.uri))
                        if path is not None and visible([path]):
                            context_paths[workspace(path)] = None
                if context_paths:
                    return list(context_paths)

        sticky = session_workspaces.get(_session_key(session)) if session is not None else None
        for path in (sticky, _last_workspace):
            if path is not None and path.is_dir() and visible([str(path)]):
                return [path]

        with suppress(OSError, ValueError, RuntimeError):
            cwd = Path.cwd().resolve()
            package = Path(__file__).resolve().parent
            if (
                cwd != cwd.parent
                and cwd != Path.home().resolve()
                and (not cwd.is_relative_to(package) or (cwd / ".zed").is_dir())
                and visible([str(cwd)])
            ):
                return [cwd]
        return []

    async def _build_panel_snapshot(
        workspace_path: str | None = None,
        include_zed: bool = True,
        scope: PanelScope = "focused",
        ctx: Context | None = None,
    ) -> PanelSnapshot:
        context_paths = await _resolve_context_paths(workspace_path, ctx)
        snapshot = await _invoke(
            client.get_panel_snapshot(
                workspace_path=context_paths[0] if workspace_path is not None else None,
                context_paths=context_paths,
                scope=scope,
                include_zed=include_zed,
                strict_allowlist=strict_allowlist,
            )
        )
        snapshot = snapshot.model_copy(update={
            "read_only": read_only,
            "context_workspaces": [
                path for path in snapshot.context_workspaces if visible([path])
            ],
        })
        return snapshot.with_workspaces(
            [ws for ws in snapshot.workspaces if visible([ws.workspace_path])],
            [ws for ws in snapshot.workspace_index if visible([ws.workspace_path])],
        )

    @mcp.resource(
        _PANEL_URI,
        name="Zed Runner Panel",
        description="Interactive service status, port, URL, and log dashboard for Zed workspaces.",
        mime_type="text/html;profile=mcp-app",
        meta={"ui": {"prefersBorder": False}},
    )
    def runner_panel_resource() -> str:
        try:
            return load_panel_html()
        except RuntimeError as error:
            raise ResourceError(str(error)) from error

    @mcp.tool(
        title="Zed Runner",
        meta={
            "ui": {"resourceUri": _PANEL_URI},
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "aux_pane", "title": "Zed Runner", "hideFloatingComposer": True},
                    {"type": "global", "title": "Zed Runner"},
                ],
            },
        },
    )
    async def open_runner_panel(
        workspace_path: str | None = None,
        scope: PanelScope = "focused",
        open_browser: bool = False,
        ctx: Context | None = None,
    ) -> CallToolResult:
        """Open the interactive workspace and service dashboard."""
        if workspace_path is not None:
            remember_workspace(workspace_path, ctx)
        snapshot = await _build_panel_snapshot(workspace_path, scope=scope, ctx=ctx)
        summary = snapshot.summary
        text = (
            f"Zed Runner: {summary.total} services across {summary.workspaces_total} "
            f"workspaces ({summary.ready} ready, {summary.running} running)."
        )
        with suppress(DaemonError, OSError):
            ticket = await client.create_ui_ticket(
                workspace_path=snapshot.focused_workspace or (
                    workspace(workspace_path) if workspace_path is not None else None
                ),
                scope=snapshot.scope,
                read_only=read_only,
                strict_allowlist=strict_allowlist,
                allowed_roots=roots,
            )
            text += f"\nLocal Web dashboard (one-time link, {ticket.expires_in_sec}s): {ticket.url}"
            if open_browser:
                await asyncio.to_thread(webbrowser.open, ticket.url, 2)
        return _panel_result(snapshot.model_dump(mode="json"), text)

    @mcp.tool(meta=_APP_ONLY)
    async def app_panel_snapshot(
        workspace_path: str | None = None,
        include_zed: bool = True,
        scope: PanelScope = "focused",
        ctx: Context | None = None,
    ) -> CallToolResult:
        """Refresh the workspace and service dashboard."""
        snapshot = await _build_panel_snapshot(workspace_path, include_zed, scope, ctx)
        return _panel_result(snapshot.model_dump(mode="json"), "Zed Runner dashboard refreshed.")

    @mcp.tool(meta=_APP_ONLY)
    async def app_service_action(
        workspace_path: str,
        service_id: str,
        action: Literal["start", "debug", "restart", "stop"],
        force: bool = False,
    ) -> CallToolResult:
        """Start, debug, restart, or stop a service from the dashboard."""
        require_mutation("app_service_action")
        target = workspace(workspace_path)
        options = {
            "caller": "antigravity-panel",
            "strict_allowlist": strict_allowlist,
            "agent_control": True,
        }
        if action == "stop":
            result = await _invoke(client.stop_service(target, service_id, force=force, **options))
        elif action == "restart":
            result = await _invoke(
                client.restart_service(target, service_id, wait_timeout_sec=2.0, **options)
            )
        else:
            mode: RunMode = "debug" if action == "debug" else "run"
            launch = client.start_service
            if mode == "debug":
                state = await _invoke(
                    client.get_service_status(target, service_id, strict_allowlist=strict_allowlist)
                )
                if isinstance(state, ServiceRuntimeState) and state.current_run is not None:
                    launch = client.restart_service
            result = await _invoke(
                launch(target, service_id, mode=mode, wait_timeout_sec=2.0, **options)
            )
        return _panel_result(dict(result), f"{service_id}: {result['status'].value}.")

    @mcp.tool(meta=_APP_ONLY)
    async def app_read_logs(
        workspace_path: str,
        service_id: str,
        run_id: str = "current",
        cursor: int | None = None,
        tail_lines: int = 120,
        mode: Literal["raw", "errors"] = "raw",
    ) -> CallToolResult:
        """Read a redacted log tail or the next page of a service log."""
        logs = await _invoke(
            client.read_service_logs(
                workspace(workspace_path),
                service_id,
                run_id=run_id,
                cursor=cursor,
                tail_lines=tail_lines,
                mode=mode,
            )
        )
        return _panel_result(logs.model_dump(mode="json"), f"Read {len(logs.lines)} log lines.")

    @mcp.tool(meta=_APP_ONLY)
    async def app_open_in_zed(target_path: str, line: int | None = None) -> CallToolResult:
        """Open a dashboard workspace or file in Zed."""
        result = await open_in_zed(target_path, line)
        return _panel_result(result, "Opened in Zed.")

    @mcp.tool(meta=_APP_ONLY)
    async def app_open_url(url: str) -> CallToolResult:
        """Open an HTTP or HTTPS service endpoint in the default browser."""
        try:
            validate_panel_url(url)
        except ValueError as error:
            raise ToolError(str(error)) from error
        if not await _invoke(asyncio.to_thread(webbrowser.open, url, 2)):
            raise ToolError("The default browser could not open the service URL.")
        return _panel_result({"url": url, "opened": True}, "Opened in the default browser.")

    @mcp.tool()
    async def discover_workspaces(
        include_zed: bool = True, limit: int = 30
    ) -> list[dict[str, Any]]:
        """Discover active runner workspaces and recent Zed workspaces."""
        candidates = await _invoke(client.discover_workspaces(include_zed=include_zed, limit=limit))
        return [item.model_dump(mode="json") for item in candidates if visible(item.paths)]

    @mcp.tool()
    async def list_services(
        workspace_path: str, ctx: Context | None = None
    ) -> list[dict[str, Any]]:
        """List configured services and their agent-control permissions."""
        services = await _invoke(
            client.list_services(
                remember_workspace(workspace_path, ctx), strict_allowlist=strict_allowlist
            )
        )
        return [service.model_dump(mode="json") for service in services]

    @mcp.tool()
    async def get_service_status(
        workspace_path: str,
        service_id: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any] | list[dict[str, Any]]:
        """Read the runtime status of one or all services in the workspace."""
        state = await _invoke(
            client.get_service_status(
                remember_workspace(workspace_path, ctx),
                service_id,
                strict_allowlist=strict_allowlist,
            )
        )
        if isinstance(state, list):
            return [item.model_dump(mode="json") for item in state]
        return state.model_dump(mode="json")

    @mcp.tool()
    async def start_service(
        workspace_path: str,
        service_id: str,
        mode: RunMode = "run",
        wait_timeout_sec: float = 20.0,
        idempotency_key: str | None = None,
        caller: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Start a configured service and wait briefly for readiness."""
        require_mutation("start_service")
        result = await _invoke(
            client.start_service(
                remember_workspace(workspace_path, ctx),
                service_id,
                mode=mode,
                wait_timeout_sec=wait_timeout_sec,
                idempotency_key=idempotency_key,
                caller=caller or "agent",
                strict_allowlist=strict_allowlist,
                agent_control=True,
            )
        )
        return dict(result)

    @mcp.tool()
    async def stop_service(
        workspace_path: str,
        service_id: str,
        force: bool = False,
        caller: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Stop a supervised service and its descendants."""
        require_mutation("stop_service")
        result = await _invoke(
            client.stop_service(
                remember_workspace(workspace_path, ctx),
                service_id,
                force=force,
                caller=caller or "agent",
                strict_allowlist=strict_allowlist,
                agent_control=True,
            )
        )
        return dict(result)

    @mcp.tool()
    async def restart_service(
        workspace_path: str,
        service_id: str,
        mode: RunMode | None = None,
        wait_timeout_sec: float = 20.0,
        idempotency_key: str | None = None,
        caller: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Stop and start a service, retaining its mode unless overridden."""
        require_mutation("restart_service")
        result = await _invoke(
            client.restart_service(
                remember_workspace(workspace_path, ctx),
                service_id,
                mode=mode,
                wait_timeout_sec=wait_timeout_sec,
                idempotency_key=idempotency_key,
                caller=caller or "agent",
                strict_allowlist=strict_allowlist,
                agent_control=True,
            )
        )
        return dict(result)

    @mcp.tool()
    async def get_operation(operation_id: str) -> dict[str, Any]:
        """Check an operation returned by a lifecycle tool."""
        operation = await _invoke(client.get_operation(operation_id))
        if roots is not None:
            workspace(operation.workspace_path)
        return operation.model_dump(mode="json")

    @mcp.tool()
    async def read_service_logs(
        workspace_path: str,
        service_id: str,
        run_id: str = "current",
        cursor: int | None = None,
        tail_lines: int = 100,
        max_bytes: int = 32768,
        mode: Literal["raw", "errors"] = "raw",
        strip_ansi: bool = True,
        redact: bool = True,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Read a service log tail, incremental page, or error context."""
        result = await _invoke(
            client.read_service_logs(
                remember_workspace(workspace_path, ctx),
                service_id,
                run_id=run_id,
                cursor=cursor,
                tail_lines=tail_lines,
                max_bytes=max_bytes,
                mode=mode,
                strip_ansi=strip_ansi,
                redact=redact,
            )
        )
        return result.model_dump(mode="json")

    @mcp.tool()
    async def search_service_logs(
        workspace_path: str,
        service_id: str,
        query: str,
        run_id: str = "current",
        context_lines: int = 2,
        max_matches: int = 50,
        strip_ansi: bool = True,
        redact: bool = True,
        ctx: Context | None = None,
    ) -> list[dict[str, Any]]:
        """Find regex matches and surrounding lines in a service log."""
        results = await _invoke(
            client.search_service_logs(
                remember_workspace(workspace_path, ctx),
                service_id,
                query,
                run_id=run_id,
                context_lines=context_lines,
                max_matches=max_matches,
                strip_ansi=strip_ansi,
                redact=redact,
            )
        )
        return [match.model_dump(mode="json") for match in results]

    @mcp.tool()
    async def generate_zed_debug_config(
        workspace_path: str, service_id: str, ctx: Context | None = None
    ) -> dict[str, Any]:
        """Generate a Zed debug attach entry for the configured service."""
        return await _invoke(
            client.generate_zed_debug_config(remember_workspace(workspace_path, ctx), service_id)
        )

    @mcp.tool()
    async def read_zed_logs(
        tail_lines: int = 100,
        level: str | None = None,
        query: str | None = None,
        max_bytes: int = 32768,
    ) -> dict[str, Any]:
        """Read Zed application logs filtered by level or text."""
        logs = await _invoke(client.read_zed_logs(tail_lines, level, query, max_bytes))
        return logs.model_dump(mode="json")

    @mcp.tool()
    async def inspect_zed_config() -> dict[str, Any]:
        """Inspect Zed context servers and agent servers with credentials masked."""
        return await _invoke(client.inspect_zed_config())

    @mcp.tool()
    async def open_in_zed(target_path: str, line: int | None = None) -> dict[str, Any]:
        """Open a directory or file in Zed, optionally at a line number."""
        try:
            target = Path(target_path).expanduser().resolve()
            if roots is not None:
                workspace(target if target.is_dir() else target.parent)
        except (OSError, ValueError) as error:
            raise ToolError(str(error)) from error
        return await _invoke(client.open_in_zed(target, line))

    @mcp.tool()
    async def daemon_health() -> dict[str, Any]:
        """Read daemon status and the number of active supervised services."""
        return (await _invoke(client.health())).model_dump(mode="json")

    return mcp
