export const namespace = 'dshZedRunner'

export const en = {
  'tab.title': 'Zed Runner',
  'guide.title': 'Zed Service Monitor',
  'guide.description': 'Monitor current project services, listening ports, URLs, and live logs',
  'shortcut.error': 'Open a session before opening Zed Runner',
  'message.rejected': 'The session could not queue the message',
}

export const zh: typeof en = {
  'tab.title': 'Zed Runner',
  'guide.title': 'Zed 服务监控',
  'guide.description': '查看当前项目运行状态、监听端口、服务链接与实时日志',
  'shortcut.error': '请在会话内打开 Zed Runner 面板',
  'message.rejected': '会话无法将消息加入队列',
}

export type LocaleKey = keyof typeof en
