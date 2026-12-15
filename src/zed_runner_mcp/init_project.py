"""Detect workspace projects and scaffold Zed tasks, runner settings, and debug entries."""

import json
import os
import re
import subprocess
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from tempfile import mkstemp
from typing import Any
from xml.etree import ElementTree

from ._ipc import atomic_replace
from .config import (
    _task_id,
    _task_specs,
    build_zed_debug_attach_config,
    detect_spring_context_path,
    validate_workspace_path,
)
from .models import DebugSpec, ReadyCheckSpec, ServiceSpec

_SPRING_BOOT = re.compile(
    r"@(?:org\.springframework\.boot\.autoconfigure\.)?SpringBootApplication\b"
)
_PORT_VALUE = re.compile(r"""["']?(?:\$\{[^}]+:)?(\d{1,5})\}?["']?""")
_JDWP = "-agentlib:jdwp=transport=dt_socket,server=y,suspend=n,address=127.0.0.1:5005"
_GITIGNORE_NOTE = "Ignore .zed/logs/ in .gitignore or .git/info/exclude."


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig", errors="replace") if path.is_file() else ""


def _spring_port(project: Path) -> int:
    resources = project / "src" / "main" / "resources"
    properties = _text(resources / "application.properties")
    candidates = re.findall(r"(?m)^[ \t]*server\.port[ \t]*[=:][ \t]*([^\r\n]+)", properties)
    for name in ("application.yml", "application.yaml"):
        yaml = _text(resources / name)
        candidates.extend(re.findall(r"(?m)^server\.port:[ \t]*([^\r\n]+)", yaml))
        candidates.extend(re.findall(r"(?m)^server:[ \t]*\{[ \t]*port:[ \t]*([^},]+)", yaml))
        block_pattern = r"(?m)^server:[ \t]*(?:#[^\n]*)?\n((?:[ \t]+[^\n]*\n?|\n)*)"
        for block in re.findall(block_pattern, yaml):
            fields = [
                line
                for line in block.splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            ]
            if fields:
                indent = min(len(line) - len(line.lstrip()) for line in fields)
                candidates.extend(re.findall(rf"(?m)^ {{{indent}}}port:[ \t]*([^\r\n]+)", block))
    for value in candidates:
        match = _PORT_VALUE.fullmatch(value.split("#", 1)[0].strip())
        if match and 1 <= (port := int(match[1])) <= 65535:
            return port
    return 8080


def _service(
    label: str,
    command: str,
    args: list[str],
    *,
    cwd: str = ".",
    port: int | None = None,
    base_path: str | None = None,
    log_regex: str | None = None,
    debug: DebugSpec | None = None,
    timeout: float = 30.0,
) -> ServiceSpec:
    ready = None
    if port is not None or log_regex is not None:
        ready = ReadyCheckSpec(tcp_port=port, log_regex=log_regex, timeout_sec=timeout)
    return ServiceSpec(
        id=_task_id(label),
        label=label,
        command=command,
        args=args,
        cwd=cwd,
        ports=[port] if port is not None else [],
        base_path=base_path,
        ready_check=ready,
        debug=debug,
    )


def _maven_modules(workspace: Path) -> Iterator[tuple[Path, ElementTree.Element, bool]]:
    pending = [(workspace, False)]
    visited: set[Path] = set()
    while pending:
        project, jacoco = pending.pop()
        pom = project / "pom.xml"
        if project in visited or not project.is_relative_to(workspace) or not pom.is_file():
            continue
        visited.add(project)
        try:
            model = ElementTree.parse(pom).getroot()
        except ElementTree.ParseError as error:
            raise ValueError(f"Invalid Maven POM {pom}: {error}") from error
        parent_artifact = model.findtext("./{*}parent/{*}artifactId", "").strip()
        report_plugin = model.find(".//{*}plugin[{*}artifactId='jacoco-maven-plugin']")
        jacoco = jacoco or report_plugin is not None or parent_artifact.endswith("-bom")
        yield project, model, jacoco
        pending.extend(
            ((project / module.text.strip()).resolve(), jacoco)
            for module in reversed(model.findall("./{*}modules/{*}module"))
            if module.text
        )


