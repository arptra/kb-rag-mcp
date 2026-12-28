import { readProbe } from './local.ts'
import { readFileSync, writeFileSync } from 'node:fs'
const html = readFileSync('dist/index.html', 'utf8')
const asset = (file: string) => readFileSync('dist' + file, 'utf8')
const script = html.match(/<script[^>]+src="([^"]+)"[^>]*><\/script>/)!
const css = html.match(/<link rel="stylesheet"[^>]+href="([^"]+)"[^>]*>/)!
const policy = `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; connect-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; font-src data:; form-action 'none'; base-uri 'none'">`
const captured = readProbe()
const probe = captured ? { ...captured, live: false } : null
const ready = html
  .replace('<head>', '<head>' + policy)
  .replace(css[0], () => '<style>' + asset(css[1]) + '</style>')
  .replace(script[0], '')
  .replace(
    '</body>',
    () =>
      '<script>window.probeSession=' +
      JSON.stringify(probe).replace(/</g, '\\u003c') +
      '</script><script type="module">' +
      asset(script[1]).replace(/<\/script/gi, '<\\/script') +
      '</script></body>',
  )
writeFileSync('dist/Cockpit.html', ready)
