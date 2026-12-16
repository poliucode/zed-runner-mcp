import type * as React from 'react'
import { MESSAGE, ROUTE_PREFIX, asRecord, type PanelContext, type SendMessageResult, type Theme } from '../shared/types.ts'

export const frameClass = 'dsh-zed-runner-frame'

type UseTheme = (select: (state?: { active?: { colorScheme?: unknown } }) => unknown) => unknown

export interface RunnerTabProps {
  sessionId?: string
  tab?: { sessionId?: string }
  useTheme?: UseTheme
  getWorkspacePath(): string | undefined
  subscribeWorkspace(listener: () => void): () => void
  sendToSession(text: string): Promise<unknown>
  messageRejected(): string
}

export interface FrameContext {
  theme: Theme
  workspacePath?: string
}

export function panelUrl(workspacePath?: string): string {
  const query = new URLSearchParams({ bridge: 'dsh', scope: 'focused' })
  if (workspacePath) query.set('workspace', workspacePath)
  return ROUTE_PREFIX + '/panel?' + query.toString()
}

function domTheme(): Theme {
  const root = document.documentElement
  const theme = root.dataset.theme
  if (theme === 'light' || theme === 'dark') return theme
  return document.body.hasAttribute('data-ds-dark-theme') || root.classList.contains('dark') ? 'dark' : 'light'
}

function subscribeDomTheme(listener: () => void): () => void {
  const observer = new MutationObserver(listener)
  observer.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme', 'class'] })
  observer.observe(document.body, { attributes: true, attributeFilter: ['data-ds-dark-theme'] })
  return () => observer.disconnect()
}

export function sendFrameContext(frame: Window | null | undefined, origin: string, context: FrameContext): void {
  const message: PanelContext = { type: MESSAGE.context, ...context }
  frame?.postMessage(message, origin)
}

export async function handleFrameMessage(
  event: MessageEvent<unknown>, frame: Window | null | undefined, origin: string,
  context: FrameContext, sendToSession: RunnerTabProps['sendToSession'], messageRejected: () => string,
): Promise<void> {
  if (!frame || event.origin !== origin || event.source !== frame) return
  const data = asRecord(event.data)
  if (data?.type === MESSAGE.ready) {
    sendFrameContext(frame, origin, context)
    return
  }
  if (data?.type !== MESSAGE.send || typeof data.requestId !== 'string' || !data.requestId) return
  const result: SendMessageResult = { type: MESSAGE.result, requestId: data.requestId, ok: false }
  try {
    if (typeof data.text !== 'string' || !data.text.trim()) throw new Error(messageRejected())
    await sendToSession(data.text)
    result.ok = true
  } catch (error) {
    result.error = error instanceof Error && error.message ? error.message : messageRejected()
  }
  frame.postMessage(result, origin)
}

export function createRunnerTabBody({ React }: { React: typeof import('react') }) {
  function RunnerFrame(props: RunnerTabProps): React.ReactElement {
    const frame = React.useRef<HTMLIFrameElement>(null)
    const workspacePath = React.useSyncExternalStore(props.subscribeWorkspace, props.getWorkspacePath)
    const fallbackTheme = React.useSyncExternalStore(subscribeDomTheme, domTheme)
    const hostTheme = props.useTheme?.((state) => state?.active?.colorScheme)
    const theme = hostTheme === 'dark' || hostTheme === 'light' ? hostTheme : fallbackTheme
    // Deliver context changes without navigating the iframe.
    const [src] = React.useState(() => panelUrl(workspacePath))
    const origin = window.location.origin

    React.useLayoutEffect(() => {
      const onMessage = (event: MessageEvent<unknown>) => {
        void handleFrameMessage(
          event, frame.current?.contentWindow, origin, { theme, workspacePath },
          props.sendToSession, props.messageRejected,
        )
      }
      window.addEventListener('message', onMessage)
      sendFrameContext(frame.current?.contentWindow, origin, { theme, workspacePath })
      return () => window.removeEventListener('message', onMessage)
    }, [origin, theme, workspacePath, props.sendToSession, props.messageRejected])

    return React.createElement('iframe', {
      ref: frame,
      className: frameClass,
      src,
      title: 'Zed Runner',
      referrerPolicy: 'same-origin',
      onLoad: () => sendFrameContext(frame.current?.contentWindow, origin, { theme, workspacePath }),
    })
  }

  return function RunnerTabBody(props: RunnerTabProps): React.ReactElement {
    return React.createElement(RunnerFrame, { ...props, key: props.tab?.sessionId ?? props.sessionId })
  }
}
