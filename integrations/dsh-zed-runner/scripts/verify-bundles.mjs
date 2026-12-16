import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { createHash } from 'node:crypto'
import { copyFile, mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { createServer, request } from 'node:http'
import { isBuiltin } from 'node:module'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'
import { runInContext, createContext } from 'node:vm'

const plugin = new URL('../', import.meta.url)
const hostFile = new URL('lib/index.js', plugin)
const hostSource = await readFile(hostFile, 'utf8')
const clientSource = await readFile(new URL('lib/client.js', plugin), 'utf8')
const patch = await readFile(new URL('cordis.patch.yml', plugin), 'utf8')
const pkg = JSON.parse(await readFile(new URL('package.json', plugin), 'utf8'))
const id = 'dsh-zed-runner'
const prefix = '/' + id
const panelPath = prefix + '/panel'

assert.equal(pkg.name, id)
assert.deepEqual(pkg.dependencies ?? {}, {})
assert.deepEqual(pkg.peerDependencies ?? {}, {})
assert.equal(pkg.dsh.bundle.patch, './cordis.patch.yml')
assert.equal(pkg.dsh.client.platform, 'web')
assert.equal(pkg.exports['.'], './lib/index.js')
assert.equal(pkg.exports['./client'], './lib/client.js')
assert.match(patch, /^- insert:\s+- id: dsh-zed-runner\s+name: 'dsh-zed-runner'\s+config:\s+autoStartDaemon: true\s+defaultScope: focused\s*$/)
assert.doesNotMatch(hostSource, /@deepseek-ai\/|\b(?:require|import)\s*\(/)
const imports = [...hostSource.matchAll(
  /\b(?:import\s+(?:[^'";]*?\bfrom\s*)?|export\s+[^'";]*?\bfrom\s*)["']([^"']+)["']/g,
)]
assert.ok(imports.length > 0)
for (const [, module] of imports) assert.ok(module.startsWith('node:') && isBuiltin(module), module)
assert.doesNotMatch(clientSource, /@deepseek-ai\/|^\s*(?:import|export)\s/m)

const client = await verifyClient()
assert.equal(client.name, id)
assert.equal(client.inject.join(','), 'locale,slots,sidebarRightTabs,sidebarRight')

const temporaryParent = process.env.ZED_RUNNER_TEST_TMP ?? tmpdir()
const temporary = await mkdtemp(join(temporaryParent, 'dsh-zed-runner-bundles-'))
const servers = []
try {
  await verifyHost()
} finally {
  for (const server of servers.reverse()) {
    await new Promise((resolve) => server.close(resolve))
  }
  await rm(temporary, { recursive: true, force: true })
}
console.log('Verified DSH plugin manifest, host routes, CSP, and client registrations.')

async function verifyClient() {
  const calls = {}
  const style = { remove: () => { calls.removedStyle = true } }
  const document = {
    createElement: (tag) => { assert.equal(tag, 'style'); return style },
    head: { append: (element) => { assert.equal(element, style) } },
  }
  document.documentElement = { dataset: {}, classList: { contains: () => false } }
  document.body = { hasAttribute: (name) => name === 'data-ds-dark-theme' }
  const window = {
    location: { origin: 'http://localhost' },
    __ModuleLoader__: { load: (mod) => { calls.module = mod } },
  }
  runInContext(clientSource, createContext({ window, document, URLSearchParams }), { filename: 'client.js' })
  assert.equal(calls.module.id, id)
  const react = {
    createElement: (type, props, ...children) => ({ type, props, children }),
    useRef: () => ({ current: { contentWindow: {
      postMessage: (message) => { calls.frameContext = message },
    } } }),
    useSyncExternalStore: (_subscribe, snapshot) => snapshot(),
    useState: (initial) => [initial()],
    useLayoutEffect: () => {},
  }
  const plugin = calls.module.factory((module) => {
    assert.equal(module, 'react')
    return react
  })
  const disposers = []
  const dispose = () => {}
  const ctx = {
    effect: (register) => disposers.push(register()),
    inject: (keys, register) => {
      assert.equal(keys.join(','), 'shortcuts')
      register(ctx)
    },
    locale: {
      register(namespace, dictionaries) { calls.locale = { namespace, dictionaries }; return dispose },
      bind(namespace) { return (key) => calls.locale.dictionaries.en[key] ?? namespace + '.' + key },
    },
    sidebarRightTabs: { register: (definition) => { calls.tab = definition; return dispose } },
    sidebarRight: {
      commandTarget: (target) => target ?? undefined,
      openTabFromTarget: (kind, target) => { calls.open = [kind, target] },
    },
    slots: {
      inject(name, register) { calls.slotName = name; return register() },
      register(options, body) { calls.slot = options; calls.body = body; return dispose },
    },
    shortcuts: { register: (command) => { calls.shortcut = command; return dispose } },
    get: (key, strict) => {
      assert.equal(strict, false)
      if (key === 'workspaces') return {
        list: {
          getSnapshot: () => ({ items: [{ sessionIds: ['session'], path: '/work' }] }),
          subscribe: () => dispose,
        },
      }
      return {
        list: { subscribe: () => dispose },
        async using(sessionId, options, operation) {
          calls.session = [sessionId, options.source]
          return operation({
            binding: { session: { prompt: (input, mode) => { calls.prompt = [input[0].text, mode] } } },
          })
        },
      }
    },
  }
  plugin.apply(ctx)
  assert.equal(calls.locale.namespace, 'dshZedRunner')
  assert.equal(calls.locale.dictionaries.zh['guide.title'], 'Zed 服务监控')
  assert.equal(calls.tab.id, id)
  assert.equal(calls.tab.kind, 'zed-runner')
  assert.equal(calls.tab.multiple, false)
  assert.equal(calls.tab.keepMounted, true)
  assert.equal(calls.tab.title(), 'Zed Runner')
  assert.equal(calls.tab.guide[0].title(), 'Zed Service Monitor')
  assert.equal(calls.tab.guide[0].icon().type, 'svg')
  assert.match(style.textContent, /\.dsh-zed-runner-frame.*width: 100%; height: 100%; border: 0; display: block;/)
  assert.equal(calls.slotName, 'sidebar.right.pane.tab')
  assert.equal(calls.slot.key, id)
  const props = calls.slot.inject('session')
  assert.equal(props.getWorkspacePath(), '/work')
  const frameComponent = calls.body(props)
  assert.equal(frameComponent.props.key, 'session')
  const frame = frameComponent.type(frameComponent.props)
  assert.equal(frame.type, 'iframe')
  assert.equal(frame.props.className, 'dsh-zed-runner-frame')
  assert.equal(frame.props.style, undefined)
  assert.equal(frame.props.src, '/dsh-zed-runner/panel?bridge=dsh&scope=focused&workspace=%2Fwork')
  frame.props.onLoad()
  assert.equal(calls.frameContext.theme, 'dark')
  assert.equal(calls.frameContext.workspacePath, '/work')
  props.subscribeWorkspace(() => {})()
  await props.sendToSession('Inspect these logs')
  assert.deepEqual(calls.session, ['session', 'controllerOperation'])
  assert.deepEqual(calls.prompt, ['Inspect these logs', 'queue'])
  assert.equal(calls.shortcut.id, 'zed-runner.open')
  for (const platform of ['linux', 'windows', 'macos']) {
    const binding = calls.shortcut.defaults['web:' + platform]
    assert.equal(binding.code, 'KeyU')
    assert.equal(binding.modifiers.join(','), 'primary,shift')
  }
  assert.equal(calls.shortcut.resolve({ target: null }).reason, 'Open a session before opening Zed Runner')
  const target = { sessionId: 'session' }
  calls.shortcut.resolve({ target }).run()
  assert.deepEqual(calls.open, ['zed-runner', target])
  for (const dispose of disposers.reverse()) dispose()
  assert.equal(calls.removedStyle, true)
  return plugin
}

async function listen(handler) {
  const server = createServer(handler)
  await new Promise((resolve, reject) => {
    server.once('error', reject)
    server.listen(0, '127.0.0.1', resolve)
  })
  servers.push(server)
  return server.address().port
}

function http(port, path, { method = 'GET', headers, chunks = [] } = {}) {
  return new Promise((resolve, reject) => {
    const req = request({ host: '127.0.0.1', port, path, method, headers, agent: false }, (res) => {
      const body = []
      res.on('data', (chunk) => body.push(chunk))
      res.on('error', reject)
      res.on('end', () => resolve({
        status: res.statusCode, headers: res.headers, body: Buffer.concat(body).toString('utf8'),
      }))
    })
    req.on('error', reject)
    for (const chunk of chunks) req.write(chunk)
    req.end()
  })
}

async function verifyHost() {
  const installed = join(temporary, 'node_modules', id)
  const library = join(installed, 'lib')
  await mkdir(library, { recursive: true })
  await copyFile(hostFile, join(library, 'index.js'))
  await writeFile(join(installed, 'package.json'), JSON.stringify(pkg))
  // Simulate an installed package that has no sibling Python checkout.
  const module = await import(pathToFileURL(join(library, 'index.js')).href)
  assert.equal(module.name, id)
  assert.deepEqual(module.inject, ['webServer'])
  const asset = await readFile(new URL('../../../src/zed_runner_mcp/assets/panel.html', import.meta.url), 'utf8')
  const calls = []
  let currentRun = { id: 'run' }
  const token = 'test-daemon-token'
  const daemonPort = await listen(async (req, res) => {
    const chunks = []
    for await (const chunk of req) chunks.push(chunk)
    const data = chunks.length ? JSON.parse(Buffer.concat(chunks).toString()) : undefined
    calls.push({ path: req.url, data })
    if (req.headers.authorization !== 'Bearer ' + token) {
      res.writeHead(401).end()
      return
    }
    if (req.url === '/ui') {
      res.end(asset)
      return
    }
    const response = req.url === '/services/status' ? { current_run: currentRun } : { status: 'ready' }
    res.end(JSON.stringify(response))
  })
  await writeFile(join(temporary, 'daemon.json'), JSON.stringify({
    host: '127.0.0.1', port: daemonPort, pid: process.pid, token, started_at: new Date().toISOString(),
  }))
  let route
  module.apply({
    effect: (register) => register(),
    webServer: { register: (value) => { route = value; return () => {} } },
  }, { stateDir: temporary, autoStartDaemon: false, defaultScope: 'all' })
  assert.equal(route.kind, 'prefix')
  assert.equal(route.path, prefix)
  const port = await listen(route.handler)
  const origin = 'http://127.0.0.1:' + port
  const headers = { Origin: origin, 'X-Zed-Runner-UI': '1', 'Content-Type': 'application/json' }
  const api = (name, data = {}, overrides = {}) => http(port, prefix + '/api/' + name, {
    method: 'POST', headers, chunks: [JSON.stringify(data)], ...overrides,
  })

  const panel = await http(port, panelPath + '?bridge=dsh')
  assert.equal(panel.status, 200)
  assert.equal(panel.headers['cache-control'], 'no-store')
  const csp = panel.headers['content-security-policy']
  assert.match(csp, /default-src 'none'/)
  assert.match(csp, /connect-src 'self'/)
  assert.match(csp, /frame-ancestors 'self'/)
  assert.doesNotMatch(panel.body.replace(/<(script|style)\b[^>]*>[\s\S]*?<\/\1>/gi, ''), /\sstyle\s*=/i)
  assert.doesNotMatch(panel.body, /<(?:script|link|img)\b[^>]*(?:src|href)\s*=/i)
  for (const [, , content] of panel.body.matchAll(/<(script|style)\b[^>]*>([\s\S]*?)<\/\1>/g)) {
    const hash = createHash('sha256').update(content.replace(/\r\n?/g, '\n')).digest('base64')
    assert.ok(csp.includes(`'sha256-${hash}'`))
  }
  assert.deepEqual(calls.map((call) => call.path), ['/health', '/ui'])
  assert.equal((await http(port, prefix + '/missing')).status, 404)
  assert.equal((await http(port, panelPath, { method: 'POST' })).headers.allow, 'GET')
  assert.equal((await api('snapshot', {}, { method: 'GET', chunks: [] })).headers.allow, 'POST')
  assert.equal((await api('snapshot', {}, { headers: { Origin: origin } })).status, 403)
  assert.equal((await api('snapshot', {}, { headers: { 'X-Zed-Runner-UI': '1' } })).status, 403)
  assert.equal((await api('snapshot', {}, { headers: { ...headers, Origin: 'https://example.invalid' } })).status, 403)
  assert.equal((await api('snapshot', {}, { headers: {
    ...headers, Host: 'example.invalid', Origin: 'http://example.invalid',
  } })).status, 403)
  assert.equal((await api('snapshot', {}, { headers: { ...headers, 'X-Zed-Runner-UI': ['1', '1'] } })).status, 403)
  assert.equal((await api('unknown')).status, 404)
  assert.equal((await api('snapshot', {}, { chunks: ['[1]'] })).status, 400)
  assert.equal((await api('snapshot', {}, { chunks: ['{'] })).status, 400)
  assert.equal((await api('snapshot', {}, { headers: { ...headers, 'Content-Length': 1024 * 1024 + 1 } })).status, 413)
  assert.equal((await api('snapshot', {}, { chunks: [Buffer.alloc(1024 * 1024), 'x'] })).status, 413)
  assert.equal((await api('action', { action: 'invalid' })).status, 400)
  assert.equal((await api('open-url', { url: 'file:///invalid' })).status, 400)
  assert.equal(calls.length, 2)

  assert.equal((await api('snapshot')).status, 200)
  assert.equal(calls.at(-1).data.scope, 'all')
  const snapshot = { scope: 'focused', workspace_path: '/work', context_paths: ['/work'], include_zed: false }
  await api('snapshot', snapshot, { headers: { ...headers, Origin: origin.replace('http:', 'https:') } })
  assert.deepEqual(calls.at(-1), { path: '/panel/snapshot', data: snapshot })
  const target = { workspace_path: '/work', service_id: 'demo' }
  await api('logs', { ...target, mode: 'errors', redact: false })
  assert.deepEqual(calls.at(-1), { path: '/logs/read', data: { ...target, mode: 'errors' } })
  await api('open-zed', { target_path: '/work/main.py', line: 10 })
  assert.deepEqual(calls.at(-1), { path: '/zed/open', data: { target_path: '/work/main.py', line: 10 } })
  for (const [action, operation, mode] of [
    ['start', 'start', 'run'], ['restart', 'restart', undefined], ['debug', 'restart', 'debug'],
    ['debug', 'start', 'debug'], ['stop', 'stop', undefined],
  ]) {
    const start = calls.length
    const result = await api('action', { ...target, action, force: true, caller: 'wrong', agent_control: false })
    assert.equal(result.status, 200)
    const { data, path } = calls.at(-1)
    assert.equal(path, '/services/' + operation)
    assert.equal(data.mode, mode)
    assert.equal(data.caller, 'dsh-panel')
    assert.equal(data.agent_control, true)
    assert.match(data.idempotency_key, /^[\da-f-]{36}$/)
    if (action === 'stop') assert.equal(data.force, true)
    else assert.equal(data.wait_timeout_sec, 2)
    if (action === 'debug') {
      assert.deepEqual(calls[start + 1], { path: '/services/status', data: target })
      currentRun = null
    }
  }
}
