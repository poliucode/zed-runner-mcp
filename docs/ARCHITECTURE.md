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

The [MCP adapter](../src/zed_runner_mcp/server.py) registers typed tools on `MCPServer` from `mcp>=2.0.0`. It accepts stdio or Streamable HTTP, validates workspace scope, enforces the adapter's lifecycle policy, and translates daemon failures to MCP tool errors. Each adapter uses the same typed [daemon client](../src/zed_runner_mcp/client.py) as the human CLI.

The [daemon](../src/zed_runner_mcp/daemon.py) runs a Starlette app served by Uvicorn on `127.0.0.1`. By default it binds an ephemeral port. It atomically publishes `daemon.json` in the state directory with its endpoint and a random bearer token. Every daemon request, including health checks, requires the token. The client verifies the advertised daemon identity against the authenticated health response and bypasses environment HTTP proxies for IPC.

OS file locks serialize startup and enforce one daemon per resolved state directory. The client finds or launches the daemon on demand. The daemon owns the service lifecycle, so several adapters using the same state directory share runs, operation IDs, and logs. It exits after the configured idle period when there are no supervised services and no in-flight requests. Shutdown closes the supervisor and removes the daemon's own endpoint record.

On Windows, the client requests a detached process and a new process group when spawning the daemon. A stdio launcher's Job Object can still tie the daemon to the chat process. To keep the daemon and managed services alive across disconnects, launch `zed-runner daemon start` from an independent terminal before opening the MCP session.

## Process supervision

The [supervisor](../src/zed_runner_mcp/process_manager.py) keys runs by resolved workspace and service ID. Lifecycle operations serialize around each service. Optional idempotency keys let repeated start or restart requests resolve to the same operation, scoped to workspace, service, and action. An operation can outlive the caller's readiness wait. Call `get_operation` with the returned ID to inspect its outcome.

The supervisor resolves configured dependencies, checks declared ports, runs configured hooks, and starts the executable with its argument vector. A port conflict records the listener when it can be identified. Debug mode appends `debug.extra_args`, overlays `debug.extra_env`, and adds `debug.port` to the conflict check. Readiness combines all configured probes:

- **HTTP** sends a GET and checks the status and, optionally, a dotted JSON key against an expected value.
- **TCP** connects to the configured host and port.
- **Log** matches a regex against captured output after ANSI stripping.

The supervisor polls until the probes pass, the process exits, or the readiness deadline expires. With no active probes, a surviving process enters `running`. With successful probes it enters `ready`.

| Platform | Launch and cleanup |
| --- | --- |
| Windows | Launches suspended with `CREATE_NEW_PROCESS_GROUP`, attempts assignment to a Win32 Job Object with kill-on-close, then resumes the process. During shutdown it attempts `CTRL_BREAK_EVENT` and falls back to `psutil` termination when needed. After the grace period, it closes the job and uses `psutil` descendant handling and `taskkill /F /T` as needed. |
| POSIX | Launches with `start_new_session=True`. The child leads its own process group (PGID). Cleanup calls `killpg` with `SIGTERM`, waits for the grace period as needed, and follows with `SIGKILL` for remaining group members. |

The runner persists each managed process's PID and `create_time`. Recovery requires a live process with a matching creation time before reattaching to it, protecting against PID reuse. Port checks are diagnostic and never terminate the listener.

## LogHub

The [LogHub](../src/zed_runner_mcp/logs.py) captures combined stdout and stderr under `logs/<workspace-hash>/<service-id>/<run-id>.log` in the daemon state directory. Each run has its own file. Optional mirroring writes to `.zed/logs/<service-id>.log` in the workspace.

- Tail reads select recent lines. Incremental reads use an absolute byte cursor into a specific run, returning line-oriented results and a `next_cursor`. Search returns regex matches with one-based line numbers and surrounding lines.
- `mode="errors"` merges overlapping windows around common error markers such as `ERROR`, `Exception`, and `Traceback`. Each window includes up to three preceding lines and twelve following lines. Results honor the caller's line and byte limits.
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
