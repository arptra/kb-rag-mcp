/** Offline, allowlisted projections of ByteDance OpsHarness 266f0ca exports. */
import { createHash } from 'node:crypto'
import type { Harness } from '../shared/harness.ts'
import type { Action, Session, SourceKind } from '../shared/types.ts'

type Row = Record<string, unknown>
type Metric = Harness['rows'][number]
const isRow = (x: unknown): x is Row => !!x && typeof x === 'object' && !Array.isArray(x)
function requireShape(ok: unknown): asserts ok {
  if (!ok) throw new Error('Неизвестный или повреждённый формат OpsHarness')
}
function obj(data: unknown): Row {
  requireShape(isRow(data))
  return data
}
const count = (v: unknown): v is number => typeof v === 'number' && Number.isSafeInteger(v) && v >= 0
const finite = (v: unknown): v is number =>
  typeof v === 'number' && Number.isFinite(v) && v >= 0 && v <= Number.MAX_SAFE_INTEGER
const id = (s: string) => createHash('sha256').update(s).digest('hex').slice(0, 16)
const knownTools = new Set([
  'Bash',
  'Read',
  'Edit',
  'Write',
  'Grep',
  'Glob',
  'Task',
  'Agent',
  'TodoWrite',
  'exec_command',
  'apply_patch',
  'write_stdin',
  'read_file',
  'shell_command',
  'update_plan',
])
const fileTools = new Set(['Read', 'Edit', 'Write', 'Grep', 'Glob', 'read_file', 'apply_patch'])
const skills = new Set([
  'diagnose',
  'setup',
  'register-tool',
  'verify',
  'evolve',
  'apply',
  'evaluate',
  'turn',
])
const modelName =
  /^(?:gpt|o[134]|claude|deepseek|qwen)(?:[.-](?:[0-9]{1,2}[a-z]?|sonnet|opus|haiku|codex|flash|pro|mini|nano|chat|v[0-9]{1,2}|20[2-3][0-9][01][0-9][0-3][0-9])){0,6}$/i
function timestamp(value: unknown): number | undefined {
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}T.*(?:Z|[+-]\d\d:\d\d)$/.test(value)) return
  const parsed = Date.parse(value)
  return Number.isFinite(parsed) ? parsed : undefined
}

