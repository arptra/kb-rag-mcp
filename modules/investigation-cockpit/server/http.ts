import { createServer, type IncomingMessage, type ServerResponse } from 'node:http'
import { readFile } from 'node:fs/promises'
import { Store, MAX_UPLOAD } from './catalog.ts'

export function createCockpit(store: Store, port: number) {
  const hosts = new Set(['localhost:' + port, '127.0.0.1:' + port])
  const server = createServer(async (req: IncomingMessage, res: ServerResponse) => {
    const path = req.url || ''
    res.setHeader('Cache-Control', 'no-store')
    res.setHeader(
      'Content-Security-Policy',
      "default-src 'none'; script-src 'self'; connect-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    )
    res.setHeader('X-Content-Type-Options', 'nosniff')
    res.setHeader('Referrer-Policy', 'no-referrer')
    const json = (data: unknown, code = 200) => {
      res.writeHead(code, { 'Content-Type': 'application/json; charset=utf-8' })
      res.end(JSON.stringify(data))
    }
    if (
      !hosts.has(req.headers.host || '') ||
      (req.headers.origin && req.headers.origin !== 'http://' + req.headers.host) ||
      req.headers['sec-fetch-site'] === 'cross-site'
    )
      return json({}, 403)
    try {
      if (req.method === 'POST' && path === '/api/import') {
        if (!req.headers.origin || req.headers['x-cockpit'] !== 'replay') return json({}, 403)
        const chunks: Buffer[] = []
        let length = 0
        for await (const chunk of req) {
          length += chunk.length
          if (length > MAX_UPLOAD) return json({}, 413)
          chunks.push(chunk)
        }
        return json({ id: store.import(Buffer.concat(chunks)) })
      }
      if (req.method !== 'GET') return json({}, 405)
      if (path === '/api/catalog') return json(store.catalog())
      if (path.startsWith('/api/sessions/')) {
        const s = store.sessions.get(path.slice('/api/sessions/'.length))
        return s ? json(s) : json({}, 404)
      }
      if (path === '/api/stream') {
        res.writeHead(200, { 'Content-Type': 'text/event-stream', Connection: 'keep-alive' })
        const notify = () => {
          if (!res.writableNeedDrain) res.write('data: refresh\n\n')
        }
        store.on('change', notify)
        notify()
        const keep = setInterval(() => res.write(': ping\n\n'), 15000)
        res.on('close', () => {
          clearInterval(keep)
          store.off('change', notify)
        })
        return
      }
      const file = path === '/' ? '/index.html' : path
      if (!/^\/(?:index\.html|assets\/[a-zA-Z0-9_-]+\.(js|css|woff2))$/.test(file)) return json({}, 404)
      const content = await readFile('dist' + file)
      const mime = file.endsWith('.js')
        ? 'text/javascript'
        : file.endsWith('.css')
          ? 'text/css'
          : file.endsWith('.woff2')
            ? 'font/woff2'
            : 'text/html'
      res.writeHead(200, { 'Content-Type': mime })
      res.end(content)
    } catch {
      if (!res.headersSent) json({}, 400)
      else res.end()
    }
  })
  return server
}
