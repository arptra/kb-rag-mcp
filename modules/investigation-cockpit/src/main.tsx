import { useState, useEffect, useMemo, useRef, useCallback, type CSSProperties } from 'react'
import { createRoot } from 'react-dom/client'
import {
  Activity,
  ChartNoAxesCombined,
  ChevronDown,
  Clock3,
  Cpu,
  FolderClock,
  FileCheck2,
  GitFork,
  Maximize,
  Minimize,
  Pause,
  Play,
  Radio,
  RotateCcw,
  SkipForward,
  Users,
  Workflow,
  Wrench,
  X,
  Coins,
  History,
  Upload,
  ShieldCheck,
  AlertTriangle,
  Check,
  FolderOpen,
} from 'lucide-react'
import type { Action, Session, Listing } from '../shared/types'
import type { Catalog } from '../server/catalog'
import { demo, demoPosition, sampleMetrics } from '../shared/demo'
import { activity, fmt, time } from './common'
import { CasePanel, Hypotheses, Timeline, Details, Result, HarnessView } from './Panels'
import { Analytics } from './Analytics'
import { InvestigationMap } from './Map'
import { local, loadFile, memory } from './offline'
import './style.css'

const pages = [
  ['map', 'Расследование', Workflow],
  ['agents', 'Агенты', Users],
  ['metrics', 'Метрики', ChartNoAxesCombined],
  ['result', 'Результат', FileCheck2],
  ['harness', 'Harness', GitFork],
] as const
type Tab = (typeof pages)[number][0]
const origins = {
  services: 'Service Map',
  probe: 'Тест CLI',
  demo: 'Демо',
  gigacode: 'GigaCode',
  investigator: 'Investigator',
  opsharness: 'OpsHarness',
}
function Logo() {
  return (
    <svg width="31" height="31" viewBox="0 0 32 32" fill="none">
      <path d="M16 2 29 9.5 16 17 3 9.5Z" fill="#66e8b9" />
      <path d="M3 14.2 16 21.7 29 14.2V19L16 26.5 3 19Z" fill="#36d799" />
      <path d="M3 22.5 16 30 29 22.5" stroke="#36d799" strokeWidth="2" strokeLinejoin="round" />
    </svg>
  )
}
function App() {
  const [catalog, C] = useState<Catalog>({ list: [], metrics: [] }),
    [id, I] = useState(''),
    [session, S] = useState<Session>(),
    [connected, Connect] = useState(true)
  const [tab, T] = useState<Tab>('map'),
    [menu, M] = useState(false),
    [error, E] = useState(''),
    [full, F] = useState(false)
  const upload = useRef<HTMLInputElement>(null)
  const active = useRef(''),
    serial = useRef(0)
  const pick = useCallback((key: string) => {
    active.current = key
    I(key)
    T('map')
    M(false)
    E('')
    if (key === 'demo') S(demo)
    else if (local) S(memory.get(key))
    else
      void fetch('/api/sessions/' + key)
        .then((r) => (r.ok ? r.json() : Promise.reject()))
        .then((s) => {
          if (active.current === key) S(s)
        })
        .catch(() => E('Сессия недоступна'))
  }, [])
  useEffect(() => {
    const refresh = async () => {
      const seq = ++serial.current
      try {
        const next: Catalog = local
          ? { list: [...memory.values()], metrics: [] }
          : await fetch('/api/catalog').then((r) => r.json())
        if (seq !== serial.current) return
        C(next)
        Connect(true)
        const key = active.current
        if (!key || (key !== 'demo' && !next.list.some((s) => s.id === key))) {
          const saved = location.hash.slice(1)
          const first =
            [...next.list, demo].find((x) => x.id === saved) ??
            next.list.find((s) => s.origin !== 'probe' || s.live) ??
            demo
          pick(first.id)
        } else if (key !== 'demo') {
          const s = local ? memory.get(key) : await fetch('/api/sessions/' + key).then((r) => r.json())
          if (seq === serial.current && active.current === key) S(s)
        }
      } catch {
        Connect(false)
      }
    }
    void refresh()
    if (local) {
      window.addEventListener('local-refresh', refresh)
      return () => window.removeEventListener('local-refresh', refresh)
    }
    const stream = new EventSource('/api/stream')
    stream.onmessage = refresh
    stream.onerror = () => Connect(false)
    return () => stream.close()
  }, [pick])
  useEffect(() => {
    if (id) history.replaceState(null, '', '#' + id)
  }, [id])
  useEffect(() => {
    const fn = () => F(!!document.fullscreenElement)
    document.addEventListener('fullscreenchange', fn)
    return () => document.removeEventListener('fullscreenchange', fn)
  }, [])
  async function load(file: File, handle?: FileSystemFileHandle) {
    try {
      E('')
      if (local) {
        pick(await loadFile(file, handle))
        return
      }
      const res = await fetch('/api/import', {
        method: 'POST',
        headers: { 'x-cockpit': 'replay' },
        body: file,
      })
      if (!res.ok) throw Error()
      const { id } = await res.json()
      if (id === 'metrics') {
        C(await fetch('/api/catalog').then((r) => r.json()))
        M(false)
        T('harness')
      } else pick(id)
    } catch {
      E(
        local
          ? 'Выберите JSONL GigaCode до 32 МБ. Для OpsHarness нужен сервер.'
          : 'Формат не распознан или файл больше 32 МБ',
      )
    }
  }
  const options: Listing[] = [...catalog.list, demo]
  return (
    <div className="shell">
      <header>
        <div className="brand">
          <Logo />
          <strong>GigaCode</strong>
          <span>Investigation Cockpit</span>
        </div>
        <nav>
          {pages.map(([key, title, Icon]) => (
            <button key={key} onClick={() => T(key)} className={tab === key ? 'chosen' : ''}>
              <Icon size={17} />
              {title}
            </button>
          ))}
        </nav>
        <div className="tools">
          <button className="border-btn" onClick={() => M(!menu)}>
            <FolderClock size={16} />
            Сессии
            <ChevronDown size={14} />
          </button>
          <button
            className="icon-btn"
            aria-label="Во весь экран"
            onClick={() => {
              void (full ? document.exitFullscreen() : document.documentElement.requestFullscreen()).catch(
                () => E('Полноэкранный режим недоступен'),
              )
            }}
          >
            {full ? <Minimize /> : <Maximize />}
          </button>
        </div>
      </header>
      {menu && (
        <>
          <div className="veil" onClick={() => M(false)} />
          <div className="sessions popup">
            <div className="minor-title">
              Сессии <b>{options.length}</b>
              <div className="spacer" />
              <button className="icon-btn" onClick={() => M(false)}>
                <X />
              </button>
            </div>
            {options.map((s) => (
              <button className={'option' + (id === s.id ? ' on' : '')} key={s.id} onClick={() => pick(s.id)}>
                {s.live ? <Radio size={17} /> : <History size={17} />}
                <span>
                  {s.title}
                  <small>
                    {origins[s.origin]} · {s.live ? 'LIVE' : 'REPLAY'}
                  </small>
                </span>
                {id === s.id && <Check size={15} />}
              </button>
            ))}
            <button className="upload-btn" onClick={() => upload.current?.click()}>
              <Upload size={15} />
              Загрузить запись {local ? 'GigaCode' : 'или отчёт'}
            </button>
            {local && window.showOpenFilePicker && (
              <button
                className="upload-btn"
                onClick={async () => {
                  try {
                    const [h] = await window.showOpenFilePicker!({ multiple: false })
                    await load(await h.getFile(), h)
                  } catch {}
                }}
              >
                <FolderOpen size={15} />
                Следить за JSONL · LIVE
              </button>
            )}
            <div className="menu-help">
              {local
                ? 'Автономный просмотр · данные остаются в этой вкладке'
                : 'Для LIVE укажите файл при запуске с флагом --watch'}
            </div>
          </div>
        </>
      )}
      <input
        type="file"
        ref={upload}
        hidden
        accept=".json,.jsonl,.ndjson"
        onChange={(e) => {
          const file = e.target.files?.[0]
          if (file) void load(file)
          e.target.value = ''
        }}
      />
      {(error || !connected) && (
        <button className="banner" onClick={() => E('')}>
          <AlertTriangle size={16} />
          {error || 'Соединение потеряно. Повторное подключение…'}
          <X size={15} />
        </button>
      )}
      {session && (
        <Work
          key={session.id + String(session.live)}
          session={session}
          tab={tab}
          catalog={catalog}
          menu={() => M(true)}
          connected={connected}
        />
      )}
    </div>
  )
}
function Work({
  session: s,
  tab,
  catalog,
  menu,
  connected,
}: {
  session: Session
  tab: Tab
  catalog: Catalog
  menu: () => void
  connected: boolean
}) {
  const example = s.origin === 'demo'
  const [replay, R] = useState(!s.live),
    [playing, P] = useState(false),
    [speed, V] = useState(1),
    [position, J] = useState<number | null>(example ? demoPosition : null)
  const [frozen, Z] = useState<Session>(),
    [selected, D] = useState<Action>(),
    [wall, W] = useState(Date.now())
  const shown = frozen || s
  const source = useMemo(
    () =>
      shown.origin === 'probe'
        ? shown.events.map((e) => (e.agent === 'GigaCode' && !e.parent ? { ...e, parent: 'CLI' } : e))
        : shown.events,
    [shown],
  )
  const ordered = source.some((e, i) => e.clock === 'order' || (i > 0 && e.at < source[i - 1].at)),
    base = source[0]?.at ?? 0
  const total = ordered ? Math.max(0, source.length - 1) : Math.max(0, (source.at(-1)?.at ?? base) - base)
  const pos = Math.min(position ?? total, total)
  const seek = (x: number) => {
    J(Math.min(total, Math.max(0, x)))
    D(undefined)
  }
  useEffect(() => {
    if (!playing) return
    const id = setInterval(() => J((p) => Math.min(total, (p ?? 0) + speed * (ordered ? 0.1 : 100))), 100)
    return () => clearInterval(id)
  }, [playing, speed, total, ordered])
  useEffect(() => {
    if (pos >= total) P(false)
  }, [pos, total])
  useEffect(() => {
    D(undefined)
  }, [tab])
  useEffect(() => {
    if (!s.live) return
    const i = setInterval(() => W(Date.now()), 1000)
    return () => clearInterval(i)
  }, [s.live])
  useEffect(() => {
    const fn = (e: KeyboardEvent) => {
      if (e.key === 'Escape') D(undefined)
    }
    window.addEventListener('keydown', fn)
    return () => window.removeEventListener('keydown', fn)
  }, [])
  const events = useMemo(
    () =>
      !replay
        ? source
        : ordered
          ? source.slice(0, Math.floor(pos) + 1)
          : source.filter((e) => e.at <= base + pos),
    [source, ordered, pos, replay, base],
  )
  const last = events.at(-1)
  const end = events.findLast((e) => !e.parent && e.kind === 'end')
  const finished = !!end && end === last
  const now = ordered
    ? (last?.at ?? 0)
    : replay
      ? base + pos
      : finished || !connected || s.waiting
        ? (last?.at ?? 0)
        : wall
  const native = s.origin === 'probe' ? events.filter((e) => e.id.startsWith('g')) : []
  const jsonEvents = events.length === source.length ? shown.jsonEvents : undefined
  const readCall = native.find((e) => e.tool === 'read_file' && e.kind === 'call' && e.callId)
  const readResult = readCall && native.find((e) => e.callId === readCall.callId && e.kind === 'result')
  const probeState =
    s.origin === 'probe'
      ? {
          goal: 'Прочитать одну строку из синтетического файла sample.txt через read_file.',
          facts: [
            ...events.flatMap((e) => (e.detail && e.kind !== 'result' ? [e.detail] : [])),
            ...(jsonEvents != null ? ['События stream-json · ' + jsonEvents] : []),
            'Действия GigaCode · ' + native.length,
          ],
          unknowns: jsonEvents === 0
            ? ['Нет событий stream-json']
            : !readCall
              ? ['Вызов не зафиксирован']
              : !readResult
                ? ['Ответ не получен']
                : readResult.status !== 'success'
                  ? ['Успешное чтение не подтверждено']
                  : [],
          hypotheses: [],
        }
      : undefined
  const state =
    probeState ??
    shown.snapshots?.findLast((x) => x.at <= now)?.state ??
    (!replay || pos >= total ? shown.state : undefined)
  const tokens = events.findLast((e) => e.tokens != null)?.tokens
  const model = events.findLast((e) => e.model)?.model
  const { agents } = activity(events)
  const running = finished ? 0 : agents.filter((a) => a.status === 'running' && a.agent !== 'CLI').length
  const count = events.filter((e) => e.kind === 'call').length
  const select = (e: Action) => {
    P(false)
    D(e)
  }
  const clock = (n: number) =>
    ordered ? String(Math.floor(n) + 1) : total < 1000 ? Math.round(n) + ' мс' : time(n)
  const move = () => {
    if (pos >= total) seek(0)
    P(!playing)
  }
  const hasTiming = events.length && !ordered
  const stats = [
    ...(model ? [[Cpu, model, 'Модель'] as const] : []),
    [
      Clock3,
      hasTiming
        ? now - base < 1000
          ? Math.max(0, now - base) + ' мс'
          : time(now - base)
        : end?.durationMs != null
          ? time(end.durationMs)
          : '—',
      source[0]?.clock === 'observed' ? 'Время наблюдения' : 'Длительность',
    ] as const,
    [Users, fmt(running), 'Активные агенты'] as const,
    [Wrench, fmt(count), 'Вызовы'] as const,
    ...(tokens != null ? [[Coins, fmt(tokens), 'Токены'] as const] : []),
  ]
  return (
    <>
      <div className="casebar">
        <div className="case-name">
          <div className="eyebrow">
            <span className={'mode ' + (replay ? '' : 'live')}>
              {replay ? <History size={12} /> : <Radio size={12} />}
              {replay ? 'REPLAY' : 'LIVE'}
            </span>
            <span>{example ? 'ДЕМО · INC-4821' : origins[s.origin]}</span>
            <span className="dot-sep">·</span>
            <span className={finished && end?.status === 'error' ? 'fail' : ''}>
              {s.waiting
                ? 'Ожидание файла'
                : finished
                  ? end?.status === 'error'
                    ? 'Ошибка'
                    : 'Завершено'
                  : replay
                    ? playing
                      ? 'Воспроизведение'
                      : 'На паузе'
                    : !connected
                      ? 'Нет связи'
                      : 'Наблюдение'}
            </span>
            {!!s.issues && <span className="warn">Ошибки чтения · {s.issues}</span>}
            {!!s.skipped && <span>Пропущено · {s.skipped}</span>}
          </div>
          <button onClick={menu}>
            <h1>{s.title}</h1>
            <ChevronDown size={17} />
          </button>
        </div>
        <div className="stats">
          {stats.map(([Icon, value, title]) => (
            <div key={title}>
              <label>
                <Icon size={14} />
                {title}
              </label>
              <strong>{value}</strong>
            </div>
          ))}
        </div>
        {s.live && (
          <button
            className="border-btn"
            onClick={() => {
              Z(replay ? undefined : s)
              J(null)
              P(false)
              R(!replay)
              D(undefined)
            }}
          >
            {replay ? 'К LIVE' : 'В Replay'}
          </button>
        )}
      </div>
      <main>
        {tab === 'map' ? (
          <div className="dashboard">
            <CasePanel events={events} state={state} select={select} probe={s.origin === 'probe'} />
            <InvestigationMap
              events={events}
              state={state}
              select={select}
              selected={selected}
              serviceOnly={s.origin === 'services'}
            />
            <Hypotheses events={events} state={state} select={select} />
            <Timeline events={events} selected={selected} select={select} live={!replay} />
          </div>
        ) : tab === 'result' ? (
          <Result
            state={state}
            events={events}
            select={select}
            jump={
              replay && pos < total
                ? () => {
                    seek(total)
                    P(false)
                  }
                : undefined
            }
          />
        ) : tab === 'harness' ? (
          <HarnessView
            metrics={catalog.metrics.length ? catalog.metrics : example ? sampleMetrics : []}
            sample={example && !catalog.metrics.length}
          />
        ) : (
          <Analytics tab={tab} events={events} now={now} onSelect={select} />
        )}
        {selected && <Details event={selected} events={events} close={() => D(undefined)} select={select} />}
      </main>
      <footer>
        {replay && total > 0 ? (
          <>
            <button
              className="icon-btn"
              aria-label="К началу"
              onClick={() => {
                seek(0)
                P(false)
              }}
            >
              <RotateCcw />
            </button>
            <button className="play" aria-label={playing ? 'Пауза' : 'Воспроизвести'} onClick={move}>
              {playing ? <Pause size={16} fill="currentColor" /> : <Play size={16} fill="currentColor" />}
            </button>
            <button
              className="icon-btn"
              aria-label="В конец"
              onClick={() => {
                seek(total)
                P(false)
              }}
            >
              <SkipForward />
            </button>
            <span className="mono">
              {ordered ? 'Шаг ' : ''}
              {clock(pos)} <em>/ {clock(total)}</em>
            </span>
            <input
              aria-label="Позиция записи"
              className="seek"
              type="range"
              value={pos}
              min="0"
              max={total}
              step={1}
              onChange={(e) => seek(+e.target.value)}
              style={{ '--played': (pos / total) * 100 + '%' } as CSSProperties}
            />
            <div className="select">
              <select aria-label="Скорость" value={speed} onChange={(e) => V(+e.target.value)}>
                {[0.5, 1, 2, 4, 8, 16].map((v) => (
                  <option key={v} value={v}>
                    {v}×
                  </option>
                ))}
              </select>
              <ChevronDown size={14} />
            </div>
          </>
        ) : (
          <>
            <Activity size={16} />
            {replay
              ? 'Снимок данных'
              : s.waiting
                ? 'Ожидание файла'
                : s.origin === 'probe'
                  ? 'Тест GigaCode CLI'
                  : 'Наблюдение за источником'}
            <div className="spacer" />
          </>
        )}
        <div className="private">
          <ShieldCheck size={15} />
          {example ? 'Синтетические данные' : 'Данные скрыты частично'}
        </div>
      </footer>
    </>
  )
}
createRoot(document.getElementById('root')!).render(<App />)
