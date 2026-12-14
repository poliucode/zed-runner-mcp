"""Read Zed diagnostics and open paths with its CLI."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, TypedDict

from .jsonc import load_jsonc_file
from .logs import _read_log, redact_secrets
from .models import LogReadResult, ZedContextServerInfo, ZedWorkspaceInfo

_CHANNELS = ("stable", "preview", "nightly")
_LOG_LEVEL = re.compile(
    r"^\s*(?:\d{4}-\d{2}-\d{2}[T ]\S+\s+)?\[?"
    r"(?P<level>TRACE|DEBUG|INFO|WARN(?:ING)?|ERROR|FATAL)\b",
    re.IGNORECASE,
)


class ZedPaths(TypedDict):
    config_dir: Path
    data_dir: Path
    log_file: Path
    cli_path: Path | None


def detect_zed_paths() -> ZedPaths:
    """Find Zed's configuration, data, logs, and CLI without creating directories."""
    home = Path.home()
    candidates: list[Path] = []
    if sys.platform == "win32":
        local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
        roaming = Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming")
        config, data = roaming / "Zed", local / "Zed"
        log = data / "logs" / "Zed.log"
        candidates = [local / "Programs" / "Zed" / "Zed.exe", data / "zed.exe"]
        commands = ("zed.exe", "Zed.exe")
    elif sys.platform == "darwin":
        data = home / "Library" / "Application Support" / "Zed"
        config = home / ".config" / "zed"
        if not (config / "settings.json").is_file() and (data / "settings.json").is_file():
            config = data
        log = home / "Library" / "Logs" / "Zed" / "Zed.log"
        candidates = [Path("/Applications/Zed.app/Contents/MacOS/cli")]
        commands = ("zed",)
    else:
        config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "zed"
        data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share") / "zed"
        log = data / "logs" / "Zed.log"
        commands = ("zed",)

    config = Path(os.environ.get("ZED_CONFIG_DIR") or config).expanduser()
    if overridden_data := os.environ.get("ZED_DATA_DIR"):
        data = Path(overridden_data).expanduser()
        log = data / "logs" / "Zed.log"
    log = Path(os.environ.get("ZED_LOG_FILE") or log).expanduser()
    if "ZED_LOG_FILE" not in os.environ and not log.is_file() and (data / "Zed.log").is_file():
        log = data / "Zed.log"

    cli: Path | None = None
    if override := os.environ.get("ZED_CLI_PATH"):
        cli = Path(shutil.which(override) or override).expanduser()
    else:
        for name in commands:
            if discovered := shutil.which(name):
                cli = Path(discovered)
                break
        if cli is None:
            cli = next((path for path in candidates if path.is_file()), None)
    return {"config_dir": config, "data_dir": data, "log_file": log, "cli_path": cli}


def _decode_paths(value: Any) -> list[str]:
    if isinstance(value, bytes):
        value = value.decode(errors="replace")
    if not isinstance(value, str) or not value:
        return []
    if value.startswith("["):
        with suppress(json.JSONDecodeError):
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return [path for path in parsed if isinstance(path, str) and path]
    return [path for path in value.replace("\x00", "\n").split("\n") if path]


def _order_paths(paths: list[str], order_value: Any) -> list[str]:
    """Apply Zed's paths_order (either 0-based index list like '1,0' or legacy path list)."""
    if not paths or not order_value:
        return paths
    raw_order = (
        order_value.decode(errors="replace")
        if isinstance(order_value, bytes)
        else order_value
    )
    if isinstance(raw_order, str):
        tokens = [
            tok.strip()
            for tok in raw_order.replace("\x00", ",").replace("\n", ",").split(",")
            if tok.strip()
        ]
        if tokens and all(tok.isdigit() for tok in tokens):
            indices = [int(tok) for tok in tokens]
            if all(0 <= idx < len(paths) for idx in indices):
                seen: set[int] = set()
                ordered: list[str] = []
                for idx in indices:
                    if idx not in seen:
                        seen.add(idx)
                        ordered.append(paths[idx])
                for idx, item in enumerate(paths):
                    if idx not in seen:
                        ordered.append(item)
                return ordered
    decoded_order = _decode_paths(raw_order)
    if decoded_order and any(item in paths for item in decoded_order):
        return decoded_order
    return paths


