import hashlib
import re
from base64 import b64encode
from contextlib import closing
from dataclasses import replace
from html.parser import HTMLParser
from pathlib import Path
from socket import AF_INET, SOCK_STREAM, socket
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from zed_runner_mcp import daemon
from zed_runner_mcp._ipc import DaemonEndpoint
from zed_runner_mcp._panel_assets import load_panel_html, prepare_http_panel_html
from zed_runner_mcp.models import (
    PanelSnapshot,
    RunRecord,
    ServiceRuntimeState,
    ServiceSpec,
    ServiceStatus,
    WebUiTicket,
    ZedWorkspaceInfo,
)

_DATE = "2026-01-01T00:00:00Z"
_TOKEN = "test-daemon-bearer-token"


@pytest.fixture
def local_daemon(tmp_path: Path) -> daemon._Daemon:
    endpoint = DaemonEndpoint(
        port=8242, pid=1, token=_TOKEN, started_at=_DATE, version="0.1", state_dir=tmp_path
    )
    return daemon._Daemon(endpoint, 0)


@pytest.fixture
async def http(local_daemon: daemon._Daemon):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=local_daemon.application()),
        base_url=local_daemon.endpoint.url,
    ) as client:
        yield client


def _configure(path: Path, *, allow_control: bool = False) -> Path:
    folder = path / ".zed"
    folder.mkdir(parents=True)
    (folder / "runner.toml").write_text(
        '[services.api]\ncommand = "python"\n'
        f'allow_agent_control = {str(allow_control).lower()}\n',
        encoding="utf-8",
    )
    return path.resolve()


def _supervised(path: Path, status: ServiceStatus) -> ServiceRuntimeState:
    run = RunRecord(
        run_id="sample", workspace_path=str(path), service_id=status.value,
        status=status, started_at=_DATE, log_path=str(path / "sample.log"),
    )
    failed = status == ServiceStatus.FAILED
    return ServiceRuntimeState(
        spec=ServiceSpec(id=status.value, label=status.value, command="python"),
        status=status,
        current_run=None if failed else run,
        last_run=run if failed else None,
    )


def _zed_candidates(monkeypatch: pytest.MonkeyPatch, *paths: Path) -> None:
    monkeypatch.setattr(daemon, "discover_zed_workspaces", lambda limit: [
        ZedWorkspaceInfo(paths=[str(path)], channel="stable", has_runner_toml=True)
        for path in paths[:limit]
    ])


async def _snapshot(http: httpx.AsyncClient, **options) -> PanelSnapshot:
    response = await http.post(
        "/panel/snapshot", headers={"Authorization": f"Bearer {_TOKEN}"}, json=options
    )
    assert response.status_code == 200, response.text
    return PanelSnapshot.model_validate(response.json())


async def test_focused_snapshot_only_loads_selected_catalogs(
    http: httpx.AsyncClient, local_daemon: daemon._Daemon, tmp_path: Path, monkeypatch,
) -> None:
    focused = _configure(tmp_path / "focused")
    background = _configure(tmp_path / "background")
    recent = _configure(tmp_path / "recent")
    nested = focused / "src" / "module"
    nested.mkdir(parents=True)
    _zed_candidates(monkeypatch, focused, recent)
    monkeypatch.setattr(local_daemon.supervisor, "active_workspaces", lambda: {background})
    runtime = [
        _supervised(background, status)
        for status in (ServiceStatus.READY, ServiceStatus.STARTING, ServiceStatus.FAILED)
    ]
    states = Mock(side_effect=lambda path: runtime if path == background else [])
    monkeypatch.setattr(local_daemon.supervisor, "get_states", states)
    load = Mock(wraps=daemon.load_workspace_services)
    enrich = Mock(wraps=daemon.enrich_state)
    monkeypatch.setattr(daemon, "load_workspace_services", load)
    monkeypatch.setattr(daemon, "enrich_state", enrich)

    snapshot = await _snapshot(http, scope="focused", context_paths=[str(nested), str(nested)])
    assert snapshot.focused_workspace == str(focused)
    assert [ws.workspace_path for ws in snapshot.workspaces] == [str(focused)]
    assert snapshot.context_workspaces == [str(nested)]
    assert snapshot.other_active_workspaces == 1 and snapshot.other_active_services == 2
    lookup = {Path(item.workspace_path): item for item in snapshot.workspace_index}
    assert set(lookup) == {focused, background, recent}
    assert lookup[focused].in_context and lookup[focused].total_count == 1
    assert lookup[background].active_count == 2
    assert lookup[background].running_count == lookup[background].failed_count == 1
    assert lookup[background].total_count is None
    assert lookup[recent].channel == "stable" and lookup[recent].total_count is None
    load.assert_called_once_with(focused, strict_allowlist=False)
    enrich.assert_called_once()
    assert states.call_count == 3


