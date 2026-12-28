/**
 * Read-only adapter for modules/gigacode-investigator/app/investigator.
 * This is a projection, never a prompt, transcript or raw evidence viewer.
 */
import { constants, closeSync, fstatSync, lstatSync, openSync, readFileSync, realpathSync } from 'node:fs'
import { dirname, extname, join, resolve } from 'node:path'
import { pathToFileURL } from 'node:url'
import { isDeepStrictEqual } from 'node:util'
import { DatabaseSync } from 'node:sqlite'
import type { Action, CaseState, Hypothesis, ImportedState, SourceKind, Status } from '../shared/types.ts'

type Row = Record<string, unknown>
const isRow = (v: unknown): v is Row => typeof v === 'object' && v !== null && !Array.isArray(v)
const obj = (v: unknown): Row => (isRow(v) ? v : {})
const rows = (v: unknown): Row[] => (Array.isArray(v) ? v.filter(isRow) : [])
const has = (values: unknown, id: unknown) => Array.isArray(values) && values.includes(id)
const get = (labels: Record<string, string>, key: unknown): string | undefined =>
  typeof key === 'string' && Object.hasOwn(labels, key) ? labels[key] : undefined
const isRef = (v: unknown): v is string => typeof v === 'string' && /^E[a-f0-9]{12}$/.test(v)
const isQid = (v: unknown): v is string => typeof v === 'string' && /^[QC][1-9][0-9]{0,5}$/.test(v)
const refs = (...items: unknown[]) => [...new Set(items.filter(isRef))]
const ms = (v: unknown) => (typeof v === 'number' && v > 0 && v < 1e11 ? Math.round(1000 * v) : undefined)
const empty = (): CaseState => ({ facts: [], unknowns: [], hypotheses: [] })
function invalid(): never {
  throw new Error('Некорректный снимок Investigator')
}
const maxBytes = 32 * 1024 * 1024

// Never interpolate model output, ticket text, arbitrary aliases, code paths or SQL.
// These identifiers come from diagnosis._RULES and mechanisms.PROBES, not NLP.
const diagnoses: Record<string, string> = {
  retry: 'Повтор после таймаута',
  redelivery: 'Повторная доставка события',
  double_request: 'Два запроса на платёж',
  dedup_key: 'Изменение ключа идемпотентности',
  dedup_race: 'Конкурирующая обработка дубликата',
  projection: 'Дублирование на витрине',
  reversal: 'Сторно или компенсация',
  posting_retry: 'Повтор записи после потери подтверждения',
  outbox: 'Задержка публикации в outbox',
  consumer: 'Событие не применено получателем',
  ordering: 'Нарушение порядка событий',
  time_basis: 'Время проверки правила',
  stale_read: 'Устаревшее состояние',
  rollback: 'Откат транзакции',
  guard: 'Условие перехода',
  rounding: 'Этап округления',
  period: 'Расчётный период',
  config: 'Расхождение конфигураций',
  routing: 'Маршрутизация операции',
  deadline: 'Таймаут зависимости',
}
const mechanisms = {
  condition: 'Переход по условию',
  assign: 'Расчёт в процедуре',
  pass: 'Передача суммы',
  call: 'Вызов обработчика',
  round: 'Округление',
  retry: 'Повтор',
  rollback: 'Откат',
  exception: 'Исключение',
}
const roles = {
  split: 'Разбор жалобы',
  plan: 'Планирование',
  knowledge: 'Поиск правил',
  graph: 'Анализ графа',
  code: 'Анализ кода',
  data: 'Проверка БД',
  logs: 'Проверка журналов',
  test_engineer: 'Подготовка тестов',
  devil: 'Проверка возражений',
  speculator: 'Поиск альтернатив',
  experiment: 'Выбор эксперимента',
  memory: 'Поиск похожих дел',
  writer: 'Подготовка отчёта',
  review: 'Проверка доказательств',
  claim_extract: 'Выделение тезисов',
  claim_probe: 'Проверка тезисов',
  claim_judge: 'Оценка тезисов',
  claim_critic: 'Рецензия',
}
const tools = {
  call: 'Вызов MCP',
  discover: 'Каталог MCP',
  describe: 'Схема MCP',
  clone: 'Клонирование Git',
  search: 'Поиск',
  read: 'Чтение',
  lookup: 'Проверка записи',
  test: 'Запуск теста',
}

