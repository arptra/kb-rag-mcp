import { test } from 'node:test'
import assert from 'node:assert/strict'
import { parseTrajectory, parseMetrics } from '../server/opsharness.ts'

// Static synthetic inputs. Upstream, Python and a network connection are optional.
const secret = 'PRIVATE_TEST_VALUE'
const at = (n: number) => new Date(1800000000000 + n * 1000).toISOString()
const base = {
  schema_version: '1.0',
  session_id: secret,
  trajectory_id: secret + '__b01_diagnose',
  skill: 'diagnose',
  input: secret,
  command_args: secret,
  final_text: secret,
  stats: { input_tokens: 12, output_tokens: 34 },
}
const call = (i: number) => ({
  kind: 'tool_call',
  tool_use_id: secret + i,
  tool: 'exec_command',
  input: secret,
  input_summary: secret,
  output: secret,
  output_summary: secret,
  structured_result: { text: secret },
  is_error: false,
})

test('OpsHarness 1.0 separates overlapping calls, unanswered tools and hidden transcript events', () => {
  const first = { ...call(1), start_time: at(1), result_time: at(4) }
  const recording = parseTrajectory({
    ...base,
    start_time: at(0),
    end_time: at(5),
    model: 'gpt-5.4-codex',
    agent: 'codex',
    events: [
      { kind: 'thinking', text: secret },
      { kind: 'text', text: secret },
      first,
      first,
      { ...call(2), start_time: at(2), result_time: at(3), exit_code: 1 },
      { ...call(3), start_time: at(5), end_time: at(5), output: null, result_time: null },
    ],
  })
  assert.equal(recording.live, false)
  assert.equal(recording.origin, 'opsharness')
  assert.equal(recording.events[0].model, 'gpt-5.4-codex')
  assert.equal(recording.events.at(-1)?.tokens, 46)
  assert.equal(recording.events.at(-1)?.status, 'unknown')
  assert.equal(JSON.stringify(recording).includes(secret), false)
  assert.deepEqual(
    recording.events.map((e) => e.kind),
    ['start', 'call', 'call', 'result', 'result', 'call', 'end'],
  )
  const [, a, b, bResult, aResult] = recording.events
  assert.equal(a.callId, aResult.callId)
  assert.equal(b.callId, bResult.callId)
  assert.notEqual(a.callId, b.callId)
  assert.equal(bResult.status, 'error')
  assert.equal(aResult.durationMs, 3000)
})

test('OpsHarness measurement.py preserves order and reported total without inventing per-call times', () => {
  const s = parseTrajectory({
    ...base,
    model: secret,
    stats: { input_tokens: 0, output_tokens: 0 },
    duration_ms: 11000,
    events: [
      { ...call(1), tool: 'mcp__' + secret + '__search' },
      { ...call(2), tool: 'mcp__' + secret + '__logs' },
    ],
  })
  assert.ok(s.events.every((e) => e.clock === 'order'))
  assert.equal(s.events[1].sourceKind, 'mcp')
  assert.ok(s.events[1].source)
  assert.equal(s.events[1].source, s.events[3].source)
  assert.notEqual(s.events[1].tool, s.events[3].tool)
  assert.equal(s.events[2].durationMs, undefined)
  assert.equal(s.events.at(-1)?.durationMs, 11000)
  assert.equal(s.events.at(-1)?.tokens, undefined)
  assert.doesNotMatch(JSON.stringify(s), /PRIVATE_TEST_VALUE/)
  assert.throws(() => parseTrajectory({ ...base, schema_version: '9.0', events: [] }))
})

const verifier = {
  schema_version: 2,
  round: 1,
  n_cases: 100,
  non_regression: true,
  accuracy_not_regressed: true,
  cost_not_increased: true,
  top1_accuracy: { before: 0.61, after: 0.65, delta: 0.65 - 0.61 },
  tokens: { before: 1000, after: 1035, delta: 35 },
}
const compare = {
  ...verifier,
  schema_version: undefined,
  strictly_better: true,
  duration: { before: 10200, after: 10900, delta: 700 },
}