async def test_panel_exact_subtree_unconfigured_and_scope_fallbacks(
    http: httpx.AsyncClient, local_daemon: daemon._Daemon, tmp_path: Path, monkeypatch,
) -> None:
    parent = tmp_path / "projects"
    first = _configure(parent / "first")
    second = _configure(parent / "second")
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    _zed_candidates(monkeypatch, second, first)
    active = set()
    monkeypatch.setattr(local_daemon.supervisor, "active_workspaces", lambda: active)

    subtree = await _snapshot(http, workspace_path=str(parent), scope="focused")
    assert subtree.scope == "focused" and subtree.focused_workspace is None
    assert {Path(ws.workspace_path) for ws in subtree.workspaces} == {first, second}
    hinted = await _snapshot(
        http, context_paths=[str(parent), str(first)], include_zed=False, scope="focused"
    )
    assert hinted.focused_workspace == str(first)
    assert [ws.workspace_path for ws in hinted.workspace_index] == [str(first)]

    unconfigured = await _snapshot(
        http, workspace_path=str(fresh), context_paths=[str(first)], scope="focused"
    )
    (card,) = unconfigured.workspaces
    assert card.workspace_path == str(fresh)
    assert not card.has_tasks_json and not card.has_runner_toml and card.services == []
    context_only = await _snapshot(http, context_paths=[str(fresh)], scope="focused")
    assert context_only.workspaces == [card]

    active.add(first)
    assert (await _snapshot(http, scope="focused")).focused_workspace == str(first)
    active.add(second)
    for active_paths in ({first, second}, set()):
        active.clear()
        active.update(active_paths)
        fallback = await _snapshot(
            http, scope="focused", context_paths=[str(tmp_path / "absent")]
        )
        assert fallback.scope == "all" and fallback.focused_workspace is None
        assert {Path(ws.workspace_path) for ws in fallback.workspaces} == {first, second}

    nested_project = _configure(first / "modules" / "nested")
    exact = await _snapshot(http, workspace_path=str(nested_project), scope="focused")
    assert exact.focused_workspace == str(nested_project)


def test_config_ancestor_stops_before_home_and_beyond_eight_levels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _configure(tmp_path / "config")
    nearest_eight = root.joinpath(*["sub"] * 8)
    nearest_eight.mkdir(parents=True)
    assert daemon._find_config_ancestor(nearest_eight) == root
    assert daemon._find_config_ancestor(nearest_eight / "sub") is None
    monkeypatch.setattr(Path, "home", lambda: root)
    assert daemon._find_config_ancestor(root / "sub") is None


async def _ticket(http: httpx.AsyncClient, **settings) -> WebUiTicket:
    response = await http.post(
        "/ui/ticket", json=settings, headers={"Authorization": f"Bearer {_TOKEN}"}
    )
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return WebUiTicket.model_validate(response.json())


def _browser_headers(http: httpx.AsyncClient) -> dict[str, str]:
    return {"Origin": str(http.base_url).rstrip("/"), "X-Zed-Runner-UI": "1"}