function decisionRefs(part: Row) {
  return refs(part.evidence, obj(part.code).id, obj(part.history).id, obj(part.rule).id)
}

function hypotheses(q: Row, id: string, accepted: Row[]): Hypothesis[] {
  const a = obj(q.active)
  const models = rows(obj(a.model).hypotheses)
  const checks = rows(a.probes)
  const trials = rows(a.trials)
  const alive = Array.isArray(a.alive) ? a.alive : []
  const out: Hypothesis[] = []
  const needs = Array.isArray(a.needed_fields) ? a.needed_fields.length : 0
  const next = needs
    ? `Не хватает полей первичной записи · ${needs}`
    : a.missing || q.missing
      ? 'См. недостающее наблюдение в локальном отчёте'
      : undefined
  for (const h of models) {
    if (typeof h.id !== 'string' || !h.id) continue
    const key = h.id
    const named = accepted.filter((p) => p.hypothesis_id === key)
    const applicable = checks.filter((c) => Object.hasOwn(obj(c.expected), key))
    const tested = trials.filter((t) => Object.hasOwn(obj(t.predictions), key))
    const supporting = applicable.filter((c) => c.value != null && has(c.supported, key) && !c.conflict)
    const contrary = applicable.filter(
      (c) =>
        c.value != null &&
        !c.conflict &&
        Array.isArray(c.supported) &&
        !has(c.supported, key) &&
        !has(c.unknown, key),
    )
    // Active trials describe the tested checkout. They do not prove a production event.
    const excluded = alive.length > 0 && !alive.includes(key) && contrary.length > 0
    const status =
      a.conflict || (named.length && excluded)
        ? 'insufficient'
        : named.length
          ? 'confirmed'
          : excluded
            ? 'rejected'
            : q.status === 'частичный' || q.status === 'установлен'
              ? 'insufficient'
              : applicable.length + tested.length
                ? 'testing'
                : 'new'
    const title = /^(?:H|h)[1-9][0-9]{0,3}$/.test(key) ? key : `H${out.length + 1}`
    out.push({
      id: `${id}-H${out.length + 1}`,
      title: `${id} · Версия ${title}`,
      status,
      checks: refs(...applicable.map((c) => c.id), ...tested.map((t) => t.id)),
      evidence: refs(...supporting.map((c) => c.id), ...named.flatMap(decisionRefs)),
      against: refs(...contrary.map((c) => c.id)),
      next: status === 'confirmed' || status === 'rejected' ? undefined : next,
    })
  }
  // Diagnosis candidates are leads, not evidence. They need not share the active model's IDs.
  if (!models.length) {
    for (const h of rows(obj(q.diagnosis).candidates)) {
      out.push({
        id: `${id}-D${out.length + 1}`,
        title: id + ' · ' + (get(diagnoses, h.id) ?? `Кандидат ${out.length + 1}`),
        status: q.status === 'частичный' ? 'insufficient' : 'new',
        checks: [],
        evidence: [],
        against: refs(...(Array.isArray(h.counter_refs) ? h.counter_refs : [])),
        next: h.check ? 'См. запланированную проверку в Investigator' : next,
      })
    }
    if (!out.length && Array.isArray(q.hypotheses)) {
      for (const h of q.hypotheses) {
        if (typeof h === 'string')
          out.push({
            id: `${id}-H${out.length + 1}`,
            title: `${id} · Версия ${out.length + 1}`,
            status: q.status === 'частичный' ? 'insufficient' : 'new',
            checks: [],
            evidence: [],
            against: [],
            next,
          })
      }
    }
  }
  for (const h of rows(q.mechanisms)) {
    const label = get(mechanisms, h.kind)
    if (!label) continue
    const checks = refs(h.test, ...rows(h.observations).map((c) => c.id))
    out.push({
      id: `${id}-M${out.length + 1}`,
      title: id + ' · PL+ · ' + label,
      status: h.status === 'falsified' ? 'rejected' : h.status === 'compatible' ? 'insufficient' : 'new',
      checks,
      evidence: refs(h.receipt),
      against: h.status === 'falsified' ? refs(h.test) : [],
      next: h.status === 'open' && h.check ? 'Проверить на синтетическом входе и контроле' : undefined,
    })
  }
  return out
}

