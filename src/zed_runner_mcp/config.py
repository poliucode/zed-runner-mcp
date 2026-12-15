"""Load and merge Zed tasks and workspace runner configuration."""

import json
import os
import re
import tomllib
import unicodedata
from contextlib import suppress
from pathlib import Path
from typing import Any

from .jsonc import load_jsonc_file
from .models import ServiceSpec

_VARIABLE = re.compile(r"\$\{([A-Za-z_]\w*)(?::-([^}]*))?\}|\$(ZED_WORKTREE_ROOT)\b")
_ENV_LINE = re.compile(r"(?:export\s+)?([A-Za-z_]\w*)\s*=\s*(.*)")
_ENV_QUOTED = re.compile(r"""("(?:[^"\\]|\\.)*"|'[^']*')\s*(?:#.*)?$""")
_WINDOWS_RESERVED = re.compile(r"(?i:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])")

_SPRING_CONTEXT_KEY = "server.servlet.context-path"
_SPRING_PROPERTY = re.compile(r"\s*server\.servlet\.context-path(?:\s*[:=]\s*|\s+)(.*)")
_SPRING_PLACEHOLDER = re.compile(r"\$\{[^}:]+(?::([^}]*))?\}")
_SPRING_TOKEN = re.compile(
    r""" "(?:[^"\\]|\\.)*" | '(?:[^']|'')*' | \$\{[^}]*\} | ([{},#]) """, re.X
)


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] in "'\"" and value[-1] == value[0]:
        return value[1:-1]
    return value


def _spring_line(raw_line: str) -> str:
    comment = next(
        (token.start() for token in _SPRING_TOKEN.finditer(raw_line) if token[1] == "#"),
        len(raw_line),
    )
    return raw_line[:comment].rstrip()


def _flow_context_path(value: str, prefix: str) -> str | None:
    parents = [prefix] if prefix else []
    start = 1
    for token in _SPRING_TOKEN.finditer(value, start):
        delimiter = token[1]
        if delimiter is None:
            continue
        key, _, scalar = value[start:token.start()].partition(":")
        key = _unquote(key)
        if delimiter == "{":
            parents.append(key)
        else:
            if ".".join([*parents, key]) == _SPRING_CONTEXT_KEY:
                return scalar
            if delimiter == "}" and parents:
                parents.pop()
        start = token.end()
    return None


def _yaml_context_path(text: str) -> str | None:
    parents: list[tuple[int, str]] = []
    for raw_line in text.splitlines():
        line = _spring_line(raw_line)
        if not line:
            continue
        if line in {"---", "..."}:
            parents.clear()
            continue
        if line.startswith("{"):
            found = _flow_context_path(line, "")
            if found is not None:
                return found
            continue
        indent = len(line) - len(line.lstrip())
        while parents and parents[-1][0] >= indent:
            parents.pop()
        key, separator, value = line.lstrip().partition(":")
        if not separator:
            continue
        key, value = _unquote(key), value.strip()
        path = ".".join([*(name for _, name in parents), key])
        if path == _SPRING_CONTEXT_KEY:
            return value
        if not value:
            parents.append((indent, key))
        elif path in {"server", "server.servlet"} and value.startswith("{"):
            found = _flow_context_path(value, path)
            if found is not None:
                return found
    return None


def normalize_base_path(value: str | None) -> str:
    """Make a context path suitable for appending to a service URL."""
    path = (value or "").strip().strip("/")
    return f"/{path}" if path else ""


def detect_spring_context_path(project_dir: Path) -> str | None:
    """Look for a Spring Boot servlet context path, preferring base configuration."""
    resources = project_dir / "src" / "main" / "resources"
    base = [resources / f"application.{suffix}" for suffix in ("properties", "yml", "yaml")]
    profiles: list[Path] = []
    with suppress(OSError):
        profiles = sorted(
            file for file in resources.glob("application-*")
            if file.suffix in {".properties", ".yml", ".yaml"}
        )
    for file in [*base, *profiles]:
        try:
            text = file.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            continue
        if file.suffix == ".properties":
            value = next(
                (
                    match[1]
                    for line in text.splitlines()
                    if (match := _SPRING_PROPERTY.fullmatch(_spring_line(line)))
                ),
                None,
            )
        else:
            value = _yaml_context_path(text)
        if value is not None:
            value = _SPRING_PLACEHOLDER.sub(lambda match: match[1] or "", _unquote(value))
            return normalize_base_path(_unquote(value)) or None
    return None


def validate_workspace_path(path: str | Path, allowed_roots: list[Path] | None = None) -> Path:
    """Resolve aliases and reject missing directories and paths outside the allowed roots."""
    resolved = Path(path).expanduser().resolve()
    if not resolved.is_dir():
        raise NotADirectoryError(f"Workspace is not a directory: {resolved}")
    if allowed_roots is not None and not any(
        resolved.is_relative_to(root.expanduser().resolve()) for root in allowed_roots
    ):
        raise ValueError(f"Workspace is outside the allowed roots: {resolved}")
    return resolved