async def test_ui_ticket_auth_redirect_cookie_and_expiry(
    http: httpx.AsyncClient, local_daemon: daemon._Daemon, tmp_path: Path,
) -> None:
    assert (await http.post("/ui/ticket", json={})).status_code == 401
    assert (await http.get("/ui/auth")).status_code == 401

    workspace = tmp_path / "space & project"
    workspace.mkdir()
    ticket = await _ticket(http, workspace_path=str(workspace), read_only=True)
    assert ticket.ui_url == f"{local_daemon.endpoint.url}/ui"
    assert len(ticket.ticket) == 32 and ticket.expires_in_sec == 60
    assert (await http.get(ticket.url, headers={"Host": "example.invalid:8242"})).status_code == 403
    response = await http.get(ticket.url)
    assert response.status_code == 302 and response.headers["referrer-policy"] == "no-referrer"
    redirect = urlsplit(response.headers["location"])
    assert redirect.path == "/ui" and not redirect.netloc
    assert parse_qs(redirect.query) == {"scope": ["focused"], "workspace": [str(workspace)]}
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "path=/ui" in cookie
    assert ticket.ticket not in response.headers["location"]
    reused = await http.get(ticket.url)
    assert reused.status_code == 401
    assert "zed-runner ui" in reused.text and "open_runner_panel" in reused.text

    stale = await _ticket(http)
    local_daemon._web_tickets[stale.ticket] = replace(
        local_daemon._web_tickets[stale.ticket], expires_at=0
    )
    assert (await http.get(stale.url)).status_code == 401
    assert stale.ticket not in local_daemon._web_tickets

    session = http.cookies["zed_runner_ui"]
    assert session != ticket.ticket and len(session) == 43
    local_daemon._web_sessions[session] = replace(
        local_daemon._web_sessions[session], expires_at=0
    )
    expired = await http.post("/ui/api/snapshot", json={}, headers=_browser_headers(http))
    assert expired.status_code == 401 and expired.json() == {"detail": "Session expired"}
    assert session not in local_daemon._web_sessions


async def test_ui_token_caps_evict_oldest(http: httpx.AsyncClient, local_daemon: daemon._Daemon):
    tickets = [await _ticket(http) for _ in range(129)]
    assert len(local_daemon._web_tickets) == 128
    assert (await http.get(tickets[0].url)).status_code == 401
    for ticket in tickets[1:66]:
        assert (await http.get(ticket.url)).status_code == 302
    assert len(local_daemon._web_sessions) == 64


