import {
  BookOpen,
  Code2,
  Database,
  Layers,
  ShieldCheck,
  Boxes,
  Search,
  FileCode2,
  GitBranch,
  FlaskConical,
  Server,
  Network,
  Wrench,
  FileCheck2,
  CircleCheck,
  LoaderCircle,
  CircleAlert,
  Clock3,
  CircleDashed,
} from 'lucide-react'
import { demoAgents } from '../shared/demo'
import type { Action, SourceKind, Status } from '../shared/types'
export const fmt = (x: number) => x.toLocaleString('ru-RU')
export const time = (ms: number) => {
  const n = Math.max(0, Math.floor(ms / 1000))
  return [Math.floor(n / 3600), Math.floor(n / 60) % 60, n % 60]
    .map((x) => String(x).padStart(2, '0'))
    .join(':')
}
export const stamp = (e: Action) =>
  e.clock === 'order' ? '#' + e.at : new Date(e.at).toLocaleTimeString('ru-RU', { hour12: false })
export const statusName = {
  running: 'В работе',
  success: 'Успешно',
  pending: 'Ожидание',
  unknown: 'Без статуса',
  error: 'Ошибка',
}
export function indicator(status: Status) {
  return {
    success: CircleCheck,
    running: LoaderCircle,
    pending: Clock3,
    error: CircleAlert,
    unknown: CircleDashed,
  }[status]
}
export const role = (agent: string) => {
  const index = demoAgents.indexOf(agent)
  const Icon = [Layers, BookOpen, Code2, Database, ShieldCheck][index] ?? Boxes
  return { Icon, color: ['#45d6a0', '#65a5ff', '#b59aff', '#4acdd9', '#f2b561'][index] || '#69a6ff' }
}
export function iconFor(kind?: SourceKind, source?: string) {
  if (source === 'OpenSearch') return Search
  if (source === 'Confluence') return FileCheck2
  return kind
    ? {
        mcp: Network,
        kb: BookOpen,
        repo: GitBranch,
        file: FileCode2,
        database: Database,
        service: Server,
        check: FlaskConical,
        evidence: FileCheck2,
        tool: Wrench,
      }[kind]
    : Wrench
}
export function AgentIcon({ agent }: { agent: string }) {
  const { color, Icon } = role(agent)
  return (
    <span className="avatar" style={{ color, backgroundColor: color + '16' }}>
      <Icon size={16} />
    </span>
  )
}
export function activity(events: Action[]) {
  const map = new Map<
    string,
    { agent: string; task?: string; status: Status; action: Action; parent?: string }
  >()
  const done = new Map<string, Action>()
  for (const a of events) {
    if (a.kind === 'result' && a.callId) done.set(a.callId, a)
    const previous = map.get(a.agent)
    const closed = a.kind === 'end'
    const status = closed
      ? a.status
      : a.kind === 'approval'
        ? a.status
        : a.kind === 'error'
          ? 'error'
          : a.kind === 'notice' && previous
            ? previous.status
            : 'running'
    map.set(a.agent, {
      agent: a.agent,
      status,
      task: a.task ?? previous?.task,
      action: a,
      parent: a.parent || previous?.parent,
    })
  }
  if (events.at(-1)?.kind === 'end' && !events.at(-1)?.parent) {
    for (const row of map.values()) if (row.status === 'running') row.status = 'unknown'
  }
  return { agents: [...map.values()], done }
}
