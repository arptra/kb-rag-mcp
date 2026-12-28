import test, { type TestContext } from 'node:test'
import assert from 'node:assert/strict'
import {
  mkdtempSync,
  readFileSync,
  readdirSync,
  mkdirSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from 'node:fs'
import { DatabaseSync } from 'node:sqlite'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { importInvestigator } from '../server/investigator.ts'

const marker = 'TEST_PRIVATE_MARKER'
const privateText = marker + ' 1111222233334444 SELECT * FROM account Bearer 1234567'
const ref = 'Eab1000000001'
const testRef = 'Eab1000000002'
const roleRef = 'Eab1000000003'
const active = {
  model: {
    hypotheses: [
      { id: 'H1', description: privateText },
      { id: 'H2', description: privateText },
    ],
  },
  conflict: false,
  alive: ['H1'],
  missing: privateText,
  needed_fields: [privateText],
  probes: [
    { id: ref, expected: { H1: 'yes', H2: 'no' }, value: privateText, supported: ['H1'], unknown: [] },
  ],
  trials: [
    { id: testRef, status: 'matched', stdout: privateText, predictions: { H1: 1, H2: 0 }, supported: ['H1'] },
  ],
}
const question = {
  id: 'Q1',
  goal: 'incident',
  quote: privateText,
  status: 'установлен',
  active,
  decision: { kind: 'trace', hypothesis_id: 'H1', evidence: ref, summary: privateText, history: { id: ref } },
}

function temp(t: TestContext) {
  const dir = mkdtempSync(join(tmpdir(), 'inv-cockpit-'))
  t.after(() => rmSync(dir, { force: true, recursive: true }))
  return dir
}

function prepare(dir: string) {
  const db = new DatabaseSync(join(dir, 'state.sqlite'))
  mkdirSync(join(dir, 'evidence'))
  db.exec(`PRAGMA journal_mode=WAL;
    CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
    CREATE TABLE questions (id TEXT PRIMARY KEY, data TEXT NOT NULL);
    CREATE TABLE attempts (id TEXT PRIMARY KEY, tag TEXT UNIQUE NOT NULL, epoch INTEGER,
      q TEXT, kind TEXT, intent TEXT, started REAL, deadline REAL, result TEXT);`)
  for (const [k, v] of Object.entries({
    epoch: 2,
    created: 1730000000,
    last_event: { time: 1730000005, text: privateText },
    status: 'готово',
    config: { apiKey: privateText },
    inventory: { [marker]: { kind: 'mcp' } },
  }))
    db.prepare('INSERT INTO meta VALUES (?,?)').run(k, JSON.stringify(v))
  db.prepare('INSERT INTO questions VALUES (?,?)').run('Q1', JSON.stringify(question))
  const add = (id: string, kind: string, delta: number, code: number | null, epoch = 2) => {
    const start = 1730000000 + delta
    const intent =
      kind === 'review'
        ? { role: 'review' }
        : { source: marker, action: { action: kind, tool: 'kb_search', arguments: privateText } }
    const path = code === null ? null : 'evidence/' + id + '.json'
    if (path)
      writeFileSync(
        join(dir, path),
        JSON.stringify({
          id,
          intent,
          start,
          end: start + 0.25,
          code,
          out: privateText,
          error: privateText,
        }),
      )
    db.prepare('INSERT INTO attempts VALUES (?,?,?,?,?,?,?,?,?)').run(
      id,
      id,
      epoch,
      'Q1',
      kind,
      JSON.stringify(intent),
      start,
      start + 8,
      path,
    )
  }
  add(ref, 'call', 1, 0)
  add(testRef, 'test', 1.1, 124)
  add(roleRef, 'review', 2, 0)
  add('Eab1000000004', 'read', 3, 1)
  add('Eab1000000005', 'clone', 0.1, 0, 1)
  return { db, add }
}

test('Investigates the current epoch in WAL, preserves parallelism, keeps all source files read-only', (t) => {
  const dir = temp(t)
  const { db } = prepare(dir)
  let result
  try {
    const before = readFileSync(join(dir, 'state.sqlite-wal'))
    result = importInvestigator(dir)
    assert.deepEqual(readFileSync(join(dir, 'state.sqlite-wal')), before)
    const { state, events } = result
    assert.deepEqual(
      events.map((e) => e.kind),
      ['start', 'call', 'call', 'result', 'result', 'agent', 'end', 'call', 'result', 'end'],
    )
    assert.equal(events[1].tool, 'kb_search')
    assert.equal(events[1].callId, ref)
    assert.equal(events[3].durationMs, 250)
    assert.equal(events[3].status, 'success')
    assert.equal(events[4].status, 'unknown')
    assert.equal(events[5].parent, 'Investigator')
    assert.equal(events[6].agent, events[5].agent)
    assert.equal(events[8].status, 'error')
    assert.equal(events[9].parent, undefined)
    assert.deepEqual(
      state.hypotheses.map((h) => h.status),
      ['confirmed', 'rejected'],
    )
    assert.deepEqual(state.hypotheses[0].checks, [ref, testRef])
    assert.deepEqual(state.hypotheses[1].against, [ref])
    assert.deepEqual(state.result?.evidence, [ref])
    assert.doesNotMatch(JSON.stringify(result), /MARKER|SELECT|11112222|Bearer|apiKey/)
  } finally {
    db.close()
  }
  const names = readdirSync(dir)
  const snapshot = readFileSync(join(dir, 'state.sqlite'))
  assert.deepEqual(importInvestigator(join(dir, 'state.sqlite')), result)
  assert.deepEqual(readdirSync(dir), names)
  assert.deepEqual(readFileSync(join(dir, 'state.sqlite')), snapshot)
})

test('Foreign, malformed or symlinked receipts cannot verify a conclusion', (t) => {
  const dir = temp(t)
  const { db, add } = prepare(dir)
  const receipt = join(dir, 'evidence', ref + '.json')
  try {
    db.prepare('UPDATE meta SET v=? WHERE k=?').run('"работает"', 'status')
    add('Eab1000000006', 'clone', 4, null)
    writeFileSync(receipt, JSON.stringify({ id: testRef, end: 1730000003, code: 0 }))
    const result = importInvestigator(dir)
    assert.equal(result.events.at(-1)?.status, 'running')
    assert.equal(result.events[1].status, 'unknown')
    assert.ok(!result.state.hypotheses.some((h) => h.status === 'confirmed'))
    const outside = join(dir, 'external.json')
    writeFileSync(outside, JSON.stringify({ id: ref, end: 1730000003, code: 0 }))
    rmSync(receipt)
    symlinkSync(outside, receipt)
    assert.equal(importInvestigator(dir).events[1].status, 'unknown')
    db.prepare('UPDATE attempts SET result=? WHERE id=?').run('evidence/../external.json', ref)
    assert.equal(importInvestigator(dir).events[1].status, 'unknown')
    const link = join(dir, 'alias.sqlite')
    symlinkSync(join(dir, 'state.sqlite'), link)
    assert.throws(() => importInvestigator(link))
  } finally {
    db.close()
  }
})

test('Experiments distinguish test compatibility from a verified incident, including conflicts', (t) => {
  const file = join(temp(t), 'experiments-v1.json')
  writeFileSync(file, JSON.stringify({ Q1: active }))
  const { state, events } = importInvestigator(file)
  assert.deepEqual(events, [])
  assert.deepEqual(
    state.hypotheses.map((h) => h.status),
    ['testing', 'rejected'],
  )
  writeFileSync(file, JSON.stringify({ Q1: { ...active, conflict: true } }))
  assert.ok(importInvestigator(file).state.hypotheses.every((h) => h.status === 'insufficient'))
  writeFileSync(file, JSON.stringify({ Q1: { ...active, probes: [] } }))
  assert.ok(importInvestigator(file).state.hypotheses.every((h) => h.status === 'testing'))
})

test('Status export, PL+ diagnostics, verification and experience are projections with no raw values', (t) => {
  const file = join(temp(t), 'status.json')
  const parse = (data: unknown) => {
    writeFileSync(file, JSON.stringify(data))
    const result = importInvestigator(file)
    assert.doesNotMatch(JSON.stringify(result), /MARKER|11112222|SELECT|Bearer/)
    return result.state
  }
  const data = parse({
    questions: [
      question,
      {
        id: 'Q2',
        status: 'частичный',
        hypotheses: [privateText],
        diagnosis: { candidates: [{ id: 'retry', description: privateText, refs: [ref] }] },
        mechanisms: [
          { kind: 'condition', status: 'compatible', receipt: ref, test: testRef, expression: privateText },
        ],
      },
    ],
  })
  assert.deepEqual(
    data.hypotheses.map((h) => h.status),
    ['confirmed', 'rejected', 'insufficient', 'insufficient'],
  )
  assert.deepEqual(data.hypotheses[2].evidence, [])
  assert.match(data.hypotheses[2].title, /таймаута/)
  const verdict = parse({
    claims: [
      {
        id: 'C1',
        status: 'mixed',
        reason: privateText,
        evidence: [
          { id: ref, side: 'for', quote: privateText },
          { id: testRef, side: 'against', quote: privateText },
        ],
      },
    ],
  })
  assert.match(verdict.unknowns[0], /Противоречие/)
  assert.ok(verdict.unknowns[0].includes(testRef))
  const memory = parse({
    epoch: 1,
    scope: marker,
    records: [{ outcome: 'partial', hint: privateText, steps: [privateText] }],
  })
  assert.match(memory.facts[0], /шагов с данными 1/)
  writeFileSync(file, privateText)
  assert.throws(
    () => importInvestigator(file),
    /^Error: Не удалось открыть локальный журнал или снимок Investigator$/,
  )
  assert.throws(() => parse({ thought: privateText }))
})

test('Offline metric exports keep denominators distinct and exclude sample records and prompts', (t) => {
  const file = join(temp(t), 'score.json')
  writeFileSync(
    file,
    JSON.stringify({
      summary: {
        mode: 'journal',
        cases: 4,
        top5: 0.75,
        correct: null,
        elapsed_seconds: { median: 8, p95: 10 },
      },
      results: [{ case: privateText }],
    }),
  )
  const score = importInvestigator(file)
  assert.match(score.state.facts.join(' '), /75%/)
  assert.match(score.state.facts.join(' '), /p95 10/)
  assert.doesNotMatch(JSON.stringify(score), /Верные выводы|MARKER/)
  const example = { cases: 2, questions: 3, partial: 1, trials: 0, matched: 0 }
  writeFileSync(
    file,
    JSON.stringify({
      baseline: example,
      active: { ...example, trials: 6, matched: 4 },
      paired: { questions: 3, baseline_needs_data: 1, now_closed_with_trial: 1 },
    }),
  )
  const comparison = importInvestigator(file)
  assert.equal(comparison.events.length, 0)
  assert.match(comparison.state.facts[1], /4 из 6/)
})