async def test_http_panel_csp_preserves_real_asset_hashes(
    http: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZED_RUNNER_APP_HTML", str(tmp_path / "missing.html"))
    raw = load_panel_html()
    assert "connect-src 'self'" not in raw

    class PanelMarkup(HTMLParser):
        def handle_starttag(self, tag, attrs):
            attributes = dict(attrs)
            assert "style" not in attributes
            assert not {"src", "srcset", "href"} & attributes.keys()
            assert tag != "svg"
            if tag == "html":
                assert attributes["lang"] == "zh-CN"

    PanelMarkup().feed(raw)
    response = await http.get("/ui", headers={"Host": "LOCALHOST:8242"})
    assert response.status_code == 200
    csp = response.headers["content-security-policy"]
    assert "default-src 'none'; connect-src 'self'" in csp and csp in response.text
    assert response.headers["cache-control"] == "no-store"
    assert "x-frame-options" not in response.headers
    for tag in ("script", "style"):
        (body,) = re.findall(rf"<{tag}\b[^>]*>(.*?)</{tag}>", raw, re.DOTALL)
        digest = b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode("ascii")
        assert f"{tag}-src 'sha256-{digest}'" in csp
    assert (await http.get("/ui", headers={"Host": "localhost:8424"})).status_code == 403

    override = tmp_path / "panel.html"
    override.write_text("<title>Panel</title>", encoding="utf-8")
    monkeypatch.setenv("ZED_RUNNER_APP_HTML", str(override))
    response = await http.get("/ui")
    assert response.text == "<title>Panel</title>"
    assert response.headers["content-security-policy"] == (
        "default-src 'none'; connect-src 'self'; base-uri 'none'; form-action 'none'"
    )

    html, csp = prepare_http_panel_html(
        "<META content='default-src &#39;none&#39;; connect-src https://example.invalid' "
        "HTTP-EQUIV='CONTENT-SECURITY-POLICY'>"
    )
    assert csp == "default-src 'none'; connect-src 'self'" and "example.invalid" not in html


async def test_web_session_returns_to_ticket_workspace_without_override(
    http: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_project = _configure(tmp_path / "current project")
    other_project = _configure(tmp_path / "other project")
    _zed_candidates(monkeypatch, other_project, session_project)
    ticket = await _ticket(http, workspace_path=str(session_project))
    assert (await http.get(ticket.url)).status_code == 302
    headers = _browser_headers(http)

    async def snapshot(**params) -> PanelSnapshot:
        response = await http.post("/ui/api/snapshot", headers=headers, json=params)
        assert response.status_code == 200, response.text
        return PanelSnapshot.model_validate(response.json())

    other = await snapshot(scope="focused", workspace_path=str(other_project))
    assert other.focused_workspace == str(other_project)
    assert other.context_workspaces == [str(session_project)]
    assert [item.workspace_path for item in other.workspace_index if item.in_context] == [
        str(session_project)
    ]
    overview = await snapshot(scope="all")
    assert {item.workspace_path for item in overview.workspaces} == {
        str(session_project), str(other_project),
    }
    returned = await snapshot(scope="focused")
    assert returned.focused_workspace == str(session_project)


async def test_browser_api_requires_method_origin_header_and_cookie(http: httpx.AsyncClient):
    valid = _browser_headers(http)
    for path in ("snapshot", "action", "logs", "open-zed", "open-url"):
        path = "/ui/api/" + path
        assert (await http.get(path, headers=valid)).status_code == 405
        for headers in (
            {},
            {"X-Zed-Runner-UI": "1"},
            {"Origin": valid["Origin"]},
            {**valid, "Origin": "null"},
            {**valid, "Origin": "http://localhost:8242.example.invalid"},
            {**valid, "Origin": "http://127.0.0.1:8243"},
            {**valid, "X-Zed-Runner-UI": "0"},
            {**valid, "Host": "localhost:8242.example.invalid"},
            {**valid, "Host": "127.0.0.1"},
        ):
            assert (await http.post(path, headers=headers, json={})).status_code == 403
        missing = await http.post(path, headers=valid, json={})
        assert missing.status_code == 401 and missing.json() == {"detail": "Session expired"}
    ticket = await _ticket(http)
    assert (await http.get(ticket.url)).status_code == 302
    localhost = {**valid, "Origin": "http://localhost:8242", "Host": "localhost:8242"}
    assert (await http.post("/ui/api/snapshot", headers=localhost, json={})).status_code == 200
    assert (await http.get("/health")).status_code == 401


async def test_browser_session_root_read_only_and_strict_control(
    http: httpx.AsyncClient, local_daemon: daemon._Daemon, tmp_path: Path, monkeypatch,
) -> None:
    allowed = _configure(tmp_path / "allowed")
    external = _configure(tmp_path / "external")
    (allowed / ".zed" / "runner.toml").write_text(
        '[services.api]\ncommand = "python"\n', encoding="utf-8"
    )
    _zed_candidates(monkeypatch, allowed, external)
    monkeypatch.setattr(local_daemon.supervisor, "active_workspaces", lambda: {external})
    workspace = {"workspace_path": str(allowed)}
    external_workspace = {"workspace_path": str(external)}
    headers = _browser_headers(http)

    async def post(route: str, **data) -> httpx.Response:
        return await http.post(f"/ui/api/{route}", headers=headers, json=data)

    ticket = await _ticket(http, read_only=True, allowed_roots=[str(allowed / ".." / "allowed")])
    assert (await http.get(ticket.url)).status_code == 302
    state = PanelSnapshot.model_validate((await post("snapshot", scope="all")).json())
    assert state.read_only
    assert [ws.workspace_path for ws in state.workspaces] == [str(allowed)]
    assert state.workspaces[0].services[0].spec.allow_agent_control
    assert [ws.workspace_path for ws in state.workspace_index] == [str(allowed)]
    assert not state.other_active_workspaces
    assert (await post("action", **workspace, service_id="api", action="start")).status_code == 403

    ticket = await _ticket(http, strict_allowlist=True, allowed_roots=[str(allowed)])
    assert (await http.get(ticket.url)).status_code == 302
    for route, body in (
        ("snapshot", external_workspace),
        ("action", {**external_workspace, "service_id": "api", "action": "start"}),
        ("logs", {**external_workspace, "service_id": "api"}),
        ("open-zed", {"target_path": str(external / "example.txt")}),
    ):
        assert (await post(route, **body)).status_code == 403
    denied = await post("action", **workspace, service_id="api", action="start")
    assert denied.status_code == 403
    assert "Agent control is disabled" in denied.json()["detail"]
    zed = Mock(return_value={"pid": 123})
    monkeypatch.setattr(daemon, "open_in_zed", zed)
    target = allowed / "example.txt"
    assert (await post("open-zed", target_path=str(target), line=5)).json() == {"pid": 123}
    zed.assert_called_once_with(target, 5)

    browser = Mock(return_value=True)
    monkeypatch.setattr(daemon.webbrowser, "open", browser)
    for invalid in ("file:///sample", "http://", "https://localhost:0", "http://localhost/sp ace"):
        assert (await post("open-url", url=invalid)).status_code == 400
    url = "http://localhost:8080/demo"
    assert (await post("open-url", url=url)).json() == {"url": url, "opened": True}
    browser.assert_called_once_with(url, 2)

    empty = await _ticket(http, allowed_roots=[])
    assert (await http.get(empty.url)).status_code == 302
    state = PanelSnapshot.model_validate((await post("snapshot")).json())
    assert state.workspaces == state.workspace_index == []


async def test_web_api_service_lifecycle_and_redacted_logs(runner):
    status = await runner.client.ensure_running()
    ticket = await runner.client.create_ui_ticket(
        workspace_path=runner.workspace, strict_allowlist=True, allowed_roots=[runner.workspace]
    )
    assert ticket.workspace_path == str(runner.workspace)
    base_url = f"http://{status.host}:{status.port}"
    async with httpx.AsyncClient(base_url=base_url, trust_env=False) as h:
        assert (await h.get(ticket.url)).status_code == 302
        headers = _browser_headers(h)
        service = {"workspace_path": str(runner.workspace), "service_id": runner.service_id}
        view = await h.post(
            "/ui/api/snapshot", json={"scope": "focused", "workspace_path": ticket.workspace_path},
            headers=headers,
        )
        assert view.json()["focused_workspace"] == ticket.workspace_path
        runs = []
        for action in ("start", "debug", "restart"):
            result = await h.post(
                "/ui/api/action", headers=headers, json={**service, "action": action}
            )
            assert result.status_code == 200, result.text
            runs.append(result.json()["run_id"])
        assert len(set(runs)) == 3
        state = await runner.client.get_service_status(runner.workspace, runner.service_id)
        assert state.current_run.caller == "web-panel" and state.current_run.mode == "debug"
        logs = await h.post(
            "/ui/api/logs", headers=headers,
            json={**service, "run_id": runs[0], "mode": "errors", "tail_lines": 5},
        )
        assert logs.status_code == 200, logs.text
        assert "ERROR sample token=[REDACTED]" in logs.json()["lines"]
        stop = await h.post(
            "/ui/api/action", headers=headers, json={**service, "action": "stop", "force": True}
        )
        assert stop.json()["status"] == "stopped"


@pytest.mark.parametrize("preferred", ["free", "busy", "invalid", "out-of-range", "explicit"])
def test_daemon_preferred_port(
    preferred: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    chosen = []

    class Server:
        started = True

        def __init__(self, config):
            pass

        async def serve(self, *, sockets):
            chosen.append(sockets[0].getsockname()[1])

    monkeypatch.setattr(daemon.uvicorn, "Server", Server)
    with closing(socket(AF_INET, SOCK_STREAM)) as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
        if preferred == "busy":
            reservation.listen()
        else:
            reservation.close()
        value = {"invalid": "abc", "out-of-range": "65536"}.get(preferred, str(port))
        monkeypatch.setenv("ZED_RUNNER_PORT", value)
        args = ["--state-dir", str(tmp_path)]
        if preferred == "explicit":
            args += ["--port", "0"]
        assert daemon.main(args) == 0
    (actual,) = chosen
    assert 1 <= actual <= 65535
    if preferred == "free":
        assert actual == port
    if preferred == "busy":
        assert actual != port