function project(questions: Row[], verified?: Map<string, string>): CaseState {
  const state = empty()
  const acceptedEvidence: string[] = []
  const codeRefs: string[] = []
  const goals = new Set<string>()
  for (const q of questions) {
    const id = q.id
    if (!isQid(id)) invalid()
    if (id.startsWith('C')) {
      goals.add('Проверить тезисы отчёта')
      const verdict = get(
        {
          supported: 'Подтверждено',
          contradicted: 'Опровергнуто',
          mixed: 'Противоречие источников',
          unknown: 'Недостаточно данных',
          открыт: 'Проверка не завершена',
        },
        q.status,
      )
      if (!verdict) invalid()
      const citations = rows(q.evidence)
      const sides = (side: string) => refs(...citations.filter((c) => c.side === side).map((c) => c.id))
      const details = [
        `${id} · ${verdict}`,
        ...sides('for').map((r) => '+ ' + r),
        ...sides('against').map((r) => '− ' + r),
      ]
      const dest = q.status === 'supported' || q.status === 'contradicted' ? state.facts : state.unknowns
      dest.push(details.join(' · '))
      continue
    }
    if (q.goal === 'incident') goals.add('Установить причину инцидента')
    if (q.goal === 'rule') goals.add('Проверить бизнес-правило')
    const decision = obj(q.decision)
    const parts = decision.kind === 'attempts' ? rows(decision.attempts) : [decision]
    const accepted =
      q.status === 'установлен' &&
      !obj(q.active).conflict &&
      parts.length > 0 &&
      parts.every(
        (p) =>
          ['incident', 'trace', 'rule'].includes(String(p.kind)) &&
          isRef(p.evidence) &&
          (!verified || decisionRefs(p).every((r) => verified.get(r) === id || verified.get(r) === '*')),
      )
    if (accepted) {
      const proof = refs(...parts.flatMap(decisionRefs))
      state.facts.push(`${id} · Вывод Investigator принят · ${proof.join(', ')}`)
      acceptedEvidence.push(...proof)
      codeRefs.push(...refs(...parts.map((p) => obj(p.code).id)))
    } else if (q.status === 'установлен') {
      state.unknowns.push(id + ' · Не удалось связать вывод со всеми доказательствами')
    } else if (q.status === 'частичный' || q.missing || obj(q.active).missing) {
      state.unknowns.push(id + ' · Недостаточно данных для вывода')
    }
    const extensions = rows(obj(q.active).extensions)
    if (extensions.length) {
      const count = (key: string) =>
        extensions.reduce((sum, e) => sum + (Array.isArray(e[key]) ? e[key].length : 0), 0)
      state.facts.push(
        `${id} · Расширений модели гипотез ${extensions.length} · добавлено версий ${count('hypotheses')}`,
      )
    }
    if (obj(q.active).conflict) state.unknowns.push(id + ' · Противоречие наблюдений и прогнозов')
    if (q.local || q.implementation) state.facts.push(id + ' · Есть отдельная проверка механизма по коду')
    const blocked = rows(q.work_queue).filter((w) => w.state === 'blocked')
    if (blocked.length) state.unknowns.push(`${id} · Заблокировано проверок ${blocked.length}`)
    state.hypotheses.push(...hypotheses(q, id, accepted ? parts : []))
  }
  if (goals.size) state.goal = [...goals].join('. ')
  if (questions.some((q) => q.quote)) state.complaint = 'Исходный текст скрыт для защиты данных'
  if (acceptedEvidence.length || codeRefs.length || state.unknowns.length) {
    state.result = { evidence: refs(...acceptedEvidence), open: [...state.unknowns] }
    if (codeRefs.length) state.result.code = 'Квитанции чтения кода · ' + refs(...codeRefs).join(', ')
  }
  return state
}

function jsonFile(file: string): Row {
  const before = lstatSync(file)
  if (!before.isFile() || before.size > maxBytes || realpathSync(dirname(file)) !== dirname(file)) invalid()
  const fd = openSync(file, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK)
  try {
    const after = fstatSync(fd)
    if (!after.isFile() || before.ino !== after.ino || before.dev !== after.dev || after.size > maxBytes)
      invalid()
    const data: unknown = JSON.parse(readFileSync(fd, 'utf8'))
    if (!isRow(data)) invalid()
    return data
  } finally {
    closeSync(fd)
  }
}

