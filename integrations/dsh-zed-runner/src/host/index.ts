import { randomUUID } from 'node:crypto'
import type { IncomingMessage, ServerResponse } from 'node:http'
import { isIP } from 'node:net'
import { ROUTE_PREFIX, PLUGIN_ID, asRecord, type ServiceAction, type SnapshotRequest } from '../shared/types.ts'
import { normalizeConfig } from './config.ts'
import { BridgeError, DaemonBridge, openExternalUrl } from './daemon-bridge.ts'

export const name = PLUGIN_ID
export const inject = ['webServer']

const panelPath = ROUTE_PREFIX + '/panel'
const apiPrefix = ROUTE_PREFIX + '/api/'
const apiRoutes = new Set(['snapshot', 'action', 'logs', 'open-zed', 'open-url'])
const maxBodyBytes = 1024 * 1024

interface HostContext {
  webServer: {
    register(route: {
      kind: 'prefix'
      path: string
      handler(req: IncomingMessage, res: ServerResponse): Promise<void>
    }): () => void
  }
  effect?(register: () => () => void, label?: string): unknown
}

function header(req: IncomingMessage, name: string): string | undefined {
  const values = req.headersDistinct?.[name]
  if (values) return values.length === 1 ? values[0] : undefined
  const value = req.headers[name]
  return typeof value === 'string' ? value : undefined
}

function loopbackAddress(address: string): boolean {
  // URL.hostname brackets IPv6 while socket.remoteAddress does not.
  const host = address.replace(/^\[(.*)\]$/, '$1').replace(/^::ffff:/i, '')
  return host === '::1' || (isIP(host) === 4 && host.startsWith('127.'))
}

function loopbackHost(host: string): boolean {
  const authority = /^(localhost|127(?:\.\d{1,3}){3}|\[::1\])(?::(\d{1,5}))?$/i.exec(host)
  return !!authority && (!authority[2] || (Number(authority[2]) > 0 && Number(authority[2]) <= 65535)) &&
    (authority[1].toLowerCase() === 'localhost' || loopbackAddress(authority[1]))
}

