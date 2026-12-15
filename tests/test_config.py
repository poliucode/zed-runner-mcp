import os
import subprocess
from pathlib import Path

import pytest

from zed_runner_mcp.config import (
    build_zed_debug_attach_config,
    detect_spring_context_path,
    load_workspace_services,
    validate_workspace_path,
)
from zed_runner_mcp.models import DebugSpec, ServiceSpec


@pytest.mark.parametrize(
    ("name", "content", "expected"),
    [
        (
            "application.properties",
            "# server.servlet.context-path=/ignored\n"
            'server.servlet.context-path = "${CONTEXT_PATH:app/}" # note\n',
            "/app",
        ),
        (
            "application.yml",
            "management:\n  server:\n    servlet:\n      context-path: /ignored\n"
            "server:\n  unrelated:\n    servlet:\n      context-path: /ignored\n"
            "  servlet:\n    # comment\n    context-path: '/demo/' # note\n",
            "/demo",
        ),
        ("application.yaml", 'server.servlet.context-path: "/api/"\n', "/api"),
        ("application.yml", "server: {port: 8080, servlet: {context-path: /app}}\n", "/app"),
        ("application.yaml", "server:\n  servlet: {context-path: /app/}\n", "/app"),
        ("application-prod.properties", "server.servlet.context-path: /profile\n", "/profile"),
        ("application.yaml", "server.servlet.context-path: ''\n", None),
    ],
)
def test_detect_spring_context_path(
    tmp_path: Path, name: str, content: str, expected: str | None
) -> None:
    resources = tmp_path / "src" / "main" / "resources"
    resources.mkdir(parents=True)
    (resources / name).write_text(content, encoding="utf-8")
    assert detect_spring_context_path(tmp_path) == expected


def test_spring_base_configuration_takes_precedence(tmp_path: Path) -> None:
    resources = tmp_path / "src" / "main" / "resources"
    resources.mkdir(parents=True)
    (resources / "application-dev.yml").write_text(
        "server.servlet.context-path: /profile\n", encoding="utf-8"
    )
    base = resources / "application.yaml"
    base.write_text("server.servlet.context-path: /base/\n", encoding="utf-8")
    assert detect_spring_context_path(tmp_path) == "/base"
    base.write_text("server.servlet.context-path: /\n", encoding="utf-8")
    assert detect_spring_context_path(tmp_path) is None


def test_expand_endpoint_fields(tmp_path: Path) -> None:
    zed = tmp_path / ".zed"
    zed.mkdir()
    (zed / "runner.toml").write_text(
        """
        [services.api]
        command = "python"
        base_path = "${CONTEXT}"
        url_host = "${HOSTNAME_FOR_URL}"
        urls = ["http://${HOSTNAME_FOR_URL}:8080${CONTEXT}"]

        [services.api.env]
        CONTEXT = "/demo"
        HOSTNAME_FOR_URL = "dev.local"
        """,
        encoding="utf-8",
    )
    (spec,) = load_workspace_services(tmp_path)
    assert spec.base_path == "/demo"
    assert spec.url_host == "dev.local"
    assert spec.urls == ["http://dev.local:8080/demo"]


def test_workspace_path_validation(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    sibling = tmp_path / "allowed-sibling"
    sibling.mkdir()
    assert validate_workspace_path(allowed / ".", [allowed]) == allowed.resolve()
    with pytest.raises(ValueError, match="outside"):
        validate_workspace_path(allowed / ".." / sibling.name, [allowed])
    with pytest.raises(ValueError, match="outside"):
        validate_workspace_path(allowed, [])
    with pytest.raises(NotADirectoryError):
        validate_workspace_path(allowed / "missing")


def test_workspace_symlink_escape(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    escape = allowed / "outside"
    try:
        escape.symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "New-Item -ItemType Junction -Path $env:RUNNER_TEST_LINK "
                "-Target $env:RUNNER_TEST_TARGET | Out-Null",
            ],
            env={
                **os.environ,
                "RUNNER_TEST_LINK": str(escape),
                "RUNNER_TEST_TARGET": str(tmp_path),
            },
            check=True,
            capture_output=True,
        )
    try:
        with pytest.raises(ValueError, match="outside"):
            validate_workspace_path(escape, [allowed])
    finally:
        if escape.is_symlink():
            escape.unlink()
        else:
            escape.rmdir()


