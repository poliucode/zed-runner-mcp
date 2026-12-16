export const PLUGIN_ID = 'dsh-zed-runner'
export const TAB_KIND = 'zed-runner'
export const ROUTE_PREFIX = '/dsh-zed-runner'

export const MESSAGE = {
  ready: 'dsh-zed-runner:ready',
  context: 'dsh-zed-runner:context',
  send: 'dsh-zed-runner:send-message',
  result: 'dsh-zed-runner:send-message-result',
} as const

export type Scope = 'focused' | 'all'
export type Theme = 'light' | 'dark'
export type ServiceAction = 'start' | 'debug' | 'restart' | 'stop'

export interface PluginConfig {
  stateDir: string
  pythonExecutable?: string
  runnerCommand?: string
  panelHtmlPath?: string
  autoStartDaemon: boolean
  defaultScope: Scope
}

export interface SnapshotRequest {
  scope: Scope
  workspace_path?: string
  context_paths?: string[]
  include_zed?: boolean
}

export interface PanelContext {
  type: typeof MESSAGE.context
  theme: Theme
  workspacePath?: string
}

export interface SendMessageResult {
  type: typeof MESSAGE.result
  requestId: string
  ok: boolean
  error?: string
}

export function asRecord(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown> : undefined
}
