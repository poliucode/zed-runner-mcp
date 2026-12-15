"""Bounded service logs with incremental reads and redacted diagnostics."""

import hashlib
import os
import re
from collections.abc import Callable
from pathlib import Path
from threading import RLock

from ._ipc import atomic_replace
from .models import LogReadResult, LogSearchMatch

_ANSI = re.compile(
    r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)"
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|\x1b[@-_]"
)
_HEADER = re.compile(r"(?im)(?<![\w-])((?:proxy-)?authorization|(?:set-)?cookie)([ \t]*:)[^\r\n]*")
_BEARER = re.compile(r"(?i)\b(Bearer)[ \t]+[^\s\"',;<>]+")
_ASSIGNMENT = re.compile(
    r"""(?i)(?<![\w-])(api[_-]?key|token|password|passwd|secret)([ \t]*=[ \t]*)"""
    r"""(?:"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*'|[^\s&;,)}\]]+)"""
)
_JDBC_USER = re.compile(r"(?i)(jdbc:[^\s]*?[?;&](?:user|username)=)[^&;\s\"']+")
_JDBC_AUTHORITY = re.compile(r"(?i)(jdbc:[\w:+.-]+://)[^/@\s:]+:[^/@\s]+@")
_ORACLE_AUTH = re.compile(r"(?i)(jdbc:oracle:thin:)[^\s/@]+/[^\s@]+@")
_ERROR = re.compile(
    r"\b(?:ERROR|FATAL|SEVERE|CRITICAL|Traceback|FAIL(?:ED|URE)?)\b"
    r"|\b(?:Caused by|panic):"
    r"|\b(?:[A-Za-z_][A-Za-z0-9_.$]*)?(?:Exception|Error)\b(?=:|\s|$)"
)
_COMPONENT = re.compile(r"[A-Za-z0-9_-]+")
_RESERVED = re.compile(r"(?i:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])")
_REDACTED = "[REDACTED]"


def strip_ansi(text: str) -> str:
    """Remove ANSI color, control, and hyperlink sequences."""
    return _ANSI.sub("", text)


def redact_secrets(text: str) -> str:
    """Mask common authorization headers, secret assignments, and JDBC credentials."""
    text = _HEADER.sub(rf"\1\2 {_REDACTED}", text)
    text = _BEARER.sub(rf"\1 {_REDACTED}", text)
    text = _JDBC_AUTHORITY.sub(rf"\1{_REDACTED}:{_REDACTED}@", text)
    text = _ORACLE_AUTH.sub(rf"\1{_REDACTED}/{_REDACTED}@", text)
    text = _JDBC_USER.sub(rf"\1{_REDACTED}", text)
    return _ASSIGNMENT.sub(rf"\1\2{_REDACTED}", text)


def _clean(text: str, strip: bool, redact: bool) -> str:
    if strip:
        text = strip_ansi(text)
    if not redact:
        return text
    # Color changes sometimes split a credential. Preserve escapes on unchanged lines.
    plain = text if strip else strip_ansi(text)
    masked = redact_secrets(plain)
    return text if masked == plain else masked


def _log_bytes(log_path: Path) -> bytes:
    try:
        return log_path.read_bytes()
    except FileNotFoundError:
        return b""


def _offset_path(log_path: Path) -> Path:
    return log_path.with_name(f".{log_path.name}.cursor")


def _offset(log_path: Path) -> int:
    try:
        return int(_offset_path(log_path).read_text(encoding="ascii"))
    except (FileNotFoundError, ValueError):
        return 0


def _error_indices(lines: list[str], pattern: re.Pattern[str]) -> list[int]:
    """Merge windows around matching lines and return each selected index once."""
    selected: list[int] = []
    end = 0
    for index, line in enumerate(lines):
        if pattern.search(line):
            start = max(end, index - 3)
            end = min(len(lines), index + 13)
            selected.extend(range(start, end))
    return selected


def _fit_lines(
    lines: list[str],
    indices: list[int],
    max_bytes: int,
    *,
    newest_first: bool,
) -> tuple[list[str], int, bool]:
    output: list[str] = []
    budget = max_bytes
    for index in reversed(indices) if newest_first else indices:
        line = lines[index]
        encoded = line.encode("utf-8")
        separator = int(bool(output))
        if len(encoded) + separator > budget:
            if output or budget == 0:
                break
            fragment = encoded[-budget:] if newest_first else encoded[:budget]
            return [fragment.decode("utf-8", errors="ignore")], 1, True
        output.append(line)
        budget -= len(encoded) + separator
    if newest_first:
        output.reverse()
    return output, len(output), len(output) < len(indices)


