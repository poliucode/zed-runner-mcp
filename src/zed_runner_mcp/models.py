"""Configuration, runtime state, and diagnostic data shared by the runner."""

import re
from enum import Enum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, field_validator

Port = Annotated[int, Field(ge=1, le=65535)]
Source = Literal["tasks_json", "runner_toml", "merged"]
RunMode = Literal["run", "debug"]
OperationStatus = Literal["pending", "running", "succeeded", "failed", "timeout"]


class ServiceStatus(str, Enum):  # noqa: UP042 - public enum contract
    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    READY = "ready"
    STOPPING = "stopping"
    FAILED = "failed"


class ReadyCheckSpec(BaseModel):
    http_url: str | None = None
    http_status: int = 200
    http_json_field: str | None = None
    http_json_value: Any = None
    tcp_host: str = "127.0.0.1"
    tcp_port: Port | None = None
    log_regex: str | None = None
    timeout_sec: float = Field(default=30.0, gt=0, allow_inf_nan=False)
    interval_sec: float = Field(default=0.5, gt=0, allow_inf_nan=False)


class DebugSpec(BaseModel):
    port: Port | None = None
    extra_args: list[str] = Field(default_factory=list)
    extra_env: dict[str, str] = Field(default_factory=dict)
    adapter_type: str | None = None
    request_name: str | None = None


class HookCommand(BaseModel):
    """A before-start hook with an executable and explicit argument vector."""

    command: str = Field(min_length=1)
    args: list[str] = Field(default_factory=list)


class ServiceSpec(BaseModel):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]+$")
    label: str
    command: str = Field(min_length=1)
    args: list[str] = Field(default_factory=list)
    cwd: str | None = None
    env: dict[str, str] = Field(default_factory=dict)
    source: Source = "runner_toml"
    allow_concurrent_runs: bool = False
    ports: list[Port] = Field(default_factory=list)
    graceful_timeout_sec: float = Field(default=5.0, ge=0, allow_inf_nan=False)
    depends_on: list[str] = Field(default_factory=list)
    before_start: list[str | list[str] | HookCommand] = Field(default_factory=list)
    allow_agent_control: bool = True
    env_file: str | None = None
    mirror_log_to_zed: bool = False
    encoding: str = Field(default="utf-8", min_length=1)
    error_regex: str | None = None
    ready_check: ReadyCheckSpec | None = None
    debug: DebugSpec | None = None

    @field_validator("encoding")
    @classmethod
    def _validate_encoding(cls, value: str) -> str:
        if value.lower() != "auto":
            try:
                b"\x00".decode(value, errors="replace")
            except UnicodeError:
                pass
            except LookupError as error:
                raise ValueError(f"Unknown text encoding: {value!r}") from error
        return value

    @field_validator("error_regex")
    @classmethod
    def _validate_error_regex(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                re.compile(value)
            except re.error as error:
                raise ValueError(f"Invalid error regex: {error}") from error
        return value


class RunRecord(BaseModel):
    run_id: str
    workspace_path: str
    service_id: str
    mode: RunMode = "run"
    pid: int | None = None
    create_time: float | None = None
    status: ServiceStatus = ServiceStatus.STARTING
    started_at: str
    stopped_at: str | None = None
    exit_code: int | None = None
    log_path: str
    mirror_log_path: str | None = None
    caller: str = "local"
    error: str | None = None


class OperationRecord(BaseModel):
    operation_id: str
    action: str
    workspace_path: str
    service_id: str
    status: OperationStatus = "pending"
    run_id: str | None = None
    idempotency_key: str | None = None
    created_at: str
    updated_at: str
    message: str | None = None
    log_tail: str = ""


class ServiceRuntimeState(BaseModel):
    spec: ServiceSpec
    status: ServiceStatus = ServiceStatus.STOPPED
    current_run: RunRecord | None = None
    last_run: RunRecord | None = None
    port_conflicts: list[dict[str, Any]] = Field(default_factory=list)


class LogReadResult(BaseModel):
    run_id: str
    log_path: str
    lines: list[str]
    text: str
    next_cursor: int
    total_lines: int
    truncated: bool
    mode: str


class LogSearchMatch(BaseModel):
    line_number: int
    line: str
    context_before: list[str]
    context_after: list[str]


class ZedWorkspaceInfo(BaseModel):
    workspace_id: int | None = None
    paths: list[str]
    channel: str
    timestamp: str | None = None
    trusted: bool | None = None
    has_tasks_json: bool = False
    has_runner_toml: bool = False


class ZedContextServerInfo(BaseModel):
    name: str
    kind: Literal["local", "remote"]
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    url: str | None = None
    env_keys: list[str] = Field(default_factory=list)
    redacted_env: dict[str, str] = Field(default_factory=dict)
    redacted_headers: dict[str, str] = Field(default_factory=dict)
    enabled: bool | None = None


class DaemonStatus(BaseModel):
    pid: int
    host: str
    port: int
    started_at: str
    version: str
    active_services: int


class AuditEvent(BaseModel):
    timestamp: str
    caller: str
    action: str
    workspace_path: str
    service_id: str | None = None
    run_id: str | None = None
    outcome: str
    detail: str | None = None
