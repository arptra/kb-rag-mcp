import { useMemo, useState, type CSSProperties, type ReactNode } from 'react'
import {
  Activity,
  ArrowRight,
  ChartGantt,
  ChevronRight,
  CircleAlert,
  Clock3,
  Coins,
  GitFork,
  Hourglass,
  ListChecks,
  LoaderCircle,
  Network,
  RadioTower,
  Timer,
  Users,
  Wrench,
  type LucideIcon,
} from 'lucide-react'
import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  Pie,
  PieChart,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts'
import type { Action, Status } from '../shared/types.ts'
import './analytics.css'

type Props = {
  tab: 'agents' | 'metrics'
  events: Action[]
  now: number
  onSelect: (event: Action) => void
}
type Select = Props['onSelect']
type Call = {
  start: Action
  end?: Action
  latency?: number
  observed: boolean
  tool?: string
  mcp?: string
  index: number
}
const colors = ['#45d6a0', '#65a5ff', '#b092ff', '#f1ac56', '#4ecbd9', '#ed8bbc']
const errorColor = '#fa7878'
const number = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 1 })
const fmt = (value?: number) => (value === undefined ? '—' : number.format(value))
const time = (ms?: number) => {
  if (ms === undefined || !Number.isFinite(ms) || ms < 0) return '—'
  if (ms < 1000) return fmt(ms) + ' мс'
  if (ms < 60000) return fmt(ms / 1000) + ' с'
  const seconds = Math.floor(ms / 1000)
  return [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
    .slice(seconds < 3600 ? 1 : 0)
    .map((n) => String(n).padStart(2, '0'))
    .join(':')
}
const statusNames: Record<Status, string> = {
  success: 'Завершён',
  running: 'В работе',
  pending: 'Ожидает',
  error: 'Ошибка',
  unknown: 'Нет статуса',
}
const stamp = (event: Action) => event.clock ?? 'source'
const started = (e: Action) => e.kind === 'start' || e.kind === 'agent'
function final(events: Action[]) {
  // A GigaCode 'result' can end a turn. Further work supersedes that marker.
  const marker = events.findLast(
    (e) =>
      e.kind === 'end' ||
      started(e) ||
      e.kind === 'call' ||
      e.kind === 'approval' ||
      (e.kind === 'notice' && e.status === 'pending'),
  )
  return marker?.kind === 'end' ? marker : undefined
}

function group<T>(values: T[], key: (item: T) => string) {
  const groups = new Map<string, T[]>()
  for (const value of values) {
    const name = key(value)
    const list = groups.get(name)
    if (list) list.push(value)
    else groups.set(name, [value])
  }
  return [...groups]
}

// A result can have a different emitter. Pair only through the source's call ID.
function correlate(events: Action[]): Call[] {
  const results = new Map<string, Action>()
  for (const e of events) {
    if (e.callId && (e.kind === 'result' || e.kind === 'error')) results.set(e.callId, e)
  }
  return events
    .filter((e) => e.kind === 'call')
    .map((start, i) => {
      const end = start.callId ? results.get(start.callId) : undefined
      const measured = end?.durationMs ?? start.durationMs
      const elapsed =
        end &&
        stamp(end) === stamp(start) &&
        stamp(start) !== 'order' &&
        end.at >= start.at &&
        (stamp(start) !== 'observed' || end.at > start.at)
          ? end.at - start.at
          : undefined
      const tool = start.tool ?? end?.tool
      const server = tool?.match(/^mcp__(.+?)__/)?.[1]
      const isMcp = start.sourceKind === 'mcp' || tool?.startsWith('mcp__')
      return {
        start,
        end,
        latency: measured ?? elapsed,
        observed: elapsed != null && stamp(start) === 'observed',
        tool,
        mcp: isMcp ? server || start.source || 'Сервер не указан' : undefined,
        index: i + 1,
      }
    })
}

function percentile(calls: Call[], fraction: number) {
  const samples = calls.flatMap((c) => (c.latency == null ? [] : [c.latency])).sort((a, b) => a - b)
  return samples[Math.ceil(samples.length * fraction) - 1]
}

function inspect(events: Action[]) {
  const calls = correlate(events)
  const byCaller = new Map(group(calls, (c) => c.start.agent))
  const begin = events.find((e) => e.kind === 'start' && !e.parent)
  const end = final(events.filter((e) => !e.parent))
  const clock = new Set(events.map(stamp)).size === 1 ? stamp(events[0]) : 'order'
  const index = new Map(events.map((e, i) => [e, i]))
  const approvals = new Map<string, Action>()
  for (const e of events) {
    if (e.kind === 'approval' && e.status === 'pending') approvals.set(e.callId || e.id, e)
    if (
      e.callId &&
      (e.kind === 'result' || e.kind === 'error' || (e.kind === 'approval' && e.status !== 'pending'))
    ) {
      approvals.delete(e.callId)
    }
  }
  const agents = group(events, (e) => e.agent).map(([name, items], i) => {
    const first = items.find(started)
    const last = items[items.length - 1]
    const finish = final(items)
    const pending = [...approvals.values()].find((a) => a.agent === name)
    const own = byCaller.get(name) ?? []
    const open = own.findLast((c) => !c.end && c.start.status === 'running')
    const status: Status =
      finish?.status ??
      (end
        ? 'unknown'
        : pending
          ? 'pending'
          : open
            ? 'running'
            : last.kind === 'error'
              ? 'error'
              : (first?.status ?? 'unknown'))
    return {
      name,
      items,
      first,
      last,
      finish,
      calls: own,
      color: colors[i % colors.length],
      status,
      process: name === 'CLI' && items.every((e) => e.id.startsWith('process-')),
      task: items.findLast((e) => e.task)?.task,
      parent: items.find((e) => e.parent),
    }
  })
  return { events, calls, begin, end, clock, index, agents, approvals: [...approvals.values()] }
}
type Analysis = ReturnType<typeof inspect>
type View = { data: Analysis; now: number; onSelect: Select }

function Stat({
  icon: Icon,
  title,
  value,
  color,
}: {
  icon: LucideIcon
  title: string
  value: string
  color?: string
}) {
  return (
    <div className="an-stat">
      <span>
        <Icon size={15} />
        {title}
      </span>
      <strong style={{ color: value === '—' ? 'var(--muted)' : color }}>{value}</strong>
    </div>
  )
}

function Heading({ icon: Icon, title, children }: { icon: LucideIcon; title: string; children?: ReactNode }) {
  return (
    <div className="an-heading">
      <h2>
        <Icon size={17} />
        {title}
      </h2>
      {children}
    </div>
  )
}

function Dot({ color }: { color: string }) {
  return <i className="an-dot" style={{ backgroundColor: color }} />
}

function Empty({ children }: { children: ReactNode }) {
  return <div className="an-empty">{children}</div>
}

function axis(data: Analysis, now: number) {
  const { events, clock, end, index } = data
  const ordered = clock === 'order'
  const origin = events[0].at
  const position = (e: Action) => (ordered ? index.get(e)! : Math.max(0, e.at - origin))
  const span = ordered
    ? events.length - 1
    : Math.max(0, (end?.at ?? now) - origin, position(events[events.length - 1]))
  const ratio = (pos: number) => 100 * Math.min(1, pos / Math.max(1, span))
  const divisions = ordered ? Math.min(6, span) : span ? 6 : 0
  const ticks = Array.from({ length: divisions + 1 }, (_, i) => {
    const offset = (span * i) / Math.max(1, divisions)
    const value = ordered ? Math.round(offset) : offset
    return { left: ratio(value) + '%', label: ordered ? '#' + (value + 1) : time(Math.round(value)) }
  })
  return { position, ratio, span, ticks }
}

// Stack overlapping calls on separate lanes. Membership comes from the caller,
// never from a guess about which tool usually belongs to a role.
function Gantt({ data, now, onSelect }: View) {
  const { position, ratio, span, ticks } = axis(data, now)
  return (
    <section className="an-panel">
      <Heading icon={ChartGantt} title="Параллельная работа">
        <div className="an-key">
          <span>
            <i className="an-swatch" />
            Вызов
          </span>
          <span>
            <i className="an-swatch an-hatch" />
            Без результата
          </span>
          <span>
            <Dot color={errorColor} />
            Ошибка
          </span>
        </div>
      </Heading>
      <div className="an-scroll">
        <div className="an-gantt">
          <div className="an-lane an-axis">
            <span>{data.agents.some((a) => a.process) ? 'Участник' : 'Агент'}</span>
            <div className="an-track">
              {ticks.map((tick, i) => (
                <span key={i} style={{ left: tick.left }}>
                  {tick.label}
                </span>
              ))}
            </div>
            <span>Вызовы</span>
          </div>
          {data.agents.map((a) => {
            const laneEnds: number[] = []
            const bars = a.calls.map((call) => {
              const start = position(call.start)
              const stop = call.end ? position(call.end) : a.finish ? position(a.finish) : span
              let lane = laneEnds.findIndex((value) => value <= start)
              if (lane < 0) lane = laneEnds.length
              laneEnds[lane] = stop
              const error = call.end?.status === 'error'
              const label = call.tool || call.start.title
              const title = [
                label,
                error ? 'Ошибка' : !call.end ? 'Нет результата' : undefined,
                call.latency != null && (call.observed ? '≈ ' : '') + time(call.latency),
              ]
                .filter(Boolean)
                .join(' · ')
              return {
                left: ratio(start),
                width: ratio(Math.max(0, stop - start)),
                lane,
                title,
                error,
                label,
                call,
              }
            })
            const height = Math.max(1, laneEnds.length) * 27
            const from = position(a.first ?? a.items[0])
            const to = a.finish ? position(a.finish) : a.first ? span : position(a.last)
            return (
              <div key={a.name} className="an-lane" style={{ '--an-accent': a.color } as CSSProperties}>
                <button
                  type="button"
                  className="an-agent"
                  title={a.name}
                  onClick={() => onSelect(a.first ?? a.items[0])}
                >
                  <span className="an-initial">{a.name.slice(0, 1).toUpperCase()}</span>
                  <span className="an-crop">{a.process ? 'Процесс CLI' : a.name}</span>
                </button>
                <div className="an-track" style={{ height: height + 28 }}>
                  {ticks.map((tick, i) => (
                    <i key={i} className="an-gridline" style={{ left: tick.left }} />
                  ))}
                  {a.first && (
                    <i
                      className="an-span"
                      style={{ left: ratio(from) + '%', width: ratio(Math.max(0, to - from)) + '%' }}
                    />
                  )}
                  {bars.map(({ left, width, lane, title, error, label, call }) => (
                    <button
                      type="button"
                      key={call.start.id}
                      title={title}
                      aria-label={title}
                      className={'an-bar' + (!call.end ? ' an-hatch' : '')}
                      style={
                        {
                          left: 'min(' + left + '%, calc(100% - 5px))',
                          width: width + '%',
                          top: 15 + 27 * lane,
                          '--an-accent': error ? errorColor : a.color,
                        } as CSSProperties
                      }
                      onClick={() => onSelect(call.end ?? call.start)}
                    >
                      {width > 5 && <span>{label}</span>}
                    </button>
                  ))}
                  {a.items
                    .filter(
                      (e) => started(e) || e.kind === 'end' || e.kind === 'approval' || e.kind === 'error',
                    )
                    .map((e) => (
                      <button
                        type="button"
                        key={e.id}
                        className="an-point"
                        title={e.title}
                        aria-label={e.title}
                        style={{
                          left: ratio(position(e)) + '%',
                          backgroundColor:
                            e.status === 'error' ? errorColor : e.kind === 'approval' ? '#f1ac56' : a.color,
                        }}
                        onClick={() => onSelect(e)}
                      />
                    ))}
                </div>
                <span className="an-count">{fmt(a.calls.length)}</span>
              </div>
            )
          })}
        </div>
      </div>
      <div className="an-note">
        {data.clock === 'order'
          ? 'Метки времени недоступны или несопоставимы. Показан порядок событий.'
          : data.clock === 'observed'
            ? 'Шкала по времени получения событий. Задержки приблизительны.'
            : 'Время от первого события. Точки отмечают запуск, завершение, запросы разрешений и ошибки.'}
      </div>
    </section>
  )
}

function Agents(view: View) {
  const { data, onSelect } = view
  const agents = data.agents.filter((a) => !a.process)
  const dependencies = agents.flatMap((a) => (a.parent ? [a.parent] : []))
  const requests = data.events.filter((e) => e.kind === 'approval')
  return (
    <>
      <div className="an-stats an-four">
        <Stat icon={Users} title="Агенты" value={fmt(agents.length)} />
        <Stat
          icon={Activity}
          title="В работе"
          value={fmt(agents.filter((a) => a.status === 'running').length)}
          color="var(--green)"
        />
        <Stat icon={GitFork} title="Связи между агентами" value={fmt(dependencies.length)} />
        <Stat
          icon={Hourglass}
          title="Запросы разрешений"
          value={fmt(requests.length)}
          color={requests.length ? '#f1ac56' : undefined}
        />
      </div>
      <Gantt {...view} />
      <div className="an-split">
        <section className="an-panel">
          <Heading icon={ListChecks} title="Задачи агентов" />
          <div className="an-task-row an-column">
            <span>Агент</span>
            <span>Задача и последнее событие</span>
            <span>Состояние</span>
          </div>
          {!agents.length && <Empty>Событий агентов пока нет</Empty>}
          {agents.map((a) => (
            <button
              type="button"
              key={a.name}
              className="an-task-row an-row"
              onClick={() => onSelect(a.last)}
            >
              <span className="an-name">
                <Dot color={a.color} />
                <span className="an-crop">{a.name}</span>
              </span>
              <span className="an-stack">
                <span className="an-crop" title={a.task}>
                  {a.task || 'Задача не указана'}
                </span>
                <small className="an-crop" title={a.last.title}>
                  {a.last.title}
                </small>
              </span>
              <span className={'an-status an-' + a.status}>{statusNames[a.status]}</span>
            </button>
          ))}
        </section>
        <section className="an-panel">
          <Heading icon={Network} title="Связи и ожидание" />
          {dependencies.map((e) => (
            <button type="button" key={e.id} className="an-relation an-row" onClick={() => onSelect(e)}>
              <span className="an-crop">{e.parent}</span>
              <ArrowRight size={15} />
              <span className="an-crop">{e.agent}</span>
              <ChevronRight size={14} />
            </button>
          ))}
          {!dependencies.length && <Empty>Источник не указал родительские связи</Empty>}
          {requests.length > 0 ? (
            requests.map((e) => (
              <button type="button" key={e.id} className="an-wait an-row" onClick={() => onSelect(e)}>
                <Hourglass size={15} />
                <span className="an-crop">
                  {e.agent} · {e.title}
                </span>
                <small>{data.approvals.includes(e) ? 'Ответ не связан' : 'Есть ответ'}</small>
              </button>
            ))
          ) : (
            <div className="an-note">Запросов разрешений в потоке нет</div>
          )}
        </section>
      </div>
    </>
  )
}

function Latency({ calls, onSelect }: { calls: Call[]; onSelect: Select }) {
  const measured = calls.filter((c) => c.latency != null)
  const [mode, setMode] = useState<'time' | 'agent'>('time')
  const median = percentile(measured, 0.5)
  const names = [...new Set(calls.map((c) => c.start.agent))]
  return (
    <section className="an-panel">
      <Heading icon={Activity} title="Задержки инструментов">
        <div className="an-tabs">
          <button type="button" aria-pressed={mode === 'time'} onClick={() => setMode('time')}>
            По вызовам
          </button>
          <button type="button" aria-pressed={mode === 'agent'} onClick={() => setMode('agent')}>
            По агентам
          </button>
        </div>
      </Heading>
      {!measured.length ? (
        <Empty>Нет данных о длительности вызовов</Empty>
      ) : (
        <>
          <div className="an-plot">
            <ResponsiveContainer width="100%" height="100%">
              <BarChart
                data={measured}
                margin={{ top: 12, bottom: 0, left: 0, right: 10 }}
                barCategoryGap="18%"
              >
                <CartesianGrid vertical={false} stroke="var(--line)" strokeDasharray="4 4" />
                <XAxis
                  dataKey="index"
                  axisLine={false}
                  tickLine={false}
                  tickMargin={9}
                  minTickGap={14}
                  tickFormatter={(v) => '#' + v}
                />
                <YAxis axisLine={false} tickLine={false} width={72} tickMargin={10} tickFormatter={time} />
                <Tooltip
                  cursor={{ fill: '#ffffff09' }}
                  content={({ payload }) => {
                    const c = payload?.[0]?.payload as Call | undefined
                    return c ? (
                      <div className="an-tip">
                        <b>
                          #{c.index} · {c.tool || c.start.title}
                        </b>
                        <span>
                          {c.start.agent} · {c.observed ? '≈ ' : ''}
                          {time(c.latency)}
                        </span>
                        {c.end?.status === 'error' && <span className="an-error">Ошибка</span>}
                      </div>
                    ) : null
                  }}
                />
                <Bar
                  dataKey="latency"
                  maxBarSize={40}
                  radius={[3, 3, 0, 0]}
                  isAnimationActive={false}
                  cursor="pointer"
                  onClick={(_, i) => onSelect(measured[i].end ?? measured[i].start)}
                >
                  {measured.map((c) => (
                    <Cell
                      key={c.index}
                      fill={
                        c.end?.status === 'error'
                          ? errorColor
                          : mode === 'agent'
                            ? colors[names.indexOf(c.start.agent) % colors.length]
                            : colors[1]
                      }
                    />
                  ))}
                </Bar>
                <ReferenceLine y={median} stroke={colors[0]} strokeDasharray="5 4" />
              </BarChart>
            </ResponsiveContainer>
          </div>
          <div className="an-note an-key">
            <span>
              <Dot color={colors[0]} />
              Медиана {time(median)}
            </span>
            {mode === 'agent' ? (
              names.map((n, i) => (
                <span key={n}>
                  <Dot color={colors[i % colors.length]} />
                  {n}
                </span>
              ))
            ) : (
              <span>
                Измерено {measured.length} из {calls.length}
              </span>
            )}
            {measured.some((c) => c.observed) && <span>Есть оценки по времени получения</span>}
          </div>
        </>
      )}
    </section>
  )
}

function Servers({ calls, onSelect }: { calls: Call[]; onSelect: Select }) {
  const servers = group(
    calls.filter((c) => c.mcp),
    (c) => c.mcp!,
  )
    .map(([name, list]) => ({ name, count: list.length, last: list[list.length - 1] }))
    .sort((a, b) => b.count - a.count)
  const total = servers.reduce((n, s) => n + s.count, 0)
  return (
    <section className="an-panel">
      <Heading icon={RadioTower} title="Вызовы MCP">
        <small>По серверам</small>
      </Heading>
      {!total ? (
        <Empty>Нет вызовов с признаком MCP</Empty>
      ) : (
        <div className="an-donut">
          <div className="an-ring">
            <ResponsiveContainer width="100%" height="100%">
              <PieChart>
                <Pie
                  data={servers}
                  dataKey="count"
                  nameKey="name"
                  isAnimationActive={false}
                  innerRadius="74%"
                  outerRadius="96%"
                  startAngle={90}
                  endAngle={-270}
                  stroke="var(--panel)"
                  strokeWidth={3}
                  style={{ cursor: 'pointer' }}
                  onClick={(_, i) => onSelect(servers[i].last.start)}
                >
                  {servers.map((s, i) => (
                    <Cell key={s.name} fill={colors[i % colors.length]} />
                  ))}
                </Pie>
              </PieChart>
            </ResponsiveContainer>
            <div className="an-total">
              <strong>{fmt(total)}</strong>
              <span>из {fmt(calls.length)}</span>
            </div>
          </div>
          <div className="an-legend">
            {servers.map((s, i) => (
              <button
                type="button"
                key={s.name}
                title={s.name}
                className="an-source an-row"
                onClick={() => onSelect(s.last.start)}
              >
                <Dot color={colors[i % colors.length]} />
                <span className="an-crop">{s.name}</span>
                <b>{fmt(s.count)}</b>
                <small>{fmt((s.count / total) * 100)}%</small>
              </button>
            ))}
          </div>
        </div>
      )}
    </section>
  )
}

function Instruments({ data, onSelect }: { data: Analysis; onSelect: Select }) {
  const { calls } = data
  const [filter, setFilter] = useState<'all' | 'error' | 'open'>('all')
  const selected = calls.filter(
    (c) => filter === 'all' || (filter === 'error' ? c.end?.status === 'error' : !c.end),
  )
  const groups = group(selected, (c) => c.tool || '').sort((a, b) => b[1].length - a[1].length)
  const retries = data.events.filter((e) => e.retryOf && (e.kind === 'call' || e.kind === 'notice'))
  return (
    <section className="an-panel">
      <Heading icon={Wrench} title="Инструменты">
        <div className="an-tabs">
          {(['all', 'error', 'open'] as const).map((key, i) => (
            <button type="button" key={key} aria-pressed={filter === key} onClick={() => setFilter(key)}>
              {['Все', 'Ошибки', 'Без результата'][i]}
            </button>
          ))}
        </div>
      </Heading>
      <div className="an-scroll">
        <div className="an-table">
          <div className="an-tool an-column">
            <span>Инструмент</span>
            <span>Вызовы</span>
            <span>Повторные вызовы</span>
            <span>P50</span>
            <span>P95</span>
            <span>Ошибки</span>
            <span>Без результата</span>
            <span />
          </div>
          {groups.map(([name, list]) => {
            const last = list[list.length - 1]
            const errors = list.filter((c) => c.end?.status === 'error').length
            const open = list.filter((c) => !c.end).length
            return (
              <button
                type="button"
                className="an-tool an-row"
                key={name}
                onClick={() => onSelect(last.end ?? last.start)}
                title={'Последнее событие · ' + (name || last.start.title)}
              >
                <span className="an-crop">{name || 'Имя не указано'}</span>
                <span>{fmt(list.length)}</span>
                <span>{name ? fmt(list.length - 1) : '—'}</span>
                <span>{time(percentile(list, 0.5))}</span>
                <span>{time(percentile(list, 0.95))}</span>
                <span className={errors ? 'an-error' : ''}>{fmt(errors)}</span>
                <span className={open ? 'an-pending' : ''}>{fmt(open)}</span>
                <ChevronRight size={14} />
              </button>
            )
          })}
        </div>
      </div>
      {!groups.length && <Empty>Нет вызовов по этому фильтру</Empty>}
      <div className="an-note">
        Повторные вызовы считаются по имени инструмента в выборке. Повторные запросы по ID ·{' '}
        {retries.length || 'нет данных'}
      </div>
    </section>
  )
}

function Metrics({ data, now, onSelect }: View) {
  const { calls, events, begin, end, clock } = data
  const duration = end?.durationMs ?? (begin && clock !== 'order' ? (end?.at ?? now) - begin.at : undefined)
  const tokens = events.findLast((e) => e.tokens !== undefined)?.tokens
  const errors = events.filter((e) => e.kind === 'error' || e.status === 'error')
  return (
    <>
      <div className="an-stats">
        <Stat
          icon={Timer}
          title={end?.durationMs == null && clock === 'observed' ? 'Время наблюдения' : 'Длительность'}
          value={time(duration)}
        />
        <Stat icon={Wrench} title="Вызовы" value={fmt(calls.length)} />
        <Stat icon={Clock3} title="Задержка P95" value={time(percentile(calls, 0.95))} color={colors[1]} />
        {tokens != null && <Stat icon={Coins} title="Токены" value={fmt(tokens)} />}
        <Stat
          icon={CircleAlert}
          title="События с ошибкой"
          value={fmt(errors.length)}
          color={errors.length ? errorColor : undefined}
        />
        <Stat icon={LoaderCircle} title="Без результата" value={fmt(calls.filter((c) => !c.end).length)} />
      </div>
      <div className="an-split">
        <Latency calls={calls} onSelect={onSelect} />
        <Servers calls={calls} onSelect={onSelect} />
      </div>
      <Instruments data={data} onSelect={onSelect} />
      {errors.some((e) => !e.callId) && (
        <section className="an-panel">
          <Heading icon={CircleAlert} title="Ошибки вне вызовов" />
          {errors
            .filter((e) => !e.callId)
            .map((e) => (
              <button type="button" key={e.id} className="an-wait an-row" onClick={() => onSelect(e)}>
                <CircleAlert size={16} className="an-error" />
                <span className="an-crop">{e.title}</span>
                <small>{e.agent}</small>
              </button>
            ))}
        </section>
      )}
    </>
  )
}

export function Analytics({ tab, events, now, onSelect }: Props) {
  const data = useMemo(() => inspect(events), [events])
  const view = { data, now, onSelect }
  return (
    <div className="an-page">
      {!events.length ? (
        <section className="an-panel">
          <Empty>В этой части сессии пока нет событий</Empty>
        </section>
      ) : tab === 'agents' ? (
        <Agents {...view} />
      ) : (
        <Metrics {...view} />
      )}
    </div>
  )
}