test('Verifier admits only the public aggregate and rejects contradictory results', () => {
  const v = parseMetrics({ ...verifier, duration: compare.duration, cases: [secret] })
  assert.equal(v.kind, 'verifier')
  assert.equal(v.status, 'success')
  assert.deepEqual(
    v.rows.map((r) => [r.unit, r.before, r.value]),
    [
      ['%', 61, 65],
      ['tokens', 1000, 1035],
    ],
  )
  assert.throws(() => parseMetrics({ ...verifier, non_regression: false }))
  assert.throws(() => parseMetrics({ ...verifier, n_cases: 0 }))
  assert.throws(() => parseMetrics({ ...verifier, tokens: { ...verifier.tokens, delta: 10 } }))
  assert.throws(() => parseMetrics({ ...verifier, tokens: { before: 1000, after: 1051, delta: 51 } }))
  assert.doesNotMatch(JSON.stringify(v), /PRIVATE_TEST_VALUE/)
})

test('Evolver and comparisons use declared durations and expose counts only', () => {
  const c = parseMetrics(compare)
  assert.equal(c.kind, 'comparison')
  assert.equal(c.rows[2].value, 10900)
  const s = parseMetrics({ gate: compare, gains: [secret], losses: [], cases: [{ text: secret }] })
  assert.equal(s.kind, 'evolver')
  assert.equal(s.rows.at(-2)?.value, 1)
  const proposal = { kind: 'RULE', action: 'add', target: secret, before: '', after: secret }
  const p = parseMetrics(proposal)
  assert.equal(p.kind, 'proposals')
  assert.deepEqual(parseMetrics([{ ...proposal, proposal: secret, files: [secret] }]), p)
  assert.throws(() => parseMetrics([{ kind: '__proto__', action: 'add' }]))
  const stage = parseMetrics({ stage_id: secret, rounds: { evolver: 2, verifier: 1 }, status: 'verifying' })
  const published = parseMetrics({
    stage_id: secret,
    promoted_at: at(1),
    added: [secret],
    modified: [],
    deleted: [],
    exploratory_ungated: false,
    new_live_fingerprint: secret,
    verification: verifier,
  })
  assert.equal(stage.kind, 'stage')
  assert.equal(published.kind, 'promotion')
  assert.doesNotMatch(JSON.stringify([s, p, stage, published]), /PRIVATE_TEST_VALUE/)
})

test('Labels, mined experience and aggregates keep unknown ground truth separate from a failed diagnosis', () => {
  const label = {
    schema_version: '2.0',
    verdict: { status: 'invalid_gt', final_correct: false },
    cost: {},
    prediction: secret,
  }
  assert.equal(parseMetrics(label).status, 'unknown')
  assert.equal(parseMetrics({ ...label, verdict: { status: 'ok', final_correct: false } }).status, 'error')
  const mined = parseMetrics({
    sources: [{ split: 'D+', id: secret }, { split: 'D-' }],
    routes: {},
    recurring: [],
    tool_candidates: [],
  })
  const agg = parseMetrics({
    labels: [secret],
    aggregate: { n_labels: 2, n_scored: 1, top1_accuracy: 0, top3_accuracy: 1, top5_accuracy: 1 },
  })
  assert.deepEqual(
    mined.rows.map((r) => r.value),
    [1, 1, 0, 0],
  )
  assert.deepEqual(
    agg.rows.map((r) => r.value),
    [1, 2, 0, 100, 100],
  )
  assert.doesNotMatch(JSON.stringify([mined, agg]), /PRIVATE_TEST_VALUE/)
  assert.throws(() => parseMetrics({ n_labels: 1, n_scored: 3 }))
})