/** One block per import. An end-of-block marker does not certify the diagnosis. */
export function parseTrajectory(data: unknown): Session {
  const t = obj(data)
  requireShape(
    t.schema_version === '1.0' &&
      typeof t.trajectory_id === 'string' &&
      t.trajectory_id &&
      typeof t.session_id === 'string' &&
      t.session_id &&
      Array.isArray(t.events),
  )
  const stats = obj(t.stats)
  const key = 'ops-' + id(t.trajectory_id)
  const title = 'OpsHarness' + (typeof t.skill === 'string' && skills.has(t.skill) ? ' · ' + t.skill : '')
  const model = typeof t.model === 'string' && modelName.test(t.model) ? t.model : undefined
  const agent = t.agent === 'codex' ? 'Codex' : t.agent === 'claude' ? 'Claude Code' : 'OpsHarness'
  const start = timestamp(t.start_time)
  const end = timestamp(t.end_time)
  const events: Action[] = [
    {
      id: key + '-start',
      kind: 'start',
      title: 'Начало траектории',
      status: 'running',
      agent,
      model,
      at: start ?? 0,
      clock: start == null ? 'order' : 'source',
    },
  ]
  let cursor = start ?? 0
  let issues = 0
  const aliases = new Map<string, string>()
  const seen = new Set<string>()
  for (const [index, row] of t.events.entries()) {
    if (!isRow(row)) {
      issues++
      continue
    }
    if (row.kind !== 'tool_call') continue
    if (!row.tool || typeof row.tool !== 'string') {
      issues++
      continue
    }
    const identity = typeof row.tool_use_id === 'string' && row.tool_use_id ? row.tool_use_id : undefined
    if (identity && seen.has(identity)) continue
    if (identity) seen.add(identity)
    const callId = key + '-' + (identity ? id(identity) : 'index-' + index)
    const mcp = row.tool.startsWith('mcp__')
    const host = mcp ? /^mcp__([^\s]+?)__/.exec(row.tool)?.[1] : undefined
    const source = host ? 'MCP-' + id(host).slice(0, 6) : undefined
    if (!aliases.has(row.tool)) aliases.set(row.tool, (mcp ? 'MCP #' : 'Инструмент #') + (aliases.size + 1))
    const tool = knownTools.has(row.tool) ? row.tool : aliases.get(row.tool)!
    const sourceKind: SourceKind = mcp ? 'mcp' : fileTools.has(tool) ? 'file' : 'tool'
    const common = { callId, tool, sourceKind, source, agent }
    const issued = timestamp(row.start_time)
    const returned = timestamp(row.result_time)
    // measurement.py can supply completed commands with no individual timestamps.
    const at = issued ?? cursor
    cursor = Math.max(cursor, at)
    events.push({
      ...common,
      id: callId + '-start',
      kind: 'call',
      status: 'running',
      at,
      clock: issued == null ? 'order' : 'source',
      title: tool,
    })
    const exit =
      typeof row.exit_code === 'number' && Number.isSafeInteger(row.exit_code) ? row.exit_code : undefined
    const failed = row.is_error === true || (exit != null && exit !== 0)
    if (returned == null && row.output == null && !failed && exit == null) continue
    const timed = returned != null && issued != null && returned >= issued
    if (returned != null && issued != null && !timed) issues++
    const resultAt = timed ? returned : at
    events.push({
      ...common,
      id: callId + '-end',
      kind: 'result',
      status: failed ? 'error' : 'success',
      at: resultAt,
      clock: timed ? 'source' : 'order',
      durationMs: timed ? returned - issued : undefined,
      title: failed ? 'Ошибка инструмента' : 'Получен ответ',
      detail: 'Содержимое ответа скрыто',
    })
  }
  events.sort((a, b) => a.at - b.at)
  const { input_tokens: input, output_tokens: output } = stats
  const tokens =
    count(input) && count(output) && count(input + output) && input + output > 0 ? input + output : undefined
  const closed = end != null && end >= events.at(-1)!.at
  events.push({
    id: key + '-end',
    kind: 'end',
    title: 'Конец траектории',
    status: 'unknown',
    agent,
    tokens,
    at: closed ? end : events.at(-1)!.at,
    clock: closed ? 'source' : 'order',
    durationMs: count(t.duration_ms) ? t.duration_ms : undefined,
  })
  // Event ordinals are for stepping through an untimed recording, never elapsed ms.
  if (events.every((e) => e.clock === 'order'))
    events.forEach((e, i) => {
      e.at = i
    })
  return { id: key, origin: 'opsharness', live: false, title, events, issues }
}

function metric(label: string, value: unknown, unit: Metric['unit'] = 'count', before?: unknown): Metric {
  const scale = (n: unknown) => {
    requireShape(finite(n) && (unit !== '%' || n <= 1) && (unit !== 'count' || count(n)))
    return unit === '%' ? n * 100 : n
  }
  return { label, value: scale(value), ...(before === undefined ? {} : { before: scale(before) }), unit }
}

function gate(data: Row, kind: 'evolver' | 'verifier' | 'comparison'): Harness {
  const a = obj(data.top1_accuracy)
  const b = obj(data.tokens)
  function pair(label: string, v: Row, unit: Metric['unit']) {
    requireShape(
      finite(v.before) &&
        finite(v.after) &&
        typeof v.delta === 'number' &&
        Math.abs(v.after - v.before - v.delta) <= 1e-9,
    )
    return metric(label, v.after, unit, v.before)
  }
  const rows = [pair('Точность Top-1', a, '%'), pair('Среднее число токенов', b, 'tokens')]
  // Reject contradictory flags. The authoritative decision belongs to the verifier.
  requireShape(typeof a.delta === 'number' && typeof b.delta === 'number' && finite(b.before))
  requireShape(finite(a.before) && finite(a.after) && finite(b.after))
  const acc = a.after >= a.before
  const cost = b.after - b.before <= Math.max(0.05 * b.before, 1)
  const stable = acc && cost
  requireShape(
    data.accuracy_not_regressed === acc && data.cost_not_increased === cost && data.non_regression === stable,
  )
  if (kind === 'verifier') {
    requireShape(
      data.schema_version === 2 &&
        count(data.round) &&
        data.round > 0 &&
        count(data.n_cases) &&
        data.n_cases > 0,
    )
    return {
      kind,
      title: 'Verifier · раунд ' + data.round,
      rows,
      status: stable ? 'success' : 'error',
      summary: stable ? 'Контрольная выборка прошла проверку' : 'Обнаружена регрессия',
      notes: ['Случаев в выборке · ' + data.n_cases, 'Публичный вердикт не содержит времени исполнения.'],
    }
  }
  if (data.duration != null) rows.push(pair('Среднее время', obj(data.duration), 'ms'))
  const improved = stable && (a.after > a.before || b.after < b.before)
  requireShape(data.strictly_better === improved)
  const source = kind === 'evolver'
  return {
    kind,
    title: source ? 'Evolver · самопроверка' : 'Сравнение версий',
    rows,
    status: source ? (improved ? 'success' : 'error') : 'unknown',
    summary: improved
      ? 'Есть строгое улучшение'
      : stable
        ? 'Без регрессии и строгого улучшения'
        : 'Обнаружена регрессия',
    notes: [
      source ? 'Проверка только на исходных случаях.' : 'Состав сравниваемых выборок в этом файле не указан.',
    ],
  }
}