def _maven_services(workspace: Path) -> list[ServiceSpec]:
    services = []
    for project, model, jacoco in _maven_modules(workspace):
        artifacts = {element.text for element in model.iterfind(".//{*}artifactId")}
        packaging = model.findtext("./{*}packaging", "jar").strip()
        boot_plugin = "spring-boot-maven-plugin" in artifacts and packaging != "pom"
        boot = boot_plugin or any(
            _SPRING_BOOT.search(_text(source))
            for source in (project / "src" / "main" / "java").rglob("*.java")
        )
        if not boot:
            continue
        relative = project.relative_to(workspace).as_posix()
        label = "Spring Boot" if project == workspace else f"Spring Boot {relative}"
        options = ["spring-boot:run", "-DskipTests"]
        if jacoco:
            options.append("-Djacoco.skip=true")
        services.append(
            _service(
                label,
                "mvn",
                options,
                cwd=relative,
                port=_spring_port(project),
                base_path=detect_spring_context_path(project),
                debug=DebugSpec(
                    port=5005,
                    adapter_type="java",
                    extra_args=[f"-Dspring-boot.run.jvmArguments={_JDWP}"],
                ),
                timeout=60,
            )
        )
    if not services and (workspace / "pom.xml").is_file():
        services.append(_service("Maven", "mvn", ["compile", "-DskipTests"]))
    return services


def _gradle_service(workspace: Path) -> ServiceSpec | None:
    build = _text(workspace / "build.gradle") or _text(workspace / "build.gradle.kts")
    markers = ("build.gradle", "build.gradle.kts", "gradlew", "gradlew.bat")
    if not any((workspace / name).is_file() for name in markers):
        return None
    command = "gradle"
    if os.name == "nt" and (workspace / "gradlew.bat").is_file():
        command = "$ZED_WORKTREE_ROOT/gradlew.bat"
    elif os.name != "nt" and (workspace / "gradlew").is_file():
        command = "./gradlew"
    boot = "org.springframework.boot" in build or any(
        _SPRING_BOOT.search(_text(source))
        for source in (workspace / "src" / "main" / "java").rglob("*.java")
    )
    if boot:
        debug = DebugSpec(port=5005, adapter_type="java", extra_args=["--debug-jvm"])
        return _service(
            "Gradle Spring Boot",
            command,
            ["bootRun"],
            port=_spring_port(workspace),
            base_path=detect_spring_context_path(workspace),
            debug=debug,
            timeout=60,
        )
    return _service("Gradle", command, ["run"])


def _node_service(workspace: Path) -> ServiceSpec | None:
    manifest = workspace / "package.json"
    if not manifest.is_file():
        return None
    data = json.loads(_text(manifest))
    if not isinstance(data, dict):
        raise ValueError(f"Expected an object in {manifest}")
    scripts = data.get("scripts", {})
    if not isinstance(scripts, dict):
        raise ValueError(f"Expected a scripts object in {manifest}")
    script = next(
        (name for name in ("dev", "start") if isinstance(scripts.get(name), str) and scripts[name]),
        None,
    )
    if script is None:
        return None
    managers = (
        ("pnpm-lock.yaml", "pnpm"),
        ("yarn.lock", "yarn"),
        ("bun.lockb", "bun"),
        ("bun.lock", "bun"),
    )
    command = next((manager for lock, manager in managers if (workspace / lock).is_file()), "npm")
    packages = {
        package
        for field in ("dependencies", "devDependencies")
        if isinstance(dependencies := data.get(field), dict)
        for package in dependencies
    }
    invocation = scripts[script]
    label, port = "Node", 3000
    log_regex = r"(?i)\b(?:listen(?:ing)?|started|running|ready)\b"
    if "vite" in packages or re.search(r"\bvite\b", invocation):
        label, port, log_regex = "Vite", 5173, r"\bLocal:\s+https?://"
    elif "next" in packages or re.search(r"\bnext\b", invocation):
        label, log_regex = "Next.js", r"\bLocal:\s+https?://|\bReady in\b"
    return _service(label, command, ["run", script], port=port, log_regex=log_regex)


def _python_service(workspace: Path) -> ServiceSpec | None:
    manifest = workspace / "pyproject.toml"
    entries = [entry for entry in ("main.py", "app.py") if (workspace / entry).is_file()]
    if not manifest.is_file() and not entries:
        return None
    entry = entries[0] if entries else "main.py"
    for candidate in entries:
        if re.search(r"\b(?:FastAPI|uvicorn)\b", _text(workspace / candidate)):
            entry = candidate
            break
    else:
        if not re.search(r"\b(?:fastapi|uvicorn)\b", _text(manifest), re.IGNORECASE):
            return _service("Python", "python", [entry])
    module = Path(entry).stem
    args = ["-m", "uvicorn", f"{module}:app", "--host", "127.0.0.1", "--port", "8000"]
    return _service("Python FastAPI", "python", args, port=8000)


