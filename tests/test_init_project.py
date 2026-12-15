import json
import os
from pathlib import Path

import pytest

from zed_runner_mcp.config import load_workspace_services
from zed_runner_mcp.init_project import init_workspace


def test_init_multi_module_maven(tmp_path: Path) -> None:
    (tmp_path / "pom.xml").write_text(
        """
        <project xmlns="http://maven.apache.org/POM/4.0.0">
          <packaging>pom</packaging>
          <modules><module>api</module><module>library</module></modules>
          <build><plugins><plugin><artifactId>jacoco-maven-plugin</artifactId></plugin></plugins></build>
        </project>
        """,
        encoding="utf-8",
    )
    module = tmp_path / "api"
    source = module / "src" / "main" / "java" / "example"
    source.mkdir(parents=True)
    (source / "ApiApplication.java").write_text(
        "package example;\n\n"
        "import org.springframework.boot.autoconfigure.SpringBootApplication;\n\n"
        "@SpringBootApplication\n"
        "public class ApiApplication {\n"
        "}\n",
        encoding="utf-8",
    )
    (module / "pom.xml").write_text(
        "<project><artifactId>api</artifactId></project>", encoding="utf-8"
    )
    resources = module / "src" / "main" / "resources"
    resources.mkdir()
    (resources / "application.yaml").write_text(
        "management:\n  server:\n    port: 9000\n"
        "server:\n  port: 8088\n  servlet:\n    context-path: /demo/\n",
        encoding="utf-8",
    )
    library = tmp_path / "library"
    library.mkdir()
    (library / "pom.xml").write_text("<project/>", encoding="utf-8")

    result = init_workspace(tmp_path)
    assert result["services"] == ["spring-boot-api"]
    assert result["files"][".zed/debug.json"]["status"] == "created"
    (service,) = load_workspace_services(tmp_path)
    assert Path(service.cwd) == module.resolve()
    assert service.command == "mvn"
    assert service.args == ["spring-boot:run", "-DskipTests", "-Djacoco.skip=true"]
    assert service.ports == [8088] and service.ready_check.tcp_port == 8088
    assert service.base_path == "/demo"
    assert service.mirror_log_to_zed and service.debug.port == 5005
    (attach,) = json.loads((tmp_path / ".zed" / "debug.json").read_text(encoding="utf-8"))
    assert attach["adapter"] == "Java" and attach["port"] == 5005


@pytest.mark.parametrize("boot", [False, True])
def test_init_gradle_uses_platform_wrapper(tmp_path: Path, boot: bool) -> None:
    wrapper = "gradlew.bat" if os.name == "nt" else "gradlew"
    (tmp_path / wrapper).touch()
    script = (
        'plugins { id("org.springframework.boot") }' if boot else 'plugins { id("application") }'
    )
    (tmp_path / "build.gradle.kts").write_text(script, encoding="utf-8")
    resources = tmp_path / "src" / "main" / "resources"
    resources.mkdir(parents=True)
    (resources / "application.properties").write_text(
        "server.servlet.context-path=/app\n", encoding="utf-8"
    )
    init_workspace(tmp_path)
    (service,) = load_workspace_services(tmp_path)
    if os.name == "nt":
        assert Path(service.command) == (tmp_path / "gradlew.bat").resolve()
    else:
        assert service.command == "./gradlew"
    assert service.args == (["bootRun"] if boot else ["run"])
    assert service.ports == ([8080] if boot else [])
    assert service.base_path == ("/app" if boot else None)


@pytest.mark.parametrize(
    ("script", "dependencies", "lock", "manager", "port"),
    [
        ("vite", {"vite": "^6"}, "pnpm-lock.yaml", "pnpm", 5173),
        ("next dev", {"next": "^15"}, "yarn.lock", "yarn", 3000),
        ("node server.js", {}, "bun.lockb", "bun", 3000),
    ],
)
def test_init_node(
    tmp_path: Path, script: str, dependencies: dict[str, str], lock: str, manager: str, port: int
) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"dev": script}, "devDependencies": dependencies}), encoding="utf-8"
    )
    (tmp_path / lock).touch()
    init_workspace(tmp_path)
    (service,) = load_workspace_services(tmp_path)
    assert service.command == manager and service.args == ["run", "dev"]
    assert service.ports == [port] and service.ready_check.tcp_port == port
    assert service.ready_check.log_regex


def test_init_fastapi(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "example"\ndependencies = ["fastapi", "uvicorn"]\n', encoding="utf-8"
    )
    (tmp_path / "app.py").touch()
    init_workspace(tmp_path)
    (service,) = load_workspace_services(tmp_path)
    assert service.command == "python"
    assert service.args == ["-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", "8000"]
    assert service.ports == [8000] and service.ready_check.tcp_port == 8000


def test_init_go(tmp_path: Path) -> None:
    (tmp_path / "go.mod").write_text("module example.com/demo\n\ngo 1.22\n", encoding="utf-8")
    init_workspace(tmp_path)
    (service,) = load_workspace_services(tmp_path)
    assert service.command == "go" and service.args == ["run", "."]
    assert service.debug.port == 2345
    (attach,) = json.loads((tmp_path / ".zed" / "debug.json").read_text(encoding="utf-8"))
    assert attach["adapter"] == "Delve" and attach["tcp_connection"]["port"] == 2345


def test_init_dry_run_no_overwrite_and_force(tmp_path: Path) -> None:
    (tmp_path / "go.mod").touch()
    (tmp_path / ".gitignore").write_text(".zed/logs/\n", encoding="utf-8")
    plan = init_workspace(tmp_path, dry_run=True)
    assert plan["gitignore_note"] is None
    assert not (tmp_path / ".zed").exists()
    assert set(plan["files"]) == {".zed/tasks.json", ".zed/runner.toml", ".zed/debug.json"}
    assert all(file["status"] == "created" and file["content"] for file in plan["files"].values())

    for path in plan["files"]:
        file = tmp_path / path
        file.parent.mkdir(exist_ok=True)
        file.write_text("existing config\n", encoding="utf-8")
    result = init_workspace(tmp_path)
    assert all(file["status"] == "skipped" for file in result["files"].values())
    assert all(
        (tmp_path / path).read_text(encoding="utf-8") == "existing config\n"
        for path in plan["files"]
    )

    dry_force = init_workspace(tmp_path, force=True, dry_run=True)
    assert all(file["status"] == "overwritten" for file in dry_force["files"].values())
    assert (tmp_path / ".zed" / "tasks.json").read_text(encoding="utf-8") == "existing config\n"
    forced = init_workspace(tmp_path, force=True)
    assert all(file["status"] == "overwritten" for file in forced["files"].values())
    (service,) = load_workspace_services(tmp_path)
    assert service.id == "go"


def test_init_runner_works_with_existing_unrelated_tasks(tmp_path: Path) -> None:
    (tmp_path / "main.py").touch()
    zed = tmp_path / ".zed"
    zed.mkdir()
    (zed / "tasks.json").write_text('[{"label": "Build", "command": "make"}]', encoding="utf-8")
    result = init_workspace(tmp_path)
    assert result["files"][".zed/tasks.json"]["status"] == "skipped"
    build, python = load_workspace_services(tmp_path)
    assert build.command == "make" and python.args == ["main.py"]