function proposals(data: unknown[]): Harness {
  const types = { SKEL: 'План', RULE: 'Правило', OP: 'Операция', TOOL: 'Метод' }
  const actions = { add: 'Добавить', update: 'Изменить', delete: 'Удалить' }
  requireShape(data.length > 0)
  const notes = data.map((v, i) => {
    const { kind, action } = obj(v)
    requireShape(
      typeof kind === 'string' &&
        Object.hasOwn(types, kind) &&
        typeof action === 'string' &&
        Object.hasOwn(actions, action),
    )
    return (
      '#' +
      (i + 1) +
      ' · ' +
      types[kind as keyof typeof types] +
      ' · ' +
      actions[action as keyof typeof actions]
    )
  })
  return {
    kind: 'proposals',
    title: 'Evolver · изменения',
    status: 'unknown',
    summary: 'Изменения знаний L2',
    rows: [metric('Предложений', notes.length)],
    notes: notes.slice(0, 100),
  }
}

const ranks = ['A@1', 'A@3', 'A@5']
function inventory(values: unknown): string[] {
  requireShape(
    Array.isArray(values) &&
      values.length > 0 &&
      new Set(values).size === values.length &&
      values.every((v) => typeof v === 'string' && v.trim()),
  )
  return values
}

// Both evaluator formats report a system macro for each run, with all systems
// equally weighted. Never pool queries or silently discard an unpaired run.
function runMeans(records: unknown, runs: Set<string>) {
  requireShape(Array.isArray(records) && records.length === runs.size)
  const seen = new Set<string>()
  const sums = [0, 0, 0]
  for (const record of records) {
    const { run_id, metrics } = obj(record)
    requireShape(typeof run_id === 'string' && runs.has(run_id) && !seen.has(run_id))
    seen.add(run_id)
    let previous = 0
    const values = obj(metrics)
    for (const [i, key] of ranks.entries()) {
      const value = values[key]
      requireShape(finite(value) && value <= 1 && value >= previous)
      sums[i] += value
      previous = value
    }
  }
  return sums.map((value) => value / runs.size)
}

function evaluationSummary(r: Row): Harness {
  requireShape(
    r.unit === 'fraction' &&
      count(r.n_queries_per_run) &&
      count(r.n_incidents_per_run) &&
      r.n_queries_per_run >= r.n_incidents_per_run &&
      r.n_incidents_per_run > 0 &&
      Array.isArray(r.system_macro),
  )
  const runs = new Set(inventory(r.runs))
  const groups = new Map(inventory(r.methods).map((name) => [name, [] as Row[]]))
  let systems: number | undefined
  for (const entry of r.system_macro) {
    const row = obj(entry)
    const group = typeof row.method === 'string' && groups.get(row.method)
    requireShape(
      group && count(row.n_systems) && row.n_systems > 0 && (systems == null || systems === row.n_systems),
    )
    systems = row.n_systems
    group.push(row)
  }
  const rows: Metric[] = []
  let index = 0
  for (const records of groups.values()) {
    index++
    runMeans(records, runs).forEach((value, i) =>
      rows.push(metric('Метод ' + index + ' · ' + ranks[i], value, '%')),
    )
  }
  return {
    kind: 'evaluation',
    title: 'Оценка методов',
    status: 'unknown',
    summary: 'Средняя точность по запускам',
    rows,
    notes: [
      'Запусков · ' + runs.size + ' / систем · ' + systems,
      'Запросов за запуск · ' + r.n_queries_per_run + ' / инцидентов · ' + r.n_incidents_per_run,
      'Методы пронумерованы по порядку в файле. Системы имеют одинаковый вес.',
    ],
  }
}