def _read_log(
    log_path: Path,
    *,
    run_id: str = "",
    cursor: int | None = None,
    tail_lines: int = 100,
    max_bytes: int = 32768,
    mode: str = "raw",
    strip_ansi_codes: bool = True,
    redact: bool = True,
    predicate: Callable[[str], bool] | None = None,
    error_regex: str | None = None,
) -> LogReadResult:
    if mode not in {"raw", "errors"}:
        raise ValueError(f"Unknown log read mode: {mode}")
    if tail_lines < 0 or max_bytes < 0 or (cursor is not None and cursor < 0):
        raise ValueError("Log limits and cursor must be nonnegative")

    base = _offset(log_path)
    data = _log_bytes(log_path)
    chunks = data.split(b"\n")
    if chunks[-1] == b"":
        chunks.pop()
    lines: list[str] = []
    ends: list[int] = []
    end = base
    first = 0
    for index, chunk in enumerate(chunks):
        if cursor is not None and end < cursor:
            first = index + 1
        terminated = index < len(chunks) - 1 or data.endswith(b"\n")
        end += len(chunk) + int(terminated)
        ends.append(end)
        lines.append(
            _clean(chunk.removesuffix(b"\r").decode(errors="replace"), strip_ansi_codes, redact)
        )

    pattern = _ERROR
    if mode == "errors":
        if error_regex is not None:
            pattern = re.compile(error_regex)
        indices = [index for index in _error_indices(lines, pattern) if index >= first]
    else:
        indices = list(range(first, len(lines)))
    if predicate is not None:
        indices = [index for index in indices if predicate(lines[index])]

    is_tail = cursor is None
    limited = indices[-tail_lines:] if is_tail and tail_lines else indices[:tail_lines]
    output, count, byte_truncated = _fit_lines(lines, limited, max_bytes, newest_first=is_tail)
    context_truncated = False
    if is_tail and mode == "errors" and tail_lines and max_bytes and indices:
        last_error = next(
            (index for index in reversed(indices) if pattern.search(lines[index])), None
        )
        if last_error is not None and last_error not in limited[len(limited) - count :]:
            # Keep an error visible when the post-error context would fill the entire tail.
            through_error = [index for index in indices if index <= last_error]
            if len(lines[last_error].encode()) > max_bytes:
                output, _, byte_truncated = _fit_lines(
                    lines,
                    [last_error],
                    max_bytes,
                    newest_first=False,
                )
            else:
                output, _, byte_truncated = _fit_lines(
                    lines,
                    through_error[-tail_lines:],
                    max_bytes,
                    newest_first=True,
                )
            context_truncated = True
    next_cursor = end
    if not is_tail and count < len(indices):
        # Advance past scanned, filtered-out lines, leaving the next selected line unread.
        next_index = indices[count]
        next_cursor = ends[next_index - 1] if next_index else base
    return LogReadResult(
        run_id=run_id,
        log_path=str(log_path),
        lines=output,
        text="\n".join(output),
        next_cursor=next_cursor,
        total_lines=len(lines),
        mode=mode,
        truncated=context_truncated
        or byte_truncated
        or len(limited) < len(indices)
        or (cursor is not None and cursor < base),
    )


