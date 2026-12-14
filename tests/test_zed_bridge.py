import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from zed_runner_mcp import zed_bridge


@pytest.fixture
def zed_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    profile = tmp_path / "test Zed profile"
    profile.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("ZED_CONFIG_DIR", str(profile))
    monkeypatch.setenv("ZED_DATA_DIR", str(profile))
    monkeypatch.setenv("ZED_LOG_FILE", str(profile / "Zed.log"))
    monkeypatch.setenv("ZED_CLI_PATH", str(profile / "zed executable.exe"))
    return profile


def _make_db(profile: Path, channel: str, rows: list[tuple], trusted: list[tuple]) -> Path:
    path = profile / "db" / f"0-{channel}" / "db.sqlite"
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE workspaces (
                workspace_id INTEGER PRIMARY KEY, paths TEXT, paths_order TEXT,
                remote_connection_id INTEGER, timestamp TEXT
            );
            CREATE TABLE trusted_worktrees (
                trust_id INTEGER PRIMARY KEY, absolute_path TEXT,
                connection_kind TEXT, host TEXT, user TEXT, port INTEGER
            );
        """)
        db.executemany("INSERT INTO workspaces VALUES (?, ?, ?, ?, ?)", rows)
        db.executemany(
            "INSERT INTO trusted_worktrees(absolute_path, host) VALUES (?, ?)",
            trusted,
        )
    return path


def test_discover_workspace_channels_read_only(tmp_path: Path, zed_profile: Path) -> None:
    repo = tmp_path / "trusted" / "api"
    other = tmp_path / "trusted" / "web"
    (repo / ".zed").mkdir(parents=True)
    (other / ".zed").mkdir(parents=True)
    (repo / ".zed" / "tasks.json").write_text("[]", encoding="utf-8")
    (other / ".zed" / "runner.toml").touch()
    stable = _make_db(
        zed_profile,
        "stable",
        [
            (1, f"{repo}\n{other}", f"{other}\n{repo}", None, "2026-09-01 09:00:00"),
            (2, str(tmp_path), None, None, "2026-09-01 08:00:00"),
        ],
        [(str(repo.parent), None), (str(tmp_path), "remote-host")],
    )
    preview = _make_db(
        zed_profile,
        "preview",
        [
            (4, "/opt/remote/project", None, 42, "2026-09-02 09:00:00"),
        ],
        [],
    )
    before = {path: path.read_bytes() for path in (stable, preview)}
    found = zed_bridge.discover_zed_workspaces()
    assert [item.workspace_id for item in found] == [4, 1, 2]
    remote, trusted, untrusted = found
    assert remote.channel == "preview" and remote.trusted is None
    assert trusted.paths == [str(other), str(repo)] and trusted.trusted is True
    assert trusted.has_tasks_json and trusted.has_runner_toml
    assert untrusted.trusted is False
    assert zed_bridge.discover_zed_workspaces(limit=1) == [remote]
    for path, original in before.items():
        assert path.read_bytes() == original
        assert list(path.parent.iterdir()) == [path]


def test_discover_workspace_numeric_paths_order(tmp_path: Path, zed_profile: Path) -> None:
    first = tmp_path / "one"
    second = tmp_path / "two"
    first.mkdir()
    second.mkdir()
    _make_db(
        zed_profile,
        "stable",
        [
            (1, f"{first}\n{second}", "1,0", None, "2026-12-14 14:34:29"),
            (2, str(first), "0", None, "2026-12-14 09:51:06"),
        ],
        [(str(tmp_path), None)],
    )
    found = zed_bridge.discover_zed_workspaces()
    assert [item.workspace_id for item in found] == [1, 2]
    assert found[0].paths == [str(second), str(first)]
    assert found[1].paths == [str(first)]
    assert all(item.trusted is True for item in found)


def test_discovery_reads_committed_wal_without_creating_sidecars(
    tmp_path: Path,
    zed_profile: Path,
) -> None:
    path = _make_db(zed_profile, "stable", [], [])
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA wal_autocheckpoint = 0")
        db.execute(
            "INSERT INTO workspaces VALUES (1, ?, NULL, NULL, '2026-09-01')",
            (str(tmp_path),),
        )
        db.commit()
        before = {file.name: file.read_bytes() for file in path.parent.iterdir()}
        (workspace,) = zed_bridge.discover_zed_workspaces()
        assert workspace.paths == [str(tmp_path)]
        assert {file.name: file.read_bytes() for file in path.parent.iterdir()} == before


def test_missing_or_unavailable_database(zed_profile: Path) -> None:
    assert zed_bridge.discover_zed_workspaces() == []
    bad = zed_profile / "db" / "0-nightly" / "db.sqlite"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"unreadable SQLite database")
    assert zed_bridge.discover_zed_workspaces() == []


def test_settings_and_log_redaction(zed_profile: Path) -> None:
    (zed_profile / "settings.json").write_text(
        """
        {
          // Zed allows JSONC.
          "context_servers": {
            "stdio": {"command":"example", "args":["--test"], "env":{"API_KEY":"local-key"}},
            "remote": {"url":"https://example.test/mcp", "enabled":false, "headers":{
              "Authorization":"Bearer remote-key", "X-Custom":"header-key",
            }},
          },
          "agent_servers": {"demo":{"type":"custom", "command":"agent",
            "env":{"ACCESS":"agent-key"}, "options":{"headers":{"Cookie":"agent-cookie"}},
          }},
        }
    """,
        encoding="utf-8",
    )
    inspection = zed_bridge.inspect_zed_config()
    local, remote = inspection["context_servers"]
    assert local.kind == "local" and local.env_keys == ["API_KEY"]
    assert local.redacted_env == {"API_KEY": "[REDACTED]"}
    assert remote.kind == "remote" and remote.enabled is False
    assert remote.redacted_headers == {"Authorization": "[REDACTED]", "X-Custom": "[REDACTED]"}
    assert inspection["agent_servers"]["demo"]["env"] == {"ACCESS": "[REDACTED]"}
    for secret in ("local-key", "remote-key", "header-key", "agent-key", "agent-cookie"):
        assert secret not in repr(inspection)

    (zed_profile / "Zed.log").write_text(
        "2026-09-01T01:00:00Z INFO [mcp] SERVICE passed\n"
        "2026-09-01 01:00:01+02:00 ERROR [mcp] service failed token=service-key\n"
        "2026-09-01T01:00:02Z ERROR [mcp] different error\n",
        encoding="utf-8",
    )
    result = zed_bridge.read_zed_logs(level="error", query="SERVICE")
    assert len(result.lines) == 1 and result.text.endswith("token=[REDACTED]")
    assert result.total_lines == 3
    assert len(zed_bridge.read_zed_logs(max_bytes=17).text.encode()) <= 17


def test_open_in_zed_uses_argv(
    tmp_path: Path,
    zed_profile: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def popen(args: list[str], **options) -> SimpleNamespace:
        calls.append((args, options))
        return SimpleNamespace(pid=7)

    monkeypatch.setattr(zed_bridge.subprocess, "Popen", popen)
    target = tmp_path / "-name & with spaces.txt"
    assert zed_bridge.detect_zed_paths()["data_dir"] == zed_profile
    assert zed_bridge.open_in_zed(target, line=42) == {
        "path": str(target.resolve()),
        "line": 42,
        "pid": 7,
    }
    args, options = calls[0]
    assert args == [str(zed_profile / "zed executable.exe"), f"{target.resolve()}:42"]
    assert not options.get("shell", False)
    with pytest.raises(ValueError, match="positive"):
        zed_bridge.open_in_zed(target, line=0)
