"""MCP tools backed by the shared runner daemon."""

import asyncio
import os
import urllib.parse
import webbrowser
from collections.abc import Awaitable
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal, TypeVar

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.types import CallToolResult, TextContent

from . import __version__
from .client import DaemonClient, DaemonError
from .config import validate_workspace_path
from .models import PanelSummary, RunMode, ServiceRuntimeState

_T = TypeVar("_T")
_PANEL_URI = "ui://zed-runner/panel.html"
_APP_ONLY = {"ui": {"visibility": ["app"]}}


def _load_panel_html() -> str:
    if override := os.environ.get("ZED_RUNNER_APP_HTML"):
        with suppress(OSError, UnicodeError, ValueError):
            path = Path(override).expanduser()
            if path.is_file():
                return path.read_text(encoding="utf-8")
    path = Path(__file__).with_name("assets") / "panel.html"
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise RuntimeError(
            "Zed Runner panel HTML is unavailable. Build it with npm run build in ui/ "
            "or set ZED_RUNNER_APP_HTML to a readable panel HTML file."
        ) from error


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

    def workspace(path: str | Path) -> Path:
        try:
            return validate_workspace_path(path, roots)
        except (OSError, ValueError) as error:
            raise ToolError(str(error)) from error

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

    async def _build_panel_snapshot(
        workspace_path: str | None = None, include_zed: bool = True
    ) -> dict[str, Any]:
        snapshot = await _invoke(
            client.get_panel_snapshot(
                workspace_path=workspace(workspace_path) if workspace_path else None,
                include_zed=include_zed,
                strict_allowlist=strict_allowlist,
            )
        )
        workspaces = [ws for ws in snapshot.workspaces if visible([ws.workspace_path])]
        snapshot = snapshot.model_copy(
            update={
                "workspaces": workspaces,
                "summary": PanelSummary.from_workspaces(workspaces),
                "read_only": read_only,
            }
        )
        return snapshot.model_dump(mode="json")

    @mcp.resource(
        _PANEL_URI,
        name="Zed Runner Panel",
        description="Interactive service status, port, URL, and log dashboard for Zed workspaces.",
        mime_type="text/html;profile=mcp-app",
        meta={"ui": {"prefersBorder": False}},
    )
    def runner_panel_resource() -> str:
        try:
            return _load_panel_html()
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
    async def open_runner_panel(workspace_path: str | None = None) -> CallToolResult:
        """Open the interactive workspace and service dashboard."""
        snapshot = await _build_panel_snapshot(workspace_path)
        summary = snapshot["summary"]
        return _panel_result(
            snapshot,
            f"Zed Runner: {summary['total']} services across {summary['workspaces_total']} "
            f"workspaces ({summary['ready']} ready, {summary['running']} running).",
        )

    @mcp.tool(meta=_APP_ONLY)
    async def app_panel_snapshot(
        workspace_path: str | None = None, include_zed: bool = True
    ) -> CallToolResult:
        """Refresh the workspace and service dashboard."""
        snapshot = await _build_panel_snapshot(workspace_path, include_zed)
        return _panel_result(snapshot, "Zed Runner dashboard refreshed.")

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
        logs = await read_service_logs(
            workspace_path,
            service_id,
            run_id=run_id,
            cursor=cursor,
            tail_lines=tail_lines,
            mode=mode,
        )
        return _panel_result(logs, f"Read {len(logs['lines'])} log lines.")

    @mcp.tool(meta=_APP_ONLY)
    async def app_open_in_zed(target_path: str, line: int | None = None) -> CallToolResult:
        """Open a dashboard workspace or file in Zed."""
        result = await open_in_zed(target_path, line)
        return _panel_result(result, "Opened in Zed.")

    @mcp.tool(meta=_APP_ONLY)
    async def app_open_url(url: str) -> CallToolResult:
        """Open an HTTP or HTTPS service endpoint in the default browser."""
        invalid = "Expected an HTTP or HTTPS URL with a host and no whitespace or controls."
        if any(char.isspace() or not char.isprintable() for char in url):
            raise ToolError(invalid)
        try:
            parsed = urllib.parse.urlparse(url)
            host = parsed.hostname
            port = parsed.port
        except ValueError as error:
            raise ToolError(invalid) from error
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or not host or port == 0:
            raise ToolError(invalid)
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
    async def list_services(workspace_path: str) -> list[dict[str, Any]]:
        """List configured services and their agent-control permissions."""
        services = await _invoke(
            client.list_services(workspace(workspace_path), strict_allowlist=strict_allowlist)
        )
        return [service.model_dump(mode="json") for service in services]

    @mcp.tool()
    async def get_service_status(
        workspace_path: str,
        service_id: str | None = None,
    ) -> dict[str, Any] | list[dict[str, Any]]:
        """Read the runtime status of one or all services in the workspace."""
        state = await _invoke(
            client.get_service_status(
                workspace(workspace_path),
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
    ) -> dict[str, Any]:
        """Start a configured service and wait briefly for readiness."""
        require_mutation("start_service")
        result = await _invoke(
            client.start_service(
                workspace(workspace_path),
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
    ) -> dict[str, Any]:
        """Stop a supervised service and its descendants."""
        require_mutation("stop_service")
        result = await _invoke(
            client.stop_service(
                workspace(workspace_path),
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
    ) -> dict[str, Any]:
        """Stop and start a service, retaining its mode unless overridden."""
        require_mutation("restart_service")
        result = await _invoke(
            client.restart_service(
                workspace(workspace_path),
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
    ) -> dict[str, Any]:
        """Read a service log tail, incremental page, or error context."""
        result = await _invoke(
            client.read_service_logs(
                workspace(workspace_path),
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
    ) -> list[dict[str, Any]]:
        """Find regex matches and surrounding lines in a service log."""
        results = await _invoke(
            client.search_service_logs(
                workspace(workspace_path),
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
    async def generate_zed_debug_config(workspace_path: str, service_id: str) -> dict[str, Any]:
        """Generate a Zed debug attach entry for the configured service."""
        return await _invoke(
            client.generate_zed_debug_config(workspace(workspace_path), service_id)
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
