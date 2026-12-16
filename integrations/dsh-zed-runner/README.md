# Zed Runner for DeepSeek Harness

Zed Runner adds a native right-sidebar tab to the DeepSeek Harness (DSH) Web profile. It follows the tab's session workspace and the Web client's theme. Open the panel to see service status, ports, links, and logs, or queue a log excerpt in that session.

The plugin manifest targets DSH 0.3.0-rc.1 and 0.3.0-rc.2. Run the Web profile on loopback and install the Python package from the [Zed Runner repository](https://github.com/poliucode/zed-runner-mcp) into an environment accessible to the DSH host.

## Install from a checkout

Run these commands from `integrations/dsh-zed-runner` with Node.js 22.18+ and pnpm.

```sh
pnpm install
pnpm run verify
dsh plugin --profile web add .
dsh --profile web
```

For a local development link, use `dsh plugin --profile web add link:.` from the same directory. For a portable package, run `pnpm pack` and pass the resulting tarball path to `dsh plugin --profile web add`. Restart the Web profile after installation.

Open a session and choose **Zed Service Monitor** from the right sidebar guide. On Windows and Linux, the shortcut is **Ctrl+Shift+U**. On macOS, it is **Cmd+Shift+U**.

## Configuration

Set these fields on the `dsh-zed-runner` Cordis entry in the Web profile.

| Field | Behavior |
| --- | --- |
| `stateDir` | Use the daemon state in this directory. Defaults to `ZED_RUNNER_HOME`, then the platform location below. |
| `pythonExecutable` | Launch this interpreter with `-m zed_runner_mcp.daemon --state-dir …`. Takes precedence over `runnerCommand`. |
| `runnerCommand` | Launch this executable with `daemon start --state-dir …`. Use a path or executable name without extra arguments. |
| `panelHtmlPath` | Read panel HTML from this file. The plugin next tries the adjacent repository asset and then the daemon's `/ui` endpoint. |
| `autoStartDaemon` | Start the daemon on demand. Defaults to `true`. With `false`, start it separately with `zed-runner daemon start`. |
| `defaultScope` | Default for snapshot API requests that omit scope. Accepts `focused` (the default) or `all`. The session tab opens focused. |

Without a launcher override, the plugin checks the adjacent checkout's virtual environment, then `zed-runner` and platform-appropriate Python executables on `PATH`.

- Windows uses `%LOCALAPPDATA%/zed-runner-mcp`, or `~/AppData/Local/zed-runner-mcp` if the variable is unset.
- macOS uses `~/Library/Application Support/zed-runner-mcp`.
- Linux uses `$XDG_STATE_HOME/zed-runner-mcp` or `~/.local/state/zed-runner-mcp`.

The browser uses same-origin requests to the DSH host. The host reads the daemon token from the shared state directory and talks to the daemon over loopback. Service actions respect the runner's agent-control settings.

## Development

After editing the shared panel, run `npm ci`, `npm run typecheck`, and `npm run build` in the repository's `ui` directory to refresh the Python package's panel asset. Run `pnpm run verify` here to type-check, run the tests, build both plugin bundles, and check their runtime contracts.

See the [DSH plugin publishing guide](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/user/develop/basic/publish.md) for profile bundle installation details.