def _table(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a table")
    return value


def _tasks(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        if "tasks" in value:
            value = value["tasks"]
        elif "command" in value or "label" in value:
            value = [value]
        else:
            value = [{"label": label, **_table(task, label)} for label, task in value.items()]
    if not isinstance(value, list):
        raise ValueError("tasks.json must contain an array or object of tasks")
    return [_table(task, "task") for task in value]


def _task_id(label: str) -> str:
    ascii_label = unicodedata.normalize("NFKD", label).encode("ascii", "ignore").decode()
    base = re.sub(r"[^a-z0-9]+", "-", ascii_label.lower()).strip("-") or "task"
    return f"task-{base}" if _WINDOWS_RESERVED.fullmatch(base) else base


def _task_specs(path: Path) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    specs: dict[str, dict[str, Any]] = {}
    for task in _tasks(load_jsonc_file(path)):
        label = task.get("label")
        if not isinstance(label, str) or not label.strip():
            raise ValueError("Every Zed task needs a nonempty label")
        base = _task_id(label)
        service_id = base
        suffix = 2
        while service_id in specs:
            service_id = f"{base}-{suffix}"
            suffix += 1
        specs[service_id] = {**task, "id": service_id, "source": "tasks_json"}
    return specs


def _merge_tasks(
    tasks: dict[str, dict[str, Any]],
    overrides: dict[str, Any],
    *,
    strict: bool,
) -> dict[str, tuple[dict[str, Any], tuple[Any, ...]]]:
    specs = {
        service_id: (task, (task["env"],) if "env" in task else ())
        for service_id, task in tasks.items()
    }
    matched: set[str] = set()
    for service_id, raw_override in overrides.items():
        override = _table(raw_override, f"services.{service_id}")
        task_id = service_id
        if "task_label" in override:
            candidates = [
                key for key, task in tasks.items() if task["label"] == override["task_label"]
            ]
            if task_id not in candidates:
                if len(candidates) != 1:
                    raise ValueError(
                        f"services.{service_id}.task_label must identify a unique Zed task"
                    )
                task_id = candidates[0]
        task = tasks.get(task_id)
        if task is not None:
            if task_id in matched:
                raise ValueError(f"Zed task {task_id!r} has multiple runner overrides")
            matched.add(task_id)
            if service_id != task_id:
                if service_id in tasks or service_id in specs:
                    raise ValueError(f"Runner service ID {service_id!r} conflicts with a Zed task")
                del specs[task_id]

        base = task or {}
        merged = {**base, **override}
        for key in ("ready_check", "debug"):
            if key in base and key in override:
                merged[key] = {**_table(base[key], key), **_table(override[key], key)}
        if "extra_env" in base.get("debug", {}) and "extra_env" in override.get("debug", {}):
            merged["debug"]["extra_env"] = {
                **base["debug"]["extra_env"],
                **override["debug"]["extra_env"],
            }
        merged.update(
            id=service_id,
            source="merged" if task is not None else "runner_toml",
            allow_agent_control=(
                override.get("allow_agent_control") is True
                if strict
                else override.get("allow_agent_control", True)
            ),
        )
        env_layers = tuple(layer["env"] for layer in (base, override) if "env" in layer)
        specs[service_id] = merged, env_layers
    return specs


def _expand(value: Any, env: dict[str, str], workspace: Path) -> Any:
    if isinstance(value, str):

        def substitute(match: re.Match[str]) -> str:
            name, default, bare_name = match.groups()
            if (name or bare_name) == "ZED_WORKTREE_ROOT":
                return str(workspace)
            found = env.get(name)
            if default is not None and not found:
                return default
            return match[0] if found is None else found

        return _VARIABLE.sub(substitute, value)
    if isinstance(value, list):
        return [_expand(item, env, workspace) for item in value]
    if isinstance(value, dict):
        return {key: _expand(item, env, workspace) for key, item in value.items()}
    return value


def _load_env_file(path: Path, inherited: dict[str, str], workspace: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for number, raw_line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _ENV_LINE.fullmatch(line)
        if match is None:
            raise ValueError(f"Invalid environment assignment in {path}:{number}")
        key, value = match.groups()
        if value.startswith(("'", '"')):
            quoted = _ENV_QUOTED.fullmatch(value)
            if quoted is None:
                raise ValueError(f"Unclosed or invalid quoted value in {path}:{number}")
            literal = quoted[1]
            if literal.startswith("'"):
                env[key] = literal[1:-1]
                continue
            value = json.loads(literal)
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
        env[key] = _expand(value, {**inherited, **env}, workspace)
    return env


def _build_service(
    data: dict[str, Any],
    env_layers: tuple[Any, ...],
    runner: dict[str, Any],
    workspace: Path,
    strict: bool,
) -> ServiceSpec:
    data = dict(data)
    data.setdefault("label", data["id"])
    data.setdefault("mirror_log_to_zed", runner.get("mirror_log_to_zed", False))
    if strict and data["source"] == "tasks_json":
        data["allow_agent_control"] = False
    lookup_env = dict(os.environ)
    explicit_env: dict[str, str] = {}
    env_file = data.get("env_file", runner.get("env_file"))
    if env_file is None and (workspace / ".env").is_file():
        env_file = ".env"
    if env_file is not None:
        env_path = workspace / Path(_expand(env_file, lookup_env, workspace)).expanduser()
        explicit_env.update(_load_env_file(env_path, lookup_env, workspace))
        lookup_env.update(explicit_env)
        data["env_file"] = str(env_path.resolve())
    for layer in env_layers:
        service_env = _table(layer, "env")
        expanded = _expand(service_env, {**lookup_env, **service_env}, workspace)
        explicit_env.update(expanded)
        lookup_env.update(expanded)
    data["env"] = explicit_env
    for key in ("command", "args", "cwd", "before_start", "base_path", "urls", "url_host"):
        if key in data:
            data[key] = _expand(data[key], lookup_env, workspace)
    data["cwd"] = str((workspace / Path(data.get("cwd") or ".").expanduser()).resolve())
    if ready := data.get("ready_check"):
        data["ready_check"] = {
            **ready,
            "http_url": _expand(ready.get("http_url"), lookup_env, workspace),
        }
    if debug := data.get("debug"):
        debug_env = _table(debug.get("extra_env", {}), "debug.extra_env")
        debug_env = _expand(debug_env, {**lookup_env, **debug_env}, workspace)
        debug_lookup = {**lookup_env, **debug_env}
        data["debug"] = {
            **debug,
            "extra_env": debug_env,
            "extra_args": _expand(debug.get("extra_args", []), debug_lookup, workspace),
        }
    hook = data.get("before_start")
    if isinstance(hook, (str, dict)):
        data["before_start"] = [hook]
    return ServiceSpec.model_validate(data)


def load_workspace_services(
    workspace_path: str | Path,
    *,
    strict_allowlist: bool = False,
) -> list[ServiceSpec]:
    """Discover Zed tasks and apply runner options, including the agent allowlist."""
    workspace = validate_workspace_path(workspace_path)
    zed = workspace / ".zed"
    tasks = _task_specs(zed / "tasks.json")
    runner_path = zed / "runner.toml"
    config: dict[str, Any] = {}
    if runner_path.is_file():
        with runner_path.open("rb") as source:
            config = tomllib.load(source)
    runner = _table(config.get("runner", {}), "runner")
    overrides = _table(config.get("services", {}), "services")
    strict = strict_allowlist or runner.get("strict_allowlist") is True
    specs = _merge_tasks(tasks, overrides, strict=strict)
    return [
        _build_service(data, env_layers, runner, workspace, strict)
        for data, env_layers in specs.values()
    ]


def build_zed_debug_attach_config(service: ServiceSpec) -> dict[str, Any]:
    """Build an attach entry for the service's debug adapter."""
    debug = service.debug
    command = re.split(r"[/\\]", service.command.lower())[-1].removesuffix(".exe")
    adapter_key = debug.adapter_type.lower() if debug and debug.adapter_type else command
    if debug is None or debug.adapter_type is None:
        if command.startswith("python") or command in {"py", "uv", "pyright"}:
            adapter_key = "python"
        elif command in {"java", "javaw", "mvn", "mvn.cmd", "gradle", "gradlew", "gradlew.bat"}:
            adapter_key = "java"
        elif command in {"node", "npm", "npm.cmd", "npx", "pnpm", "yarn", "bun"}:
            adapter_key = "node"
    adapters = {
        "java": ("Java", 5005, "java"),
        "jdwp": ("Java", 5005, "java"),
        "node": ("JavaScript", 9229, "node"),
        "javascript": ("JavaScript", 9229, "node"),
        "python": ("Debugpy", 5678, "python"),
        "debugpy": ("Debugpy", 5678, "python"),
        "go": ("Delve", 2345, "go"),
        "dlv": ("Delve", 2345, "go"),
        "delve": ("Delve", 2345, "go"),
    }
    generic = debug.adapter_type if debug and debug.adapter_type else "Generic"
    adapter, port, kind = adapters.get(adapter_key, (generic, None, "generic"))
    if debug and debug.port is not None:
        port = debug.port
    entry: dict[str, Any] = {
        "label": f"Attach to {service.label}",
        "adapter": adapter,
        "request": (debug.request_name if debug else None) or "attach",
    }
    if port is None:
        return entry
    host = "127.0.0.1"
    if kind == "java":
        entry.update(hostName=host, port=port)
    elif kind == "node":
        entry.update(address=host, port=port, type="pwa-node")
    elif kind == "python":
        entry.update(connect={"host": host, "port": port})
    else:
        entry.update(tcp_connection={"host": host, "port": port})
        if kind == "go":
            entry["mode"] = "remote"
    return entry
