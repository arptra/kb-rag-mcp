import { randomUUID } from 'node:crypto'
import { spawn, spawnSync } from 'node:child_process'
import { mkdtempSync, writeFileSync, rmSync, mkdirSync, renameSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { Gigacode } from './gigacode.ts'
import { PROBE_TIMEOUT_MS } from './local.ts'
import { JsonLines } from './tail.ts'
import type { Action } from '../shared/types.ts'

/** Explicit opt-in smoke test. No HTTP route can invoke this command. */
async function run() {
  const cwd = mkdtempSync(join(tmpdir(), 'gigacode-check-'))
  const dest = resolve('.local/probe.jsonl')
  mkdirSync('.local', { recursive: true, mode: 0o700 })
  try {
    writeFileSync(join(cwd, 'sample.txt'), 'COCKPIT_SYNTHETIC_42\n', { mode: 0o600 })
    const v = spawnSync('gigacode', ['--version'], { cwd, encoding: 'utf8', timeout: 10000 })
    const version = v.stdout?.trim().match(/^\d+\.\d+\.\d+$/)?.[0] || '—'
    const cli = new Gigacode('probe', false, 'Проверка GigaCode ' + version)
    cli.session.origin = 'probe'
    cli.session.live = true
    let jsonEvents = 0
    const publish = () => {
      cli.session.jsonEvents = jsonEvents
      const temp = dest + '.' + randomUUID()
      writeFileSync(temp, JSON.stringify(cli.session) + '\n', { mode: 0o600, flag: 'wx' })
      renameSync(temp, dest)
    }
    const actions = cli.session.events
    const local = (kind: Action['kind'], title: string, status: Action['status'], detail?: string) => {
      actions.push({
        kind,
        title,
        status,
        agent: 'CLI',
        id: 'process-' + actions.length,
        at: Date.now(),
        clock: 'observed',
        detail,
      })
    }
    const lines = new JsonLines(
      (r) => {
        if (typeof r.type === 'string' && r.type) jsonEvents++
        cli.accept(r, Date.now())
      },
      () => cli.session.issues++,
    )
    const child = spawn(
      'gigacode',
      [
        '--safe-mode',
        '-o',
        'stream-json',
        '-p',
        'Read sample.txt in this directory using read_file. Return only its contents. Do nothing else.',
      ],
      { cwd, stdio: ['ignore', 'pipe', 'pipe'], timeout: PROBE_TIMEOUT_MS },
    )
    child.once('spawn', () => {
      local('start', 'Процесс GigaCode запущен', 'running', 'v' + version + ' · --safe-mode -o stream-json')
      publish()
    })
    let err = ''
    child.stderr.on('data', (b) => {
      if (err.length < 8192) err += b.toString()
    })
    child.stdout.on('data', (b) => {
      lines.push(b)
      publish()
    })
    child.once('error', () => local('error', 'Ошибка запуска CLI', 'error'))
    const exit = await new Promise<number | null>((res) => child.once('close', res))
    lines.finish()
    if (child.killed) local('error', 'Истекло время проверки CLI', 'error')
    if (err.includes('protected storage is unavailable'))
      local('error', 'Защищённое хранилище GigaCode недоступно', 'error')
    if (err.includes('Sec log unavailable'))
      local('notice', 'Журнал аудита недоступен', 'pending', 'Политика безопасности остаётся активной')
    if (err.includes('fetch failed'))
      local(
        'error',
        'Ошибка подключения',
        'error',
        err.includes('loadBackendModelSource') ? 'fetch failed · загрузка списка моделей' : 'fetch failed',
      )
    local(
      'end',
      'Процесс завершён',
      exit === 0 ? 'success' : 'error',
      exit === null ? 'Остановлен' : 'Код выхода ' + exit,
    )
    const native = actions.filter((a) => a.id.startsWith('g')).length
    cli.session.live = false
    publish()
    console.log(
      'GigaCode %s | exit=%s | JSON events=%d | projected actions=%d | process events=%d | parse errors=%d',
      version,
      exit,
      jsonEvents,
      native,
      actions.length - native,
      cli.session.issues,
    )
    if (exit !== 0 || !native) process.exitCode = 1
  } finally {
    rmSync(cwd, { recursive: true, force: true })
  }
}
run().catch(() => {
  console.error('Не удалось выполнить проверку CLI')
  process.exitCode = 1
})
