import { useState, type ReactNode } from 'react'
import {
  Activity,
  ChevronRight,
  ChevronDown,
  FileText,
  Check,
  CircleHelp,
  Users,
  Lightbulb,
  Link2,
  FlaskConical,
  Search,
  Filter,
  X,
  LockKeyhole,
  ArrowRight,
  BookMarked,
  ListChecks,
  Braces,
  ShieldCheck,
  History,
  AlertCircle,
  Clock3,
  CheckCheck,
  OctagonX,
  Eye,
  FileCheck2,
} from 'lucide-react'
import type { Action, CaseState, HypStatus, Status } from '../shared/types'
import type { Harness } from '../shared/harness'
import { activity, AgentIcon, fmt, indicator, stamp, statusName, role } from './common'
type Select = (e: Action) => void
const statuses: Record<HypStatus, string> = {
  new: 'Новая',
  testing: 'Проверяется',
  confirmed: 'Подтверждена',
  rejected: 'Опровергнута',
  insufficient: 'Мало данных',
}
export function CasePanel({
  events,
  state,
  select,
  probe,
}: {
  events: Action[]
  state?: CaseState
  select: Select
  probe?: boolean
}) {
  const { agents } = activity(events)
  const sources = [...new Set(events.flatMap((e) => (e.source ? [e.source] : [])))]
  const [list, setList] = useState(false)
  return (
    <aside className="case panel">
      <div className="section-title">
        <FileText />
        <h2>Дело</h2>
        <div className="spacer" />
        <button className="text-btn" onClick={() => setList(!list)}>
          Источники · {sources.length}
          <ChevronDown size={14} />
        </button>
      </div>
      {list && (
        <div className="popup sources">
          {sources.length ? (
            sources.map((name) => (
              <button
                key={name}
                onClick={() => {
                  select(events.findLast((e) => e.source === name)!)
                  setList(false)
                }}
              >
                {name}
                <ChevronRight size={14} />
              </button>
            ))
          ) : (
            <p>Пока нет обращений</p>
          )}
        </div>
      )}
      <div className="scroll">
        <div className="case-data">
          <label>{probe ? 'Тип запуска' : 'Жалоба клиента'}</label>
          <p className="quote">
            {probe ? 'Синтетическая проверка CLI' : state?.complaint || 'Текст обращения скрыт'}
          </p>
          <label>Цель</label>
          <p>{state?.goal || 'Нет структурированной цели'}</p>
          <label>Установленные факты</label>
          {state?.facts.length ? (
            state.facts.map((f, i) => (
              <div key={i} className="fact">
                <Check />
                {f}
              </div>
            ))
          ) : (
            <span className="muted">Нет подтверждённых фактов</span>
          )}
          <label>{probe ? 'Проверка read_file' : 'Неизвестно'}</label>
          {state?.unknowns.length ? (
            state.unknowns.map((u, i) => (
              <div key={i} className="fact unknown">
                <CircleHelp />
                {u}
              </div>
            ))
          ) : (
            <span className="muted">{probe ? 'Получен успешный результат' : 'Нет данных'}</span>
          )}
        </div>
        <div className="agent-list">
          <div className="minor-title">
            <Users size={17} />
            {probe ? 'Агенты' : 'Субагенты'} <b>{agents.filter((a) => a.parent).length}</b>
          </div>
          {agents
            .filter((a) => a.parent)
            .map((a) => (
              <button key={a.agent} onClick={() => select(a.action)}>
                <AgentIcon agent={a.agent} />
                <span>
                  <strong>{a.agent}</strong>
                  <small>{a.task || a.action.title}</small>
                </span>
                <i title={statusName[a.status]} className={a.status} />
              </button>
            ))}
          {!agents.some((a) => a.parent) && <p className="muted">Делегирование не зафиксировано</p>}
        </div>
      </div>
    </aside>
  )
}
function Evidence({ ids, events, select }: { ids: string[]; events: Action[]; select: Select }) {
  return (
    <div className="refs">
      {ids.map((id) => {
        const event = events.findLast((e) => e.evidence?.includes(id) || e.callId === id)
        return (
          <button key={id} disabled={!event} title={event?.title} onClick={() => event && select(event)}>
            {id}
            {event && <ChevronRight size={12} />}
          </button>
        )
      })}
    </div>
  )
}
export function Hypotheses({
  state,
  events,
  select,
}: {
  state?: CaseState
  events: Action[]
  select: Select
}) {
  const [open, set] = useState<string | undefined>('H1')
  const h = state?.hypotheses || []
  return (
    <aside className="panel hypotheses">
      <div className="section-title">
        <Lightbulb />
        <h2>Гипотезы</h2>
        <b>{h.length}</b>
      </div>
      <div className="scroll hyps">
        {!h.length && (
          <div className="placeholder">
            <LockKeyhole />
            Нет структурированных гипотез<small>Нужны данные Investigator</small>
          </div>
        )}
        {h.map((item) => {
          const reveal = item.id === open
          const Icon = {
            testing: Activity,
            rejected: OctagonX,
            confirmed: CheckCheck,
            insufficient: CircleHelp,
            new: Eye,
          }[item.status]
          return (
            <div className={'hyp ' + item.status + (reveal ? ' reveal' : '')} key={item.id}>
              <button
                className="hyp-top"
                aria-expanded={reveal}
                onClick={() => set(reveal ? undefined : item.id)}
              >
                <span className="hyp-status">
                  <span className="mono">{item.id}</span>
                  <span className="badge">
                    <Icon size={13} />
                    {statuses[item.status]}
                  </span>
                  <span className="spacer" />
                  {reveal ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
                </span>
                <strong>{item.title}</strong>
                <span className="hyp-nums">
                  <Link2 size={15} />
                  Доказательства · {item.evidence.length}
                  <span />
                  <FlaskConical size={14} />
                  Проверки · {item.checks.length}
                </span>
              </button>
              {reveal && (
                <div className="hyp-body">
                  {(
                    [
                      ['Доказательства', item.evidence],
                      ['Проверки', item.checks],
                      ['Противоречия', item.against],
                    ] as const
                  ).map(([title, ids]) =>
                    ids.length ? (
                      <div className="hyp-line" key={title}>
                        <span>{title}</span>
                        <Evidence ids={ids} events={events} select={select} />
                      </div>
                    ) : null,
                  )}
                  {item.next && (
                    <div className="next">
                      <ArrowRight size={15} />
                      <div>
                        <label>Следующий шаг</label>
                        {item.next}
                      </div>
                    </div>
                  )}
                  {!item.next && !item.evidence.length && !item.checks.length && !item.against.length && (
                    <p className="muted">Ссылок на проверки нет</p>
                  )}
                </div>
              )}
            </div>
          )
        })}
      </div>
    </aside>
  )
}
const types = {
  start: 'Начало',
  end: 'Завершение',
  agent: 'Агент',
  call: 'Вызов',
  result: 'Результат',
  error: 'Ошибка',
  notice: 'Событие',
  approval: 'Разрешение',
}
function FilterList({
  title,
  value,
  values,
  set,
}: {
  title: string
  value: string
  values: [string, string][]
  set: (v: string) => void
}) {
  return (
    <div className={'select' + (value ? ' accent' : '')}>
      <select aria-label={title} value={value} onChange={(e) => set(e.target.value)}>
        <option value="">{title}</option>
        {values.map(([v, label]) => (
          <option key={v} value={v}>
            {label}
          </option>
        ))}
      </select>
      <ChevronDown size={13} />
    </div>
  )
}
const uniq = (x: string[]) => [...new Set(x)].map((v) => [v, v] as [string, string])
export function Timeline({
  events,
  selected,
  select,
  live,
}: {
  events: Action[]
  selected?: Action
  select: Select
  live: boolean
}) {
  const [agent, A] = useState(''),
    [kind, K] = useState(''),
    [status, S] = useState(''),
    [mcp, M] = useState(''),
    [query, Q] = useState(''),
    [search, B] = useState(false)
  const [limit, L] = useState(200)
  const server = (e: Action) =>
    e.tool?.startsWith('mcp__') ? e.tool.split('__')[1] : e.sourceKind === 'mcp' ? e.source : ''
  const filtered = events.filter(
    (e) =>
      (!agent || agent === e.agent) &&
      (!kind || kind === e.kind) &&
      (!status || status === e.status) &&
      (!mcp || server(e) === mcp) &&
      (!query ||
        [e.title, e.source, e.tool, e.agent, e.detail]
          .join(' ')
          .toLocaleLowerCase()
          .includes(query.toLocaleLowerCase())),
  )
  return (
    <section className="panel timeline">
      <div className="section-title">
        <Activity />
        <h2>{live ? 'События LIVE' : 'Хронология'}</h2>
        <b>{filtered.length}</b>
        <div className="spacer" />
        {search && (
          <input autoFocus value={query} onChange={(e) => Q(e.target.value)} placeholder="Найти событие" />
        )}
        <button
          className="icon-btn"
          aria-label="Поиск событий"
          onClick={() => {
            B(!search)
            Q('')
          }}
        >
          <Search />
        </button>
        <FilterList title="Все агенты" value={agent} set={A} values={uniq(events.map((e) => e.agent))} />
        <FilterList
          title="Все MCP"
          value={mcp}
          set={M}
          values={uniq(events.map(server).filter(Boolean) as string[])}
        />
        <FilterList title="Все события" value={kind} set={K} values={Object.entries(types)} />
        <FilterList title="Все статусы" value={status} set={S} values={Object.entries(statusName)} />
        {(agent || mcp || kind || status || query) && (
          <button
            className="icon-btn"
            aria-label="Сбросить фильтры"
            onClick={() => {
              A('')
              K('')
              S('')
              M('')
              Q('')
            }}
          >
            <X />
          </button>
        )}
      </div>
      <div className="table-head tgrid">
        {['Время', 'Агент', 'Событие', 'Источник', 'Длительность', 'Статус', ''].map((x) => (
          <label key={x}>{x}</label>
        ))}
      </div>
      <div className="scroll t-body">
        {filtered
          .slice(-limit)
          .reverse()
          .map((e) => {
            const Icon = indicator(e.status)
            return (
              <button
                key={e.id}
                className={'tgrid t-row' + (selected?.id === e.id ? ' current' : '')}
                onClick={() => select(e)}
              >
                <span className="mono">{stamp(e)}</span>
                <span className="actor" style={{ color: role(e.agent).color }}>
                  <AgentIcon agent={e.agent} />
                  {e.agent}
                </span>
                <span className="t-title">
                  <span className={'evtype ' + e.kind}>{types[e.kind]}</span>
                  {e.title}
                </span>
                <span className="source">{e.source || e.tool || '—'}</span>
                <span className="mono">
                  {e.durationMs == null
                    ? '—'
                    : e.durationMs < 1000
                      ? e.durationMs + ' мс'
                      : (e.durationMs / 1000).toLocaleString('ru-RU') + ' с'}
                </span>
                <span className={'result-status ' + e.status}>
                  <Icon size={14} />
                  {statusName[e.status]}
                </span>
                <ChevronRight size={14} />
              </button>
            )
          })}
        {!filtered.length && (
          <div className="none">
            <Filter size={15} />
            Нет событий для отображения
          </div>
        )}
        {filtered.length > limit && (
          <button className="load" onClick={() => L(limit + 200)}>
            Показать ещё
          </button>
        )}
      </div>
    </section>
  )
}
export function Details({
  event: e,
  events,
  close,
  select,
}: {
  event: Action
  events: Action[]
  close: () => void
  select: Select
}) {
  const linked = e.callId ? events.filter((r) => r.callId === e.callId && r.id !== e.id) : []
  const items = [
    ['Время', stamp(e)],
    ['Агент', e.agent],
    ['Делегировал', e.parent],
    ['Задача', e.task],
    ['Источник', e.source],
    ['Сервис', e.service],
    ['Инструмент', e.tool],
    ['ID вызова', e.callId],
    ['Длительность', e.durationMs != null ? fmt(e.durationMs) + ' мс' : null],
    ['Токены', e.tokens != null ? fmt(e.tokens) : null],
    ['Квитанции', e.evidence?.join(', ')],
  ]
  return (
    <aside className="details panel">
      <div className="section-title">
        <FileCheck2 />
        <h2>Детали события</h2>
        <div className="spacer" />
        <button className="icon-btn" aria-label="Закрыть детали" onClick={close}>
          <X />
        </button>
      </div>
      <div className="scroll detail-body">
        <span className={'result-status ' + e.status}>{statusName[e.status]}</span>
        <h3>{e.title}</h3>
        <p>{e.detail}</p>
        {items.map(([key, value]) =>
          value ? (
            <div className="field" key={key}>
              <span>{key}</span>
              <strong>{value}</strong>
            </div>
          ) : null,
        )}
        {linked.map((a) => (
          <button key={a.id} className="link-btn" onClick={() => select(a)}>
            <Link2 size={14} />
            {a.title}
            <ChevronRight size={15} />
          </button>
        ))}
        <small>
          <LockKeyhole size={14} />
          Аргументы вызовов и сырые ответы скрыты.
        </small>
      </div>
    </aside>
  )
}
function Block({
  title,
  children,
  icon: Icon = FileText,
}: {
  title: string
  children: ReactNode
  icon?: typeof FileText
}) {
  return (
    <section className="panel summary-block">
      <div className="section-title">
        <Icon />
        <h2>{title}</h2>
      </div>
      <div className="summary-content">{children}</div>
    </section>
  )
}
export function Result({
  state,
  events,
  select,
  jump,
}: {
  state?: CaseState
  events: Action[]
  select: Select
  jump?: () => void
}) {
  const r = state?.result
  return (
    <div className="report scroll">
      <div className="page-heading">
        <div>
          <label>Отчёт Investigator</label>
          <h1>Результат расследования</h1>
        </div>
        {jump && (
          <button className="border-btn" onClick={jump}>
            Перейти к концу записи
            <ArrowRight size={15} />
          </button>
        )}
      </div>
      <div className="report-grid">
        <div>
          <Block title="Установленная причина" icon={ShieldCheck}>
            <h3>{r?.cause || 'Нет подтверждённой причины в доступных данных'}</h3>
            {r?.code && (
              <code>
                <Braces size={17} />
                {r.code}
              </code>
            )}
            <div className="compare">
              <div>
                <label>Ожидаемое поведение</label>
                {r?.expected || 'Нет данных'}
              </div>
              <div>
                <label>Фактическое поведение</label>
                {r?.actual || 'Нет данных'}
              </div>
            </div>
          </Block>
          <Block title="Рекомендация" icon={ListChecks}>
            {r?.recommendation || 'Рекомендация не зафиксирована'}
          </Block>
          <Block title="Открытые вопросы" icon={CircleHelp}>
            {(r?.open || state?.unknowns || []).map((s, i) => (
              <p key={i}>{s}</p>
            ))}
            {!r?.open?.length && !state?.unknowns.length && 'Нет данных'}
          </Block>
        </div>
        <div>
          <Block title="Цепочка доказательств" icon={Link2}>
            {r?.evidence?.length
              ? r.evidence.map((id, i) => {
                  const e = events.findLast((e) => e.evidence?.includes(id) || e.callId === id)
                  return (
                    <button key={i} className="chain" disabled={!e} onClick={() => e && select(e)}>
                      <span>{i + 1}</span>
                      <div>
                        <label>
                          {id} · {e?.source || 'Квитанция'}
                        </label>
                        {e?.title || 'Ссылка на доказательство'}
                      </div>
                      {e && <ChevronRight size={16} />}
                    </button>
                  )
                })
              : 'Нет привязанных доказательств'}
          </Block>
        </div>
      </div>
    </div>
  )
}
export function HarnessView({ metrics, sample }: { metrics: Harness[]; sample: boolean }) {
  return (
    <div className="report scroll">
      <div className="page-heading">
        <div>
          <label>OpsHarness · {sample ? 'Синтетический пример' : 'Локальные артефакты'}</label>
          <h1>Эволюция диагностики</h1>
        </div>
      </div>
      {!metrics.length && (
        <div className="placeholder">
          <History />
          Нет загруженных оценок
          <small>Загрузите JSON сравнения, предложений или проверки Verifier через меню сессий.</small>
        </div>
      )}
      <div className="metric-grid">
        {metrics.map((m, i) => (
          <Block
            key={i}
            title={m.title}
            icon={m.kind === 'verifier' ? ShieldCheck : m.kind === 'proposals' ? Lightbulb : BookMarked}
          >
            <p className={'gate ' + m.status}>
              {m.status === 'error' ? (
                <AlertCircle size={16} />
              ) : m.status === 'success' ? (
                <Check size={16} />
              ) : (
                <Clock3 size={16} />
              )}
              {m.summary}
            </p>
            {m.rows.map((r, j) => {
              const value = (n: number) =>
                r.unit === 'ms' ? fmt(n / 1000) + ' с' : fmt(n) + (r.unit === '%' ? '%' : '')
              return (
                <div className="metric-line" key={j}>
                  <span>{r.label}</span>
                  <div>
                    {r.before != null && (
                      <>
                        {value(r.before)} <ArrowRight size={15} />
                      </>
                    )}
                    <strong>{value(r.value)}</strong>
                  </div>
                </div>
              )
            })}
            {m.notes.map((n, j) => (
              <p className="note" key={j}>
                {n}
              </p>
            ))}
          </Block>
        ))}
      </div>
    </div>
  )
}
