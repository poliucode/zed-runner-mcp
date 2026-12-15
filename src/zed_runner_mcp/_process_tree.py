"""Ownership and platform-specific termination of runner subprocesses."""

import asyncio
import ctypes
import os
import shutil
import signal
import subprocess
from contextlib import suppress
from ctypes import wintypes
from dataclasses import dataclass

import psutil

_WINDOWS = os.name == "nt"
_CREATE_SUSPENDED = 0x00000004


class _BasicLimit(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IOCounters(ctypes.Structure):
    _fields_ = [
        (field, ctypes.c_uint64)
        for field in (
            "ReadOperationCount",
            "WriteOperationCount",
            "OtherOperationCount",
            "ReadTransferCount",
            "WriteTransferCount",
            "OtherTransferCount",
        )
    ]


class _ExtendedLimit(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimit),
        ("IoInfo", _IOCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _Job:
    def __init__(self, pid: int) -> None:
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        api.CreateJobObjectW.restype = wintypes.HANDLE
        api.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        api.OpenProcess.restype = wintypes.HANDLE
        api.SetInformationJobObject.argtypes = (
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        )
        api.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        api.CloseHandle.argtypes = (wintypes.HANDLE,)
        self._api = api
        self._handle = api.CreateJobObjectW(None, None)
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            limits = _ExtendedLimit()
            limits.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
            if not api.SetInformationJobObject(
                self._handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            process = api.OpenProcess(0x0100 | 0x0001, False, pid)  # SET_QUOTA | TERMINATE
            if not process:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                if not api.AssignProcessToJobObject(self._handle, process):
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                api.CloseHandle(process)
        except OSError:
            self.close()
            raise

    def close(self) -> None:
        if self._handle:
            self._api.CloseHandle(self._handle)
            self._handle = None


def matching_process(pid: int | None, create_time: float | None) -> psutil.Process | None:
    """Find a live process only if the persisted identity still matches."""
    if pid is None or pid <= 0 or create_time is None:
        return None
    try:
        process = psutil.Process(pid)
        if process.create_time() == create_time and process.status() != psutil.STATUS_ZOMBIE:
            return process
    except psutil.Error:
        pass
    return None


@dataclass
class ProcessTree:
    identity: psutil.Process | None
    child: asyncio.subprocess.Process | None = None
    job: _Job | None = None

    @property
    def pid(self) -> int:
        if self.child is not None:
            return self.child.pid
        assert self.identity is not None
        return self.identity.pid

    @property
    def create_time(self) -> float | None:
        return self.identity.create_time() if self.identity is not None else None

    @property
    def alive(self) -> bool:
        if self.child is not None:
            return self.child.returncode is None
        assert self.identity is not None
        try:
            return self.identity.is_running() and self.identity.status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return False

    async def wait(self) -> int | None:
        """Wait for the leader even when descendants still hold its output pipe."""
        while self.alive:
            await asyncio.sleep(0.025)
        return self.child.returncode if self.child is not None else None

    async def stop(self, timeout: float) -> None:
        """Gracefully stop the tree and then force termination after the deadline."""
        was_alive = self.alive
        descendants: list[psutil.Process] = []
        group = False
        if _WINDOWS:
            if was_alive and self.job is None and self.identity is not None:
                with suppress(psutil.Error):
                    descendants = self.identity.children(recursive=True)
            if was_alive and timeout > 0:
                self._signal_windows()
        else:
            group = self.child is not None
            if was_alive and not group:
                with suppress(ProcessLookupError):
                    group = os.getpgid(self.pid) == self.pid
            if group:
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(self.pid, signal.SIGTERM)
            elif was_alive and self.identity is not None:
                with suppress(psutil.NoSuchProcess):
                    self.identity.terminate()

        if was_alive and timeout:
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wait_for_tree(descendants, group), timeout)
        if self.job is not None:
            self.job.close()
            self.job = None
        if group:
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(self.pid, signal.SIGKILL)
        if _WINDOWS and self.alive and self.identity is not None:
            with suppress(psutil.Error):
                for child in self.identity.children(recursive=True):
                    if child not in descendants:
                        descendants.append(child)
        for child in reversed(descendants):
            with suppress(psutil.Error, SystemError):
                child.kill()
        if self.alive and self.identity is not None:
            with suppress(psutil.NoSuchProcess, psutil.AccessDenied, SystemError):
                self.identity.kill()
        if _WINDOWS and (self.alive or any(child.is_running() for child in descendants)):
            await self._taskkill(descendants)
        with suppress(TimeoutError):
            await asyncio.wait_for(self.wait(), 5.0)

    async def _wait_for_tree(self, descendants: list[psutil.Process], group: bool) -> None:
        while (
            self.alive
            or any(child.is_running() for child in descendants)
            or (group and self._group_alive())
        ):
            await asyncio.sleep(0.025)

    def _group_alive(self) -> bool:
        try:
            os.killpg(self.pid, 0)
        except (ProcessLookupError, PermissionError):
            return False
        return True

    def _signal_windows(self) -> None:
        if self.child is not None:
            try:
                self.child.send_signal(signal.CTRL_BREAK_EVENT)
                return
            except (OSError, SystemError):
                pass
        if self.identity is not None:
            with suppress(psutil.NoSuchProcess, psutil.AccessDenied, SystemError):
                self.identity.terminate()

    async def _taskkill(self, descendants: list[psutil.Process]) -> None:
        kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if _WINDOWS else {}
        for process in [self.identity, *descendants]:
            if process is None or not process.is_running():
                continue
            with suppress(OSError):
                command = await asyncio.create_subprocess_exec(
                    "taskkill.exe",
                    "/F",
                    "/T",
                    "/PID",
                    str(process.pid),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    **kwargs,
                )
                await command.wait()


async def spawn_tree(
    command: str,
    args: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    shell: bool = False,
) -> ProcessTree:
    """Spawn with isolated tree ownership and a merged output pipe."""
    options = {
        "cwd": cwd,
        "env": env,
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.STDOUT,
    }
    if _WINDOWS:
        options["creationflags"] = (
            subprocess.CREATE_NO_WINDOW
            | subprocess.CREATE_NEW_PROCESS_GROUP
            | _CREATE_SUSPENDED
        )
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        options["startupinfo"] = startupinfo
    else:
        options["start_new_session"] = True
    if shell:
        child = await asyncio.create_subprocess_shell(command, **options)
    else:
        try:
            child = await asyncio.create_subprocess_exec(command, *args, **options)
        except FileNotFoundError:
            # Windows executable lookup can miss package managers installed as .cmd shims.
            if not _WINDOWS or (resolved := shutil.which(command, path=env.get("PATH"))) is None:
                raise
            child = await asyncio.create_subprocess_exec(resolved, *args, **options)

    job = None
    try:
        identity = psutil.Process(child.pid)
        identity.create_time()  # cache the PID's identity before it can be reused
        if _WINDOWS:
            # Establish ownership before the executable can spawn children.
            with suppress(OSError):
                job = _Job(child.pid)
            identity.resume()
        return ProcessTree(identity, child, job)
    except psutil.NoSuchProcess:
        if not _WINDOWS:
            # A short-lived POSIX child may exit before psutil can inspect it.
            # The asyncio transport still owns its exit status and captured output.
            return ProcessTree(None, child)
        if job is not None:
            job.close()
        await child.communicate()
        raise
    except (OSError, psutil.Error):
        if job is not None:
            job.close()
        with suppress(ProcessLookupError):
            child.kill()
        await child.communicate()
        raise
