import assert from 'node:assert/strict'
import { once } from 'node:events'
import { appendFile, mkdtemp, rename, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { Duplex } from 'node:stream'
import { test, type TestContext } from 'node:test'
import { setImmediate as flush } from 'node:timers/promises'
import { MAX_UPLOAD, Store } from '../server/catalog.ts'
import { createCockpit } from '../server/http.ts'

const port = 4317
const host = '127.0.0.1:' + port
const origin = 'http://' + host
const upload = { Origin: origin, 'X-Cockpit': 'replay' }
const secret = 'PRIVATE_TEST_иллюстрация'
const init = (name: string) => ({
  type: 'system',
  subtype: 'init',
  session_id: secret + name,
  model: 'gpt-5',
})
const encode = (x: unknown) => JSON.stringify(x)
const call = {
  type: 'assistant',
  message: {
    content: [
      { type: 'thinking', text: secret },
      { type: 'tool_use', name: 'read_file', id: 'call-1', input: { file_path: secret } },
    ],
  },
}
const result = {
  type: 'user',
  message: { content: [{ type: 'tool_result', tool_use_id: 'call-1', content: secret, is_error: false }] },
}

function fixture(t: TestContext) {
  const store = new Store()
  const server = createCockpit(store, port)
  const clients = new Set<Duplex>()
  t.after(async () => {
    for (const client of clients) client.destroy()
    await flush()
    await store.close()
  })

  // Node's real HTTP parser and response writer on a memory-only duplex stream.
  // HTTP/1.0 with Connection: close keeps the response body unchunked.
  function connect(
    path: string,
    method = 'GET',
    headers: Record<string, string> = {},
    chunks: Buffer[] = [],
  ) {
    const response: Buffer[] = []
    const socket = new Duplex({
      read() {},
      write(bytes, _encoding, done) {
        response.push(Buffer.from(bytes))
        done()
      },
    })
    clients.add(socket)
    socket.once('close', () => clients.delete(socket))
    const done = once(socket, 'finish')
    const length = chunks.reduce((n, chunk) => n + chunk.length, 0)
    const fields = { Host: host, Connection: 'close', 'Content-Length': String(length), ...headers }
    const lines = Object.entries(fields).map(([name, value]) => name + ': ' + value)
    server.emit('connection', socket)
    socket.push([method + ' ' + path + ' HTTP/1.0', ...lines, '', ''].join('\r\n'))
    for (const chunk of chunks) socket.push(chunk)
    function read() {
      const raw = Buffer.concat(response).toString('utf8')
      const i = raw.indexOf('\r\n\r\n')
      assert.ok(i > 0)
      const head = raw.slice(0, i)
      const body = raw.slice(i + 4)
      assert.ok(!raw.includes(secret), 'source data leaked to HTTP')
      return { code: Number(head.split(' ')[1]), head, body }
    }
    return { done, read, socket }
  }

  async function request(
    path: string,
    method = 'GET',
    headers: Record<string, string> = {},
    chunks: Buffer[] = [],
  ) {
    const c = connect(path, method, headers, chunks)
    await c.done
    c.socket.destroy()
    return c.read()
  }
  const post = (data: string) => request('/api/import', 'POST', upload, [Buffer.from(data)])
  return { store, connect, request, post }
}

test('HTTP enforces loopback Host and same-origin import, CORS and CSP', async (t) => {
  const { request, store } = fixture(t)
  const ok = await request('/api/catalog', 'GET', { Host: 'localhost:' + port })
  assert.equal(ok.code, 200)
  assert.match(ok.head, /Cache-Control: no-store/i)
  assert.match(
    ok.head,
    /Content-Security-Policy: .*default-src 'none'.*connect-src 'self'.*frame-ancestors 'none'/i,
  )
  assert.match(ok.head, /X-Content-Type-Options: nosniff/i)
  assert.doesNotMatch(ok.head, /Access-Control-Allow-Origin/i)
  const hostile: Record<string, string>[] = [
    { Host: 'example.invalid:' + port },
    { Host: '127.0.0.1:80' },
    { Origin: 'http://example.invalid' },
    { Origin: 'null' },
    { 'Sec-Fetch-Site': 'cross-site' },
  ]
  for (const headers of hostile) assert.equal((await request('/api/catalog', 'GET', headers)).code, 403)
  for (const headers of [
    { Origin: origin },
    { 'X-Cockpit': 'replay' },
    { ...upload, Origin: 'null' },
  ] as Record<string, string>[]) {
    assert.equal((await request('/api/import', 'POST', headers, [Buffer.from(encode(init('1')))])).code, 403)
  }
  assert.equal(store.catalog().list.length, 0)
  for (const path of [
    '/.env',
    '/assets/../.env',
    '/assets/%2e%2e/server.js',
    '/server/index.ts',
    '/api/sessions/../../.env',
    '/api/import?file=events.jsonl',
    '/api/launch',
  ]) {
    assert.equal((await request(path)).code, 404)
  }
  assert.equal((await request('/api/catalog', 'POST', upload)).code, 405)
})

test('HTTP import restores multiple recordings and omits transcript, paths and SQL results', async (t) => {
  const { post, request, store } = fixture(t)
  const data = [init('1'), call, result, init('2'), { type: 'result', result: secret, is_error: false }]
    .map(encode)
    .join('\n')
  const b = Buffer.from(data)
  const first = await request('/api/import', 'POST', upload, [b.subarray(0, 31), b.subarray(31)])
  assert.equal(first.code, 200)
  const { id } = JSON.parse(first.body)
  const catalog = JSON.parse((await request('/api/catalog')).body)
  assert.equal(catalog.list.length, 2)
  assert.equal(catalog.list[0].id, id)
  assert.equal(catalog.list[1].live, false)
  const one = await request('/api/sessions/' + id)
  const two = await request('/api/sessions/' + id)
  assert.equal(one.body, two.body)
  const session = JSON.parse(one.body)
  assert.equal(session.live, false)
  assert.equal(session.origin, 'gigacode')
  assert.equal(session.events.length, 3)
  assert.equal(session.events[1].callId, session.events[2].callId)
  assert.equal((await post('{"secret":"' + secret + '"')).code, 400)
  assert.equal((await post(encode({ type: 'unsupported', raw: secret }))).code, 400)
  assert.equal(store.sessions.size, 2)
})

test('HTTP import limits cumulative body length before parsing', async (t) => {
  const { request, store } = fixture(t)
  const block = Buffer.alloc(1024 * 1024, 0x20)
  const chunks = Array(Math.floor(MAX_UPLOAD / block.length)).fill(block)
  chunks.push(Buffer.alloc(1 + (MAX_UPLOAD % block.length)))
  const response = await request('/api/import', 'POST', upload, chunks)
  assert.equal(response.code, 413)
  assert.equal(store.sessions.size, 0)
})

test('OpsHarness trajectories stay in Replay, aggregate reports do not create sessions', async (t) => {
  const { post, request } = fixture(t)
  const traj = {
    schema_version: '1.0',
    session_id: secret,
    trajectory_id: secret + '__b01_diagnose',
    skill: 'diagnose',
    events: [{ kind: 'tool_call', tool: 'exec_command', tool_use_id: secret, output: secret, exit_code: 0 }],
    stats: { input_tokens: 2, output_tokens: 3 },
  }
  const id = JSON.parse((await post(encode(traj))).body).id
  const session = JSON.parse((await request('/api/sessions/' + id)).body)
  assert.equal(session.live, false)
  assert.equal(session.origin, 'opsharness')
  assert.equal(session.events.at(-1).tokens, 5)
  const p = await post(encode([{ kind: 'RULE', action: 'add', files: [secret], proposal: secret }]))
  assert.equal(p.code, 200)
  const catalog = JSON.parse((await request('/api/catalog')).body)
  assert.equal(catalog.list.length, 1)
  assert.equal(catalog.metrics[0].kind, 'proposals')
})

test('LIVE watch emits refresh-only SSE, rejoins partial lines, deduplicates and reopens after rotation', async (t) => {
  const { store, connect, request } = fixture(t)
  const dir = await mkdtemp(join(tmpdir(), 'cockpit-http-'))
  const file = join(dir, 'events.jsonl')
  t.after(() => rm(dir, { recursive: true, force: true }))
  store.watch(file)
  await store.tick()
  const first = store.catalog().list[0]
  const current = async () => JSON.parse((await request('/api/sessions/' + first.id)).body)
  assert.equal(first.live, true)
  assert.equal((await current()).waiting, true)
  const sse = connect('/api/stream')
  await flush()
  assert.equal(sse.read().code, 200)
  assert.match(sse.read().head, /Content-Type: text\/event-stream/i)
  assert.equal(store.listenerCount('change'), 1)
  const notifications = () => sse.read().body.split('data: refresh\n\n').length - 1
  assert.equal(notifications(), 1)
  const bytes = Buffer.from(encode(call))
  await writeFile(file, Buffer.concat([Buffer.from(encode(init('1')) + '\n'), bytes.subarray(0, -2)]))
  await store.tick()
  await flush()
  assert.equal(notifications(), 2)
  assert.equal((await current()).events.length, 1)
  await appendFile(
    file,
    Buffer.concat([bytes.subarray(-2), Buffer.from('\n' + encode(call) + '\n' + secret + '\n')]),
  )
  await store.tick()
  await flush()
  const pending = await current()
  assert.equal(pending.events.length, 2)
  assert.equal(pending.events[1].kind, 'call')
  assert.equal(pending.issues, 1)
  const before = notifications()
  await store.tick()
  await flush()
  assert.equal(notifications(), before)
  await appendFile(file, encode(result) + '\n' + encode(init('2')) + '\n')
  await store.tick()
  await flush()
  assert.equal((await current()).events[2].kind, 'result')
  assert.equal(store.sessions.size, 2)
  assert.equal(notifications(), before + 1)
  assert.equal(sse.read().body, 'data: refresh\n\n'.repeat(notifications()))
  sse.socket.destroy()
  await flush()
  assert.equal(store.listenerCount('change'), 0)
  await rename(file, file + '.previous')
  await writeFile(file, encode(init('3')) + '\n')
  await store.tick()
  assert.equal(store.sessions.size, 1)
  assert.equal((await current()).events.length, 1)
  assert.equal((await current()).issues, 0)
})