class LogHub:
    """Store per-run logs and optionally mirror their output into workspace logs."""

    def __init__(
        self,
        state_dir: Path,
        *,
        max_file_bytes: int = 5 * 1024 * 1024,
        max_runs_per_service: int = 10,
    ) -> None:
        if max_file_bytes < 1 or max_runs_per_service < 1:
            raise ValueError("Log retention limits must be positive")
        self.state_dir = state_dir.resolve()
        self.max_file_bytes = max_file_bytes
        self.max_runs_per_service = max_runs_per_service
        self._lock = RLock()

    def _service_directory(self, workspace: Path, service_id: str) -> Path:
        if not _COMPONENT.fullmatch(service_id) or _RESERVED.fullmatch(service_id):
            raise ValueError(f"Invalid log path component: {service_id!r}")
        workspace_hash = hashlib.sha256(
            os.fsencode(os.path.normcase(workspace.resolve()))
        ).hexdigest()[:24]
        directory = self.state_dir / "logs" / workspace_hash / service_id
        if not directory.resolve().is_relative_to(self.state_dir):
            raise ValueError("Run log directory resolves outside the state directory")
        return directory

    def find_log(self, workspace: Path, service_id: str, run_id: str) -> Path:
        """Locate a retained run log even after the supervisor has restarted."""
        directory = self._service_directory(workspace, service_id)
        if run_id in {"current", "previous"}:
            with self._lock:
                retained = sorted(
                    (path for path in directory.glob("*.log") if not path.is_symlink()),
                    key=lambda path: (path.stat().st_mtime_ns, path.name),
                    reverse=True,
                )
            index = 0 if run_id == "current" else 1
            if index >= len(retained):
                raise FileNotFoundError(f"No {run_id} log for service {service_id!r}")
            path = retained[index]
        else:
            if not _COMPONENT.fullmatch(run_id) or _RESERVED.fullmatch(run_id):
                raise ValueError(f"Invalid run ID: {run_id!r}")
            path = directory / f"{run_id}.log"
        if path.is_symlink() or not path.is_file():
            raise FileNotFoundError(f"No log for run {run_id!r}")
        return path

    def create_log(
        self,
        workspace: Path,
        service_id: str,
        run_id: str,
        *,
        mirror: bool = False,
    ) -> tuple[Path, Path | None]:
        """Create a run log and return its path and optional mirror destination."""
        if not _COMPONENT.fullmatch(run_id) or _RESERVED.fullmatch(run_id):
            raise ValueError(f"Invalid log path component: {run_id!r}")
        workspace = workspace.resolve()
        directory = self._service_directory(workspace, service_id)
        log_path = directory / f"{run_id}.log"
        mirror_path = workspace / ".zed" / "logs" / f"{service_id}.log" if mirror else None
        with self._lock:
            if not log_path.resolve().is_relative_to(self.state_dir):
                raise ValueError("Run log resolves outside the state directory")
            if mirror_path is not None:
                if not mirror_path.resolve().is_relative_to(workspace):
                    raise ValueError("Mirror log resolves outside the workspace")
                mirror_path.parent.mkdir(parents=True, exist_ok=True)
            directory.mkdir(parents=True, exist_ok=True)
            log_path.touch(exist_ok=False)
            previous = sorted(
                (path for path in directory.glob("*.log") if path != log_path),
                key=lambda path: (path.stat().st_mtime_ns, path.name),
                reverse=True,
            )
            for old in previous[self.max_runs_per_service - 1 :]:
                old.unlink()
                _offset_path(old).unlink(missing_ok=True)
        return log_path, mirror_path

    def append(self, log_path: Path, text: str, *, mirror_path: Path | None = None) -> None:
        """Append output as complete lines, retaining recent lines within the byte cap."""
        payload = text.encode("utf-8", errors="replace")
        if not payload.endswith(b"\n"):
            payload += b"\n"
        with self._lock:
            # A run evicted by retention must never recreate its file.
            if log_path.is_file():
                self._append_bounded(log_path, payload, track_offset=True)
            if mirror_path is not None:
                self._append_bounded(mirror_path, payload, track_offset=False)

    def _append_bounded(self, path: Path, payload: bytes, *, track_offset: bool) -> None:
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            size = 0
        limit = self.max_file_bytes
        if size + len(payload) <= limit:
            with path.open("ab") as stream:
                stream.write(payload)
            return

        data = _log_bytes(path) + payload
        # Leave headroom after trimming a large log to avoid rewriting it on every line.
        target = max(limit * 3 // 4, min(len(payload), limit)) if limit >= 65536 else limit
        cut = len(data) - target
        if data[cut - 1 : cut] != b"\n":
            cut = data.index(b"\n", cut) + 1
        retained = data[cut:]
        if not retained:
            # Preserve a bounded, sanitized prefix when a single line exceeds the cap.
            start = data.rfind(b"\n", 0, len(data) - 1) + 1
            last = _clean(data[start:-1].decode(errors="replace"), True, True)
            retained = last.encode()[: limit - 1].decode("utf-8", errors="ignore").encode() + b"\n"
            cut = len(data) - len(retained)
        temporary = path.with_name(f".{path.name}.tmp")
        temporary.write_bytes(retained)
        atomic_replace(temporary, path)
        if track_offset:
            cursor_file = _offset_path(path)
            cursor_file.write_text(str(_offset(path) + cut), encoding="ascii")

    def read_logs(
        self,
        log_path: Path,
        *,
        run_id: str = "",
        cursor: int | None = None,
        tail_lines: int = 100,
        max_bytes: int = 32768,
        mode: str = "raw",
        strip_ansi_codes: bool = True,
        redact: bool = True,
        error_regex: str | None = None,
    ) -> LogReadResult:
        """Read a tail or page. Use its absolute byte cursor for the next page."""
        with self._lock:
            return _read_log(
                log_path,
                run_id=run_id,
                cursor=cursor,
                tail_lines=tail_lines,
                max_bytes=max_bytes,
                mode=mode,
                strip_ansi_codes=strip_ansi_codes,
                redact=redact,
                error_regex=error_regex,
            )

    def search_logs(
        self,
        log_path: Path,
        pattern: str,
        *,
        context_lines: int = 2,
        max_matches: int = 50,
        strip_ansi_codes: bool = True,
        redact: bool = True,
    ) -> list[LogSearchMatch]:
        """Find regex matches with one-based line numbers and surrounding lines."""
        if context_lines < 0 or max_matches < 0:
            raise ValueError("Search limits must be nonnegative")
        expression = re.compile(pattern)
        with self._lock:
            contents = _log_bytes(log_path).decode("utf-8", errors="replace")
        lines = [_clean(line, strip_ansi_codes, redact) for line in contents.splitlines()]
        matches: list[LogSearchMatch] = []
        for index, line in enumerate(lines):
            if len(matches) == max_matches:
                break
            if expression.search(line):
                matches.append(
                    LogSearchMatch(
                        line_number=index + 1,
                        line=line,
                        context_before=lines[max(0, index - context_lines) : index],
                        context_after=lines[index + 1 : index + 1 + context_lines],
                    )
                )
        return matches
