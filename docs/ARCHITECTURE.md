# Architecture

```text
Agent (Antigravity / Codex / DSH / Claude Code / Zed)
  <-> Thin MCP Server (stdio / streamable-http)
    <-> Shared Loopback Bearer Daemon
      +-- ProcessSupervisor
      +-- LogHub
      +-- Zed bridge
```

## MCP adapter and daemon

The [MCP adapter](../src/zed_runner_mcp/server.py) registers typed tools and the `ui://zed-runner/panel.html` [MCP App](https://github.com/modelcontextprotocol/ext-apps) resource on `MCPServer` from `mcp>=2.0.0`. It accepts stdio or Streamable HTTP, validates workspace scope, enforces the adapter's lifecycle policy, and translates daemon failures to MCP tool errors. `open_runner_panel` resolves session workspace context (explicit `workspace_path`, MCP `roots/list`, session-sticky workspace, or process `cwd` with ancestor/subtree matching), exposes Antigravity `aux_pane` and `global` entrypoints, and mints a scoped one-time `/ui/auth?ticket=...` link for browser-based clients (Codex, DeepSeek Harness, CLI). App-only `app_*` tools use `visibility: ["app"]` to power panel snapshots, immediate lifecycle actions, incremental logs, Zed file links, and URL launching without adding model tool clutter. The single-file UI bundle (`src/zed_runner_mcp/assets/panel.html`, built from `ui/`) detects MCP App vs loopback HTTP Web transport at runtime and requires no Node.js runtime at install time. Each adapter uses the same typed [daemon client](../src/zed_runner_mcp/client.py) as the human CLI.

The [daemon](../src/zed_runner_mcp/daemon.py) runs a Starlette app served by Uvicorn on `127.0.0.1`. By default it binds an ephemeral port (or tries `ZED_RUNNER_PORT` when set, falling back cleanly if busy). It atomically publishes `daemon.json` in the state directory with its endpoint and a random bearer token. Every daemon IPC request, including health checks and `/ui/ticket`, requires the bearer token. Browser-facing `/ui` routes use single-use 60-second tickets redeemed for an `HttpOnly`, `SameSite=Lax` `/ui` session cookie carrying the ticket's `read_only`, `strict_allowlist`, and `allowed_roots` scope, plus loopback `Host`, `Origin`, and `X-Zed-Runner-UI` CSRF checks on `/ui/api/*`. The client verifies the advertised daemon identity against the authenticated health response and bypasses environment HTTP proxies for IPC.

OS file locks serialize startup and enforce one daemon per resolved state directory. The client finds or launches the daemon on demand. The daemon owns the service lifecycle, so several adapters using the same state directory share runs, operation IDs, and logs. It exits after the configured idle period when there are no supervised services and no in-flight requests. Shutdown closes the supervisor and removes the daemon's own endpoint record.

On Windows, `zed-runner snippet --local` emits a `pythonw.exe -m zed_runner_mcp` command when that interpreter is available beside the running Python executable. The daemon client also prefers a sibling `pythonw.exe` when running under `python.exe`. It redirects standard streams to the null device and uses `CREATE_NO_WINDOW` and `CREATE_NEW_PROCESS_GROUP`. It first adds `CREATE_BREAKAWAY_FROM_JOB` and retries without that flag if spawning raises `OSError`. A stdio launcher's Job Object can still tie the daemon to the chat process after the retry. Starting the daemon from an independent terminal with the same state directory avoids that launcher dependency. On POSIX, the daemon launches in a new session.

The shared `atomic_replace` helper in `_ipc.py` replaces a target with a temporary file and retries `PermissionError` on Windows with a short increasing delay. Endpoint publication, supervisor state snapshots, bounded log rewrites, and forced scaffold overwrites use it.

## Workspace configuration and CLI

`config.py` stores only explicitly configured variables in `ServiceSpec.env`. It layers the selected env file (workspace `.env` by default when present), the task's `env`, and the TOML service's `env`. The daemon environment is also available as a lookup for substitution. The supervisor builds `{**os.environ, **spec.env}` at launch time and overlays `debug.extra_env` for debug runs. Hooks and the service process receive the resulting environment.

`zed-runner init` calls `init_project.py` directly to detect project types and scaffold `.zed/tasks.json`, `.zed/runner.toml`, and debugger attach entries in `.zed/debug.json` where supported. It can preview the plan and file contents with `--dry-run` or replace existing generated paths with `--force`. It reports when `.zed/logs/` should be added to the Git ignore rules.

`zed-runner watch` polls service status and the selected service's recent log tail through the daemon client. It refreshes the dashboard in an interactive terminal and prints one snapshot for `--once`. It can run in Zed's integrated terminal.

## Process supervision

The [supervisor](../src/zed_runner_mcp/process_manager.py) keys runs by resolved workspace and service ID. Lifecycle operations serialize around each service. Optional idempotency keys let repeated start or restart requests resolve to the same operation, scoped to workspace, service, and action. An operation can outlive the caller's readiness wait. Call `get_operation` with the returned ID to inspect its outcome.

The supervisor resolves configured dependencies, checks declared ports, runs configured hooks, and starts the executable with its argument vector. Debug mode appends `debug.extra_args` and adds `debug.port` to the conflict check. The supervisor first queries `psutil.net_connections(kind="tcp")` for listeners. If system-wide enumeration fails, as it can on macOS, it tries each accessible process's `proc.net_connections(kind="tcp")`. On all platforms, remaining ports are checked by attempting IPv4 loopback and IPv4 and IPv6 wildcard binds. Conflicts include the listener's PID and name when available.

Readiness combines all configured probes.

- **HTTP** sends a GET and checks the status and, optionally, a dotted JSON key against an expected value.
- **TCP** connects to the configured host and port.
- **Log** matches a regex against captured output after ANSI stripping.

The supervisor polls until the probes pass, the process exits, or the readiness deadline expires. With no active probes, a surviving process enters `running`. With successful probes it enters `ready`.

| Platform | Launch and cleanup |
| --- | --- |
| Windows | Launches suspended with `CREATE_NO_WINDOW` and `CREATE_NEW_PROCESS_GROUP`, attempts assignment to a Win32 Job Object with kill-on-close, then resumes the process. During shutdown it attempts `CTRL_BREAK_EVENT` and falls back to `psutil` termination when needed. After the grace period, it closes the job and uses `psutil` descendant handling and `taskkill /F /T` as needed. |
| POSIX | Launches with `start_new_session=True`. The child leads its own process group (PGID). Cleanup calls `killpg` with `SIGTERM`, waits for the grace period as needed, and follows with `SIGKILL` for remaining group members. |

The runner persists each managed process's PID and `create_time`. Recovery requires a live process with a matching creation time before reattaching to it, protecting against PID reuse. Port checks are diagnostic and never terminate the listener.

## LogHub

The [LogHub](../src/zed_runner_mcp/logs.py) captures combined stdout and stderr under `logs/<workspace-hash>/<service-id>/<run-id>.log` in the daemon state directory. Each run has its own file. Optional mirroring writes to `.zed/logs/<service-id>.log` in the workspace.

- The supervisor decodes captured output with the service's `encoding` (default `"utf-8"`). `"auto"` tries strict UTF-8 first, then decodes with replacement using GBK on Windows or the preferred locale encoding elsewhere. If the fallback codec fails, it uses UTF-8 with replacement. Readiness checks use the decoded text and LogHub writes UTF-8.
- Tail reads select recent lines. Incremental reads use an absolute byte cursor into a specific run, returning line-oriented results and a `next_cursor`. Search returns regex matches with one-based line numbers and surrounding lines.
- `mode="errors"` uses case-sensitive, word-bounded markers such as `ERROR` and `Traceback`, plus patterns for exception and error class names. This reduces matches on incidental text. A service's `error_regex` replaces the default matcher. The reader merges overlapping windows with up to three lines before and twelve lines after each match, subject to the caller's line and byte limits.
- The default read and search format strips ANSI sequences and masks common credential forms such as authorization headers, cookies, bearer tokens, password assignments, and JDBC credentials. Service metadata returned by list and status also masks environment values.
- By default the hub retains up to ten run logs per workspace and service. Files are bounded at 5 MiB each, with older lines trimmed as needed. Cursor sidecars track discarded bytes so incremental reads can resume on retained data and report truncation when the cursor predates it.

Redaction is applied when formatting responses. Run files and workspace mirrors can contain raw output.

## Zed bridge

The [Zed bridge](../src/zed_runner_mcp/zed_bridge.py) discovers Zed paths and reads workspace history across release channels. It opens checkpointed `db.sqlite` files with SQLite URI `?mode=ro&immutable=1`. For a live WAL database, it copies the database and WAL into a private snapshot, then queries the copy with `?mode=ro`. The bridge leaves Zed's original files untouched.

The bridge tails `Zed.log` with level and text filters, and parses JSONC `settings.json` to report context and agent server configuration with credential fields masked. `open_in_zed` invokes the configured or detected Zed CLI with a path argument using a shell-free subprocess. `generate_zed_debug_config` returns an attach entry assembled from the service spec. Save it in the workspace's `.zed/debug.json` when appropriate.

## Security and isolation

- `--allowed-roots` checks resolved workspace directories, filters discovered workspaces, scopes operation lookups, and applies to `open_in_zed` targets. Host-level Zed logs and settings are separate diagnostics.
- `--read-only` blocks lifecycle mutations on that MCP adapter. Other adapters and the local CLI retain their own policy.
- `--strict-allowlist` requires explicit `allow_agent_control = true` in `.zed/runner.toml` for MCP-controlled services and their dependencies. The workspace can also enable strict allowlisting through `[runner].strict_allowlist`. An explicit denial also applies in non-strict MCP sessions.
- The MCP API selects configured services by ID. There is no arbitrary shell `exec` tool. Trusted workspace configuration can supply executables, working directories, env files, and hooks, including string hooks evaluated in a shell. Root and allowlist checks govern access through the adapter. Service processes run with the daemon user's OS permissions.
- The daemon's bearer token is local IPC state, separate from the MCP transport. On POSIX, endpoint files have owner-only permissions. On Windows, place the state directory under a location with suitable access controls. Keep the MCP HTTP listener local unless your deployment supplies its own access controls.

## Release workflow

[`release.yml`](../.github/workflows/release.yml) verifies the code, builds a wheel and source distribution, and uploads them as the `dist` workflow artifact. The PyPI and GitHub Release jobs both use that artifact and run only for refs matching `refs/tags/v*`. A manual dispatch on a branch runs verification and build. The distribution version comes from `pyproject.toml`, so check that it matches the intended release tag before pushing the tag.

PyPI publishing uses OIDC. Configure the PyPI Trusted Publisher for repository owner `poliucode`, repository `zed-runner-mcp`, workflow filename `release.yml`, and environment `pypi`. [PyPI Trusted Publishing setup](https://docs.pypi.org/trusted-publishers/adding-a-publisher/)
