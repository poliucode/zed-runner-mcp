"""State directory, endpoint discovery, and process locks for local IPC."""

import errno
import os
import sys
import time
from contextlib import suppress
from pathlib import Path
from tempfile import mkstemp
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

if os.name == "nt":
    import msvcrt
else:
    import fcntl


class DaemonEndpoint(BaseModel):
    host: Literal["127.0.0.1"] = "127.0.0.1"
    port: int = Field(ge=1, le=65535)
    pid: int = Field(gt=0)
    token: str = Field(min_length=1, repr=False)
    started_at: str
    version: str
    state_dir: Path

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}


def resolve_state_dir(state_dir: str | Path | None = None) -> Path:
    """Resolve the explicit path, environment override, or platform state directory."""
    if state_dir is None:
        state_dir = os.environ.get("ZED_RUNNER_HOME") or None
    if state_dir is not None:
        return Path(state_dir).expanduser().resolve()
    home = Path.home()
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = home / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_STATE_HOME") or home / ".local" / "state")
    return (base / "zed-runner-mcp").expanduser().resolve()


def read_endpoint(state_dir: Path) -> DaemonEndpoint | None:
    """Read a valid loopback endpoint for the requested state directory."""
    try:
        record = DaemonEndpoint.model_validate_json(
            (state_dir / "daemon.json").read_text(encoding="utf-8")
        )
        return record if record.state_dir.resolve() == state_dir else None
    except (OSError, UnicodeError, ValidationError):
        return None


def atomic_replace(temporary: Path, target: Path, *, retries: int = 5) -> None:
    """Replace a file atomically, retrying transient sharing failures on Windows."""
    attempts = max(1, retries)
    for attempt in range(attempts):
        try:
            temporary.replace(target)
            return
        except PermissionError:
            if os.name != "nt" or attempt + 1 == attempts:
                raise
            time.sleep(0.02 * (attempt + 1))


def write_endpoint(record: DaemonEndpoint) -> None:
    """Publish the endpoint atomically with owner-only permissions on POSIX."""
    descriptor, name = mkstemp(prefix=".daemon-", dir=record.state_dir)
    temporary = Path(name)
    target = record.state_dir / "daemon.json"
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            if os.name != "nt":
                os.fchmod(stream.fileno(), 0o600)
            stream.write(record.model_dump_json() + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        atomic_replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


class FileLock:
    """Hold an exclusive OS file lock until release or process exit."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._descriptor: int | None = None

    def try_acquire(self) -> bool:
        """Attempt to acquire the existing lock file without waiting."""
        descriptor = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.name == "nt":
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            os.close(descriptor)
            if error.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                return False
            raise
        self._descriptor = descriptor
        return True

    def release(self) -> None:
        """Close the descriptor, releasing its lock without unlinking the file."""
        if self._descriptor is not None:
            os.close(self._descriptor)
            self._descriptor = None


def remove_owned_endpoint(record: DaemonEndpoint) -> None:
    """Remove endpoint metadata only when it belongs to this daemon."""
    existing = read_endpoint(record.state_dir)
    if existing is not None and (existing.pid, existing.token) == (record.pid, record.token):
        with suppress(FileNotFoundError):
            (record.state_dir / "daemon.json").unlink()
