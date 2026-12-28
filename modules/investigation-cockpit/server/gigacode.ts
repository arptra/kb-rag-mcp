import { digest } from './digest.ts'
import type { Action, Session, SourceKind } from '../shared/types.ts'

type Row = Record<string, unknown>
const obj = (x: unknown): Row => (x && typeof x === 'object' && !Array.isArray(x) ? (x as Row) : {})
const str = (x: unknown) => (typeof x === 'string' ? x : '')
const num = (x: unknown) => (typeof x === 'number' && Number.isFinite(x) && x >= 0 ? x : undefined)
const sum = (u: Row) =>
  num(u.total_tokens) ??
  (num(u.input_tokens) != null && num(u.output_tokens) != null
    ? Number(u.input_tokens) + Number(u.output_tokens)
    : undefined)
export const modelName = (x: unknown) =>
  /^(?:qwen|gigachat|gigacode|deepseek|gpt|codex|claude|gemini|llama|o[134])(?:(?:[- .:_/]|\d)|flash|chat|coder|code|plus|haiku|opus|sonnet|mini|turbo|pro|thinking|reasoner|max|large|fast|v|r|b|a){0,32}$/i.test(
    str(x),
  ) && !/\d{7}|key|token|secret/i.test(str(x))
    ? str(x)
    : undefined
const knownTools: Record<string, [string, SourceKind]> = {
  read_file: ['Чтение файла', 'file'],
  read_many_files: ['Чтение файлов', 'file'],
  list_directory: ['Обзор каталога', 'file'],
  glob: ['Поиск файлов', 'file'],
  grep_search: ['Поиск в коде', 'repo'],
  search_file_content: ['Поиск в коде', 'repo'],
  run_shell_command: ['Команда терминала', 'tool'],
  shell: ['Команда терминала', 'tool'],
  edit: ['Изменение файла', 'file'],
  write_file: ['Запись файла', 'file'],
  task: ['Делегирование', 'tool'],
  agent: ['Делегирование', 'tool'],
  web_fetch: ['Запрос к ресурсу', 'service'],
  web_search: ['Поиск', 'service'],
  todo_write: ['Обновление задач', 'tool'],
  search: ['Поиск', 'tool'],
  read: ['Чтение', 'file'],
  query: ['Запрос', 'tool'],
  execute_sql: ['Вызов SQL', 'database'],
}
function classify(name: string, input: Row, servers: Set<string>) {
  let server = '',
    method = name
  if (name.startsWith('mcp__')) {
    const [, host, ...rest] = name.split('__')
    if (rest.length) {
      server = host
      method = rest.join('__')
    }
  } else {
    for (const host of servers)
      if (name.startsWith(host + '__')) {
        server = host
        method = name.slice(host.length + 2)
        break
      }
  }
  const alias = (s: string) => digest(s).slice(0, 6)
  const k = method.toLowerCase()
  const known = Object.hasOwn(knownTools, k)
  let [title, sourceKind] = known ? knownTools[k] : ['Вызов инструмента', 'tool' as SourceKind]
  let tool = known ? k : 'tool-' + alias(method)
  let source = tool
  if (server) {
    source = ['corp-kb', 'harness', 'bitbucket', 'postgres', 'git', 'logs', 'knowledge'].includes(server)
      ? server
      : 'MCP-' + alias(server)
    tool = 'mcp__' + source + '__' + tool
    title = known ? title + ' · MCP' : 'Вызов MCP'
    sourceKind = 'mcp'
  } else if (k === 'run_shell_command' || k === 'shell') {
    const command = str(input.command).trim()
    if (/^git\s+clone(?:\s|$)/.test(command)) {
      title = 'Клонирование репозитория'
      sourceKind = 'repo'
    } else if (/^(?:mvnw?|\.\/mvnw|gradle|\.\/gradlew|npm|pnpm)\s+test\b|^pytest\b/.test(command)) {
      title = 'Запуск тестов'
      sourceKind = 'check'
    } else if (/^(?:psql|sqlplus|mysql)\b/.test(command)) {
      title = 'Вызов SQL-клиента'
      sourceKind = 'database'
    }
  } else if (k === 'read_file') {
    const path = str(input.file_path) || str(input.absolute_path) || str(input.path)
    if (path) source = 'Файл ' + alias(path)
    if (/\.(sql|pks|pkb|plsql)$/i.test(path)) title = 'Чтение SQL-файла'
    else if (/\.java$/i.test(path)) title = 'Чтение Java-файла'
  }
  return { tool, title, source, sourceKind }
}