function pairedComparison(r: Row): Harness {
  const pair = obj(r.paired_comparison)
  requireShape(
    r.summary_unit === 'fraction' &&
      r.difference_unit === 'percentage_points' &&
      count(r.n_queries) &&
      r.n_queries > 0 &&
      Array.isArray(r.repeated_runs) &&
      r.repeated_runs.length === 2,
  )
  const runs = new Set(inventory(r.runs))
  const [baseline, candidate] = inventory([pair.baseline, pair.method])
  const repeated = r.repeated_runs
  const means = (name: string) => {
    const group = obj(repeated.find((v) => isRow(v) && v.method === name))
    requireShape(group.n_runs === runs.size)
    const declared = obj(group.metrics)
    return runMeans(group.per_run, runs).map((value, i) => {
      const mean = obj(declared[ranks[i]]).mean
      requireShape(finite(mean) && Math.abs(mean - value) < 1e-9)
      return mean
    })
  }
  const before = means(baseline)
  const after = means(candidate)
  const summary = obj(pair.metrics)
  const confidence = obj(r.bootstrap).confidence
  requireShape(finite(confidence) && confidence > 0 && confidence < 1)
  const fmt = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 2 })
  const notes = [
    'Пар запусков · ' + runs.size + ' / запросов на запуск · ' + r.n_queries,
    'Изменение и доверительный интервал (' + fmt.format(100 * confidence) + '%) по инцидентам, п. п.',
  ]
  const rows = ranks.map((rank, i) => {
    const { mean_difference_pp: delta, percentile_ci_pp: ci } = obj(summary[rank])
    requireShape(
      typeof delta === 'number' &&
        Math.abs(delta - (after[i] - before[i]) * 100) < 1e-9 &&
        Array.isArray(ci) &&
        ci.length === 2 &&
        ci.every((n) => typeof n === 'number' && Math.abs(n) <= 100 + 1e-9) &&
        ci[0] <= ci[1],
    )
    notes.push(rank + ' · ' + fmt.format(delta) + ' [' + fmt.format(ci[0]) + ' … ' + fmt.format(ci[1]) + ']')
    return metric(rank, after[i], '%', before[i])
  })
  return {
    kind: 'comparison',
    title: 'Парное сравнение',
    status: 'unknown',
    summary: 'Базовый и проверяемый методы',
    rows,
    notes,
  }
}