def test_merge_strict_allowlist_and_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    zed = tmp_path / ".zed"
    zed.mkdir()
    monkeypatch.setenv("SHARED", "host")
    monkeypatch.setenv("INHERITED", "host-only")
    monkeypatch.delenv("MISSING_RUNNER_SETTING", raising=False)
    (tmp_path / ".env").write_text(
        "export SHARED=dotenv\n"
        "FROM_FILE=\"a # value\" # comment\n"
        "FROM_HOST=${INHERITED}\n"
        "LITERAL='${SHARED}'\n",
        encoding="utf-8",
    )
    (zed / "tasks.json").write_text(
        """
        [
            {
                "label": "Build + Serve",
                "command": "old",
                "env": {"SHARED": "task", "TASK": "${FROM_HOST}-task"}
            },
            {"label": "Build + Serve", "command": "echo", "allow_agent_control": true,},
            {"label": "API helper", "command": "node",},
        ]
        """,
        encoding="utf-8",
    )
    (zed / "runner.toml").write_text(
        """
        [runner]
        strict_allowlist = true
        env_file = ".env"
        mirror_log_to_zed = true

        [services.build-serve]
        command = "$ZED_WORKTREE_ROOT/bin/run"
        cwd = "${ZED_WORKTREE_ROOT}"
        args = ["${MISSING_RUNNER_SETTING:-serve}", "${SHARED}", "${INHERITED}"]
        before_start = [{command = "${ZED_WORKTREE_ROOT}/setup", args = ["${SHARED}"]}]
        allow_agent_control = true
        [services.build-serve.env]
        SHARED = "runner"
        RUNNER = "${TASK}-runner"
        [services.build-serve.ready_check]
        http_url = "http://127.0.0.1:${MISSING_RUNNER_SETTING:-8080}/status"
        [services.build-serve.debug]
        extra_args = ["${SHARED}"]
        [services.build-serve.debug.extra_env]
        SHARED = "debug"

        [services.api]
        task_label = "API helper"
        label = "API"
        mirror_log_to_zed = false

        [services.standalone]
        command = "go"
        allow_agent_control = true
        """,
        encoding="utf-8",
    )
    services = {service.id: service for service in load_workspace_services(tmp_path)}
    assert list(services) == ["build-serve", "build-serve-2", "api", "standalone"]
    first = services["build-serve"]
    assert first.source == "merged" and first.allow_agent_control and first.mirror_log_to_zed
    assert first.command == f"{tmp_path.resolve()}/bin/run"
    assert first.cwd == str(tmp_path.resolve())
    assert first.args == ["serve", "runner", "host-only"]
    hook = first.before_start[0]
    assert hook.command == f"{tmp_path.resolve()}/setup"
    assert hook.args == ["runner"]
    assert first.env_file == str(tmp_path / ".env")
    assert first.env == {
        "SHARED": "runner",
        "FROM_FILE": "a # value",
        "FROM_HOST": "host-only",
        "LITERAL": "${SHARED}",
        "TASK": "host-only-task",
        "RUNNER": "host-only-task-runner",
    }
    assert first.debug.extra_env == {"SHARED": "debug"}
    assert first.debug.extra_args == ["debug"]
    assert first.ready_check.http_url == "http://127.0.0.1:8080/status"
    assert services["build-serve-2"].env["SHARED"] == "dotenv"
    assert not services["build-serve-2"].allow_agent_control
    assert services["api"].source == "merged" and not services["api"].allow_agent_control
    assert not services["api"].mirror_log_to_zed
    assert services["standalone"].source == "runner_toml"
    assert services["standalone"].allow_agent_control


def test_zero_config_object_and_argument_allowlist(tmp_path: Path) -> None:
    zed = tmp_path / ".zed"
    zed.mkdir()
    (zed / "tasks.json").write_text('{"Serve": {"command": "python"}}', encoding="utf-8")
    (tmp_path / ".env").write_text("RUNNER_EXAMPLE=hello\n", encoding="utf-8")
    (service,) = load_workspace_services(tmp_path)
    assert (service.id, service.source) == ("serve", "tasks_json")
    assert service.allow_agent_control
    assert service.env["RUNNER_EXAMPLE"] == "hello"
    (restricted,) = load_workspace_services(tmp_path, strict_allowlist=True)
    assert not restricted.allow_agent_control


@pytest.mark.parametrize(
    ("command", "adapter", "endpoint"),
    [
        ("java.exe", "Java", {"hostName": "127.0.0.1", "port": 5005}),
        ("node", "JavaScript", {"address": "127.0.0.1", "port": 9229}),
        ("python3.13", "Debugpy", {"connect": {"host": "127.0.0.1", "port": 5678}}),
        ("go", "Delve", {"tcp_connection": {"host": "127.0.0.1", "port": 2345}}),
    ],
)
def test_debug_attach_defaults(command: str, adapter: str, endpoint: dict) -> None:
    attach = build_zed_debug_attach_config(ServiceSpec(id="demo", label="Demo", command=command))
    assert attach["adapter"] == adapter
    assert attach["request"] == "attach"
    assert attach["label"] == "Attach to Demo"
    assert endpoint.items() <= attach.items()


def test_debug_attach_explicit_adapter() -> None:
    service = ServiceSpec(
        id="demo",
        label="Demo",
        command="node",
        debug=DebugSpec(port=9000, adapter_type="Other", request_name="custom-attach"),
    )
    assert build_zed_debug_attach_config(service) == {
        "label": "Attach to Demo",
        "adapter": "Other",
        "request": "custom-attach",
        "tcp_connection": {"host": "127.0.0.1", "port": 9000},
    }
