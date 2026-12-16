# zed-runner-mcp

[![CI](https://github.com/poliucode/zed-runner-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/poliucode/zed-runner-mcp/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
[![Python >=3.11](https://img.shields.io/badge/python-%3E%3D3.11-blue)](https://www.python.org/)

[English](README.md) · [架构说明](docs/ARCHITECTURE.md) · [代理技能](skills/zed-runner/SKILL.md) · [配置示例](examples/)

**zed-runner-mcp** 让本地代理运行和诊断 Zed 工作区中定义的开发服务。Antigravity、Codex、DSH、Claude Code 和 Zed 使用相同的运行器状态目录时，可以共享守护进程、服务状态和日志。

- 直接使用已有的 `.zed/tasks.json`，无需额外配置运行器。通过 `.zed/runner.toml` 增加服务依赖、就绪探针和代理控制权限。
- 按 `run_id` 区分各次运行，用 `cursor` 增量读取。`mode="errors"` 提取错误上下文，默认去除 ANSI 控制序列并遮蔽常见格式的凭据。
- 在 Windows 上优先用 Win32 Job Object 管理进程树，在类 Unix 系统上使用 POSIX 进程组。
- 可以组合 HTTP、TCP 和日志正则三类就绪探针，以调试模式启动服务，并生成 Zed 调试器附加配置。
- 可以查找 Zed 最近打开的工作区，读取 Zed 应用诊断信息。运行服务本身无需安装 Zed。

```text
Agent (Antigravity / Codex / DSH / Claude Code / Zed)
  <-> Thin MCP Server (stdio / streamable-http)
    <-> Shared Loopback Bearer Daemon
      <-> ProcessSupervisor / LogHub / ZedBridge
```

## 快速开始

需要 Python 3.11 或更高版本。包发布到索引后，如果客户端的 PATH 中有 `uvx`，可用以下命令启动服务端、检查本机环境并生成配置。

```sh
uvx zed-runner-mcp
uvx --from zed-runner-mcp zed-runner doctor
uvx --from zed-runner-mcp zed-runner snippet --client codex
```

在源码检出目录中，可以安装到本地 `.venv`。

```sh
uv sync
uv run zed-runner doctor
uv run zed-runner snippet --client codex --local
```

把生成的命令和参数填入客户端。也可用 `snippet --executable PATH` 为指定的可执行文件生成配置。如果希望独立安装，可以在包发布后使用 `pipx install zed-runner-mcp`，或在源码检出目录中使用 `pipx install .`，然后运行 `zed-runner doctor` 和 `zed-runner snippet --client codex --local`。

选择包含 `.zed/tasks.json` 或 `.zed/runner.toml` 的工作区。例如，标签为 `My Service` 的任务默认对应服务 ID `my-service`。如果 `zed-runner` 已在 PATH 中，可直接运行以下命令。从源码运行时，在运行器源码检出目录中给命令加上 `uv run` 前缀。

```sh
zed-runner status --workspace /path/to/workspace
zed-runner start --workspace /path/to/workspace my-service
zed-runner logs --workspace /path/to/workspace my-service --errors
```

### v0.2 工作区初始化与监控

```sh
zed-runner init --workspace /path/to/workspace --dry-run
zed-runner init --workspace /path/to/workspace
zed-runner watch --workspace /path/to/workspace
```

`init` 会识别 Maven 和 Spring Boot（包括 Maven 模块）、Gradle、提供 `dev` 或 `start` 脚本的 Node 项目（包括 Vite 和 Next.js）、Python 和 FastAPI，以及 Go。检测到服务时会生成 `.zed/tasks.json` 和 `.zed/runner.toml`，有调试器附加设置时还会生成 `.zed/debug.json`。请检查生成的命令和端口是否适合项目。已有文件默认跳过，`--force` 可覆盖。`--dry-run` 仅输出计划和生成内容。未忽略 `.zed/logs/` 时，命令会给出提醒。

可在 Zed 底部终端或任意终端运行 `watch`。面板显示服务状态、运行模式、PID、端口、调用方和最近的错误，并展示一个服务的近期日志。`--service ID` 选择要查看日志的服务，状态表仍显示全部服务。默认选择第一个有当前运行记录的服务，若都没有则选择第一个服务。交互式终端下使用备用屏幕并按当前终端高度自动调整默认日志行数（`--once` 或非 TTY 下默认 20 行）。可用 `--interval SEC` 指定大于 0 的有限刷新间隔，用 `--tail N` 指定非负日志行数，或用 `--once` 查看一次快照。按 Ctrl+C 退出。

### 跨客户端交互面板（Antigravity MCP App + 本地 Web 控制台）

`zed-runner-mcp` 将同一套中文/双语面板同时提供给 **Antigravity MCP App**（`ui://zed-runner/panel.html`，支持右侧 `aux_pane` 与左侧 `global` 入口）以及 **守护进程内置本地 Web 服务**（`/ui`，可直接用于 **Codex**、**DeepSeek Harness** 右侧内置浏览器、Claude Code、Zed 与系统浏览器）：

- **按当前会话项目聚焦**：默认通过显式 `workspace_path`、MCP `roots/list`、会话粘性记忆或进程工作目录（支持子目录向上回溯及父目录子树收敛）只聚焦当前会话项目，并在存在其他后台运行项目时展示紧凑的「其他项目运行中」切换徽章；对尚未配置的项目显示一键初始化引导卡片。
- **实时状态、端口与一键操控**：展示 `运行中 / 就绪`、`启动中`、`异常`、`已停止` 统计、PID 与运行时长、进程树递归监听端口徽章（`监听中` / `调试`）、完整可点击服务链接（默认采用 `http://localhost:<port><base_path>`）、一键即时 `启动`/`调试`/`重启`/`停止` 以及可展开的报错高亮日志抽屉，支持 **发给 AI 排查**（Antigravity）或 **复制 AI 排查上下文**（Web / Codex / DSH）。
- **回环安全认证与可选固定端口**：`zed-runner ui` 与 `open_runner_panel` 生成 60 秒单次有效的 `/ui/auth?ticket=...` 链接，兑换 `HttpOnly` 会话 Cookie 并校验回环 `Host`、`Origin` 与 `X-Zed-Runner-UI` 防 CSRF 请求头，完整继承 `--read-only` 与 `--allowed-roots` 限制。可通过 `ZED_RUNNER_PORT` 指定首选固定端口（被占用时自动回退随机空闲端口）。
- 打包产物已预编译到 `src/zed_runner_mcp/assets/panel.html`，Python 安装零 Node.js 运行时依赖。如需自定义前端，可在 `ui/` 下运行 `npm install && npm run build`（或通过 `ZED_RUNNER_APP_HTML` 指定开发中的 HTML 文件）。

## 客户端配置

将下面的服务条目合并到现有配置中。示例通过 `uvx` 启动 stdio 服务端。使用本地安装时，复制 `zed-runner snippet --local` 为客户端生成的命令和参数，再按需追加 MCP 服务端参数。`snippet --client` 的可选值为 `antigravity`、`codex`、`claude`、`zed` 和 `generic`。

在 Windows 上，如果当前 Python 可执行文件旁有 `pythonw.exe`，`snippet --local` 会生成 `pythonw.exe -m zed_runner_mcp` 的无窗口启动配置，否则会回退到已安装的 `zed-runner-mcp.exe` 启动器。守护进程使用 `CREATE_NO_WINDOW` 启动，并尝试添加 `CREATE_BREAKAWAY_FROM_JOB`。如果启动失败，会去掉后一个标志重试。如果启动器的 Job Object 仍将守护进程绑定到聊天会话，可提前在独立终端运行 `zed-runner daemon start`，并使用相同的状态目录。

### Antigravity

打开 MCP 设置，按界面显示的配置路径编辑 `mcp_config.json`。[Antigravity 配置指南](https://codelabs.developers.google.com/getting-started-google-antigravity)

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

将此配置段加入 `~/.codex/config.toml`，也可以放在受信任项目的 `.codex/config.toml` 中。[Codex MCP 配置](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)

```toml
[mcp_servers.zed-runner-mcp]
command = "uvx"
args = ["zed-runner-mcp"]
```

### Claude Code

将条目加入项目根目录的 `.mcp.json`，并在提示时批准该服务器。[Claude Code MCP 配置](https://code.claude.com/docs/en/mcp)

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

将条目加入 Zed 的 `settings.json` 中的 `context_servers`。[Zed MCP 配置](https://zed.dev/docs/ai/mcp)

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

### DSH 和通用 MCP 客户端

DeepSeek Harness 支持直接接入 MCP 工具与安装原生右侧栏插件（两者共享同一个本机守护进程）：

- **原生右侧栏插件（[`integrations/dsh-zed-runner`](integrations/dsh-zed-runner/README.md)）**：在 DSH 右侧栏 `+` 引导页注册 **Zed Runner / Zed 服务监控** 独立标签页（支持 `Ctrl+Shift+U`），自动跟随当前会话项目、同步浅/深色主题，并支持一键启停、浏览器跳转及直接将报错队列发送给当前 DSH 会话排查。
- **MCP 工具接入**：把下面的条目合并到当前配置档的 `cordis.patch.yml` 顶层补丁列表。[DSH 配置档补丁格式](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.2.2-rc.5/docs/user/guide/mcp-memory.md#bring-another-mcp-server)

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

对于接受 `mcpServers` 对象的通用 stdio 客户端，`zed-runner snippet --client generic` 会生成与 Antigravity 示例相同的 JSON。若客户端要求逐项填写，选择 stdio，命令填 `uvx`，参数填一项 `zed-runner-mcp`。

对于接受 Streamable HTTP URL 的客户端，在回环地址启动 MCP 监听器，并连接 `http://127.0.0.1:8765/mcp`。

```sh
zed-runner-mcp --transport streamable-http --host 127.0.0.1 --port 8765
```

## 工作区配置

### .zed/tasks.json

支持注释和尾随逗号。通常写成任务对象数组，也支持单个任务对象、`{"tasks": [...]}` 包装对象或以任务标签为键的对象。每个任务都需要非空的标签，应用 TOML 覆盖后得到的服务需要非空的 `command`。运行器还会读取 `args`（参数数组）、`cwd`、`env` 和 `allow_concurrent_runs` 等字段。运行器根据任务标签生成小写 ASCII 服务 ID，用连字符分隔，遇到重复时加数字后缀。

### .zed/runner.toml

使用 `[services.<id>]` 覆盖同 ID 的任务，也可通过 `task_label` 按完整标签匹配任务，或为任务指定新的服务 ID。只在 TOML 中定义的服务需要提供自己的 `command`。同名值以 TOML 为准，`env`、`ready_check`、`debug` 和 `debug.extra_env` 会合并各自的条目。

| 配置表 | 字段与默认值 |
| --- | --- |
| `[runner]` | `strict_allowlist`（默认关闭）、`env_file`（默认尝试使用工作区中已有的 `.env`）、`mirror_log_to_zed`（默认 `false`）。 |
| `[services.<id>]` | `task_label`、`label`（默认使用任务标签或 ID）、`command`、`args`（默认 `[]`）、`cwd`（默认为工作区目录）、`env`（字符串映射）、`env_file`（覆盖运行器默认值）、`allow_concurrent_runs`（默认 `false`）、`ports`（默认 `[]`，启动前检查冲突）、`base_path`（可选 URL 路径前缀如 `"/api"`，未设置时对 Spring Boot 自动识别 `server.servlet.context-path`）、`url_host`（默认 `"localhost"`）、`urls`（显式配置的服务地址列表，默认 `[]`）、`graceful_timeout_sec`（默认 `5.0`）、`depends_on`（服务 ID 列表，默认 `[]`）、`before_start`（启动前钩子，默认 `[]`）、`allow_agent_control`（非严格模式下默认 `true`）、`mirror_log_to_zed`（继承运行器默认值）、`encoding`（默认 `"utf-8"`）、`error_regex`（可选）。 |
| `[services.<id>.ready_check]` | `http_url`、`http_status`（默认 `200`）、`http_json_field`（点号分隔的键路径）、`http_json_value`（预期值）、`tcp_host`（默认 `"127.0.0.1"`）、`tcp_port`、`log_regex`、`timeout_sec`（默认 `30.0`）、`interval_sec`（默认 `0.5`）。配置的探针都通过后，服务才进入就绪状态。 |
| `[services.<id>.debug]` | `port`（调试模式下检查端口冲突）、`extra_args`（调试启动时追加，默认 `[]`）、`extra_env`（调试启动时覆盖环境变量）、`adapter_type`（可显式指定，也可由可执行文件推断）、`request_name`（生成的附加配置默认使用 `"attach"`）。应用需通过自身的参数或环境变量开启调试端口。 |

服务 ID 可使用英文字母、数字、下划线和连字符。服务命令使用可执行文件和独立的参数数组。`before_start` 支持 shell 命令字符串、argv 数组或含 `command` 和可选 `args` 的表。也可直接提供一个字符串或一个表作为钩子。

用 `encoding` 指定服务输出的文本编码，例如 `"utf-8"` 或 `"gbk"`。`"auto"` 优先尝试 UTF-8，失败时在 Windows 上使用 GBK，在其他平台使用区域设置首选的编码。日志以 UTF-8 保存。默认错误过滤器匹配 `ERROR`、`Traceback` 和异常名称等标记。可为服务设置 `error_regex`，在使用 `mode="errors"` 或 `zed-runner logs --errors` 时替换默认过滤器。

**环境变量优先级。** `ServiceSpec.env` 仅包含所选 env 文件、`tasks.json` 中的任务 `env` 和 `runner.toml` 中的服务 `env` 显式配置的变量，优先级依次升高。子进程启动时仍会继承守护进程的环境，并用这些配置值覆盖。调试模式下 `debug.extra_env` 的优先级最高。env 文件按服务级 `env_file`、`[runner].env_file`、工作区中已有的 `.env` 的顺序选取。相对路径以工作区为基准。变量替换可使用继承的环境值，支持 `${VAR}`、`${VAR:-fallback}` 和 `$ZED_WORKTREE_ROOT`（也可写作 `${ZED_WORKTREE_ROOT}`）。守护进程在启动时继承环境。托管服务或 Zed 桥接需要的环境变量，应在守护进程启动前设置。

### 安全与守护进程设置

| 选项 | 作用 |
| --- | --- |
| `--allowed-roots ROOTS` | 将工作区路径和 `open_in_zed` 的目标限制在解析后的根目录内，并限制工作区发现结果和可查询的操作。可重复传入，也可用逗号或系统路径分隔符分隔（Windows 为 `;`，POSIX 为 `:`）。 |
| `--read-only` | 禁用 MCP 的 `start_service`、`stop_service` 和 `restart_service`。诊断工具仍可用，包括 `open_in_zed`。 |
| `--strict-allowlist` | 可由代理控制的服务及其依赖都必须在 TOML 中显式声明 `allow_agent_control = true`。也可用 `[runner].strict_allowlist = true` 为单个工作区启用该策略。 |
| `--state-dir DIR` / `ZED_RUNNER_HOME` | 优先级为显式参数、环境变量、平台默认值。默认使用 Windows 的 Local AppData、macOS 的 `~/Library/Application Support` 或 Linux 的 `$XDG_STATE_HOME`（回退到 `~/.local/state`）下的 `zed-runner-mcp` 子目录。 |
| `ZED_RUNNER_IDLE_TIMEOUT` | 守护进程空闲超时，单位为秒，默认 `1800`。无活动服务且无处理中请求时，可在超时后退出。设为 `0` 可禁用空闲退出。 |
| `ZED_RUNNER_PORT` | 可选的守护进程与 `/ui` Web 面板首选固定端口（仅绑定 `127.0.0.1`，若端口已被占用则自动回退随机空闲端口）。 |
| `ZED_CONFIG_DIR` / `ZED_DATA_DIR` / `ZED_LOG_FILE` / `ZED_CLI_PATH` | 可覆盖 Zed 设置目录、数据目录、应用日志和 CLI 路径。 |

本机使用时，让 MCP HTTP 监听器绑定回环地址。Bearer 认证保护的是内部守护进程接口。工作区限制由 MCP 适配器实施，服务命令和钩子以守护进程所属用户的权限运行，因此请使用受信任的工作区。日志读取默认按常见格式遮蔽凭据，磁盘日志和可选的 `.zed/logs/` 镜像可能包含敏感内容。

## MCP 工具

没有列出默认值的参数为必填项。服务启动模式为 `"run"` 或 `"debug"`，日志模式为 `"raw"` 或 `"errors"`。

| 工具 | 参数 | 用途 |
| --- | --- | --- |
| `discover_workspaces` | `include_zed=true`, `limit=30` | 发现正在运行服务的工作区和 Zed 最近打开的工作区。 |
| `list_services` | `workspace_path` | 列出服务配置和代理控制权限。 |
| `get_service_status` | `workspace_path`, `service_id=null` | 查看单个服务或整个工作区的状态，包括已知端口冲突。 |
| `start_service` | `workspace_path`, `service_id`, `mode="run"`, `wait_timeout_sec=20.0`, `idempotency_key=null`, `caller=null` | 启动已配置的服务，短暂等待其就绪。 |
| `stop_service` | `workspace_path`, `service_id`, `force=false`, `caller=null` | 停止受监督的服务进程树。 |
| `restart_service` | `workspace_path`, `service_id`, `mode=null`, `wait_timeout_sec=20.0`, `idempotency_key=null`, `caller=null` | 重启服务，默认沿用上次的运行模式。 |
| `get_operation` | `operation_id` | 查询生命周期操作的进度。 |
| `read_service_logs` | `workspace_path`, `service_id`, `run_id="current"`, `cursor=null`, `tail_lines=100`, `max_bytes=32768`, `mode="raw"`, `strip_ansi=true`, `redact=true` | 读取末尾日志、增量日志或错误上下文。 |
| `search_service_logs` | `workspace_path`, `service_id`, `query`, `run_id="current"`, `context_lines=2`, `max_matches=50`, `strip_ansi=true`, `redact=true` | 用正则表达式搜索单次运行的日志。 |
| `generate_zed_debug_config` | `workspace_path`, `service_id` | 返回 Zed 调试器附加配置。 |
| `read_zed_logs` | `tail_lines=100`, `level=null`, `query=null`, `max_bytes=32768` | 按级别和文本筛选 Zed 应用日志。 |
| `inspect_zed_config` | — | 检查 Zed 的上下文服务器和代理服务器配置，凭据字段会被遮蔽。 |
| `open_in_zed` | `target_path`, `line=null` | 在 Zed 中打开目录或文件，打开文件时可指定行号。 |
| `daemon_health` | — | 查看守护进程状态和活动服务数量，必要时自动启动守护进程。 |
| `open_runner_panel` | `workspace_path=null`, `scope="focused"`, `open_browser=false` | 打开按当前会话聚焦的交互式服务管理面板（支持 Antigravity `aux_pane`/`global` 视图与一次性本地 Web 链接；设 `open_browser=true` 可直接用浏览器打开）。内部 `app_*` 工具标记了 `visibility: ["app"]`。 |

启动和重启会返回 `status`、`operation_id`、`run_id` 和 `log_tail`。如果 `status="starting"`，用 `get_operation` 轮询，直到操作进入 `succeeded`、`failed` 或 `timeout`。增量读取日志时，将返回的 `next_cursor` 作为下次请求的 `cursor`，并使用同一个具体 `run_id`。首次读取可用 `"current"` 或 `"previous"` 选择运行记录，也可直接指定仍保留的运行 ID。

## CLI 参考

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

- `--workspace` 默认为当前目录。`status` 省略服务 ID 时显示全部服务。`start` 默认以普通模式运行。`restart` 会沿用当前或上次运行的模式（如有）。`--wait` 默认 20 秒。
- `logs` 默认读取 `current` 的末尾 100 行。`--run` 还接受 `previous` 或具体运行 ID。`open-log` 在 Zed 中打开当前运行的日志。
- `daemon start` 启动或复用共享守护进程。`daemon stop` 关闭守护进程并停止托管服务。`doctor` 检查状态目录、可选的 Zed 路径以及已有守护进程的状态。`doctor --strict` 还要求本机具备 Zed 设置、工作区数据库、日志和 CLI。
- `snippet` 默认生成 `generic` 格式。`--local` 生成本地安装的启动命令和参数。`--executable` 解析指定路径并生成空参数列表。

```text
zed-runner-mcp [--transport {stdio,streamable-http}] [--host HOST] [--port PORT]
               [--allowed-roots ROOTS] [--read-only] [--strict-allowlist] [--state-dir DIR]
zed-runner-mcp --version

python -m zed_runner_mcp.daemon [--state-dir DIR] [--port PORT] [--idle-timeout SEC]
```

MCP 服务端默认使用 `stdio`，HTTP 监听器默认绑定 `127.0.0.1:8000`。内部守护进程绑定 `127.0.0.1`，默认选择空闲端口（`--port 0`）。直接运行守护进程时，`--idle-timeout` 可覆盖 `ZED_RUNNER_IDLE_TIMEOUT`。

两个入口命令及 `zed-runner` 的各子命令都支持用 `-h` 或 `--help` 查看帮助。

## 示例

把示例的 `.zed/` 文件复制到同类型的现有项目中，并按守护进程的环境调整可执行文件路径。

| 工作区 | 使用条件 |
| --- | --- |
| [Spring Boot](examples/spring-boot/.zed/) | 需要 Maven 和 Spring Boot Maven 插件，在 `8080` 端口提供 `/actuator/health`。如果 Windows 上的 Maven 使用批处理启动器，请用 `mvn.cmd` 或其完整路径。调试模式在 `127.0.0.1:5005` 开启 JDWP，`debug.json` 提供对应的附加配置。在 Zed 中附加调试器需要 [Java 扩展](https://zed.dev/docs/languages/java#debugging)。 |
| [Vite / Node](examples/vite-node/.zed/) | 需要 Node 和项目本地安装的 Vite 依赖。Vite 监听 `127.0.0.1:5173`，调试模式在 `127.0.0.1:9229` 开启 Node 检查器。 |
| [Python / FastAPI](examples/python-fastapi/.zed/) | 需要 `main:app`、默认 OpenAPI 路由和安装了 Uvicorn 的 Python 环境。如果守护进程的 PATH 指向其他环境，请在 `command` 中指定应用所用的 Python 可执行文件。 |

服务生命周期和日志排查流程见 [代理技能](skills/zed-runner/SKILL.md)。项目采用 [MIT 许可证](LICENSE)。