def _trusted_paths(db: sqlite3.Connection) -> list[Path] | None:
    try:
        rows = db.execute("SELECT * FROM trusted_worktrees")
        paths = []
        for row in rows:
            values = dict(row)
            if (
                values.get("host") is not None
                or values.get("host_name") is not None
                or values.get("trusted", 1) == 0
            ):
                continue
            path = values.get("absolute_path") or values.get("path") or values.get("worktree_path")
            if isinstance(path, str) and Path(path).is_absolute():
                paths.append(Path(path).resolve())
        return paths
    except (sqlite3.Error, OSError):
        return None


@contextmanager
def _readonly_database(path: Path) -> Iterator[sqlite3.Connection]:
    """Open a checkpointed DB or make a private snapshot of a live WAL database."""
    wal = path.with_name(f"{path.name}-wal")
    if not wal.is_file():
        uri = f"{path.resolve().as_uri()}?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as db:
            yield db
        return

    # SQLite can create or update a shared-memory index even for a read-only WAL
    # connection. Let it build that index beside a private copy of the DB and WAL.
    with TemporaryDirectory(prefix="zed-runner-db-") as directory:
        snapshot = Path(directory) / path.name
        sources = (path, wal)
        for _ in range(3):
            before = [source.stat() for source in sources]
            for source in sources:
                shutil.copyfile(source, snapshot.with_name(source.name))
            after = [source.stat() for source in sources]
            if all(
                (old.st_ino, old.st_size, old.st_mtime_ns)
                == (new.st_ino, new.st_size, new.st_mtime_ns)
                for old, new in zip(before, after, strict=True)
            ):
                break
        else:
            raise sqlite3.OperationalError("Zed database changed during snapshot")
        with closing(sqlite3.connect(f"{snapshot.as_uri()}?mode=ro", uri=True, timeout=0.1)) as db:
            yield db


def _channel_workspaces(path: Path, channel: str, limit: int) -> list[ZedWorkspaceInfo]:
    if not path.is_file():
        return []
    try:
        with _readonly_database(path) as db:
            db.row_factory = sqlite3.Row
            trusted_paths = _trusted_paths(db)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(workspaces)")}
            order = "ORDER BY timestamp DESC" if "timestamp" in columns else ""
            rows = db.execute(f"SELECT * FROM workspaces {order}")
            workspaces: list[ZedWorkspaceInfo] = []
            for row in rows:
                values = dict(row)
                raw_paths = _decode_paths(
                    values.get("paths")
                    or values.get("identity_paths")
                    or values.get("local_paths_array")
                    or values.get("local_paths")
                    or values.get("workspace_location")
                )
                paths = _order_paths(raw_paths, values.get("paths_order"))
                if not paths:
                    continue
                remote = any(
                    values.get(column) is not None
                    for column in (
                        "remote_connection_id",
                        "ssh_connection_id",
                        "remote_project_id",
                    )
                )
                local = [Path(item).resolve() for item in paths if Path(item).is_absolute()]
                trusted = None
                if not remote and trusted_paths is not None:
                    trusted = (
                        bool(local)
                        and len(local) == len(paths)
                        and all(
                            any(root.is_relative_to(trusted_path) for trusted_path in trusted_paths)
                            for root in local
                        )
                    )
                timestamp = values.get("timestamp")
                workspaces.append(
                    ZedWorkspaceInfo(
                        workspace_id=values.get("workspace_id", values.get("id")),
                        paths=paths,
                        channel=channel,
                        timestamp=str(timestamp) if timestamp is not None else None,
                        trusted=trusted,
                        has_tasks_json=not remote
                        and any((root / ".zed" / "tasks.json").is_file() for root in local),
                        has_runner_toml=not remote
                        and any((root / ".zed" / "runner.toml").is_file() for root in local),
                    )
                )
                if len(workspaces) >= limit:
                    break
            return workspaces
    except (sqlite3.Error, OSError, ValueError):
        return []


