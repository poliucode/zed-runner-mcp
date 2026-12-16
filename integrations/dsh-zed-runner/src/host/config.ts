import { homedir } from 'node:os'
import { isAbsolute, join, resolve } from 'node:path'
import { asRecord, type PluginConfig } from '../shared/types.ts'

function nonempty(value: unknown): string | undefined {
  return typeof value === 'string' && value.trim() ? value.trim() : undefined
}

function resolvePath(path: string, home = homedir()): string {
  return resolve(path === '~' ? home : /^~[/\\]/.test(path) ? join(home, path.slice(2)) : path)
}

function executable(value: unknown): string | undefined {
  const command = nonempty(value)
  return command && (isAbsolute(command) || /[/\\]/.test(command)) ? resolvePath(command) : command
}

export function defaultStateDir(env = process.env, platform: string = process.platform, home = homedir()): string {
  const override = nonempty(env.ZED_RUNNER_HOME)
  if (override) return resolvePath(override, home)

  let base: string
  if (platform === 'win32') base = env.LOCALAPPDATA || join(home, 'AppData', 'Local')
  else if (platform === 'darwin') base = join(home, 'Library', 'Application Support')
  else base = env.XDG_STATE_HOME || join(home, '.local', 'state')
  return join(resolvePath(base, home), 'zed-runner-mcp')
}

export function normalizeConfig(rawConfig: unknown): PluginConfig {
  const raw = asRecord(rawConfig)
  const stateDir = nonempty(raw?.stateDir)
  const panelHtmlPath = nonempty(raw?.panelHtmlPath)
  return {
    stateDir: stateDir ? resolvePath(stateDir) : defaultStateDir(),
    pythonExecutable: executable(raw?.pythonExecutable),
    runnerCommand: executable(raw?.runnerCommand),
    panelHtmlPath: panelHtmlPath ? resolvePath(panelHtmlPath) : undefined,
    autoStartDaemon: raw?.autoStartDaemon !== false,
    defaultScope: raw?.defaultScope === 'all' ? 'all' : 'focused',
  }
}