export function sessionKey(r: Row) {
  return digest(str(r.session_id) || str(r.sessionId) || str(obj(r.data).session_id) || 'unscoped')
}

/** Only emit explicitly constructed fields. No generic text/arguments/results cross this boundary. */
export class Gigacode {
  readonly session: Session
  private seen = new Set<string>()
  private calls = new Map<string, Action>()
  private agents = new Map<string, string>()
  private servers = new Set<string>()
  private approvals = new Map<string, string>()
  private done = new Set<string>()
  private tokens = 0
  private interim = 0
  private serial = 0
  constructor(id = 'cli', live = false, title = 'Сессия GigaCode') {
    this.session = { id, live, origin: 'gigacode', title, events: [], issues: 0, skipped: 0 }
  }
  accept(r: Row, observedAt?: number) {
    const type = str(r.type),
      sub = str(r.subtype),
      data = obj(r.data),
      msg = obj(r.message)
    if (type === 'stream_event') return // deltas can contain thinking or incomplete arguments
    const uuid = str(r.uuid) || str(r.request_id) || str(obj(r.response).request_id)
    const key = uuid ? digest(type + '|' + sub + '|' + uuid) : undefined
    if (key && this.seen.has(key)) return
    if (key) this.seen.add(key)
    const sourceTime = Date.parse(str(r.timestamp))
    const clock = Number.isFinite(sourceTime) ? 'source' : observedAt != null ? 'observed' : 'order'
    const parentTool = str(r.parent_tool_use_id)
    const parent = parentTool ? this.calls.get(parentTool)?.agent || 'GigaCode' : undefined
    const actor = (id: string) => 'Агент ' + digest(id).slice(0, 6)
    const agent = parentTool ? this.agents.get(parentTool) || actor(parentTool) : 'GigaCode'
    const model = modelName(r.model ?? msg.model)
    const emit = (event: Pick<Action, 'title' | 'kind' | 'status'> & Partial<Action>) => {
      const id = 'g' + ++this.serial
      const at = clock === 'source' ? sourceTime : (observedAt ?? this.serial)
      const action: Action = { id, at, clock, agent, parent, model, ...event }
      this.session.events.push(action)
      return action
    }
    if (type === 'system') {
      if (sub === 'init' || sub === 'session_start') {
        if (Array.isArray(r.mcp_servers))
          for (const m of r.mcp_servers) if (str(obj(m).name)) this.servers.add(str(obj(m).name))
        emit({ kind: 'start', title: 'Сессия открыта', status: 'running' })
      } else if (sub === 'session_end') {
        emit({ kind: 'end', title: 'Сессия закрыта', status: 'unknown' })
      } else if (sub === 'task_started' && str(data.task_id)) {
        const id = str(data.task_id),
          tool = str(data.tool_use_id),
          label = actor(tool || id)
        this.agents.set(id, label)
        if (tool) this.agents.set(tool, label)
        emit({
          kind: 'agent',
          title: data.subagent_type ? 'Субагент запущен' : 'Фоновая задача запущена',
          agent: label,
          parent: this.calls.get(tool)?.agent || agent,
          status: 'running',
        })
      } else if (sub === 'task_notification' && str(data.task_id)) {
        const label = this.agents.get(str(data.task_id))
        if (label && ['completed', 'failed', 'stopped'].includes(str(data.status)))
          emit({
            kind: 'end',
            title: 'Завершение задачи',
            agent: label,
            parent: agent,
            status: data.status === 'completed' ? 'success' : data.status === 'failed' ? 'error' : 'unknown',
          })
      } else if (sub === 'retry' || sub === 'model_fallback') {
        emit({
          kind: 'notice',
          title: sub === 'retry' ? 'Повтор запроса модели' : 'Смена модели',
          status: 'pending',
          model: modelName(data.toModel),
        })
      } else if (sub === 'session_recording_degraded' || sub === 'continue_turn_failed') {
        emit({
          kind: 'error',
          title: sub === 'session_recording_degraded' ? 'Ошибка записи журнала' : 'Ошибка продолжения',
          status: 'error',
        })
      } else if (sub === 'ui_telemetry') {
        const u = obj(obj(r.systemPayload).uiEvent),
          kind = u['event.name']
        if (kind === 'qwen-code.api_error' || kind === 'qwen-code.api_response') {
          const error = kind === 'qwen-code.api_error'
          emit({
            kind: error ? 'error' : 'notice',
            title: error ? 'Ошибка запроса модели' : 'Ответ модели',
            status: error ? 'error' : 'success',
            model: modelName(u.model),
            durationMs: num(u.duration_ms),
          })
        }
      } else if (sub === 'slash_command') {
        emit({ kind: 'notice', title: 'Команда GigaCode', status: 'unknown' })
      }
      return
    }
    if (type === 'control_request' && obj(r.request).subtype === 'can_use_tool') {
      const req = obj(r.request)
      if (str(r.request_id) && str(req.tool_use_id))
        this.approvals.set(str(r.request_id), digest(str(req.tool_use_id)))
      emit({
        ...classify(str(req.tool_name), {}, this.servers),
        title: 'Ожидает разрешения',
        kind: 'approval',
        status: 'pending',
        callId: str(req.tool_use_id) ? digest(str(req.tool_use_id)) : undefined,
      })
      return
    }
    if (type === 'control_response') {
      const request = str(obj(r.response).request_id)
      const callId = this.approvals.get(request)
      emit({
        kind: callId ? 'approval' : 'notice',
        callId,
        title: 'Ответ на запрос управления',
        status: obj(r.response).subtype === 'error' ? 'error' : 'unknown',
      })
      this.approvals.delete(request)
      return
    }
    if (type === 'result') {
      const total = sum(obj(r.usage))
      if (!parent) {
        this.tokens += total ?? this.interim
        this.interim = 0
      }
      emit({
        kind: 'end',
        title: r.is_error ? 'Ошибка выполнения' : 'Ответ завершён',
        status: r.is_error === true ? 'error' : r.is_error === false ? 'success' : 'unknown',
        tokens: total != null && !parent ? this.tokens : undefined,
        durationMs: num(r.duration_ms),
      })
      return
    }
    if (type !== 'user' && type !== 'assistant') {
      this.session.skipped = (this.session.skipped || 0) + 1
      return
    }
    const parts = Array.isArray(msg.parts) ? msg.parts : Array.isArray(msg.content) ? msg.content : []
    let hasTool = false
    const countBefore = this.session.events.length
    for (const part of parts) {
      const b = obj(part)
      if (b.thought === true || b.type === 'thinking') continue
      const call = b.type === 'tool_use' ? b : obj(b.functionCall)
      const result = b.type === 'tool_result' ? b : obj(b.functionResponse)
      if (type === 'assistant' && str(call.name)) {
        hasTool = true
        const id = str(call.id)
        if (id && this.calls.has(id)) continue
        const a = emit({
          ...classify(str(call.name), obj(call.input ?? call.args), this.servers),
          kind: 'call',
          status: 'running',
          callId: id ? digest(id) : undefined,
        })
        if (id) this.calls.set(id, a)
      } else if (str(result.tool_use_id) || str(result.id)) {
        hasTool = true
        const id = str(result.tool_use_id) || str(result.id)
        if (this.done.has(id)) continue
        this.done.add(id)
        const c = this.calls.get(id),
          err = result.is_error === true || !!obj(result.response).error
        const a = emit({
          kind: 'result',
          status: err ? 'error' : result.is_error === false ? 'success' : 'unknown',
          title: err ? 'Ошибка инструмента' : 'Получен результат',
          tool: c?.tool,
          callId: digest(id),
          source: c?.source,
          sourceKind: c?.sourceKind,
          agent: c?.agent || agent,
          parent: c?.parent || parent,
          detail: 'Содержимое ответа скрыто',
        })
        if (
          c &&
          c.clock === a.clock &&
          c.clock !== 'order' &&
          a.at >= c.at &&
          (a.clock !== 'observed' || a.at > c.at)
        )
          a.durationMs = a.at - c.at
      }
    }
    if (type === 'assistant') {
      const total = num(obj(r.usageMetadata).totalTokenCount) ?? sum(obj(msg.usage))
      if (hasTool && countBefore === this.session.events.length) return
      if (total != null && !parent) this.interim += total
      if (total != null && !parent && hasTool && this.session.events.at(-1)?.kind === 'call') {
        this.session.events.at(-1)!.tokens = this.tokens + this.interim
      } else if (!hasTool && (total != null || model))
        emit({
          kind: 'notice',
          title: 'Сообщение модели',
          status: 'unknown',
          tokens: total == null || parent ? undefined : this.tokens + this.interim,
        })
    } else if (!hasTool && (msg.role === 'user' || parts.length)) {
      emit({ kind: 'notice', title: 'Получен запрос', status: 'pending' })
    }
  }
}
