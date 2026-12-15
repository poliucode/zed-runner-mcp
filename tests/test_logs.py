from pathlib import Path

import pytest

from zed_runner_mcp.logs import LogHub, redact_secrets, strip_ansi


def test_secret_redaction_and_ansi() -> None:
    raw = (
        "\x1b[31mERROR\x1b[0m Bearer abc.def==\nAuthorization: Basic abc123\n"
        "Cookie: session=unseen; theme=safe\n"
        "api_key=apik token=tok password='two words' passwd=pwd secret=hidden\n"
        "jdbc:postgresql://joe:dbpw@127.0.0.1/db?user=alice&password=jdbcpass\n"
        "jdbc:oracle:thin:orauser/orapass@host:1521/db"
    )
    cleaned = redact_secrets(strip_ansi(raw))
    assert "ERROR Bearer [REDACTED]" in cleaned
    for secret in (
        "abc.def",
        "abc123",
        "unseen",
        "theme=safe",
        "apik",
        "=tok",
        "two words",
        "pwd",
        "hidden",
        "joe",
        "dbpw",
        "alice",
        "jdbcpass",
        "orauser",
        "orapass",
    ):
        assert secret not in cleaned
    assert "127.0.0.1/db" in cleaned
    assert strip_ansi("\x1b]8;;https://example.org\x1b\\link\x1b]8;;\x1b\\") == "link"


def test_tail_cursor_byte_budget_and_search(tmp_path: Path) -> None:
    hub = LogHub(tmp_path)
    path, mirror = hub.create_log(tmp_path, "api", "one", mirror=True)
    hub.append(path, "alpha\n\x1b[32mbeta\x1b[0m token=private", mirror_path=mirror)
    tail = hub.read_logs(path, run_id="one", tail_lines=1)
    assert tail.lines == ["beta token=[REDACTED]"]
    assert tail.total_lines == 2 and tail.truncated
    assert tail.next_cursor == path.stat().st_size
    assert mirror.read_bytes() == path.read_bytes()

    hub.append(path, "三\nfour\nfive")
    incremental = hub.read_logs(path, cursor=tail.next_cursor, max_bytes=8)
    assert incremental.lines == ["三", "four"]
    assert incremental.truncated
    assert hub.read_logs(path, cursor=incremental.next_cursor).lines == ["five"]
    assert hub.read_logs(path, cursor=path.stat().st_size).lines == []

    (match,) = hub.search_logs(path, r"\bbeta\b", context_lines=1)
    assert match.line_number == 2
    assert match.line == "beta token=[REDACTED]"
    assert match.context_before == ["alpha"] and match.context_after == ["三"]
    assert hub.search_logs(path, "private") == []


def test_error_windows_merge_and_stay_in_budget(tmp_path: Path) -> None:
    hub = LogHub(tmp_path)
    path, _ = hub.create_log(tmp_path, "build", "one")
    lines = [f"line {index:02d}" for index in range(40)]
    lines[6] = "ERROR compiler error"
    lines[10] = "Caused by: bad argument"
    hub.append(path, "\n".join(lines))
    result = hub.read_logs(path, mode="errors")
    assert result.lines == lines[3:23]
    assert len(result.lines) == len(set(result.lines))
    bounded = hub.read_logs(path, mode="errors", tail_lines=5, max_bytes=15)
    assert bounded.truncated and len(bounded.text.encode()) <= 15
    assert "Caused by" in bounded.text


@pytest.mark.parametrize(
    ("line", "is_error"),
    [
        ("INFO FailureAnalyzer registered", False),
        ("INFO DefaultFailureHandler initialized", False),
        ("INFO failover enabled", False),
        ("INFO failure retry interval configured", False),
        ("ERROR something broke", True),
        ("SEVERE: cannot connect", True),
        ("Traceback (most recent call last):", True),
        ("Caused by: bad input", True),
        ("java.lang.NullPointerException: missing value", True),
        ("panic: invalid memory address", True),
        ("TypeError: undefined value", True),
        ("[FAIL] assertion", True),
        ("FAILED test_service", True),
        ("BUILD FAILURE", True),
    ],
)
def test_default_error_matches(tmp_path: Path, line: str, is_error: bool) -> None:
    hub = LogHub(tmp_path)
    path, _ = hub.create_log(tmp_path, "build", "one")
    hub.append(path, line)
    assert hub.read_logs(path, mode="errors").lines == ([line] if is_error else [])


def test_custom_error_regex_overrides_default(tmp_path: Path) -> None:
    hub = LogHub(tmp_path)
    path, _ = hub.create_log(tmp_path, "build", "one")
    hub.append(path, "ERROR ordinary diagnostic\nBUILD_BROKEN dependencies\n" + "context\n" * 15)
    assert hub.read_logs(path, mode="errors", tail_lines=1).lines == ["ERROR ordinary diagnostic"]
    custom = hub.read_logs(path, mode="errors", tail_lines=1, error_regex=r"^BUILD_BROKEN\b")
    assert custom.lines == ["BUILD_BROKEN dependencies"]


def test_retention_caps_and_cursors_survive_trim(tmp_path: Path) -> None:
    hub = LogHub(tmp_path, max_file_bytes=20, max_runs_per_service=2)
    path, _ = hub.create_log(tmp_path, "api", "one")
    hub.append(path, "abcde\nsecond\nthird")
    first = hub.read_logs(path)
    hub.append(path, "fourth")
    reopened = LogHub(tmp_path)
    added = reopened.read_logs(path, cursor=first.next_cursor)
    assert added.lines == ["fourth"]
    assert path.stat().st_size <= 20

    hub.create_log(tmp_path, "api", "two")
    latest, _ = hub.create_log(tmp_path, "api", "three")
    assert {p.stem for p in latest.parent.glob("*.log")} == {"two", "three"}
    hub.append(path, "cannot recreate this")
    assert not path.exists()
    hub.append(latest, "x" * 100)
    assert latest.stat().st_size <= 20
