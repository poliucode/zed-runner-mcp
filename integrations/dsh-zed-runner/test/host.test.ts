import assert from 'node:assert/strict'
import { mkdtemp, rm, writeFile } from 'node:fs/promises'
import { createServer } from 'node:http'
import type { AddressInfo } from 'node:net'
import { homedir, tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { test } from 'node:test'
import { defaultStateDir, normalizeConfig } from '../src/host/config.ts'
import { BridgeError, DaemonBridge, openExternalUrl, preparePanelHtml } from '../src/host/daemon-bridge.ts'

test('uses the runner state directory on each platform and expands home paths', () => {
  const home = homedir()
  assert.equal(defaultStateDir({}, 'win32', home), join(home, 'AppData', 'Local', 'zed-runner-mcp'))
  assert.equal(defaultStateDir({ LOCALAPPDATA: home }, 'win32', home), join(home, 'zed-runner-mcp'))
  assert.equal(defaultStateDir({}, 'darwin', home), join(home, 'Library', 'Application Support', 'zed-runner-mcp'))
  assert.equal(defaultStateDir({}, 'linux', home), join(home, '.local', 'state', 'zed-runner-mcp'))
  assert.equal(defaultStateDir({ XDG_STATE_HOME: '~/state' }, 'linux', home), join(home, 'state', 'zed-runner-mcp'))
  assert.equal(defaultStateDir({ ZED_RUNNER_HOME: '~/runner' }, 'darwin', home), join(home, 'runner'))
})

test('normalizes supported config and falls back on invalid values', () => {
  assert.deepEqual(normalizeConfig({
    stateDir: ' state ', pythonExecutable: ' python3 ', runnerCommand: './runner',
    panelHtmlPath: '~/panel.html', autoStartDaemon: false, defaultScope: 'all',
  }), {
    stateDir: resolve('state'), pythonExecutable: 'python3', runnerCommand: resolve('runner'),
    panelHtmlPath: join(homedir(), 'panel.html'), autoStartDaemon: false, defaultScope: 'all',
  })
  assert.equal(normalizeConfig({ defaultScope: 'other' }).defaultScope, 'focused')
  assert.equal(normalizeConfig(null).autoStartDaemon, true)
})

test('replaces CSP in the meta and header while keeping hashes', () => {
  const html = `<meta content='default-src &#39;none&#39;; script-src &#39;sha256-abc&#39;; style-src &#39;sha256-xyz&#39;; connect-src https://example.invalid' http-equiv='CONTENT-SECURITY-POLICY'><p>Panel</p>`
  const panel = preparePanelHtml(html)
  assert.match(panel.html, /connect-src &#39;self&#39;/)
  assert.match(panel.csp, /script-src 'sha256-abc'; style-src 'sha256-xyz'/)
  assert.match(panel.csp, /connect-src 'self'; frame-ancestors 'self'/)
  assert.doesNotMatch(panel.html, /example\.invalid/)
  assert.match(panel.html, /<p>Panel<\/p>/)
  assert.equal(preparePanelHtml('<p>Panel</p>').html, '<p>Panel</p>')
})

test('prefers a configured panel file and falls back to the checkout asset', async (t) => {
  const parent = process.env.ZED_RUNNER_TEST_TMP ?? tmpdir()
  const dir = await mkdtemp(join(parent, 'dsh-zed-runner-'))
  t.after(() => rm(dir, { recursive: true, force: true }))
  const path = join(dir, 'panel.html')
  await writeFile(path, '<p>Configured panel</p>')
  const config = normalizeConfig({ stateDir: dir, panelHtmlPath: path, autoStartDaemon: false })
  assert.match((await new DaemonBridge(config).loadPanelHtml()).html, /Configured panel/)
  assert.match((await new DaemonBridge({ ...config, panelHtmlPath: dir }).loadPanelHtml()).html, /theme-toggle/)
})

test('authenticates daemon requests and retries a reset against the new daemon record', async (t) => {
  const parent = process.env.ZED_RUNNER_TEST_TMP ?? tmpdir()
  const dir = await mkdtemp(join(parent, 'dsh-zed-runner-'))
  t.after(() => rm(dir, { recursive: true, force: true }))
  const calls: [string | undefined, string | undefined, string | undefined][] = []
  const daemon = async (token: string, reset?: () => Promise<void>) => {
    const server = createServer(async (req, res) => {
      calls.push([req.method, req.url, req.headers.authorization])
      const chunks: Buffer[] = []
      for await (const chunk of req) chunks.push(chunk)
      if (req.url === '/panel/snapshot' && reset) {
        await reset()
        req.socket.destroy()
        return
      }
      const authorized = req.headers.authorization === 'Bearer ' + token
      res.writeHead(authorized ? 200 : 401)
      res.end(chunks.length ? Buffer.concat(chunks) : '{}')
    })
    await new Promise<void>((resolve, reject) => {
      server.once('error', reject)
      server.listen(0, '127.0.0.1', resolve)
    })
    t.after(() => new Promise<void>((resolve) => server.close(() => resolve())))
    return {
      host: '127.0.0.1', port: (server.address() as AddressInfo).port,
      pid: process.pid, token, started_at: new Date().toISOString(),
    }
  }
  const path = join(dir, 'daemon.json')
  const replacement = await daemon('new-token')
  const original = await daemon('old-token', () => writeFile(path, JSON.stringify(replacement)))
  await writeFile(path, JSON.stringify(original))
  const bridge = new DaemonBridge(normalizeConfig({ stateDir: dir, autoStartDaemon: false }))
  assert.deepEqual(await bridge.post('/panel/snapshot', { scope: 'focused' }), {
    status: 200, data: { scope: 'focused' },
  })
  assert.deepEqual(calls, [
    ['GET', '/health', 'Bearer old-token'],
    ['POST', '/panel/snapshot', 'Bearer old-token'],
    ['GET', '/health', 'Bearer new-token'],
    ['POST', '/panel/snapshot', 'Bearer new-token'],
  ])
  await writeFile(path, JSON.stringify({ ...replacement, host: 'example.invalid' }))
  await assert.rejects(bridge.post('/panel/snapshot', {}), { status: 503 })
  assert.equal(calls.length, 4)
  await writeFile(path, JSON.stringify({ ...replacement, token: 'stale-token' }))
  await assert.rejects(bridge.post('/panel/snapshot', {}), { status: 503 })
  assert.deepEqual(calls.at(-1), ['GET', '/health', 'Bearer stale-token'])
})

test('rejects unsafe browser URLs before launching anything', async () => {
  for (const url of ['file:///panel.html', 'javascript:alert(1)', 'https://', 'https://example.invalid:0',
    'https://example.invalid/white space', 'https://example.invalid/\u0000', 'https://example.invalid/\u200B', null]) {
    await assert.rejects(openExternalUrl(url), (error: unknown) => error instanceof BridgeError && error.status === 400)
  }
})
