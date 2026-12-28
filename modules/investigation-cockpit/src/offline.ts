import { Gigacode, sessionKey } from '../server/gigacode'
import type { Session } from '../shared/types'
declare global {
  interface Window {
    probeSession?: Session
    showOpenFilePicker?: (opts: { multiple: boolean }) => Promise<FileSystemFileHandle[]>
  }
}
export const local = location.protocol === 'file:'
export const memory = new Map<string, Session>()
if (local && window.probeSession) memory.set('probe', window.probeSession)
export const changed = () => window.dispatchEvent(new Event('local-refresh'))
export async function loadFile(file: File, handle?: FileSystemFileHandle) {
  if (file.size > 32 * 1024 * 1024) throw Error('size')
  const key = 'local-' + crypto.randomUUID().slice(0, 8)
  let last = '',
    buffer = '',
    offset = 0,
    errors = 0
  let decoder = new TextDecoder()
  const batch = new Map<string, Gigacode>()
  function accept(row: Record<string, unknown>, fresh: boolean) {
    if (!row || typeof row !== 'object' || Array.isArray(row)) {
      errors++
      return
    }
    last = row.session_id || row.sessionId ? sessionKey(row) : last || sessionKey(row)
    if (!batch.has(last)) {
      const id = batch.size ? key + '-' + batch.size : key
      batch.set(
        last,
        new Gigacode(
          id,
          !!handle,
          (handle ? 'Поток' : 'Запись') + ' GigaCode · ' + (memory.size + batch.size + 1),
        ),
      )
    }
    batch.get(last)!.accept(row, fresh ? Date.now() : undefined)
  }
  async function ingest(f: File, fresh: boolean) {
    if (f.size < offset) {
      batch.forEach((cli) => memory.delete(cli.session.id))
      batch.clear()
      last = ''
      offset = 0
      buffer = ''
      errors = 0
      decoder = new TextDecoder()
    }
    if (f.size - offset > 32 * 1024 * 1024) throw Error('size')
    buffer += decoder.decode(await f.slice(offset).arrayBuffer(), { stream: !!handle })
    offset = f.size
    if (!handle && buffer.trimStart().startsWith('[')) {
      for (const row of JSON.parse(buffer)) accept(row, false)
    } else {
      const lines = buffer.split('\n')
      buffer = handle ? lines.pop()! : ''
      if (buffer.length > 4 * 1024 * 1024) throw Error('size')
      for (const line of lines)
        if (line.trim()) {
          try {
            accept(JSON.parse(line), fresh)
          } catch {
            errors++
          }
        }
    }
    if (!handle && ![...batch.values()].some((cli) => cli.session.events.length)) throw Error()
    for (const { session } of batch.values())
      memory.set(session.id, { ...session, events: [...session.events], issues: errors })
    if (handle && !batch.size)
      memory.set(key, {
        id: key,
        origin: 'gigacode',
        title: 'Поток GigaCode',
        events: [],
        live: true,
        issues: errors,
      })
    changed()
  }
  await ingest(file, false)
  if (handle) {
    const update = async () => {
      try {
        const f = await handle.getFile()
        if (f.size !== offset) await ingest(f, true)
        setTimeout(update, 650)
      } catch {
        for (const [id, s] of memory)
          if (id.startsWith(key)) memory.set(id, { ...s, waiting: true, live: false, issues: s.issues + 1 })
        changed()
      }
    }
    setTimeout(update, 650)
  }
  return key
}
