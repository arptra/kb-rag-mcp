import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { Gigacode } from '../server/gigacode.ts'
import { JsonLines } from '../server/tail.ts'
const sensitive = 'MARKER_987654321'
const use = {
  type: 'tool_use',
  id: 'cut',
  name: 'read_file',
  input: { file_path: '/Users/' + sensitive + '/Payment.java' },
}
const result = { type: 'tool_result', tool_use_id: 'cut', is_error: false, content: sensitive }
const assistant = (content: unknown[]) => ({ type: 'assistant', message: { role: 'assistant', content } })
test('actual installed StreamJsonOutputAdapter serialisation is accepted byte by byte', () => {
  const c = new Gigacode()
  const input = readFileSync('fixtures/formatter-26.11.141.jsonl')
  const parser = new JsonLines(
    (r) => c.accept(r),
    () => assert.fail('JSON'),
  )
  for (const byte of input) parser.push(Buffer.from([byte]))
  parser.finish()
  assert.deepEqual(
    c.session.events.map((x) => x.kind),
    ['start', 'call', 'result', 'end'],
  )
  assert.equal(c.session.events[1].callId, c.session.events[2].callId)
  assert.equal(c.session.events[2].durationMs, undefined)
  assert.equal(c.session.events[2].status, 'success')
  assert.ok(c.session.events.every((e) => e.clock === 'order'))
  assert.doesNotMatch(JSON.stringify(c.session), /SYNTHETIC_ONLY|synthetic\.txt/)
})
test('strongly typed model and MCP projection, no thought fragments, SQL, IDs or arguments', () => {
  const c = new Gigacode()
  c.accept({
    type: 'system',
    subtype: 'init',
    model: 'DeepSeek V4.1 Flash',
    session_id: sensitive,
    mcp_servers: [{ name: sensitive }],
  })
  c.accept({ type: 'stream_event', event: { type: 'content_block_delta', delta: { thinking: sensitive } } })
  c.accept(
    assistant([
      { type: 'thinking', text: sensitive },
      use,
      {
        type: 'tool_use',
        id: sensitive,
        name: sensitive + '__execute_sql',
        input: { query: 'select ' + sensitive },
      },
    ]),
    100,
  )
  c.accept(
    { type: 'user', message: { content: [result, { ...result, tool_use_id: sensitive, is_error: true }] } },
    140,
  )
  c.accept({
    type: 'result',
    uuid: 'x',
    is_error: false,
    result: sensitive,
    usage: { input_tokens: 20, output_tokens: 5, total_tokens: 29 },
    duration_ms: 200,
  })
  const [init, read, sql, ok, err, finish] = c.session.events
  assert.equal(init.model, 'DeepSeek V4.1 Flash')
  assert.equal(read.title, 'Чтение Java-файла')
  assert.equal(sql.sourceKind, 'mcp')
  assert.equal(ok.durationMs, 40)
  assert.equal(err.status, 'error')
  assert.equal(finish.tokens, 29)
  assert.ok(!JSON.stringify(c.session).includes(sensitive))
})
test('interleaved tool results, agent parent and retries preserve identity without merging parallel calls', () => {
  const c = new Gigacode()
  c.accept(assistant([{ ...use, id: 'parent', name: 'task' }]))
  c.accept({
    type: 'system',
    subtype: 'task_started',
    data: { task_id: 'job', tool_use_id: 'parent', subagent_type: 'code', description: sensitive },
  })
  const m = { ...assistant([use, { ...use, id: 'other' }]), parent_tool_use_id: 'parent' }
  c.accept(m)
  c.accept(m)
  for (const key of ['other', 'cut', 'cut'])
    c.accept({ type: 'user', message: { content: [{ ...result, tool_use_id: key }] } })
  c.accept({ type: 'system', subtype: 'task_notification', data: { task_id: 'job', status: 'completed' } })
  const e = c.session.events
  assert.equal(e.length, 7)
  assert.equal(e[1].parent, 'GigaCode')
  assert.equal(e[1].agent, e[6].agent)
  assert.equal(e[1].agent, e[4].agent)
  assert.equal(e[3].callId, e[4].callId)
  assert.equal(e[2].callId, e[5].callId)
  assert.notEqual(e[2].callId, e[3].callId)
  assert.ok(!JSON.stringify(e).includes(sensitive))
})
test('local session metadata only, observed latency, per-message usage reconciled with result', () => {
  const c = new Gigacode()
  const row = {
    type: 'assistant',
    uuid: 'a',
    timestamp: '2026-12-15T12:00:00Z',
    model: 'DeepSeek V4.1 Flash',
    message: { parts: [{ text: sensitive, thought: true }, { text: sensitive }] },
    usageMetadata: { totalTokenCount: 18 },
  }
  c.accept(row)
  c.accept(row)
  c.accept({
    type: 'system',
    subtype: 'ui_telemetry',
    systemPayload: {
      uiEvent: { 'event.name': 'qwen-code.api_error', duration_ms: 30, error_message: sensitive },
    },
  })
  c.accept({ type: 'result', usage: { input_tokens: 15, output_tokens: 3 } })
  assert.equal(c.session.events[0].tokens, 18)
  assert.equal(c.session.events[0].clock, 'source')
  assert.equal(c.session.events[1].kind, 'error')
  assert.equal(c.session.events[2].tokens, 18)
  assert.ok(!JSON.stringify(c.session).includes(sensitive))
})
test('no permission control, result or tool payload crosses the boundary', () => {
  const c = new Gigacode()
  c.accept({
    type: 'control_request',
    request_id: sensitive,
    request: { subtype: 'can_use_tool', tool_name: 'read_file', input: sensitive, tool_use_id: sensitive },
  })
  c.accept({
    type: 'control_response',
    response: { subtype: 'success', response: { updatedInput: sensitive } },
  })
  c.accept({
    type: 'assistant',
    model: 'gpt-' + sensitive,
    message: { content: [{ type: 'text', text: sensitive }] },
  })
  assert.deepEqual(
    c.session.events.map((e) => e.kind),
    ['approval', 'notice'],
  )
  assert.ok(!JSON.stringify(c.session).includes(sensitive))
})
test('control response resolves the corresponding approval and never grants access itself', () => {
  const c = new Gigacode()
  c.accept({
    type: 'control_request',
    request_id: 'req',
    request: { subtype: 'can_use_tool', tool_name: 'read_file', tool_use_id: 'call' },
  })
  c.accept({
    type: 'control_response',
    response: { subtype: 'success', request_id: 'req', response: { updatedInput: sensitive } },
  })
  const [ask, reply] = c.session.events
  assert.equal(ask.callId, reply.callId)
  assert.equal(reply.kind, 'approval')
  assert.notEqual(reply.status, 'pending')
  assert.ok(!JSON.stringify(c.session).includes(sensitive))
})