def _detect_services(workspace: Path) -> list[ServiceSpec]:
    services = _maven_services(workspace)
    for detect in (_gradle_service, _node_service, _python_service):
        if service := detect(workspace):
            services.append(service)
    if (workspace / "go.mod").is_file():
        debug = DebugSpec(port=2345, adapter_type="go")
        services.append(_service("Go", "go", ["run", "."], debug=debug))
    used: set[str] = set()
    for service in services:
        base, suffix = service.id, 2
        while service.id in used:
            service.id = f"{base}-{suffix}"
            suffix += 1
        used.add(service.id)
    return services


def _launch_settings(service: ServiceSpec) -> dict[str, Any]:
    return {"command": service.command, "args": service.args, "cwd": service.cwd}


def _json(data: object) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def _runner_toml(services: list[ServiceSpec], task_ids: set[str]) -> str:
    lines = ["[runner]", "mirror_log_to_zed = true"]
    for service in services:
        section = f"services.{service.id}"
        lines.extend(["", f"[{section}]"])
        if service.id not in task_ids:
            launch = _launch_settings(service)
            lines.extend(
                f"{key} = {json.dumps(value, ensure_ascii=False)}" for key, value in launch.items()
            )
        lines.append(f"ports = {json.dumps(service.ports)}")
        if service.base_path is not None:
            lines.append(f"base_path = {json.dumps(service.base_path, ensure_ascii=False)}")
        for name in ("ready_check", "debug"):
            value = getattr(service, name)
            if value is not None:
                lines.extend(["", f"[{section}.{name}]"])
                settings = value.model_dump(exclude_none=True, exclude_defaults=True)
                lines.extend(
                    f"{key} = {json.dumps(item, ensure_ascii=False)}"
                    for key, item in settings.items()
                )
    return "\n".join(lines) + "\n"


def _logs_ignored(workspace: Path) -> bool:
    command = ["git", "-C", str(workspace), "check-ignore", "-q", "--no-index", "--", ".zed/logs/"]
    with suppress(OSError):
        result = subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if result.returncode in {0, 1}:
            return result.returncode == 0
    ignored = False
    for file, patterns in (
        (workspace / ".gitignore", {".zed", ".zed/logs", "logs"}),
        (workspace / ".zed" / ".gitignore", {"logs"}),
    ):
        for line in _text(file).splitlines():
            if line.removeprefix("!").strip("/") in patterns:
                ignored = not line.startswith("!")
    return ignored


def _write_scaffold(path: Path, content: str, *, force: bool) -> str:
    try:
        with path.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
        return "created"
    except FileExistsError:
        if not force:
            return "skipped"

    descriptor, name = mkstemp(prefix=f".{path.name}-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
        atomic_replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return "overwritten"


def init_workspace(
    workspace_path: str | Path, *, force: bool = False, dry_run: bool = False
) -> dict[str, Any]:
    """Plan or create Zed configuration for projects detected in a workspace."""
    workspace = validate_workspace_path(workspace_path)
    zed = workspace / ".zed"
    if not zed.resolve().is_relative_to(workspace):
        raise ValueError(f"Zed configuration directory is outside the workspace: {zed}")
    services = _detect_services(workspace)
    tasks_path = zed / "tasks.json"
    tasks = [{"label": service.label, **_launch_settings(service)} for service in services]
    task_ids = {service.id for service in services}
    if tasks_path.exists() and not force:
        task_ids = set()
        with suppress(OSError, ValueError):
            task_ids = set(_task_specs(tasks_path))
    planned = {}
    if services:
        planned = {"tasks.json": _json(tasks), "runner.toml": _runner_toml(services, task_ids)}
    if debug := [build_zed_debug_attach_config(service) for service in services if service.debug]:
        planned["debug.json"] = _json(debug)

    files = {}
    if planned and not dry_run:
        zed.mkdir(exist_ok=True)
    for name, content in planned.items():
        path = zed / name
        if dry_run:
            exists = path.exists() or path.is_symlink()
            status = ("overwritten" if force else "skipped") if exists else "created"
            files[f".zed/{name}"] = {"status": status, "content": content}
        else:
            files[f".zed/{name}"] = {"status": _write_scaffold(path, content, force=force)}
    return {
        "workspace": str(workspace),
        "dry_run": dry_run,
        "services": [service.id for service in services],
        "files": files,
        "gitignore_note": None if _logs_ignored(workspace) else _GITIGNORE_NOTE,
    }
