# zed-runner-mcp

[简体中文](README.zh-CN.md) · [Architecture](docs/ARCHITECTURE.md) · [Agent skill](skills/zed-runner/SKILL.md) · [Examples](examples/)

**zed-runner-mcp** lets local agents run and diagnose development services defined in a Zed workspace. Antigravity, Codex, DSH, Claude Code, and Zed can share the same daemon, service state, and logs when they use the same runner state directory.

- Use existing `.zed/tasks.json` tasks with zero runner configuration. Add `.zed/runner.toml` for dependencies, readiness checks, and agent permissions.
- Follow logs by `run_id` and incremental `cursor`. Use `mode="errors"` for compact error context, with ANSI stripping and common secret patterns redacted by default.
- Manage process trees with Win32 Job Objects where available and POSIX process groups on Unix-like systems.
- Combine HTTP, TCP, and log-regex readiness probes. Launch in debug mode and generate a Zed attach entry.
- Optionally discover recent Zed workspaces and read Zed application diagnostics. Runner services work without Zed installed.

```text
Agent (Antigravity / Codex / DSH / Claude Code / Zed)
  <-> Thin MCP Server (stdio / streamable-http)
    <-> Shared Loopback Bearer Daemon
      <-> ProcessSupervisor / LogHub / ZedBridge
```

## Quickstart

Requires Python 3.11 or later. With an indexed release and `uvx` on your client's PATH, use the following.

```sh
uvx zed-runner-mcp
uvx --from zed-runner-mcp zed-runner doctor
uvx --from zed-runner-mcp zed-runner snippet --client codex
```

From a source checkout, install into the local `.venv`.

```sh
uv sync
uv run zed-runner doctor
uv run zed-runner snippet --client codex --local
```

Use the generated absolute executable path in your client, or pass it explicitly to `snippet --executable PATH`. The executable is `.venv/Scripts/zed-runner-mcp.exe` on Windows and `.venv/bin/zed-runner-mcp` on macOS and Linux. For a standalone install, use `pipx install zed-runner-mcp` for an indexed release or `pipx install .` from the checkout, then run `zed-runner doctor` and `zed-runner snippet --client codex --local`.

Use the workspace containing `.zed/tasks.json` or `.zed/runner.toml`. For example, a task labelled `My Service` maps to `my-service` by default. Run these commands with `zed-runner` on PATH, or prefix them with `uv run` from the runner source checkout.

```sh
zed-runner status --workspace /path/to/workspace
zed-runner start --workspace /path/to/workspace my-service
zed-runner logs --workspace /path/to/workspace my-service --errors
```

> **Windows stdio launchers:** If your MCP launcher wraps children in a Windows Job Object and you want the daemon and its services to survive individual chat disconnects, run `zed-runner daemon start` beforehand from a terminal outside the launcher's job. For a local checkout, use `uv run zed-runner daemon start`. Use the same state directory in the terminal and the MCP launcher.

## Client setup

Merge the server entry into your existing configuration. The snippets use `uvx` and stdio. For a local install, use the absolute executable path as `command` and an empty `args` array, plus any runner flags you need. The `snippet --client` values are `antigravity`, `codex`, `claude`, `zed`, and `generic`.

### Antigravity