def discover_zed_workspaces(limit: int = 30) -> list[ZedWorkspaceInfo]:
    """Read recent local and remote workspace entries across Zed release channels."""
    if limit <= 0:
        return []
    db_dir = detect_zed_paths()["data_dir"] / "db"
    workspaces = [
        item
        for channel in _CHANNELS
        for item in _channel_workspaces(db_dir / f"0-{channel}" / "db.sqlite", channel, limit)
    ]
    return sorted(workspaces, key=lambda item: item.timestamp or "", reverse=True)[:limit]


def read_zed_logs(
    tail_lines: int = 100,
    level: str | None = None,
    query: str | None = None,
    max_bytes: int = 32768,
) -> LogReadResult:
    """Read a redacted Zed log tail filtered by level or case-insensitive substring."""
    level = level.upper().replace("WARNING", "WARN") if level else None
    query = query.casefold() if query else None

    def matches(line: str) -> bool:
        if level is not None:
            found = _LOG_LEVEL.match(line)
            if found is None or found["level"].upper().replace("WARNING", "WARN") != level:
                return False
        return query is None or query in line.casefold()

    return _read_log(
        detect_zed_paths()["log_file"],
        run_id="zed",
        tail_lines=tail_lines,
        max_bytes=max_bytes,
        predicate=matches,
    )


def _mask_mapping(value: Any) -> dict[str, str]:
    return dict.fromkeys(value, "[REDACTED]") if isinstance(value, dict) else {}


def _redact_server_config(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _mask_mapping(item)
            if key.lower() in {"env", "headers"}
            else _redact_server_config(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_server_config(item) for item in value]
    return redact_secrets(value) if isinstance(value, str) else value


def inspect_zed_config() -> dict[str, Any]:
    """Inspect settings and mask all values belonging to server env and header maps."""
    path = detect_zed_paths()["config_dir"] / "settings.json"
    settings = load_jsonc_file(path) if path.is_file() else {}
    contexts = []
    for name, raw in settings.get("context_servers", {}).items():
        if not isinstance(raw, dict):
            continue
        server = _redact_server_config(raw)
        env = server.get("env") or {}
        contexts.append(
            ZedContextServerInfo(
                name=name,
                kind="remote" if server.get("url") else "local",
                command=server.get("command"),
                args=server.get("args") or [],
                url=server.get("url"),
                env_keys=sorted(env),
                redacted_env=env,
                redacted_headers=server.get("headers") or {},
                enabled=server.get("enabled"),
            )
        )
    return {
        "settings_path": str(path),
        "context_servers": contexts,
        "agent_servers": _redact_server_config(settings.get("agent_servers", {})),
    }


def open_in_zed(target_path: str | Path, line: int | None = None) -> dict[str, Any]:
    """Request that Zed open an absolute path using a shell-free CLI invocation."""
    target = Path(target_path).expanduser().resolve()
    if line is not None and line < 1:
        raise ValueError("Line number must be positive")
    cli = detect_zed_paths()["cli_path"]
    if cli is None:
        raise FileNotFoundError("Zed CLI was not found")
    if os.name == "nt" and cli.suffix.lower() in {".cmd", ".bat"}:
        raise ValueError("ZED_CLI_PATH must point to a native executable")
    argument = str(target) if line is None else f"{target}:{line}"
    process = subprocess.Popen(
        [str(cli), argument],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return {"path": str(target), "line": line, "pid": process.pid}