function json(res: ServerResponse, status: number, data: unknown): void {
  res.writeHead(status, { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' })
  res.end(JSON.stringify(data))
}

async function requestBody(req: IncomingMessage): Promise<Record<string, unknown>> {
  if (Number(header(req, 'content-length')) > maxBodyBytes) {
    throw new BridgeError(413, 'Request body exceeds 1 MiB.')
  }
  const chunks: Buffer[] = []
  let length = 0
  for await (const chunk of req.iterator({ destroyOnReturn: false }) as AsyncIterable<Buffer>) {
    length += chunk.length
    if (length > maxBodyBytes) throw new BridgeError(413, 'Request body exceeds 1 MiB.')
    chunks.push(chunk)
  }
  try {
    const data = asRecord(JSON.parse(Buffer.concat(chunks).toString('utf8')))
    if (data) return data
  } catch {
    // Treat malformed JSON and non-object input alike.
  }
  throw new BridgeError(400, 'Expected a JSON object.')
}

function serviceAction(value: unknown): ServiceAction {
  if (value === 'start' || value === 'debug' || value === 'restart' || value === 'stop') return value
  throw new BridgeError(400, 'Expected action start, debug, restart or stop.')
}

export function apply(ctx: HostContext, rawConfig?: unknown): void {
  const config = normalizeConfig(rawConfig)
  const bridge = new DaemonBridge(config)

  async function handleApi(route: string, params: Record<string, unknown>, res: ServerResponse): Promise<void> {
    const { workspace_path, service_id } = params
    const target = { workspace_path, service_id }
    let result: Awaited<ReturnType<DaemonBridge['post']>>
    switch (route) {
      case 'snapshot': {
        const snapshot: SnapshotRequest = { scope: config.defaultScope }
        if (params.scope === 'all' || params.scope === 'focused') snapshot.scope = params.scope
        if (typeof workspace_path === 'string') snapshot.workspace_path = workspace_path
        if (Array.isArray(params.context_paths) && params.context_paths.every((path) => typeof path === 'string')) {
          snapshot.context_paths = params.context_paths
        } else if (snapshot.workspace_path) {
          snapshot.context_paths = [snapshot.workspace_path]
        }
        if (typeof params.include_zed === 'boolean') snapshot.include_zed = params.include_zed
        result = await bridge.post('/panel/snapshot', snapshot)
        break
      }
      case 'action': {
        const action = serviceAction(params.action)
        const control = { ...target, caller: 'dsh-panel', agent_control: true, idempotency_key: randomUUID() }
        if (action === 'stop') {
          result = await bridge.post('/services/stop', { ...control, force: params.force === true })
          break
        }
        let operation = action === 'restart' ? 'restart' : 'start'
        if (action === 'debug') {
          const status = await bridge.post('/services/status', target)
          if (status.status !== 200) {
            json(res, status.status, status.data)
            return
          }
          if (asRecord(status.data)?.current_run != null) operation = 'restart'
        }
        const mode = action === 'restart' ? undefined : action === 'debug' ? 'debug' : 'run'
        result = await bridge.post('/services/' + operation, { ...control, mode, wait_timeout_sec: 2.0 })
        break
      }
      case 'logs': {
        const { run_id, cursor, tail_lines, mode } = params
        result = await bridge.post('/logs/read', { ...target, run_id, cursor, tail_lines, mode })
        break
      }
      case 'open-zed':
        result = await bridge.post('/zed/open', { target_path: params.target_path, line: params.line })
        break
      case 'open-url':
        await openExternalUrl(params.url)
        result = { status: 200, data: { opened: true, url: params.url } }
        break
      default:
        return json(res, 404, { detail: 'Not Found' })
    }
    json(res, result.status, result.data)
  }

  async function handler(req: IncomingMessage, res: ServerResponse): Promise<void> {
    try {
      const path = req.url?.split('?', 1)[0] ?? ''
      const isPanel = path === panelPath
      const route = path.startsWith(apiPrefix) ? path.slice(apiPrefix.length) : ''
      const isApi = path.startsWith(apiPrefix)
      if (!isPanel && !isApi) return json(res, 404, { detail: 'Not Found' })
      const method = isPanel ? 'GET' : 'POST'
      if (req.method !== method) {
        res.setHeader('allow', method)
        return json(res, 405, { detail: 'Method Not Allowed' })
      }
      const host = header(req, 'host')
      if (!host || !loopbackHost(host) || !loopbackAddress(req.socket.remoteAddress ?? '')) {
        return json(res, 403, { detail: 'Invalid Host' })
      }
      if (isPanel) {
        const { html, csp } = await bridge.loadPanelHtml()
        res.writeHead(200, {
          'content-type': 'text/html; charset=utf-8',
          'content-security-policy': csp,
          'cache-control': 'no-store',
          'referrer-policy': 'same-origin',
        })
        res.end(html)
        return
      }
      const origin = header(req, 'origin')
      if (header(req, 'x-zed-runner-ui') !== '1' || (origin !== `http://${host}` && origin !== `https://${host}`)) {
        return json(res, 403, { detail: 'Invalid UI request' })
      }
      if (!apiRoutes.has(route)) return json(res, 404, { detail: 'Not Found' })
      await handleApi(route, await requestBody(req), res)
    } catch (error) {
      if (res.destroyed) return
      if (error instanceof BridgeError) {
        if (error.status === 413) {
          res.setHeader('connection', 'close')
          req.resume()
        }
        return json(res, error.status, { detail: error.message })
      }
      json(res, 500, { detail: 'Zed Runner could not complete the request.' })
    }
  }

  const register = () => ctx.webServer.register({ kind: 'prefix', path: ROUTE_PREFIX, handler })
  if (ctx.effect) ctx.effect(register, 'Zed Runner panel routes')
  else register()
}
