/**
 * Opt-in smoke test. Real GigaCode process, local synthetic input, real UI.
 * An explicit --memory mode exercises HTTP without binding a port in a restricted CI.
 */
import { spawn } from 'node:child_process'
import { Duplex } from 'node:stream'
import { once } from 'node:events'
import { mkdirSync, readFileSync, writeFileSync, appendFileSync, mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { setImmediate as flush } from 'node:timers/promises'
import assert from 'node:assert/strict'
import { chromium, type Route } from 'playwright'
import { Store } from '../server/catalog.ts'
import { createCockpit } from '../server/http.ts'
import { readProbe } from '../server/local.ts'

const port = Number(process.env.COCKPIT_TEST_PORT || 4379)
const root = 'http://127.0.0.1:' + port
const memory = process.argv.includes('--memory')
const store = new Store()
const server = createCockpit(store, port)
const tmp = mkdtempSync(join(tmpdir(), 'cockpit-transport-'))
const input = join(tmp, 'stream.jsonl')
const out = 'docs/screenshots'
mkdirSync(out, { recursive: true })
writeFileSync(input, '', { mode: 0o600 })
await store.setup(['--watch', input])

async function dispatch(route: Route) {
  const url = new URL(route.request().url())
  if (url.origin !== root) return route.abort()
  const chunks: Buffer[] = []
  const socket = new Duplex({
    read() {},
    write(b, _, done) {
      chunks.push(Buffer.from(b))
      done()
    },
  })
  const finish = once(socket, 'finish')
  server.emit('connection', socket)
  socket.push('GET ' + url.pathname + ' HTTP/1.0\r\nHost: ' + url.host + '\r\nConnection: close\r\n\r\n')
  const sse = url.pathname === '/api/stream'
  if (sse) await flush()
  else await finish
  const raw = Buffer.concat(chunks)
  const i = raw.indexOf('\r\n\r\n')
  const [status, ...lines] = raw.subarray(0, i).toString().split('\r\n')
  const headers: Record<string, string> = {}
  for (const line of lines) {
    const idx = line.indexOf(': ')
    if (idx > 0) headers[line.slice(0, idx).toLowerCase()] = line.slice(idx + 2)
  }
  socket.destroy()
  // A finite SSE response makes Chromium reconnect for the next snapshot.
  const data = raw.subarray(i + 4)
  const body = sse ? Buffer.concat([Buffer.from('retry: 120\n'), data]) : data
  await route.fulfill({ status: Number(status.split(' ')[1]), headers, body })
}
async function check() {
  if (!memory) {
    server.listen(port, '127.0.0.1')
    await once(server, 'listening')
  }
  console.log(memory ? 'HTTP in memory, finite SSE responses' : 'HTTP + SSE at ' + root)
  const browser = await chromium.launch({
    args: process.env.COCKPIT_SINGLE_PROCESS ? ['--single-process', '--no-zygote'] : [],
  })
  try {
    const page = await browser.newPage({
      viewport: { width: 1920, height: 1080 },
      timezoneId: 'Europe/Moscow',
    })
    page.setDefaultTimeout(7500)
    const failures: string[] = []
    page.on('pageerror', (err) => failures.push(err.message))
    if (memory) await page.route('**/*', dispatch)
    await page.goto(root + '/#w1')
    await page.locator('.mode.live').waitFor()
    const lines = readFileSync('fixtures/formatter-26.11.141.jsonl', 'utf8').trim().split('\n')
    appendFileSync(input, lines[0] + '\n' + lines[1].slice(0, 9))
    await store.tick()
    await page.waitForFunction(() => document.querySelectorAll('.t-row').length === 1)
    appendFileSync(input, lines[1].slice(9) + '\n')
    await store.tick()
    await page.waitForFunction(() => document.querySelectorAll('.t-row').length === 2)
    appendFileSync(input, lines.slice(2).join('\n') + '\n')
    await store.tick()
    await page.waitForFunction(() => document.querySelectorAll('.t-row').length === 4)
    assert.ok(!(await page.locator('body').innerText()).includes('SYNTHETIC_ONLY'))
    await page.reload()
    await page.waitForFunction(() => document.querySelectorAll('.t-row').length === 4)
    await page.getByText('В Replay', { exact: true }).click()
    await page.locator('.mode:not(.live)').waitFor()
    console.log('Formatter contract: partial row, streaming, reload and Replay passed')
    const start = Date.now()
    const child = spawn(process.execPath, ['--import', 'tsx', 'server/probe.ts'], {
      stdio: ['ignore', 'inherit', 'inherit'],
    })
    const poll = setInterval(() => void store.tick(), 75)
    let code: number | null
    try {
      code = await new Promise<number | null>((ok, bad) => {
        child.on('close', ok)
        child.on('error', bad)
      })
    } finally {
      clearInterval(poll)
    }
    await store.tick()
    const actual = readProbe()
    assert.ok(actual && actual.events[0]?.at >= start && !actual.live, 'Fresh CLI capture not available')
    await page.getByRole('button', { name: 'Сессии', exact: true }).click()
    await page.locator('.option').filter({ hasText: 'Проверка GigaCode' }).click()
    await page.waitForFunction(
      (count) =>
        document.querySelectorAll('.t-row').length === count &&
        document.querySelector('.case-name h1')?.textContent?.includes('Проверка GigaCode') &&
        !document.querySelector('.mode.live'),
      actual.events.length,
    )
    await page.waitForTimeout(550)
    await page.screenshot({ path: out + '/07-cli.png', animations: 'disabled' })
    const native = actual.events.filter((e) => e.id.startsWith('g'))
    const callIndex = native.findIndex((e) => e.kind === 'call' && e.tool === 'read_file' && e.callId)
    const call = native[callIndex]
    const result =
      call && native.slice(callIndex + 1).find((e) =>
        e.kind === 'result' && e.callId === call.callId && e.status === 'success',
      )
    const end = native.findLast((e) => e.kind === 'end' && !e.parent && e.agent === 'GigaCode')
    console.log(
      'CLI events in UI:',
      actual.events.length,
      'projected actions:',
      native.length,
      'successful read_file:',
      !!result,
    )
    assert.deepEqual(failures, [])
    if (!result || end?.status !== 'success' || native.indexOf(end) <= native.indexOf(result) || code !== 0) {
      console.error(
        'INCOMPLETE: no successful native read_file / result / end. Process diagnostics are separate.',
      )
      process.exitCode = 1
      return
    }
    assert.equal(actual.issues, 0)
    assert.ok(actual.jsonEvents && actual.jsonEvents >= 3)
    await page.getByText('События stream-json · ' + actual.jsonEvents, { exact: true }).waitFor()
    for (const action of [call, result, end]) {
      // The timeline renders newest first. Check the actual rows, including the joined result.
      const row = page.locator('.t-row').nth(actual.events.length - 1 - actual.events.indexOf(action))
      await row.locator('.t-title').filter({ hasText: action.title }).waitFor()
      await row.locator('.result-status.' + action.status).waitFor()
      if (action.callId) {
        await row.click()
        const details = page.locator('.details')
        await details.locator('.field').filter({ hasText: 'Инструмент' }).getByText('read_file', { exact: true }).waitFor()
        await details.getByText(call.callId!, { exact: true }).waitFor()
        await details.getByRole('button', { name: 'Закрыть детали' }).click()
      }
    }
    console.log('PASS: installed GigaCode completed the synthetic task and its tool events reached the UI.')
  } finally {
    await browser.close()
  }
}
try {
  await check()
} catch (e) {
  console.error('Check failed:', (e as NodeJS.ErrnoException).code || String(e).slice(0, 450))
  process.exitCode = 1
} finally {
  server.close()
  server.closeAllConnections()
  await store.close()
  rmSync(tmp, { recursive: true, force: true })
}
