// Optional contract test for exactly the installed 26.11.141 formatter.
// This is a synthetic transport test. No model, policy decisions or tools are invoked.
import { homedir } from 'node:os'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'
import { writeFileSync } from 'node:fs'
import { randomUUID } from 'node:crypto'
import assert from 'node:assert/strict'
const file = process.env.GIGACODE_FORMATTER_PATH ||
  join(homedir(), '.local/opt/gigacode-cli/26.11.141/lib/chunks/c-TFC7KV24.js')
const { b: Formatter } = await import(pathToFileURL(file).href)
assert.equal(Formatter.name, 'StreamJsonOutputAdapter')
let body = ''
const id = randomUUID()
const format = new Formatter({ getSessionId: () => id, getModel: () => 'synthetic' }, false, {
  write: (line) => {
    body += line
  },
})
const call = { name: 'read_file', callId: randomUUID(), args: { file_path: 'synthetic.txt' } }
format.emitSystemMessage('session_start', { session_id: id })
format.startAssistantMessage()
format.processEvent({ type: 'tool_call_request', value: call })
format.finalizeAssistantMessage()
format.emitToolResult(call, {
  callId: call.callId,
  responseParts: [
    { functionResponse: { name: call.name, id: call.callId, response: { output: 'SYNTHETIC_ONLY' } } },
  ],
})
format.emitSystemMessage('session_end', { session_id: id })
assert.deepEqual(
  body
    .trim()
    .split('\n')
    .map((line) => JSON.parse(line).type),
  ['system', 'assistant', 'user', 'system'],
)
writeFileSync('fixtures/formatter-26.11.141.jsonl', body)
