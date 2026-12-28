import {
  closeSync,
  constants,
  existsSync,
  fstatSync,
  lstatSync,
  openSync,
  readFileSync,
  realpathSync,
} from 'node:fs'
import { dirname, resolve } from 'node:path'
import type { Session, Action } from '../shared/types.ts'
import { modelName } from './gigacode.ts'

export const MAX_UPLOAD = 32 * 1024 * 1024
// A real run may spend several minutes on each side of the tool call.
export const PROBE_TIMEOUT_MS = 12 * 60_000
export function readLocal(input: string) {
  const original = resolve(input)
  const path =
    process.platform === 'darwin' && /^\/(tmp|var|etc)\//.test(original) ? '/private' + original : original
  const before = lstatSync(path)
  if (!before.isFile() || before.size > MAX_UPLOAD || realpathSync(dirname(path)) !== dirname(path))
    throw Error()
  const fd = openSync(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK)
  try {
    const stat = fstatSync(fd)
    if (!stat.isFile() || stat.ino !== before.ino || stat.dev !== before.dev || stat.size > MAX_UPLOAD)
      throw Error()
    return readFileSync(fd)
  } finally {
    closeSync(fd)
  }
}
const titles = new Set([
  'Процесс GigaCode запущен',
  'Ошибка запуска CLI',
  'Защищённое хранилище GigaCode недоступно',
  'Истекло время проверки CLI',
  'Журнал аудита недоступен',
  'Ошибка подключения',
  'Процесс завершён',
  'Сессия открыта',
  'Сессия закрыта',
  'Субагент запущен',
  'Фоновая задача запущена',
  'Завершение задачи',
  'Повтор запроса модели',
  'Смена модели',
  'Ошибка записи журнала',
  'Ошибка продолжения',
  'Ошибка запроса модели',
  'Ответ модели',
  'Ожидает разрешения',
  'Ответ на запрос управления',
  'Ошибка выполнения',
  'Ответ завершён',
  'Ошибка инструмента',
  'Получен результат',
  'Сообщение модели',
  'Получен запрос',
  'Чтение файла',
  'Обзор каталога',
  'Чтение файлов',
  'Поиск файлов',
])
const text = (value: unknown, allowed: RegExp) =>
  typeof value === 'string' && allowed.test(value) ? value : undefined
const num = (value: unknown) =>
  typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : undefined
export function readProbe(): Session | undefined {
  if (!existsSync('.local/probe.jsonl')) return
  try {
    const source = JSON.parse(readLocal('.local/probe.jsonl').toString())
    if (
      source.id !== 'probe' ||
      source.origin !== 'probe' ||
      typeof source.live !== 'boolean' ||
      !Array.isArray(source.events)
    )
      return
    const events = source.events.map((e: Action): Action => {
      const id = text(e.id, /^(?:process-|g)\d{1,7}$/)
      const agent = text(e.agent, /^(CLI|GigaCode|Агент [a-f0-9]{6})$/)
      if (
        !id ||
        !agent ||
        !num(e.at) ||
        !['start', 'end', 'agent', 'call', 'result', 'error', 'notice', 'approval'].includes(e.kind) ||
        !['running', 'success', 'error', 'pending', 'unknown'].includes(e.status)
      )
        throw Error()
      return {
        id,
        agent,
        at: e.at,
        kind: e.kind,
        status: e.status,
        clock: e.clock === 'source' ? 'source' : 'observed',
        title: titles.has(e.title) ? e.title : 'Событие CLI',
        parent: text(e.parent, /^(CLI|GigaCode|Агент [a-f0-9]{6})$/),
        detail: text(
          e.detail,
          /^(?:v[0-9.]{3,15} · --safe-mode -o stream-json|Код выхода -?\d{1,4}|Остановлен|Политика безопасности остаётся активной|fetch failed(?: · загрузка списка моделей)?|Содержимое ответа скрыто)$/,
        ),
        tool: text(e.tool, /^(?:read_file|read_many_files|list_directory|glob|tool-[a-f0-9]{6})$/),
        callId: text(e.callId, /^[a-f0-9]{12}$/),
        source: text(e.source, /^(Файл [a-f0-9]{6}|read_file|list_directory|glob)$/),
        sourceKind: e.sourceKind === 'file' ? 'file' : undefined,
        model: modelName(e.model),
        tokens: num(e.tokens),
        durationMs: num(e.durationMs),
      }
    })
    const live = source.live && events.length > 0 && Date.now() - events[0].at < PROBE_TIMEOUT_MS + 15_000
    return {
      id: 'probe',
      origin: 'probe',
      live,
      events,
      jsonEvents: num(source.jsonEvents),
      issues: num(source.issues) || 0,
      title: text(source.title, /^Проверка GigaCode [0-9.]{3,15}$/) || 'Проверка GigaCode',
    }
  } catch {
    return
  }
}
