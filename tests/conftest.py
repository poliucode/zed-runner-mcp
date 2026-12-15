"""Isolated workspace, Zed profile, and daemon cleanup for integration tests."""

import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

import psutil
import pytest

from zed_runner_mcp.client import DaemonClient


@dataclass
class RunnerSandbox:
    state_dir: Path
    workspace: Path
    profile: Path
    client: DaemonClient
    service_id: str = "demo-api"


def _daemons(state_dir: Path) -> list[psutil.Process]:
    expected = os.path.normcase(str(state_dir))
    return [
        process
        for process in psutil.process_iter(["cmdline"], ad_value=[])
        if (args := process.info["cmdline"])
        and "zed_runner_mcp.daemon" in args
        and any(os.path.normcase(arg) == expected for arg in args)
    ]


def _live(process: psutil.Process) -> bool:
    with suppress(psutil.NoSuchProcess):
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    return False


@pytest.fixture
async def runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[RunnerSandbox]:
    workspace, state_dir = tmp_path / "workspace", tmp_path / "state"
    config = workspace / ".zed"
    config.mkdir(parents=True)
    profile = tmp_path / "mock-zed"
    profile.mkdir()
    monkeypatch.setenv("ZED_RUNNER_HOME", str(state_dir))
    monkeypatch.setenv("ZED_RUNNER_IDLE_TIMEOUT", "1800")
    monkeypatch.setenv("ZED_CONFIG_DIR", str(profile))
    monkeypatch.setenv("ZED_DATA_DIR", str(profile))
    monkeypatch.setenv("ZED_LOG_FILE", str(profile / "Zed.log"))
    monkeypatch.setenv("ZED_CLI_PATH", str(profile / "not-installed.exe"))
    monkeypatch.setenv("RUNNER_TEST_PRIVATE", "hidden-process-environment-value")
    (profile / "settings.json").write_text(
        """
        {
          // Isolated Zed settings used by the daemon process.
          "context_servers": {"sample": {"command": "demo", "env": {"TOKEN": "real-token"}}},
          "agent_servers": {"demo": {"headers": {"Cookie": "real-cookie"}}},
        }
        """,
        encoding="utf-8",
    )
    (profile / "Zed.log").write_text(
        "2026-09-01T08:00:00Z INFO [sample] Zed started\n"
        "2026-09-01T08:01:00Z ERROR [sample] token=real-zed-log-secret\n",
        encoding="utf-8",
    )
    script = workspace / "demo.py"
    script.write_text(
        "import os\n"
        "import time\n"
        "from pathlib import Path\n\n"
        "print('ERROR sample token=demo-log-secret', flush=True)\n"
        "if os.environ.get('RUNNER_TEST_PRIVATE') == 'hidden-process-environment-value':\n"
        "    print('host environment inherited', flush=True)\n"
        "print('READY ' + os.environ.get('RUNNER_TEST_MODE', 'run'), flush=True)\n"
        "while not Path('emit').exists():\n"
        "    time.sleep(0.03)\n"
        "print('new incremental line', flush=True)\n"
        "time.sleep(120)\n",
        encoding="utf-8",
    )
    (workspace / ".env").write_text("RUNNER_FILE_TOKEN=dotenv-token\n", encoding="utf-8")
    (config / "tasks.json").write_text(
        json.dumps([
            {
                "label": "Demo API",
                "command": sys.executable,
                "args": ["-u", str(script)],
                "env": {"RUNNER_TASK_TOKEN": "task-token"},
            }
        ]),
        encoding="utf-8",
    )
    (config / "runner.toml").write_text(
        """
        [services.demo-api]
        allow_agent_control = true
        graceful_timeout_sec = 0.1

        [services.demo-api.ready_check]
        log_regex = "^READY"
        timeout_sec = 8
        interval_sec = 0.05

        [services.demo-api.env]
        RUNNER_CONFIG_TOKEN = "runner-token"

        [services.demo-api.debug.extra_env]
        RUNNER_TEST_MODE = "debug"
        """,
        encoding="utf-8",
    )

    client = DaemonClient()
    try:
        yield RunnerSandbox(state_dir, workspace, profile, client)
    finally:
        daemons = _daemons(state_dir)
        children = []
        for process in daemons:
            with suppress(psutil.NoSuchProcess):
                children.extend(process.children(recursive=True))
        try:
            await client.shutdown_daemon()
            async with asyncio.timeout(8):
                while any(_live(process) for process in [*daemons, *children]):
                    await asyncio.sleep(0.05)
            assert not (state_dir / "daemon.json").exists()
        finally:
            # Ensure a failed assertion or broken startup cannot leave test processes running.
            for process in [*children, *daemons, *_daemons(state_dir)]:
                if _live(process):
                    with suppress(psutil.NoSuchProcess):
                        process.kill()