/** Parse one analytical export. Never forward caller-supplied text or nested records. */
export function parseMetrics(data: unknown): Harness {
  if (Array.isArray(data)) return proposals(data)
  const r = obj(data)
  if (r.schema_version === 1 && Array.isArray(r.system_macro)) return evaluationSummary(r)
  if (r.schema_version === 1 && isRow(r.paired_comparison)) return pairedComparison(r)
  if (r.schema_version === 2) return gate(r, 'verifier')
  if (isRow(r.gate)) {
    const result = gate(r.gate, 'evolver')
    if (Array.isArray(r.gains) && Array.isArray(r.losses)) {
      result.rows.push(metric('Улучшения Top-1', r.gains.length), metric('Ухудшения Top-1', r.losses.length))
    }
    return result
  }
  if (isRow(r.top1_accuracy) && isRow(r.tokens)) return gate(r, 'comparison')
  if (r.target && Object.hasOwn(r, 'before') && Object.hasOwn(r, 'after')) return proposals([r])
  if (typeof r.stage_id === 'string' && isRow(r.verification) && typeof r.promoted_at === 'string') {
    const result = gate(r.verification, 'verifier')
    requireShape(
      result.status === 'success' &&
        r.exploratory_ungated === false &&
        typeof r.new_live_fingerprint === 'string',
    )
    for (const [key, label] of [
      ['added', 'Добавлено'],
      ['modified', 'Изменено'],
      ['deleted', 'Удалено'],
    ]) {
      const list = r[key]
      requireShape(Array.isArray(list))
      result.rows.push(metric(label, list.length))
    }
    return {
      ...result,
      kind: 'promotion',
      title: 'Публикация знаний',
      summary: 'Зарегистрирована квитанция публикации',
    }
  }
  if (typeof r.stage_id === 'string' && isRow(r.rounds)) {
    const stages = {
      staged: 'Подготовка',
      verifying: 'Проверка',
      promoted: 'Опубликовано',
      rejected: 'Отклонено',
    }
    requireShape(typeof r.status === 'string' && Object.hasOwn(stages, r.status))
    return {
      kind: 'stage',
      title: 'Версия знаний',
      status: r.status === 'rejected' ? 'error' : 'unknown',
      summary: stages[r.status as keyof typeof stages],
      rows: [metric('Раунды Evolver', r.rounds.evolver), metric('Раунды Verifier', r.rounds.verifier)],
      notes: r.baseline_ready === true ? ['Базовые измерения собраны.'] : [],
    }
  }
  if (r.schema_version === '2.0' && isRow(r.verdict) && isRow(r.cost)) {
    const { verdict: v, cost: c } = r
    const scored =
      v.status !== 'invalid_gt' && typeof v.final_correct === 'boolean' && typeof v.status === 'string'
    const rows: Metric[] = []
    if (finite(c.total_tokens) && c.total_tokens > 0) rows.push(metric('Токены', c.total_tokens, 'tokens'))
    if (finite(c.duration_ms) && c.duration_ms > 0) rows.push(metric('Время', c.duration_ms, 'ms'))
    if (scored && finite(v.score)) rows.push(metric('Совпадение полей', v.score, '%'))
    return {
      kind: 'evaluation',
      title: 'Оценка диагноза',
      rows,
      status: !scored ? 'unknown' : v.final_correct ? 'success' : 'error',
      summary: !scored
        ? 'Нет корректного эталона'
        : v.final_correct
          ? 'Диагноз верен'
          : 'Диагноз не засчитан',
      notes:
        scored && typeof v.top1_correct === 'boolean'
          ? [v.top1_correct ? 'Первый ответ верен' : 'Первый ответ не засчитан']
          : [],
    }
  }
  if (
    Array.isArray(r.sources) &&
    isRow(r.routes) &&
    Array.isArray(r.recurring) &&
    Array.isArray(r.tool_candidates)
  ) {
    const n = r.sources.filter((x) => isRow(x) && x.split === 'D+').length
    const m = r.sources.filter((x) => isRow(x) && x.split === 'D-').length
    requireShape(n + m === r.sources.length)
    return {
      kind: 'evaluation',
      title: 'Опыт расследований',
      summary: 'Анализ размеченных траекторий',
      status: 'unknown',
      rows: [
        metric('Успешные D+', n),
        metric('Неуспешные D−', m),
        metric('Повторяющиеся действия', r.recurring.length),
        metric('Кандидаты методов', r.tool_candidates.length),
      ],
      notes: ['Кандидаты требуют отдельной проверки перед публикацией.'],
    }
  }
  const a = isRow(r.aggregate) ? r.aggregate : r
  requireShape(count(a.n_labels) && count(a.n_scored) && a.n_scored <= a.n_labels)
  const rows: Metric[] = [metric('Оценено', a.n_scored), metric('Размечено', a.n_labels)]
  if (a.n_scored > 0) {
    for (const k of [1, 3, 5]) rows.push(metric('Точность Top-' + k, a['top' + k + '_accuracy'], '%'))
  }
  if (finite(a.mean_total_tokens) && a.mean_total_tokens > 0)
    rows.push(metric('Среднее число токенов', a.mean_total_tokens, 'tokens'))
  if (finite(a.mean_duration_ms) && a.mean_duration_ms > 0)
    rows.push(metric('Среднее время', a.mean_duration_ms, 'ms'))
  return {
    kind: 'evaluation',
    title: 'Оценка выборки',
    status: 'unknown',
    summary: 'Агрегат расследований',
    rows,
    notes: Array.isArray(r.unlabeled) && r.unlabeled.length ? ['Без разметки · ' + r.unlabeled.length] : [],
  }
}
