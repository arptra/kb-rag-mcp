import type { Action, Session, CaseState, SourceKind, Hypothesis } from './types'
import type { Harness } from './harness'
export const demoAt = Date.parse('2026-12-18T11:30:00+03:00')
export const demoPosition = 192000
export const demoAgents = ['Investigator', 'Knowledge', 'Code', 'Data', 'Verifier']
const [main, kb, code, data, ver] = demoAgents
const events: Action[] = []
const at = (s: number) => demoAt + s * 1000
function add(
  s: number,
  agent: string,
  kind: Action['kind'],
  status: Action['status'],
  title: string,
  fields: Partial<Action> = {},
) {
  events.push({ id: 'd' + events.length, at: at(s), agent, kind, status, title, clock: 'source', ...fields })
}
add(0, main, 'start', 'running', 'Расследование запущено', {
  task: 'Координация расследования',
  model: 'DeepSeek V4.1 Flash',
})
const tasks = [
  'Правила обработки платежей',
  'Анализ Java и PL+',
  'Сверка проводок и логов',
  'Проверка идемпотентности',
]
;[kb, code, data, ver].forEach((agent, i) => {
  add([3, 6, 11, 72][i], agent, 'agent', 'running', 'Запущен агент ' + agent, {
    task: tasks[i],
    parent: main,
  })
  add([136, 228, 210, 254][i], agent, 'end', 'success', 'Задача агента завершена', { parent: main })
})
function call(
  s: number,
  t: number,
  agent: string,
  source: string,
  sourceKind: SourceKind,
  tool: string,
  title: string,
  result: string,
  tokens: number,
  service: string,
  evidence?: string,
  error = false,
  retryOf?: string,
) {
  const callId = 'C' + String(s).padStart(3, '0')
  const base = { source, sourceKind, tool, callId, service }
  add(s, agent, 'call', 'running', title, { ...base, retryOf })
  add(t, agent, 'result', error ? 'error' : 'success', result, {
    ...base,
    tokens,
    durationMs: (t - s) * 1000,
    evidence: evidence ? [evidence] : [],
  })
}
const payment = 'payment-core',
  ledger = 'ledger-api'