const scores = (a: number, b = a, c = b) => ({ 'A@1': a, 'A@3': b, 'A@5': c })
const run = (method: string, run_id: string, metrics: ReturnType<typeof scores>) => ({
  method,
  run_id,
  n_systems: 2,
  metrics,
})
const runs = [secret + '-1', secret + '-2']
const methods = [secret + '-candidate', secret + '-baseline']

test('evaluation/summary.json follows declared method order and validates complete run inventories', () => {
  const system_macro = [
    run(methods[1], runs[1], scores(0.25, 0.5, 0.5)),
    run(methods[0], runs[0], scores(0.5, 0.75, 1)),
    run(methods[1], runs[0], scores(0.5, 0.5, 1)),
    run(methods[0], runs[1], scores(1)),
  ]
  const input = {
    schema_version: 1,
    unit: 'fraction',
    methods,
    runs,
    n_queries_per_run: 5,
    n_incidents_per_run: 4,
    system_macro,
    scoring_policy: { path: secret },
  }
  const out = parseMetrics(input)
  assert.equal(out.kind, 'evaluation')
  assert.deepEqual(
    out.rows.map((v) => v.value),
    [75, 87.5, 100, 37.5, 50, 75],
  )
  assert.ok(out.rows.every((v) => v.unit === '%' && v.before === undefined))
  assert.doesNotMatch(JSON.stringify(out), /PRIVATE_TEST_VALUE/)
  assert.throws(() => parseMetrics({ ...input, system_macro: system_macro.slice(1) }))
  assert.throws(() => parseMetrics({ ...input, system_macro: [system_macro[2], ...system_macro.slice(1)] }))
  assert.throws(() =>
    parseMetrics({
      ...input,
      system_macro: [run(methods[1], runs[1], scores(0.5, 0.25)), ...system_macro.slice(1)],
    }),
  )
})

test('analyze_runs.py comparison uses the explicit baseline, validates means, hides raw names and reports percentage points', () => {
  const triple = <T>(value: T) => ({ 'A@1': value, 'A@3': value, 'A@5': value })
  const group = (method: string, x: number, y: number) => ({
    method,
    n_runs: 2,
    metrics: triple({ mean: (x + y) / 2 }),
    per_run: [
      { run_id: runs[0], metrics: scores(x) },
      { run_id: runs[1], metrics: scores(y) },
    ],
  })
  const paired_comparison = {
    method: methods[0],
    baseline: methods[1],
    metrics: triple({ mean_difference_pp: -12.5, percentile_ci_pp: [-25, 0] }),
  }
  const left = group(methods[1], 0.5, 0.75)
  const right = group(methods[0], 0.5, 0.5)
  const input = {
    schema_version: 1,
    summary_unit: 'fraction',
    difference_unit: 'percentage_points',
    runs,
    n_queries: 5,
    paired_comparison,
    bootstrap: { confidence: 0.95 },
    repeated_runs: [right, left],
    input_sha256: [{ path: secret }],
  }
  const out = parseMetrics(input)
  assert.equal(out.kind, 'comparison')
  assert.equal(out.status, 'unknown')
  assert.deepEqual(
    out.rows.map((r) => [r.before, r.value]),
    [
      [62.5, 50],
      [62.5, 50],
      [62.5, 50],
    ],
  )
  assert.ok(out.notes.some((n) => n.includes('95%')))
  assert.ok(out.notes.some((n) => n.includes('-12,5') && n.includes('-25')))
  assert.doesNotMatch(JSON.stringify(out), /PRIVATE_TEST_VALUE/)
  assert.throws(() => parseMetrics({ ...input, repeated_runs: [right, right] }))
  assert.throws(() =>
    parseMetrics({ ...input, repeated_runs: [right, { ...left, metrics: triple({ mean: 0.7 }) }] }),
  )
  assert.throws(() =>
    parseMetrics({
      ...input,
      paired_comparison: {
        ...paired_comparison,
        metrics: triple({ mean_difference_pp: 12.5, percentile_ci_pp: [0, 25] }),
      },
    }),
  )
})
