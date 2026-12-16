# zed-runner-mcp

[![CI](https://github.com/poliucode/zed-runner-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/poliucode/zed-runner-mcp/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
[![Python >=3.11](https://img.shields.io/badge/python-%3E%3D3.11-blue)](https://www.python.org/)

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

Copy the generated command and arguments into your client. To generate a snippet for a specific executable, use `snippet --executable PATH`. For a standalone install, use `pipx install zed-runner-mcp` for an indexed release or `pipx install .` from the checkout, then run `zed-runner doctor` and `zed-runner snippet --client codex --local`.

Use the workspace containing `.zed/tasks.json` or `.zed/runner.toml`. For example, a task labelled `My Service` maps to `my-service` by default. Run these commands with `zed-runner` on PATH, or prefix them with `uv run` from the runner source checkout.

```sh
zed-runner status --workspace /path/to/workspace
zed-runner start --workspace /path/to/workspace my-service
zed-runner logs --workspace /path/to/workspace my-service --errors
```

### Bootstrap and monitor a workspace in v0.2

```sh
zed-runner init --workspace /path/to/workspace --dry-run
zed-runner init --workspace /path/to/workspace
zed-runner watch --workspace /path/to/workspace
```

`init` detects Maven and Spring Boot (including Maven modules), Gradle, Node with a `dev` or `start` script (including Vite and Next.js), Python and FastAPI, and Go. It generates `.zed/tasks.json` and `.zed/runner.toml` when it finds services, plus `.zed/debug.json` when detected services have debugger attach settings. Review the generated commands and ports for your project. Existing files are skipped unless you pass `--force`. `--dry-run` prints the plan and generated contents without writing files. The command reminds you to ignore `.zed/logs/` when needed.

Run `watch` in Zed's bottom terminal or any terminal. The dashboard shows service status, mode, PID, ports, caller, and the last error, plus a recent log tail. `--service ID` selects the log tail while the table still shows all services. By default the dashboard tails the first service with a current run, or the first service if none has one. It uses the alternate screen buffer and sizes the default log tail to fit interactive terminal height (defaulting to 20 lines for `--once` or non-TTY output). Use `--interval SEC` (positive and finite), `--tail N` (nonnegative), or `--once` for a single snapshot. Press Ctrl+C to exit.

### Interactive panel (Antigravity MCP App + Cross-Client Web UI)

`zed-runner-mcp` bundles a single self-contained [SEP-1865 MCP App](https://github.com/modelcontextprotocol/ext-apps) and local Web dashboard served both via `ui://zed-runner/panel.html` (Antigravity `aux_pane` right-side `+` menu and `global` sidebar) and directly from the shared loopback daemon (`/ui`) for Codex, DeepSeek Harness (`ui-sidebar-browser`), Claude Code, Zed, and desktop browsers:

- **Session-focused by default**: `open_runner_panel` resolves the active session workspace (explicit `workspace_path`, MCP `roots/list`, session-sticky tool workspace, or process `cwd` with ancestor/subtree matching) so the sidebar displays only the current project instead of every workspace on disk, while surfacing a compact badge when services are running in other projects. Unconfigured projects show quick setup actions.
- **Live telemetry & one-click control**: Displays `Ready / Running`, `Starting`, `Failed`, and `Stopped` KPIs, PIDs, uptimes, recursive process-tree listening port badges (`LIVE` / `DEBUG`), clickable full service URLs (defaulting to `http://localhost:<port><base_path>`), immediate `Start` / `Debug` / `Restart` / `Stop` controls where permitted, and a collapsible `Raw` / `Errors` log drawer with **Send Errors to Chat** (or one-click **Copy AI Diagnostics** in Web mode).
- **Secure loopback Web auth**: `zed-runner ui` and `open_runner_panel` mint short-lived 60-second single-use tickets (`/ui/auth?ticket=...`) exchanged for an `HttpOnly`, `SameSite=Lax` `/ui` session cookie, with `Host`, `Origin`, and `X-Zed-Runner-UI` CSRF checks and `read_only` / `allowed_roots` propagation. Set `ZED_RUNNER_PORT` if you want a preferred loopback port (falling back cleanly to an ephemeral port when busy).
- Pre-built HTML lives in `src/zed_runner_mcp/assets/panel.html`, so Python installs require no Node.js runtime. To customize the frontend, build under `ui/` with `npm install && npm run build` (or point `ZED_RUNNER_APP_HTML` at a local file during iteration).

## Client setup

Merge the server entry into your existing configuration. The snippets below use `uvx` and stdio. For a local install, copy the command and arguments from `zed-runner snippet --local` for your client and append any MCP server flags you need. The `snippet --client` values are `antigravity`, `codex`, `claude`, `zed`, and `generic`.

On Windows, `snippet --local` uses `pythonw.exe -m zed_runner_mcp` when `pythonw.exe` is available beside the running Python executable. It falls back to the installed `zed-runner-mcp.exe` launcher. The daemon starts with `CREATE_NO_WINDOW` and tries `CREATE_BREAKAWAY_FROM_JOB`. If that launch fails, it retries without the breakaway flag. If the launcher's Job Object still ties the daemon to the chat session, start it beforehand with `zed-runner daemon start` from an independent terminal using the same state directory.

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

For DeepSeek Harness, you can connect the MCP tools, install the native right-sidebar plugin, or both:

- **Native right-sidebar plugin ([`integrations/dsh-zed-runner`](integrations/dsh-zed-runner/README.md))**: Adds a dedicated **Zed Runner** tab (`Zed Service Monitor` / `Ctrl+Shift+U`) to DSH's right-sidebar `+` guide with automatic session workspace focus, live theme sync, one-click start/debug/restart/stop controls, and direct Send-to-Chat diagnostics.
- **MCP tools**: Merge this entry into the top-level patch list of the active profile's `cordis.patch.yml`. [DSH profile patch format](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.2.2-rc.5/docs/user/guide/mcp-memory.md#bring-another-mcp-server)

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

The runner accepts JSON with comments and trailing commas. The usual form is an array of task objects. The loader also accepts a single task, a `{"tasks": [...]}` wrapper, or an object keyed by task label. Each task needs a nonempty label, and the resulting service needs a nonempty `command` after applying TOML overrides. Task fields consumed by the runner include `args` (argument array), `cwd`, `env`, and `allow_concurrent_runs`. The runner normalizes labels into lowercase ASCII service IDs, hyphenates separators, and appends numeric suffixes to resolve collisions.

### .zed/runner.toml

Use `[services.<id>]` to override a task with the same ID. Use `task_label` to select a task by its exact label, including when assigning it a different ID. A TOML-only service supplies its own `command`. TOML fields win on overlap. The loader merges entries of `env`, `ready_check`, `debug`, and `debug.extra_env`.

| Table | Keys and defaults |
| --- | --- |
| `[runner]` | `strict_allowlist` (default off), `env_file` (default inferred from workspace `.env` if it exists), `mirror_log_to_zed` (default `false`). |
| `[services.<id>]` | `task_label`, `label` (task label or ID), `command`, `args` (default `[]`), `cwd` (workspace by default), `env` (string map), `env_file` (overrides the runner default), `allow_concurrent_runs` (default `false`), `ports` (default `[]`, checked for conflicts before launch), `base_path` (optional URL path prefix such as `"/api"`, auto-detected for Spring Boot `server.servlet.context-path` when omitted), `url_host` (default `"localhost"`), `urls` (explicit endpoint URLs, default `[]`), `graceful_timeout_sec` (default `5.0`), `depends_on` (service IDs, default `[]`), `before_start` (hooks, default `[]`), `allow_agent_control` (default `true` outside strict mode), `mirror_log_to_zed` (inherits runner default), `encoding` (default `"utf-8"`), `error_regex` (optional). |
| `[services.<id>.ready_check]` | `http_url`, `http_status` (default `200`), `http_json_field` (dotted key path), `http_json_value` (expected value), `tcp_host` (default `"127.0.0.1"`), `tcp_port`, `log_regex`, `timeout_sec` (default `30.0`), `interval_sec` (default `0.5`). Every configured probe must pass. |
| `[services.<id>.debug]` | `port` (checked for conflicts in debug mode), `extra_args` (appended in debug mode, default `[]`), `extra_env` (overrides in debug mode), `adapter_type` (explicit adapter or inferred from the executable), `request_name` (generated attach entry defaults to `"attach"`). Configure the executable to listen on the debugger port using its own flags or environment. |

Service IDs use letters, digits, underscores, and hyphens. Service commands use an executable and a separate argument array. A `before_start` hook can be a shell string, an argv array, or a table with `command` and optional `args`. A single string or table is also accepted in place of a list of hooks.

Set `encoding` to the text encoding of the service's output, for example `"utf-8"` or `"gbk"`. `"auto"` tries UTF-8 first, then GBK on Windows or the preferred locale encoding elsewhere. Logs are stored as UTF-8. The default error filter matches markers such as `ERROR`, `Traceback`, and exception names. Set `error_regex` to replace that filter for the service when using `mode="errors"` or `zed-runner logs --errors`.

**Environment precedence.** `ServiceSpec.env` contains only values explicitly configured in the selected env file, the task's `env` in `tasks.json`, and the service's `env` in `runner.toml`, in increasing precedence. Child processes still inherit the daemon's environment at spawn time. Configured values override it, and `debug.extra_env` takes final precedence in debug mode. Env file selection uses service `env_file`, then `[runner].env_file`, then workspace `.env` when present. Relative paths resolve from the workspace. Substitution can use inherited values and supports `${VAR}`, `${VAR:-fallback}`, and `$ZED_WORKTREE_ROOT` (also `${ZED_WORKTREE_ROOT}`). The daemon inherits its environment at startup. Set variables before starting the daemon if the managed services or Zed bridge need them.

### Security and daemon settings

| Option | Behavior |
| --- | --- |
| `--allowed-roots ROOTS` | Restricts workspace paths and `open_in_zed` targets to resolved roots, and filters workspace discovery and operation lookups. Repeat the option or separate roots with commas or the OS path separator (`;` on Windows, `:` on POSIX). |
| `--read-only` | Disables MCP `start_service`, `stop_service`, and `restart_service`. Diagnostic tools, including `open_in_zed`, remain available. |
| `--strict-allowlist` | Requires explicit `allow_agent_control = true` on each agent-controllable TOML service, including dependencies. `[runner].strict_allowlist = true` enables the same policy for that workspace. |
| `--state-dir DIR` / `ZED_RUNNER_HOME` | Explicit flag > environment override > platform default. The default is the `zed-runner-mcp` subdirectory in Windows Local AppData, macOS `~/Library/Application Support`, or Linux `$XDG_STATE_HOME` (fallback `~/.local/state`). |
| `ZED_RUNNER_IDLE_TIMEOUT` | Daemon idle timeout in seconds, default `1800`. The daemon exits when idle with no active services or in-flight requests. Set `0` to disable idle shutdown. |
| `ZED_RUNNER_PORT` | Optional preferred loopback port for the shared daemon and `/ui` Web dashboard (falls back cleanly to an ephemeral port if occupied). |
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
| `open_runner_panel` | `workspace_path=null`, `scope="focused"`, `open_browser=false` | Open the session-focused MCP App service panel (`ui://zed-runner/panel.html`, Antigravity `aux_pane` + `global`) and mint a one-time local Web URL (optionally opening the browser for Codex/DSH/CLI workflows). App-only panel callbacks (`app_*`) have `visibility: ["app"]`. |

Start and restart return `status`, `operation_id`, `run_id`, and `log_tail`. If `status="starting"`, poll `get_operation` until `succeeded`, `failed`, or `timeout`. For incremental log reads, pass the returned `next_cursor` as `cursor` with the same concrete `run_id`. Use `"current"` or `"previous"` as a run selector for the first read, or supply a retained run ID directly.

## CLI reference

```text
zed-runner [--state-dir DIR] daemon {start,stop,status}
zed-runner [--state-dir DIR] doctor [--strict]
zed-runner snippet [--client {antigravity,codex,claude,zed,generic}] [--local | --executable PATH]
zed-runner init [--workspace PATH] [--force] [--dry-run]
zed-runner [--state-dir DIR] ui [--workspace PATH] [--all] [--no-open]
zed-runner [--state-dir DIR] watch [--workspace PATH] [--service ID] [--interval SEC] [--tail N] [--once]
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
- `snippet` defaults to `generic`. `--local` generates the command and arguments for the local install. `--executable` resolves the supplied path and emits an empty argument list.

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