// Totals are already calculated by the offline Investigator evaluators. A null metric
// means that there was no denominator, not that performance was zero.
function evaluation(summary: Row): CaseState {
  const state = empty()
  const mode = get({ candidates: 'Подбор кандидатов', journal: 'Оценка закрытых вопросов' }, summary.mode)
  if (!mode || !Number.isSafeInteger(summary.cases)) invalid()
  state.goal = mode
  state.facts.push('Примеров в выборке · ' + summary.cases)
  for (const [key, label] of Object.entries({
    top5: 'Все ожидаемые версии в топ-5',
    recall: 'Полнота поиска версий',
    correct: 'Верные выводы среди размеченных',
    false_confirmation: 'Ошибочные подтверждения среди размеченных',
  })) {
    const value = summary[key]
    if (typeof value === 'number' && value >= 0 && value <= 1) {
      state.facts.push(
        label + ' · ' + (100 * value).toLocaleString('ru-RU', { maximumFractionDigits: 2 }) + '%',
      )
    }
  }
  for (const [key, label] of Object.entries({
    tools: 'Инструменты',
    model_calls: 'Запросы к модели',
    repeats: 'Повторы',
    elapsed_seconds: 'Время, с',
  })) {
    const { median, p95 } = obj(summary[key])
    if (
      typeof median === 'number' &&
      typeof p95 === 'number' &&
      Number.isFinite(median) &&
      Number.isFinite(p95)
    ) {
      state.facts.push(`${label} · медиана ${median} · p95 ${p95}`)
    }
  }
  return state
}

function metrics(data: Row): CaseState {
  const state = empty()
  state.goal = 'Сравнение запусков Investigator'
  for (const [key, name] of [
    ['baseline', 'Без решателя'],
    ['active', 'С решателем'],
  ]) {
    const { cases, questions, partial, trials, matched } = obj(data[key])
    if (![cases, questions, partial, trials, matched].every(Number.isSafeInteger)) invalid()
    state.facts.push(
      `${name} · дел ${cases} · вопросов ${questions} · частичных ${partial} · прогноз совпал в ${matched} из ${trials} тестов`,
    )
  }
  const { questions, baseline_needs_data, now_closed_with_trial } = obj(data.paired)
  if (![questions, baseline_needs_data, now_closed_with_trial].every(Number.isSafeInteger)) invalid()
  state.facts.push(
    `Пар вопросов ${questions} · требовали данных ${baseline_needs_data} · из них закрыты с совпадением прогноза ${now_closed_with_trial}`,
  )
  return state
}

function snapshot(data: Row): CaseState {
  if (isRow(data.summary) && Array.isArray(data.results)) return evaluation(data.summary)
  if (isRow(data.baseline) && isRow(data.active) && isRow(data.paired)) return metrics(data)
  if (Array.isArray(data.questions)) return project(rows(data.questions))
  if (Array.isArray(data.claims)) return project(rows(data.claims))
  if (Array.isArray(data.records) && typeof data.scope === 'string' && Number.isInteger(data.epoch)) {
    const state = empty()
    state.goal = 'Опыт проведённых проверок'
    for (const record of rows(data.records)) {
      const outcome = get(
        {
          incident: 'Инцидент',
          trace: 'Трасса',
          rule: 'Бизнес-правило',
          attempts: 'Несколько попыток',
          component: 'Компонент',
          partial: 'Частичный итог',
        },
        record.outcome,
      )
      if (!outcome) invalid()
      const count = (field: string) => (Array.isArray(record[field]) ? record[field].length : 0)
      state.facts.push(
        `${outcome} · шагов с данными ${count('steps')} · без данных или с ошибкой ${count('failures')} · неоднозначных ${count('inconclusive')} · исход неизвестен ${count('unknown')}`,
      )
    }
    return state
  }
  // report.render writes experiments-vN.json as {Q1: active, ...}; no decision is exported.
  const entries = Object.entries(data)
  if (
    entries.length &&
    entries.every(([id, a]) => isQid(id) && id.startsWith('Q') && Array.isArray(obj(obj(a).model).hypotheses))
  ) {
    return project(entries.map(([id, active]) => ({ id, active })))
  }
  invalid()
}

