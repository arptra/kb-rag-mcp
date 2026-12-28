import { lstat } from 'node:fs/promises'
import { lstatSync } from 'node:fs'
import { EventEmitter } from 'node:events'
import { resolve, join } from 'node:path'
import { parseTrajectory, parseMetrics } from './opsharness.ts'
import { Gigacode, sessionKey } from './gigacode.ts'
import { Tail, JsonLines } from './tail.ts'
import { importInvestigator } from './investigator.ts'
import type { Session, Listing } from '../shared/types.ts'
import type { Harness } from '../shared/harness.ts'
export type Catalog = { list: Listing[]; metrics: Harness[] }
import { readLocal as read, readProbe, MAX_UPLOAD } from './local.ts'
import { parseServiceMap } from './serviceMap.ts'
export { MAX_UPLOAD }
export class Store extends EventEmitter {
  sessions = new Map<string, Session>()
  metrics: Harness[] = []
  private polls: Array<() => Promise<void>> = []
  private tails: Tail[] = []
  private serial = 0
  private timer?: ReturnType<typeof setInterval>
  private busy = false
  catalog(): Catalog {
    const list = [...this.sessions.values()].map(({ id, title, origin, live }) => ({
      id,
      title,
      origin,
      live,
    }))
    return { list, metrics: this.metrics }
  }
  changed() {
    this.emit('change')
  }
  probe() {
    const s = readProbe()
    if (s) this.sessions.set(s.id, s)
  }
  import(body: Buffer) {
    if (body.length > MAX_UPLOAD) throw Error()
    let json
    try {
      json = JSON.parse(body.toString())
    } catch {
      /* JSONL below */
    }
    if (json && !Array.isArray(json) && !json.type) {
      if (json.schema_version === 2 && Array.isArray(json.dependencies) && Array.isArray(json.services)) {
        const links = parseServiceMap(json)
        const id = 'map' + ++this.serial
        this.sessions.set(id, {
          id,
          title: 'Карта сервисов · ' + this.serial,
          origin: 'services',
          live: false,
          events: [],
          issues: 0,
          state: { links, hypotheses: [], unknowns: [], facts: ['Подтверждённые связи · ' + links.length] },
        })
        this.changed()
        return id
      }
      if (json.trajectory_id && Array.isArray(json.events)) {
        const s = parseTrajectory(json)
        s.id = 'o' + ++this.serial
        this.sessions.set(s.id, s)
        this.changed()
        return s.id
      }
      this.metrics.push(parseMetrics(json))
      this.changed()
      return 'metrics'
    }
    if (Array.isArray(json) && json[0]?.kind && json[0]?.action) {
      this.metrics.push(parseMetrics(json))
      this.changed()
      return 'metrics'
    }
    const batch = new Map<string, Gigacode>()
    let last = '',
      issues = 0,
      overflow = false
    const accept = (r: Record<string, unknown>) => {
      const name = r.sessionId || r.session_id ? sessionKey(r) : last || sessionKey(r)
      last = name
      if (!batch.has(name)) {
        if (batch.size >= 100) {
          overflow = true
          return
        }
        const n = ++this.serial
        batch.set(name, new Gigacode('r' + n, false, 'Запись GigaCode · ' + n))
      }
      batch.get(name)!.accept(r)
    }
    if (Array.isArray(json)) json.forEach(accept)
    else {
      const lines = new JsonLines(accept, () => issues++)
      lines.push(body)
      lines.finish()
    }
    const sessions = [...batch.values()].map((v) => v.session).filter((s) => s.events.length)
    if (overflow || !sessions.length) throw Error()
    sessions.forEach((s) => {
      s.issues += issues
      this.sessions.set(s.id, s)
    })
    this.changed()
    return sessions[0].id
  }
  watch(path: string) {
    const n = ++this.serial,
      prefix = 'w' + n
    let inputs = new Map<string, Gigacode>(),
      key = '',
      updated = true,
      first = true,
      issues = 0
    const reset = () => {
      for (const cli of inputs.values()) this.sessions.delete(cli.session.id)
      inputs = new Map()
      key = ''
      updated = true
      first = true
      issues = 0
      this.sessions.set(prefix, {
        id: prefix,
        title: 'Поток GigaCode · ' + n,
        origin: 'gigacode',
        events: [],
        issues,
        waiting: true,
        live: true,
      })
    }
    reset()
    const tail = new Tail(
      resolve(path),
      (r) => {
        key = r.session_id || r.sessionId ? sessionKey(r) : key || sessionKey(r)
        if (!inputs.has(key)) {
          const id = inputs.size ? prefix + '-' + key : prefix
          const cli = new Gigacode(
            id,
            true,
            'Поток GigaCode · ' + n + (inputs.size ? ' / ' + (inputs.size + 1) : ''),
          )
          inputs.set(key, cli)
          this.sessions.set(id, cli.session)
          updated = true
        }
        const cli = inputs.get(key)!,
          size = cli.session.events.length
        cli.accept(r, first ? undefined : Date.now())
        if (cli.session.events.length !== size) updated = true
      },
      () => {
        issues++
        updated = true
      },
      reset,
    )
    this.tails.push(tail)
    this.polls.push(async () => {
      const waiting = (await tail.poll()) === 'waiting'
      first = false
      for (const s of inputs.size
        ? [...inputs.values()].map((c) => c.session)
        : [this.sessions.get(prefix)!]) {
        if (s.waiting !== waiting) updated = true
        s.waiting = waiting
        s.issues = issues
      }
      if (updated) {
        updated = false
        this.changed()
      }
    })
  }
  investigator(path: string) {
    const n = ++this.serial,
      id = 'i' + n
    const db = lstatSync(path).isDirectory() ? join(path, 'state.sqlite') : path
    const live = db.endsWith('.sqlite')
    let mark = ''
    const update = async () => {
      const signature = [db, db + '-wal']
        .map((file) => {
          try {
            const s = lstatSync(file)
            return [s.ino, s.mtimeMs, s.size].join('/')
          } catch {
            return '-'
          }
        })
        .join('|')
      if (signature === mark) return
      try {
        const imported = importInvestigator(resolve(path))
        this.sessions.set(id, {
          ...imported,
          id,
          title: 'Дело Investigator · ' + n,
          live,
          issues: 0,
          origin: 'investigator',
        })
        mark = signature
      } catch {
        if (!this.sessions.has(id)) throw Error('Не удалось прочитать состояние Investigator')
        const s = this.sessions.get(id)!
        if (s.waiting) return
        s.waiting = true
        s.issues++
      }
      this.changed()
    }
    if (live) this.polls.push(update)
    return update()
  }
  async tick() {
    if (this.busy) return
    this.busy = true
    try {
      await Promise.all(this.polls.map((p) => p()))
    } finally {
      this.busy = false
    }
  }
  async setup(args: string[]) {
    for (let i = 0; i < args.length; i += 2) {
      if (!args[i + 1]) throw Error()
      switch (args[i]) {
        case '--watch':
          this.watch(args[i + 1])
          break
        case '--replay':
        case '--ops':
        case '--services':
          this.import(read(args[i + 1]))
          break
        case '--investigator':
          await this.investigator(args[i + 1])
          break
        default:
          throw Error()
      }
    }
    let probeMark = ''
    this.polls.push(async () => {
      const mark = await lstat('.local/probe.jsonl')
        .then((s) => s.ino + '-' + s.mtimeMs)
        .catch(() => '')
      if (!mark || (mark === probeMark && !this.sessions.get('probe')?.live)) return
      const before = this.sessions.get('probe')
      this.probe()
      if (mark !== probeMark || this.sessions.get('probe')?.live !== before?.live) this.changed()
      probeMark = mark
    })
    await this.tick()
    this.timer = setInterval(
      () => void this.tick().catch(() => console.error('Ошибка чтения источника')),
      450,
    )
    this.timer.unref()
  }
  async close() {
    clearInterval(this.timer)
    this.removeAllListeners()
    await Promise.all(this.tails.map((t) => t.close()))
  }
}
