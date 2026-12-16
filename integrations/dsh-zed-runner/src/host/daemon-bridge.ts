import { spawn, type ChildProcess } from 'node:child_process'
import { constants } from 'node:fs'
import { access, readFile, stat } from 'node:fs/promises'
import { request as httpRequest } from 'node:http'
import { basename, dirname, join } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'
import { fileURLToPath } from 'node:url'
import { asRecord, type PluginConfig } from '../shared/types.ts'

const moduleDir = dirname(fileURLToPath(import.meta.url))
const repoRoot = join(moduleDir, basename(moduleDir) === 'lib' ? '../../..' : '../../../..')
const launchOptions = { detached: true, stdio: 'ignore', windowsHide: true } as const
const startupTimeout = 10_000
const healthTimeout = 500
const requestTimeout = 30_000
const retryCodes = new Set(['ECONNREFUSED', 'ECONNRESET'])

interface Endpoint {
  host: string
  port: number
  pid: number
  token: string
  started_at: string
}

interface DaemonResponse {
  status: number
  body: string
}

interface Command {
  executable: string
  args: string[]
}

export class BridgeError extends Error {
  readonly status: number

  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

async function readEndpoint(stateDir: string): Promise<Endpoint | undefined> {
  try {
    const data = asRecord(JSON.parse(await readFile(join(stateDir, 'daemon.json'), 'utf8')))
    if (!data || data.host !== '127.0.0.1' ||
        typeof data.port !== 'number' || !Number.isInteger(data.port) || data.port < 1 || data.port > 65535 ||
        typeof data.pid !== 'number' || !Number.isInteger(data.pid) || data.pid < 1 ||
        typeof data.token !== 'string' || !/^[\x21-\x7e]+$/.test(data.token) ||
        typeof data.started_at !== 'string' || !data.started_at) return
    return { host: data.host, port: data.port, pid: data.pid, token: data.token, started_at: data.started_at }
  } catch {
    return undefined
  }
}

function requestEndpoint(
  endpoint: Endpoint, method: 'GET' | 'POST', path: string, timeout: number, params?: object,
): Promise<DaemonResponse> {
  const body = params === undefined ? undefined : JSON.stringify(params)
  const headers: Record<string, string | number> = { Authorization: `Bearer ${endpoint.token}` }
  if (body !== undefined) {
    headers['Content-Type'] = 'application/json'
    headers['Content-Length'] = Buffer.byteLength(body)
  }
  return new Promise((resolve, reject) => {
    const req = httpRequest({
      hostname: endpoint.host, port: endpoint.port, path, method, headers,
      agent: false,
      signal: AbortSignal.timeout(timeout),
    }, (res) => {
      const chunks: Buffer[] = []
      res.on('data', (chunk: Buffer) => chunks.push(chunk))
      res.on('error', reject)
      res.on('end', () => resolve({
        status: res.statusCode ?? 502,
        body: Buffer.concat(chunks).toString('utf8'),
      }))
    })
    req.on('error', reject)
    req.end(body)
  })
}

async function healthyEndpoint(stateDir: string, timeout = healthTimeout): Promise<Endpoint | undefined> {
  const endpoint = await readEndpoint(stateDir)
  if (!endpoint) return
  try {
    const response = await requestEndpoint(endpoint, 'GET', '/health', timeout)
    if (response.status === 200) return endpoint
  } catch {
    // The record can outlive the daemon or be replaced during startup.
  }
}

async function* daemonCommands(config: PluginConfig): AsyncGenerator<Command> {
  const stateArgs = ['--state-dir', config.stateDir]
  const pythonArgs = ['-m', 'zed_runner_mcp.daemon', ...stateArgs]
  const runnerArgs = ['daemon', 'start', ...stateArgs]
  if (config.pythonExecutable) {
    yield { executable: config.pythonExecutable, args: pythonArgs }
    return
  }
  if (config.runnerCommand) {
    yield { executable: config.runnerCommand, args: runnerArgs }
    return
  }
  const windows = process.platform === 'win32'
  const venv = join(repoRoot, '.venv', windows ? 'Scripts' : 'bin')
  for (const name of windows ? ['pythonw.exe', 'python.exe'] : ['python3', 'python']) {
    const executable = join(venv, name)
    try {
      await access(executable, constants.X_OK)
      yield { executable, args: pythonArgs }
    } catch {
      // An installed plugin may be outside the runner checkout.
    }
  }
  // Older installed runner releases accept --state-dir before the subcommand.
  yield { executable: 'zed-runner', args: [...stateArgs, 'daemon', 'start'] }
  for (const executable of windows ? ['pythonw', 'python'] : ['python3', 'python']) {
    yield { executable, args: pythonArgs }
  }
}

function launch(command: Command): ChildProcess {
  const child = spawn(command.executable, command.args, launchOptions)
  child.unref()
  return child
}

async function readPanelFile(path: string): Promise<string | undefined> {
  try {
    if ((await stat(path)).isFile()) return await readFile(path, 'utf8')
  } catch {
    // A checkout-independent install can serve the asset from the daemon.
  }
}

export function preparePanelHtml(html: string): { html: string; csp: string } {
  let csp = "default-src 'none'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
  const metaTags = /<meta\b(?:[^>'"]|'[^']*'|"[^"]*")*>/gi
  for (const meta of html.matchAll(metaTags)) {
    const attributes = [...meta[0].matchAll(/\s+([\w:-]+)\s*=\s*(['"])(.*?)\2/gds)]
    const policy = attributes.find((attr) => attr[1].toLowerCase() === 'http-equiv')
    const content = attributes.find((attr) => attr[1].toLowerCase() === 'content')
    const span = content?.indices?.[3]
    if (policy?.[3].toLowerCase() !== 'content-security-policy' || !content || !span) continue
    const original = content[3].replace(/&(?:quot|apos|#39|#34|amp);/g, (entity) => ({
      '&quot;': '"', '&apos;': "'", '&#39;': "'", '&#34;': '"', '&amp;': '&',
    })[entity] ?? entity)
    const directives = original.split(';').map((part) => part.trim())
      .filter((part) => part && !/^(?:connect-src|frame-ancestors)(?:\s|$)/i.test(part))
    directives.push("connect-src 'self'")
    const metaCsp = directives.join('; ')
    directives.push("frame-ancestors 'self'")
    csp = directives.join('; ')
    const encoded = metaCsp.replaceAll('&', '&amp;').replaceAll(content[2], content[2] === '"' ? '&quot;' : '&#39;')
    const start = meta.index + span[0]
    const end = meta.index + span[1]
    return { html: html.slice(0, start) + encoded + html.slice(end), csp }
  }
  return { html, csp }
}

export class DaemonBridge {
  private readonly config: PluginConfig
  private startup?: Promise<Endpoint>

  constructor(config: PluginConfig) {
    this.config = config
  }

  private async start(): Promise<Endpoint> {
    const deadline = Date.now() + startupTimeout
    for await (const command of daemonCommands(this.config)) {
      if (Date.now() >= deadline) break
      const child = launch(command)
      let failed = false
      child.on('error', () => { failed = true })
      child.on('exit', (code) => { failed = code !== 0 })
      while (Date.now() < deadline) {
        const endpoint = await healthyEndpoint(
          this.config.stateDir, Math.max(1, Math.min(healthTimeout, deadline - Date.now())),
        )
        if (endpoint) return endpoint
        if (failed) break
        const remaining = deadline - Date.now()
        if (remaining > 0) await delay(Math.min(150, remaining))
      }
    }
    throw new BridgeError(503, 'Zed Runner did not start. Check the daemon installation and plugin configuration.')
  }

  private async endpoint(): Promise<Endpoint> {
    const endpoint = await healthyEndpoint(this.config.stateDir)
    if (endpoint) return endpoint
    if (!this.config.autoStartDaemon) throw new BridgeError(503, 'The Zed Runner daemon is unavailable.')
    this.startup ??= this.start().finally(() => { this.startup = undefined })
    return this.startup
  }

  private async request(method: 'GET' | 'POST', path: string, params?: object): Promise<DaemonResponse> {
    const endpoint = await this.endpoint()
    try {
      return await requestEndpoint(endpoint, method, path, requestTimeout, params)
    } catch (error) {
      const code = asRecord(error)?.code
      if (typeof code !== 'string' || !retryCodes.has(code)) {
        throw new BridgeError(502, 'The Zed Runner daemon did not respond.')
      }
      const refreshed = await this.endpoint()
      try {
        return await requestEndpoint(refreshed, method, path, requestTimeout, params)
      } catch {
        throw new BridgeError(502, 'The Zed Runner daemon did not respond.')
      }
    }
  }

  async post(path: string, params: object): Promise<{ status: number; data: unknown }> {
    const { status, body } = await this.request('POST', path, params)
    try {
      return { status, data: JSON.parse(body) as unknown }
    } catch {
      throw new BridgeError(502, 'The Zed Runner daemon returned invalid JSON.')
    }
  }

  async loadPanelHtml(): Promise<{ html: string; csp: string }> {
    for (const path of [this.config.panelHtmlPath, join(repoRoot, 'src', 'zed_runner_mcp', 'assets', 'panel.html')]) {
      if (!path) continue
      const html = await readPanelFile(path)
      if (html) return preparePanelHtml(html)
    }
    const response = await this.request('GET', '/ui')
    if (response.status !== 200) throw new BridgeError(502, 'The Zed Runner daemon could not serve the panel.')
    return preparePanelHtml(response.body)
  }
}

export async function openExternalUrl(url: unknown): Promise<void> {
  const parsed = typeof url === 'string' && /^https?:\/\//i.test(url) && !/[\s\p{Cc}\p{Cf}]/u.test(url)
    ? URL.parse(url) : null
  if (!parsed?.hostname || parsed.port === '0') {
    throw new BridgeError(400, 'Expected an HTTP or HTTPS URL with a host and no whitespace or controls.')
  }
  const command = process.platform === 'win32'
    ? { executable: 'rundll32.exe', args: ['url.dll,FileProtocolHandler', parsed.href] }
    : { executable: process.platform === 'darwin' ? 'open' : 'xdg-open', args: [parsed.href] }
  await new Promise<void>((resolve, reject) => {
    const child = launch(command)
    child.once('spawn', resolve)
    child.once('error', () => reject(new BridgeError(502, 'The default browser could not be launched.')))
  })
}