call(
  5,
  18,
  kb,
  'corp-kb',
  'kb',
  'mcp__corp-kb__search',
  'Поиск правил погашения',
  'Найден регламент погашения',
  1280,
  payment,
  'E01',
)
call(
  9,
  30,
  code,
  'Bitbucket',
  'repo',
  'git_clone',
  'Клонирование payment-core',
  'Получен репозиторий payment-core',
  2360,
  payment,
)
call(
  14,
  38,
  data,
  'PostgreSQL',
  'database',
  'mcp__postgres__query',
  'Сверка операций по ключу',
  'У одного платежа две проводки',
  3650,
  ledger,
  'E02',
)
call(
  20,
  43,
  kb,
  'Confluence',
  'kb',
  'mcp__corp-kb__read',
  'Чтение контракта ledger-api',
  'На один ключ допустима одна проводка',
  4280,
  ledger,
  'E03',
)
call(
  34,
  49,
  code,
  'Payment.java',
  'file',
  'read_file',
  'Чтение обработчика Payment.java',
  'Найден повтор после таймаута',
  5210,
  payment,
  'E04',
)
call(
  42,
  59,
  data,
  'OpenSearch',
  'mcp',
  'mcp__logs__search',
  'Поиск запроса в журнале',
  'Таймаут поиска в логах',
  6100,
  payment,
  undefined,
  true,
)
call(
  52,
  70,
  code,
  'Payment.java',
  'file',
  'read_file',
  'Проверка ключа идемпотентности',
  'Ключ создаётся в обработчике',
  7360,
  payment,
  'E05',
)
call(
  62,
  84,
  data,
  'OpenSearch',
  'mcp',
  'mcp__logs__search',
  'Повторный запрос к логам',
  'Один входящий запрос клиента',
  8830,
  payment,
  'E06',
  false,
  'C042',
)
call(
  79,
  99,
  ver,
  'Test Harness',
  'check',
  'mcp__harness__prepare',
  'Подготовка тестового стенда',
  'Тестовый сценарий готов',
  10280,
  payment,
)
call(
  88,
  115,
  data,
  'PostgreSQL',
  'database',
  'mcp__postgres__query',
  'Сверка статусов проводок',
  'Обе проводки имеют статус POSTED',
  12010,
  ledger,
  'E07',
)
call(
  103,
  131,
  kb,
  'corp-kb',
  'kb',
  'mcp__corp-kb__search',
  'Поиск описания повторов',
  'Повтор должен сохранять ключ',
  13540,
  payment,
  'E08',
)
call(
  112,
  149,
  ver,
  'JUnit',
  'check',
  'run_test',
  'Тест одиночного списания',
  'Контрольный тест пройден',
  15040,
  payment,
  'E09',
)
call(
  121,
  156,
  code,
  'Bitbucket',
  'repo',
  'search',
  'Поиск точки повтора в коде',
  'Найден вызов retry в applyPayment',
  16610,
  payment,
  'E10',
)
call(
  145,
  174,
  data,
  'OpenSearch',
  'mcp',
  'mcp__logs__search',
  'Проверка цепочки событий',
  'Повтор через 30 секунд после таймаута',
  18340,
  ledger,
  'E11',
)
call(
  161,
  182,
  code,
  'Payment.java',
  'file',
  'read_file',
  'Чтение метода applyPayment',
  'Повтор создаёт новый requestId',
  19170,
  payment,
  'E12',
)
call(
  175,
  204,
  data,
  'PostgreSQL',
  'database',
  'mcp__postgres__query',
  'Сверка ключей двух проводок',
  'Идентификаторы попыток различаются',
  21000,
  ledger,
  'E13',
)
call(
  181,
  218,
  ver,
  'Test Harness',
  'check',
  'mcp__harness__run',
  'Воспроизведение таймаута',
  'Воспроизведено второе списание',
  22460,
  payment,
  'E14',
)
call(
  187,
  211,
  code,
  'Payment.java',
  'file',
  'read_file',
  'Проверка границ транзакции',
  'Повтор выполняется вне транзакции',
  21640,
  payment,
  'E15',
)
call(
  222,
  248,
  ver,
  'JUnit',
  'check',
  'run_test',
  'Проверка повтора с тем же ключом',
  'Вторая проводка не создана',
  24850,
  payment,
  'E16',
)
add(260, main, 'end', 'success', 'Расследование завершено', { tokens: 26140, durationMs: 260000 })
events.sort((a, b) => a.at - b.at)
function state(s: number): CaseState {
  const h: Hypothesis[] = []
  if (s >= 38)
    h.push({
      id: 'H1',
      title: 'Повторное списание после таймаута',
      status: s >= 248 ? 'confirmed' : 'testing',
      evidence: [
        ...(s >= 49 ? ['E04'] : []),
        ...(s >= 174 ? ['E11'] : []),
        ...(s >= 182 ? ['E12'] : []),
        ...(s >= 204 ? ['E13'] : []),
      ],
      checks: [...(s >= 149 ? ['E09'] : []), ...(s >= 218 ? ['E14'] : []), ...(s >= 248 ? ['E16'] : [])],
      against: [],
      next:
        s < 218
          ? 'Воспроизвести таймаут на тестовом стенде'
          : s < 248
            ? 'Повторить с исходным ключом'
            : undefined,
    })
  if (s >= 43)
    h.push({
      id: 'H2',
      title: 'Два запроса от клиента',
      status: s >= 84 ? 'rejected' : 'testing',
      evidence: [],
      checks: s >= 84 ? ['E06'] : [],
      against: s >= 84 ? ['E06'] : [],
    })
  if (s >= 49)
    h.push({
      id: 'H3',
      title: 'Дублирование операции в выписке',
      status: s >= 115 ? 'rejected' : 'testing',
      evidence: [],
      checks: s >= 115 ? ['E07'] : [],
      against: s >= 115 ? ['E02', 'E07'] : [],
    })
  if (s >= 115)
    h.push({
      id: 'H4',
      title: 'Повторная доставка события',
      status: 'insufficient',
      evidence: [],
      checks: [],
      against: [],
      next: 'Получить журнал брокера событий',
    })
  return {
    complaint: '«После погашения кредита деньги списались со счёта дважды»',
    goal: 'Установить причину двойного списания и проверить механизм повтора.',
    facts: [
      ...(s >= 38 ? ['Две проводки по одному платежу'] : []),
      ...(s >= 84 ? ['Один запрос от клиента'] : []),
      ...(s >= 174 ? ['Повтор через 30 с после таймаута'] : []),
    ],
    unknowns:
      s >= 248
        ? ['Масштаб проблемы в других операциях']
        : s >= 204
          ? ['Влияние ключа на повтор']
          : ['Ключ второй попытки'],
    hypotheses: h,
    links: s >= 43 ? [{ from: 'payment-core', to: 'ledger-api', proof: 'E03 · Контракт погашения' }] : [],
    result:
      s < 248
        ? undefined
        : {
            cause:
              'После таймаута обработчик повторил платёж с новым ключом идемпотентности. Сервис проводок принял повтор как новую операцию.',
            code: 'payment-core / Payment.java:148 · applyPayment()',
            expected: 'Повтор с тем же ключом возвращает результат первой попытки.',
            actual: 'Новый requestId привёл ко второй проводке.',
            recommendation:
              'Создавать ключ до первой попытки и повторно использовать его при таймауте. Добавить регрессионный тест.',
            evidence: ['E06', 'E11', 'E12', 'E13', 'E14', 'E16'],
            open: ['Проверить другие операции с таймаутом в том же обработчике.'],
          },
  }
}
export const demo: Session = {
  id: 'demo',
  origin: 'demo',
  live: false,
  title: 'Двойное списание по кредиту',
  issues: 0,
  events,
  snapshots: [0, 38, 43, 49, 84, 115, 149, 174, 182, 204, 218, 248].map((s) => ({
    at: at(s),
    state: state(s),
  })),
}
export const sampleMetrics: Harness[] = [
  {
    kind: 'comparison',
    title: 'Сравнение двух версий',
    summary: 'Одна выборка из 40 учебных инцидентов',
    status: 'unknown',
    rows: [
      { label: 'Точность Top-1', before: 75, value: 82.5, unit: '%' },
      { label: 'Среднее время', before: 293000, value: 260000, unit: 'ms' },
      { label: 'Токены на случай', before: 28500, value: 26140, unit: 'tokens' },
    ],
    notes: ['Версия 04 → 05 · одинаковые условия проверки'],
  },
  {
    kind: 'proposals',
    title: 'Evolver',
    summary: 'Предложения по работе с повторами',
    status: 'unknown',
    rows: [],
    notes: [
      'RULE · Сверять ключи всех попыток до заключения о дубликате.',
      'OP · При таймауте сопоставлять входящие запросы с проводками.',
    ],
  },
  {
    kind: 'verifier',
    title: 'Verifier',
    summary: 'Регрессий на контрольной выборке нет',
    status: 'success',
    rows: [
      { label: 'Точность Top-1', before: 80, value: 80, unit: '%' },
      { label: 'Токены', before: 26100, value: 25200, unit: 'tokens' },
    ],
    notes: ['10 контрольных случаев · проверка пройдена'],
  },
  {
    kind: 'evaluation',
    title: 'Диагностический опыт',
    summary: 'Учебный архив размеченных случаев',
    status: 'unknown',
    rows: [
      { label: 'Верный диагноз', value: 33, unit: 'count' },
      { label: 'Ошибочный диагноз', value: 7, unit: 'count' },
      { label: 'Кандидаты правил', value: 2, unit: 'count' },
    ],
    notes: ['Результат оценки диагноза учитывается отдельно от технических ошибок.'],
  },
]
