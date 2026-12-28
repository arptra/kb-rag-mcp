import { useState, useMemo, useEffect } from 'react'
import ReactFlow, {
  Background,
  Handle,
  Position,
  MarkerType,
  ReactFlowProvider,
  useReactFlow,
  useViewport,
  type NodeProps,
  type Node,
  type Edge,
} from 'reactflow'
import 'reactflow/dist/style.css'
import {
  Workflow,
  SlidersHorizontal,
  Maximize2,
  Minimize2,
  Plus,
  Minus,
  Scan,
  Network,
  Server,
  Check,
  X,
} from 'lucide-react'
import type { Action, CaseState, Status } from '../shared/types'
import { activity, role, iconFor } from './common'
type Data = {
  label: string
  sub: string
  color: string
  type: 'main' | 'person' | 'leaf'
  item?: Action
  status: Status
  side: number
  proof?: string
  chosen?: boolean
}
const colors: Record<Status, string> = {
  running: '#54dca8',
  success: '#74879b',
  pending: '#edb465',
  error: '#f47776',
  unknown: '#6c7685',
}
function Vertex({ data: d }: NodeProps<Data>) {
  const Icon =
    d.type === 'leaf' ? (d.proof ? Server : iconFor(d.item?.sourceKind, d.label)) : role(d.label).Icon
  return (
    <div
      className={'vertex ' + d.type + ' ' + d.status + (d.chosen ? ' selected' : '')}
      style={{ '--color': d.color } as React.CSSProperties}
    >
      {d.side !== 0 && (
        <Handle
          type="target"
          position={d.side === 1 ? Position.Left : Position.Right}
          isConnectable={false}
        />
      )}
      <span className="v-icon">
        <Icon size={d.type === 'main' ? 30 : d.type === 'person' ? 23 : 19} strokeWidth={1.8} />
      </span>
      <span className="v-text">
        <strong>{d.label}</strong>
        <small>{d.sub}</small>
      </span>
      <span className="v-dot" />
      <Handle id="left" type="source" position={Position.Left} isConnectable={false} />
      <Handle id="right" type="source" position={Position.Right} isConnectable={false} />
    </div>
  )
}
const nodeTypes = { vertex: Vertex }
function Zoom({ layout }: { layout: string }) {
  const flow = useReactFlow(),
    { zoom } = useViewport()
  const fit = () => flow.fitView({ padding: 0.075, maxZoom: 1.35, duration: 160 })
  useEffect(() => {
    const t = setTimeout(fit, 80)
    return () => clearTimeout(t)
  }, [layout])
  return (
    <div className="zoom">
      <button aria-label="Уменьшить" onClick={() => flow.zoomOut()}>
        <Minus />
      </button>
      <span>{Math.round(zoom * 100)}%</span>
      <button aria-label="Увеличить" onClick={() => flow.zoomIn()}>
        <Plus />
      </button>
      <button aria-label="Уместить карту" onClick={fit}>
        <Scan />
      </button>
    </div>
  )
}
type Props = {
  events: Action[]
  serviceOnly?: boolean
  state?: CaseState
  selected?: Action
  select: (a: Action) => void
}
export function InvestigationMap(props: Props) {
  const [services, setServices] = useState(!!props.serviceOnly),
    [open, setOpen] = useState(false),
    [group, setGroup] = useState(false),
    [active, setActive] = useState(false),
    [expanded, setExpanded] = useState(false),
    [proof, setProof] = useState('')
  const { events, state, selected } = props
  const { nodes, edges } = useMemo(() => {
    const nodes: Node<Data>[] = [],
      edges: Edge[] = []
    function add(id: string, x: number, y: number, d: Data) {
      const [width, height] = d.type === 'main' ? [178, 108] : d.type === 'leaf' ? [174, 64] : [168, 72]
      nodes.push({
        id,
        type: 'vertex',
        position: { x: x - width / 2, y: y - height / 2 },
        data: d,
        style: { width, height },
      })
    }
    function edge(from: string, to: string, side: number, status: Status, shade: string, picked = false) {
      const running = status === 'running',
        color = picked ? '#e2edff' : status === 'error' ? colors.error : running ? shade : '#536174'
      edges.push({
        id: from + '>' + to,
        source: from,
        target: to,
        sourceHandle: side < 0 ? 'left' : 'right',
        type: 'default',
        markerEnd: { type: MarkerType.ArrowClosed, color, width: 15, height: 15 },
        animated: running,
        style: {
          stroke: color,
          strokeWidth: picked ? 2.6 : running ? 2 : 1.6,
          opacity: running || picked ? 1 : 0.83,
        },
      })
    }
    if (services) {
      const names = new Map<string, string>()
      for (const item of state?.links || []) {
        names.set(item.from, item.proof)
        names.set(item.to, item.proof)
        edge(item.from, item.to, 1, 'unknown', '#65a5ff')
      }
      ;[...names].forEach(([label, p], i) =>
        add(label, (i % 3) * 315, Math.floor(i / 3) * 140, {
          label,
          sub: 'Сервис',
          color: '#65a5ff',
          proof: p,
          side: 1,
          type: 'leaf',
          status: 'unknown',
        }),
      )
      return { nodes, edges }
    }
    const { agents, done } = activity(events)
    const doneSession = events.at(-1)?.kind === 'end' && !events.at(-1)?.parent
    if (!agents.length) return { nodes, edges }
    const root = agents.find((x) => !x.parent) ?? agents[0]
    const list = agents.filter((x) => x !== root)

    const addAgent = (a: typeof root, side: number, y: number) => {
      const count = events.filter((e) => e.agent === a.agent && e.kind === 'call').length
      const label = a.agent
      add('agent:' + label, side * 238, y, {
        label,
        sub: !side
          ? list.length && label !== 'CLI'
            ? 'Координатор'
            : 'Основной процесс'
          : 'Вызовы · ' + count,
        color: role(label).color,
        type: side ? 'person' : 'main',
        status: a.status,
        side,
        item: a.action,
        chosen: selected?.agent === label && !selected.source,
      })
    }
    addAgent(root, 0, 0)
    const calls = new Map<string, Map<string, Action[]>>()
    for (const e of events) {
      if (e.kind !== 'call') continue
      const res = done.get(e.callId || '')
      if (active && res) continue
      const label = (group && e.service) || e.source || e.tool || 'Инструмент'
      const m = calls.get(e.agent) ?? new Map()
      m.set(label, [...(m.get(label) ?? []), e])
      calls.set(e.agent, m)
    }
    function leaves(a: typeof root, side: number, x: number, start: number, split: boolean) {
      let i = 0
      for (const [label, rows] of calls.get(a.agent) || []) {
        const result = rows.map((r) => done.get(r.callId || ''))
        const pending = result.findIndex((e) => !e)
        const last = pending >= 0 ? rows[pending] : result.at(-1)!
        const status = last.status === 'running' && doneSession ? 'unknown' : last.status
        const picked = rows.some(
          (r) => selected && (r.id === selected.id || (r.callId && r.callId === selected.callId)),
        )
        const sub =
          status === 'running'
            ? 'Выполняется'
            : status === 'error'
              ? 'Ошибка'
              : status === 'unknown'
                ? 'Нет статуса'
                : last.sourceKind === 'file'
                  ? 'Файл'
                  : last.sourceKind === 'repo'
                    ? 'Репозиторий'
                    : last.sourceKind === 'database'
                      ? 'База данных'
                      : last.sourceKind === 'check'
                        ? 'Проверка'
                        : last.sourceKind === 'kb'
                          ? 'База знаний'
                          : last.sourceKind === 'mcp'
                            ? 'MCP'
                            : 'Вызовы · ' + rows.length
        const id = 'leaf:' + a.agent + ':' + label
        const dir = split ? (i % 2 ? 1 : -1) : side
        const y = start + (split ? Math.floor(i / 2) : i) * 110
        const shade = role(a.agent).color
        add(id, x * dir, y, {
          type: 'leaf',
          side: dir,
          label,
          sub,
          item: picked ? selected : last,
          status,
          color: shade,
          chosen: picked,
        })
        edge('agent:' + a.agent, id, dir, status, shade, picked)
        i++
      }
    }
    const mainCalls = calls.get(root.agent)?.size ?? 0
    if (!list.length) {
      leaves(root, 1, 313, -(Math.ceil(mainCalls / 2) - 1) * 55, true)
    } else {
      let top = 0
      for (const side of [-1, 1]) {
        const subset = list.filter((_, i) => i % 2 === (side === -1 ? 0 : 1))
        const heights = subset.map((a) => Math.max(1, calls.get(a.agent)?.size || 0) * 110 + 30)
        let y = -heights.reduce((n, h) => n + h, 0) / 2
        top = Math.min(top, y)
        subset.forEach((a, i) => {
          const center = y + heights[i] / 2
          addAgent(a, side, center)
          if (a.parent && agents.some((x) => x.agent === a.parent)) {
            const shade = role(a.agent).color
            edge('agent:' + a.parent, 'agent:' + a.agent, side, a.status, shade, selected?.agent === a.agent)
          }
          leaves(a, side, 492, y + 70, false)
          y += heights[i]
        })
      }
      if (mainCalls) leaves(root, 1, 238, top - Math.ceil(mainCalls / 2) * 110, true)
    }
    return { nodes, edges }
  }, [events, state, selected, services, active, group])
  return (
    <section className={'map panel' + (expanded ? ' expanded' : '')}>
      <div className="section-title">
        <Workflow />
        <h2>Карта расследования</h2>
        <div className="spacer" />
        <div className="switch">
          <button
            className={!services ? 'on' : ''}
            onClick={() => {
              setServices(false)
              setProof('')
            }}
          >
            Вызовы
          </button>
          <button
            className={services ? 'on' : ''}
            onClick={() => {
              setServices(true)
              setOpen(false)
            }}
          >
            Сервисы
          </button>
        </div>
        <button
          className={'icon-btn' + (active || group ? ' accent' : '')}
          aria-label="Настройки карты"
          disabled={services}
          onClick={() => setOpen(!open)}
        >
          <SlidersHorizontal />
        </button>
        <button
          className="icon-btn"
          aria-label={expanded ? 'Свернуть карту' : 'Развернуть карту'}
          onClick={() => setExpanded(!expanded)}
        >
          {expanded ? <Minimize2 /> : <Maximize2 />}
        </button>
      </div>
      {open && (
        <div className="map-menu popup">
          {[
            [active, 'Только активные вызовы', setActive],
            [group, 'Группировать по сервисам', setGroup],
          ].map(([flag, title, toggle]) => (
            <button
              key={String(title)}
              onClick={() => {
                if (typeof toggle === 'function') toggle(!flag)
              }}
            >
              <span>{String(title)}</span>
              {flag && <Check size={15} />}
            </button>
          ))}
        </div>
      )}
      <div className="flow">
        <ReactFlowProvider>
          <ReactFlow
            nodes={nodes}
            edges={edges}
            nodeTypes={nodeTypes}
            fitView
            fitViewOptions={{ padding: 0.075, maxZoom: 1.35 }}
            minZoom={0.08}
            maxZoom={2.5}
            nodesDraggable={false}
            nodesConnectable={false}
            elementsSelectable={false}
            onNodeClick={(_, n) => {
              if (n.data.item) props.select(n.data.item)
              else if (n.data.proof) setProof(n.data.proof)
            }}
            onEdgeClick={(_, e) => {
              if (services)
                setProof(state?.links?.find((l) => l.from === e.source && l.to === e.target)?.proof || '')
              else {
                const a = nodes.find((n) => n.id === e.target)?.data.item
                if (a) props.select(a)
              }
            }}
            proOptions={{ hideAttribution: true }}
          >
            <Background color="#303944" gap={22} size={1.1} />
            <Zoom layout={String(nodes.length) + expanded + services} />
          </ReactFlow>
        </ReactFlowProvider>
        {!nodes.length && (
          <div className="map-empty">
            <Network size={30} />
            {services ? 'Нет подтверждённых зависимостей сервисов' : 'Ожидание наблюдаемых событий'}
          </div>
        )}
        {proof && (
          <button className="proof" onClick={() => setProof('')}>
            {proof}
            <X size={14} />
          </button>
        )}
        <div className="legend">
          <span>
            <i className="running" />В работе
          </span>
          <span>
            <i className="success" />
            Завершено
          </span>
          <span>
            <i className="error" />
            Ошибка
          </span>
        </div>
      </div>
    </section>
  )
}
