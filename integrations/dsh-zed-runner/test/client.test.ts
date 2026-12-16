import assert from 'node:assert/strict'
import { test } from 'node:test'
import { sessionProps, type ClientContext } from '../src/client/app.ts'
import { handleFrameMessage, panelUrl } from '../src/client/panel-tab.ts'
import { MESSAGE } from '../src/shared/types.ts'

test('constructs a same-origin iframe URL with encoded workspace and bridge context', () => {
  const workspace = 'C:\\Work space\\demo#?&中文'
  const url = new URL(panelUrl(workspace), 'http://localhost')
  assert.equal(url.pathname, '/dsh-zed-runner/panel')
  assert.equal(url.searchParams.get('bridge'), 'dsh')
  assert.equal(url.searchParams.get('scope'), 'focused')
  assert.equal(url.searchParams.get('workspace'), workspace)
  assert.equal(new URL(panelUrl(), url).searchParams.has('workspace'), false)
})

test('requires the exact iframe source and same origin before sending context or forwarding prompts', async () => {
  const origin = 'http://localhost:3080'
  const posted: unknown[] = []
  const frame = { postMessage: (data: unknown, target: string) => posted.push([data, target]) } as unknown as Window
  const context = { theme: 'dark' as const, workspacePath: '/workspace' }
  const sent: string[] = []
  const send = async (text: string) => { sent.push(text) }
  const receive = (data: unknown, source: unknown = frame, sender = origin) => handleFrameMessage(
    { data, source, origin: sender } as MessageEvent, frame, origin, context, send, () => 'Queue refused',
  )
  await receive({ type: MESSAGE.ready }, {})
  await receive({ type: MESSAGE.ready }, frame, 'https://example.invalid')
  await receive({ type: MESSAGE.send, requestId: 'bad', text: 'spoofed' }, {})
  assert.deepEqual(posted, [])
  assert.deepEqual(sent, [])
  await receive({ type: MESSAGE.ready })
  await receive({ type: MESSAGE.send, requestId: 'a', text: 'Inspect these logs' })
  await receive({ type: MESSAGE.send, requestId: 'b', text: ' ' })
  await receive({ type: MESSAGE.send, requestId: 123, text: 'ignored' })
  assert.deepEqual(sent, ['Inspect these logs'])
  assert.deepEqual(posted, [
    [{ type: MESSAGE.context, ...context }, origin],
    [{ type: MESSAGE.result, requestId: 'a', ok: true }, origin],
    [{ type: MESSAGE.result, requestId: 'b', ok: false, error: 'Queue refused' }, origin],
  ])

  await handleFrameMessage({
    data: { type: MESSAGE.send, requestId: 'c', text: 'queued text' }, source: frame, origin,
  } as MessageEvent, frame, origin, context, async () => { throw new Error('Session ended') }, () => 'Queue refused')
  assert.deepEqual(posted.at(-1), [{ type: MESSAGE.result, requestId: 'c', ok: false, error: 'Session ended' }, origin])
})

test('tracks both stores and queues text against the tab session', async () => {
  let workspace: string | undefined = '/workspace'
  const workspaces = new Set<() => void>()
  const sessions = new Set<() => void>()
  const calls: unknown[] = []
  let receipt: unknown = { ok: true, value: { accepted: true } }
  const ctx = {
    get(key: string) {
      if (key === 'workspaces') return {
        list: {
          getSnapshot: () => ({ items: [{ path: '/unrelated', sessionIds: ['other'] }, { path: workspace, sessionIds: ['tab'] }] }),
          subscribe: (fn: () => void) => { workspaces.add(fn); return () => workspaces.delete(fn) },
        },
      }
      return {
        list: {
          getSnapshot: () => ({ byId: { tab: { cwd: '/fallback' } } }),
          subscribe: (fn: () => void) => { sessions.add(fn); return () => sessions.delete(fn) },
        },
        async using(id: string, options: unknown, operation: (ref: unknown) => Promise<unknown>) {
          calls.push([id, options])
          return operation({ binding: { session: { prompt: async (...args: unknown[]) => {
            calls.push(args)
            return receipt
          } } } })
        },
      }
    },
  } as unknown as ClientContext
  const props = sessionProps(ctx, 'tab', (key) => key)
  assert.equal(props.getWorkspacePath(), '/workspace')
  let updates = 0
  const unsubscribe = props.subscribeWorkspace(() => { updates++ })
  workspace = undefined
  workspaces.forEach((fn) => fn())
  sessions.forEach((fn) => fn())
  assert.equal(updates, 2)
  assert.equal(props.getWorkspacePath(), '/fallback')
  unsubscribe()
  assert.equal(workspaces.size + sessions.size, 0)
  await props.sendToSession('Inspect these logs')
  assert.deepEqual(calls, [
    ['tab', { source: 'controllerOperation' }],
    [[{ type: 'text', text: 'Inspect these logs' }], 'queue'],
  ])
  receipt = { ok: false, error: { message: 'Session is stopping' } }
  await assert.rejects(props.sendToSession('Inspect these logs'), /Session is stopping/)
  const absent = sessionProps({ get: () => undefined } as unknown as ClientContext, 'tab', () => 'No session')
  await assert.rejects(absent.sendToSession('Inspect these logs'), /No session/)
})