Open the MCP settings and use the configuration-file path shown there to edit `mcp_config.json`. [Antigravity setup guide](https://codelabs.developers.google.com/getting-started-google-antigravity)

```json
{
  "mcpServers": {
    "zed-runner-mcp": {
      "command": "uvx",
      "args": [
        "zed-runner-mcp"
      ]
    }
  }
}
```

### Codex

Add this table to `~/.codex/config.toml` or a trusted project's `.codex/config.toml`. [Codex MCP configuration](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)

```toml
[mcp_servers.zed-runner-mcp]
command = "uvx"
args = ["zed-runner-mcp"]
```

### Claude Code

Add the entry to `.mcp.json` at the project root and approve the server if prompted. [Claude Code MCP configuration](https://code.claude.com/docs/en/mcp)

```json
{
  "mcpServers": {
    "zed-runner-mcp": {
      "type": "stdio",
      "command": "uvx",
      "args": [
        "zed-runner-mcp"
      ]
    }
  }
}
```

### Zed

Add the entry under `context_servers` in Zed's `settings.json`. [Zed MCP configuration](https://zed.dev/docs/ai/mcp)

```json
{
  "context_servers": {
    "zed-runner-mcp": {
      "command": "uvx",
      "args": [
        "zed-runner-mcp"
      ]
    }
  }
}
```

### DSH and generic MCP clients

For DeepSeek Harness, merge this entry into the top-level patch list of the active profile's `cordis.patch.yml`. [DSH profile patch format](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.2.2-rc.5/docs/user/guide/mcp-memory.md#bring-another-mcp-server)

```yaml
- insert:
    - id: mcp-zed-runner
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: zed-runner-mcp
        transport: stdio
        command: uvx
        args: [zed-runner-mcp]
```

For generic stdio clients that accept an `mcpServers` object, use `zed-runner snippet --client generic`. It produces the same JSON as the Antigravity snippet. If the client prompts for individual fields, choose stdio with command `uvx` and one argument, `zed-runner-mcp`.

For a client that accepts a Streamable HTTP URL, start the MCP listener on loopback and use `http://127.0.0.1:8765/mcp`.

```sh
zed-runner-mcp --transport streamable-http --host 127.0.0.1 --port 8765
```

## Workspace configuration

### .zed/tasks.json

The runner accepts JSON with comments and trailing commas. The usual form is an array of task objects. The loader also accepts a single task, a `{"tasks": [...]}` wrapper, or an object keyed by task label. Each task needs a nonempty `label` and `command`. Task fields consumed by the runner include `args` (argument array), `cwd`, `env`, and `allow_concurrent_runs`. The runner normalizes labels into lowercase ASCII service IDs, hyphenates separators, and appends numeric suffixes to resolve collisions.

### .zed/runner.toml

Use `[services.<id>]` to override a task with the same ID. Use `task_label` to select a task by its exact label, including when assigning it a different ID. A TOML-only service supplies its own `command`. TOML fields win on overlap. The loader merges entries of `env`, `ready_check`, `debug`, and `debug.extra_env`.

| Table | Keys and defaults |
| --- | --- |
| `[runner]` | `strict_allowlist` (default off), `env_file` (default inferred from workspace `.env` if it exists), `mirror_log_to_zed` (default `false`). |
| `[services.<id>]` | `task_label`, `label` (task label or ID), `command`, `args` (default `[]`), `cwd` (workspace by default), `env` (string map), `env_file` (overrides the runner default), `allow_concurrent_runs` (default `false`), `ports` (default `[]`, checked for conflicts before launch), `graceful_timeout_sec` (default `5.0`), `depends_on` (service IDs, default `[]`), `before_start` (hooks, default `[]`), `allow_agent_control` (default `true` outside strict mode), `mirror_log_to_zed` (inherits runner default). |
| `[services.<id>.ready_check]` | `http_url`, `http_status` (default `200`), `http_json_field` (dotted key path), `http_json_value` (expected value), `tcp_host` (default `"127.0.0.1"`), `tcp_port`, `log_regex`, `timeout_sec` (default `30.0`), `interval_sec` (default `0.5`). Every configured probe must pass. |
| `[services.<id>.debug]` | `port` (checked for conflicts in debug mode), `extra_args` (appended in debug mode, default `[]`), `extra_env` (overrides in debug mode), `adapter_type` (explicit adapter or inferred from the executable), `request_name` (generated attach entry defaults to `"attach"`). Configure the executable to listen on the debugger port using its own flags or environment. |

Service IDs use letters, digits, underscores, and hyphens. Service commands use an executable and a separate argument array. A `before_start` hook can be a shell string, an argv array, or a table with `command` and optional `args`. A single string or table is also accepted in place of a list of hooks.

**Environment precedence.** The daemon's inherited environment is overlaid by the selected env file, then the merged task/service `env`, and finally `debug.extra_env` for debug launches. Env file selection uses service `env_file`, then `[runner].env_file`, then workspace `.env` when present. Relative paths resolve from the workspace. Supported substitutions include `${VAR}`, `${VAR:-fallback}`, and `$ZED_WORKTREE_ROOT` (also `${ZED_WORKTREE_ROOT}`). The daemon inherits its environment at startup. Set variables before starting the daemon if the managed services or Zed bridge need them.

### Security and daemon settings

| Option | Behavior |
| --- | --- |
| `--allowed-roots ROOTS` | Restricts workspace paths and `open_in_zed` targets to resolved roots, and filters workspace discovery and operation lookups. Repeat the option or separate roots with commas or the OS path separator (`;` on Windows, `:` on POSIX). |
| `--read-only` | Disables MCP `start_service`, `stop_service`, and `restart_service`. Diagnostic tools, including `open_in_zed`, remain available. |
| `--strict-allowlist` | Requires explicit `allow_agent_control = true` on each agent-controllable TOML service, including dependencies. `[runner].strict_allowlist = true` enables the same policy for that workspace. |
| `--state-dir DIR` / `ZED_RUNNER_HOME` | Explicit flag > environment override > platform default. The default is the `zed-runner-mcp` subdirectory in Windows Local AppData, macOS `~/Library/Application Support`, or Linux `$XDG_STATE_HOME` (fallback `~/.local/state`). |
| `ZED_RUNNER_IDLE_TIMEOUT` | Daemon idle timeout in seconds, default `1800`. The daemon exits when idle with no active services or in-flight requests. Set `0` to disable idle shutdown. |
| `ZED_CONFIG_DIR` / `ZED_DATA_DIR` / `ZED_LOG_FILE` / `ZED_CLI_PATH` | Optional overrides for Zed's settings directory, data directory, application log, and CLI. |

Keep the MCP HTTP listener on loopback for local use. Bearer authentication protects the internal daemon interface. Workspace controls apply to the MCP adapter, and service commands and hooks run with the daemon user's permissions. Use trusted workspaces. Log reads redact common patterns by default, and on-disk logs and optional `.zed/logs/` mirrors can contain sensitive output.

## MCP tools

Parameters without defaults are required. The service launch modes are `"run"` and `"debug"`. Log modes are `"raw"` and `"errors"`.

| Tool | Parameters | Purpose |
| --- | --- | --- |
| `discover_workspaces` | `include_zed=true`, `limit=30` | Discover active and recent Zed workspaces. |
| `list_services` | `workspace_path` | List configured services and agent-control permissions. |
| `get_service_status` | `workspace_path`, `service_id=null` | Inspect one service or the whole workspace, including known port conflicts. |
| `start_service` | `workspace_path`, `service_id`, `mode="run"`, `wait_timeout_sec=20.0`, `idempotency_key=null`, `caller=null` | Start a configured service and wait briefly for readiness. |
| `stop_service` | `workspace_path`, `service_id`, `force=false`, `caller=null` | Stop a supervised service tree. |
| `restart_service` | `workspace_path`, `service_id`, `mode=null`, `wait_timeout_sec=20.0`, `idempotency_key=null`, `caller=null` | Restart a service, reusing its last mode by default. |
| `get_operation` | `operation_id` | Poll a lifecycle operation. |
| `read_service_logs` | `workspace_path`, `service_id`, `run_id="current"`, `cursor=null`, `tail_lines=100`, `max_bytes=32768`, `mode="raw"`, `strip_ansi=true`, `redact=true` | Read a tail, an incremental page, or error context. |
| `search_service_logs` | `workspace_path`, `service_id`, `query`, `run_id="current"`, `context_lines=2`, `max_matches=50`, `strip_ansi=true`, `redact=true` | Search a run with a regular expression. |
| `generate_zed_debug_config` | `workspace_path`, `service_id` | Return a Zed debugger attach entry. |
| `read_zed_logs` | `tail_lines=100`, `level=null`, `query=null`, `max_bytes=32768` | Read Zed application logs with level and text filters. |
| `inspect_zed_config` | — | Inspect Zed context and agent servers with credential fields masked. |
| `open_in_zed` | `target_path`, `line=null` | Open a directory or file in Zed, optionally at a line. |
| `daemon_health` | — | Read daemon health and active service count. Starts the daemon on demand. |

Start and restart return `status`, `operation_id`, `run_id`, and `log_tail`. If `status="starting"`, poll `get_operation` until `succeeded`, `failed`, or `timeout`. For incremental log reads, pass the returned `next_cursor` as `cursor` with the same concrete `run_id`. Use `"current"` or `"previous"` as a run selector for the first read, or supply a retained run ID directly.

## CLI reference

```text
zed-runner [--state-dir DIR] daemon {start,stop,status}
zed-runner [--state-dir DIR] doctor [--strict]
zed-runner snippet [--client {antigravity,codex,claude,zed,generic}] [--local | --executable PATH]
zed-runner [--state-dir DIR] status [--workspace DIR] [SERVICE_ID]
zed-runner [--state-dir DIR] start [--workspace DIR] SERVICE_ID [--mode {run,debug}] [--wait SEC]
zed-runner [--state-dir DIR] stop [--workspace DIR] SERVICE_ID [--force]
zed-runner [--state-dir DIR] restart [--workspace DIR] SERVICE_ID [--mode {run,debug}] [--wait SEC]
zed-runner [--state-dir DIR] logs [--workspace DIR] SERVICE_ID [-f | --follow] [--errors] [--tail N] [--run RUN_ID]
zed-runner [--state-dir DIR] open-log [--workspace DIR] SERVICE_ID
zed-runner --version
```

- `--workspace` defaults to the current directory. `status` without a service ID shows all services. `start` defaults to run mode. `restart` keeps the current or last run mode when available. `--wait` defaults to 20 seconds.
- `logs` defaults to the last 100 lines of `current`. `--run` also accepts `previous` or a concrete run ID. `open-log` opens the current run log in Zed.
- `daemon start` starts or reuses the shared daemon. `daemon stop` shuts it down and stops managed services. `doctor` checks state-directory access, optional Zed paths, and existing daemon health. `doctor --strict` also requires the Zed settings, workspace database, log, and CLI.
- `snippet` defaults to `generic`. `--local` finds the installed executable, while `--executable` uses the supplied path.

```text
zed-runner-mcp [--transport {stdio,streamable-http}] [--host HOST] [--port PORT]
               [--allowed-roots ROOTS] [--read-only] [--strict-allowlist] [--state-dir DIR]
zed-runner-mcp --version

python -m zed_runner_mcp.daemon [--state-dir DIR] [--port PORT] [--idle-timeout SEC]
```

The MCP server defaults to `stdio`. The HTTP listener defaults to `127.0.0.1:8000`. The internal daemon binds to `127.0.0.1` and chooses a free port by default (`--port 0`). Its internal `--idle-timeout` flag overrides `ZED_RUNNER_IDLE_TIMEOUT`.

Use `-h` or `--help` on either entry point or on a `zed-runner` subcommand for its command-line help.

## Examples

Copy the example's `.zed/` files into an existing project of the matching type. Set executable paths for the daemon's environment as needed.

| Workspace | Assumptions |
| --- | --- |
| [Spring Boot](examples/spring-boot/.zed/) | Maven and the Spring Boot Maven plugin. Enable Actuator health at `/actuator/health` on port `8080`. Use `mvn.cmd` or its full path on Windows if Maven is installed as a batch launcher. Debug mode opens JDWP on `127.0.0.1:5005`, with an attach entry in `debug.json`. Attaching in Zed requires the [Java extension](https://zed.dev/docs/languages/java#debugging). |
| [Vite / Node](examples/vite-node/.zed/) | Node and local Vite dependencies installed. Vite binds to `127.0.0.1:5173`, and debug mode adds the Node inspector on `127.0.0.1:9229`. |
| [Python / FastAPI](examples/python-fastapi/.zed/) | `main:app` with the default OpenAPI endpoint, and Uvicorn installed in the selected Python environment. Use the application's Python executable in `command` if the daemon's PATH points elsewhere. |

See the [agent skill](skills/zed-runner/SKILL.md) for the lifecycle and log-triage workflow. The project is licensed under the [MIT License](LICENSE).