function receipt(root: string, row: Row, intent: Row): Row | undefined {
  const { id, result } = row
  if (
    !isRef(id) ||
    typeof result !== 'string' ||
    (result !== `evidence/${id}.json` && result !== `evidence/${id}.unknown.json`)
  )
    return
  try {
    const data = jsonFile(join(root, result))
    if (
      data.id === id &&
      Number.isSafeInteger(data.code) &&
      (!Object.hasOwn(data, 'intent') || isDeepStrictEqual(data.intent, intent))
    )
      return data
  } catch {
    // Missing or incomplete data must never turn an attempt into a successful result.
  }
}

const publicTools = new Set([
  'kb_search',
  'kb_search_versions',
  'kb_search_index',
  'kb_get_document',
  'kb_get_chunk',
  'kb_system_graph',
  'code_graph_search',
  'code_graph_service',
  'code_graph_dependencies',
  'code_graph_evidence',
  'code_graph_data_model',
  'codegraph_explore',
  'codegraph_context',
  'codegraph_callers',
])

function sourceType(kind: string, category: unknown): SourceKind {
  if (kind === 'test') return 'check'
  if (kind === 'clone' || category === 'git') return 'repo'
  if (['call', 'discover', 'describe'].includes(kind) || category === 'mcp') return 'mcp'
  if (category === 'kb_http') return 'kb'
  if (['history_files', 'files'].includes(String(category))) return 'file'
  return 'tool'
}

function timeline(root: string, meta: Row, attempts: Row[], inventory: Row, questions: Row[]): ImportedState {
  const events: Action[] = []
  const verified = new Map<string, string>()
  const aliases = new Map<string, number>()
  function alias(name: string) {
    if (!aliases.has(name)) aliases.set(name, aliases.size + 1)
    return aliases.get(name)
  }
  const start = ms(meta.created)
  const base = { agent: 'Investigator', clock: 'source' as const }
  if (start)
    events.push({
      ...base,
      id: 'case:start',
      kind: 'start',
      at: start,
      status: 'running',
      title: 'Начата редакция расследования',
    })
  let incomplete = 0
  for (const row of attempts) {
    const { id, q, kind } = row
    const at = ms(row.started)
    if (
      !isRef(id) ||
      (q !== '*' && !isQid(q)) ||
      !at ||
      typeof kind !== 'string' ||
      typeof row.intent !== 'string'
    )
      invalid()
    const intent = obj(JSON.parse(row.intent))
    const role = get(roles, kind)
    const action = get(tools, kind)
    if (!role && !action) {
      incomplete++
      continue
    }
    const prefix = q === '*' ? '' : q + ' · '
    const res = receipt(root, row, intent)
    const end = ms(res?.end)
    const done = res && end !== undefined && end >= at
    const source = typeof intent.source === 'string' ? intent.source : ''
    const toolName = obj(intent.action).tool
    const tool =
      typeof toolName === 'string' && publicTools.has(toolName)
        ? toolName
        : kind === 'call' && typeof toolName === 'string'
          ? 'MCP #' + alias('tool:' + source + '/' + toolName)
          : kind
    const sourceKind = sourceType(kind, obj(inventory[source]).kind)
    const sourceLabel = get(
      {
        repo: 'Git',
        mcp: 'MCP',
        file: 'Файлы',
        kb: 'База знаний',
        tool: 'Источник',
        check: 'Тест',
      },
      sourceKind,
    )
    const common = {
      ...base,
      detail: prefix + id,
      ...(role
        ? { agent: kind + ' · ' + id, parent: base.agent, task: prefix + role }
        : {
            callId: id,
            tool,
            sourceKind,
            source: source ? sourceLabel + ' #' + alias('source:' + source) : undefined,
          }),
    }
    const missing =
      !done && (row.result != null || !['работает', 'запускается'].includes(String(meta.status)))
    events.push({
      ...common,
      id: id + ':start',
      at,
      kind: role ? 'agent' : 'call',
      status: missing ? 'unknown' : 'running',
      title: prefix + (role ?? action),
    })
    if (!done) {
      if (missing) incomplete++
      continue
    }
    const status: Status =
      res.code === 0 ? 'success' : res.code === 75 || res.code === 124 ? 'unknown' : 'error'
    if (status === 'success' && !role) verified.set(id, q)
    const label = status === 'success' ? 'Завершено' : status === 'unknown' ? 'Исход неизвестен' : 'Ошибка'
    events.push({
      ...common,
      id: id + ':finish',
      at: end,
      kind: role ? 'end' : 'result',
      status,
      title: label + ' · ' + (role ?? action),
      durationMs: end - at,
      evidence: role ? undefined : [id],
    })
  }
  const last = ms(obj(meta.last_event).time)
  const endTitle = get(
    {
      готово: 'Отчёт подготовлен',
      прервано: 'Расследование прервано',
      ошибка: 'Ошибка расследования',
      'нужен SSH-ключ': 'Ожидание доступа к Git',
    },
    meta.status,
  )
  if (last && endTitle) {
    const waiting = meta.status === 'нужен SSH-ключ'
    events.push({
      ...base,
      id: 'case:last',
      title: endTitle,
      at: last,
      kind: waiting ? 'approval' : 'end',
      status: waiting
        ? 'pending'
        : meta.status === 'готово'
          ? 'success'
          : meta.status === 'ошибка'
            ? 'error'
            : 'unknown',
    })
  }
  const state = project(questions, verified)
  if (incomplete)
    state.unknowns.push('Попытки без проверяемой квитанции или с неизвестным типом · ' + incomplete)
  return { state, events: events.sort((a, b) => a.at - b.at) }
}

function journal(file: string): ImportedState {
  if (!lstatSync(file).isFile()) invalid()
  const wal = lstatSync(file + '-wal', { throwIfNoEntry: false })
  const shm = lstatSync(file + '-shm', { throwIfNoEntry: false })
  if (wal && (!wal.isFile() || !shm?.isFile())) invalid()
  if (shm && !shm.isFile()) invalid()
  if (lstatSync(file + '-journal', { throwIfNoEntry: false })) invalid()
  // Like Investigator's evaluation._closed, avoid creating WAL sidecars for an offline ledger.
  const url = pathToFileURL(file).href + '?mode=ro' + (wal ? '' : '&immutable=1')
  const db = new DatabaseSync(url, { readOnly: true, allowExtension: false })
  try {
    db.exec('PRAGMA trusted_schema=OFF; PRAGMA query_only=ON; PRAGMA temp_store=MEMORY; BEGIN')
    const meta: Row = Object.create(null)
    for (const { k, v } of rows(
      db
        .prepare("SELECT k,v FROM meta WHERE k IN ('epoch','created','status','last_event','inventory')")
        .all(),
    )) {
      if (typeof k !== 'string' || typeof v !== 'string' || v.length > maxBytes) invalid()
      meta[k] = JSON.parse(v)
    }
    if (typeof meta.epoch !== 'number' || !Number.isSafeInteger(meta.epoch)) invalid()
    const questions = rows(db.prepare('SELECT id,data FROM questions ORDER BY rowid').all()).map(
      ({ id, data }) => {
        if (typeof data !== 'string' || data.length > maxBytes) invalid()
        const q = obj(JSON.parse(data))
        if (q.id !== id) invalid()
        return q
      },
    )
    const attempts = rows(
      db
        .prepare('SELECT id,q,kind,intent,started,result FROM attempts WHERE epoch=? ORDER BY started,rowid')
        .all(meta.epoch),
    )
    db.exec('COMMIT')
    return timeline(dirname(file), meta, attempts, obj(meta.inventory), questions)
  } finally {
    db.close()
  }
}

/** Caller passes an operator-selected local path, never a path from a journal or HTTP client. */
export function importInvestigator(path: string): ImportedState {
  try {
    if (!path) invalid()
    let source = resolve(path)
    if (process.platform === 'darwin' && /^\/(tmp|var|etc)\//.test(source)) source = '/private' + source
    if (realpathSync(source) !== source) invalid()
    if (lstatSync(source).isDirectory()) source = join(source, 'state.sqlite')
    if (extname(source) === '.sqlite') return journal(source)
    if (extname(source) === '.json') return { state: snapshot(jsonFile(source)), events: [] }
    invalid()
  } catch {
    // Native errors and JSON syntax diagnostics can contain personal data and paths.
    throw new Error('Не удалось открыть локальный журнал или снимок Investigator')
  }
}
