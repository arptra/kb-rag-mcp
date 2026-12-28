import assert from 'node:assert/strict'
import { appendFile, mkdtemp, rename, rm, symlink, truncate, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { test, type TestContext } from 'node:test'
import { JsonLines, Tail } from '../server/tail.ts'

function collector() {
  const rows: Record<string, unknown>[] = []
  const errors: unknown[][] = []
  const resetAt: number[] = []
  return {
    rows,
    errors,
    resetAt,
    record: (row: Record<string, unknown>) => rows.push(row),
    error: (...args: unknown[]) => errors.push(args),
    reset: () => resetAt.push(rows.length),
  }
}

test('byte-split UTF-8, BOM, CRLF and empty lines, preserving repeated records', () => {
  const c = collector()
  const parser = new JsonLines(c.record, c.error)
  const bytes = Buffer.from('\uFEFF{"id":"проверка 🔎"}\r\n   \n\r\n{"x":1}\n{"x":1}\n{"id":3}')
  for (const byte of bytes) parser.push(Buffer.from([byte]))
  assert.deepEqual(c.rows, [{ id: 'проверка 🔎' }, { x: 1 }, { x: 1 }])
  parser.finish()
  parser.finish()
  assert.equal(c.rows.length, 4)
  assert.deepEqual(c.rows.at(-1), { id: 3 })
  assert.deepEqual(c.errors, [])
})

test('malformed UTF-8, invalid JSON and wrong types give only empty signals and recover', () => {
  const c = collector()
  const parser = new JsonLines(c.record, c.error)
  parser.push(Buffer.from('[1]\nnull\ntrue\n"private string"\n{"secret":}\n{"id":"'))
  parser.push(Buffer.from([0xc0, 0xaf]))
  parser.push(Buffer.from('"}\n{"id":42}\n{"partial":'))
  assert.equal(c.errors.length, 6)
  parser.finish()
  assert.deepEqual(c.rows, [{ id: 42 }])
  assert.deepEqual(
    c.errors,
    Array.from({ length: 7 }, () => []),
  )
})

test('oversized lines are skipped once, even across multiple blocks', () => {
  const c = collector()
  const parser = new JsonLines(c.record, c.error)
  parser.push(Buffer.from('{"long":"'))
  for (let i = 0; i < 80; ++i) parser.push(Buffer.alloc(65536, 0x61))
  parser.push(Buffer.from('"}\n{"short":true}\n'))
  parser.push(Buffer.alloc(4 * 1024 * 1024 + 1, 0x20))
  parser.finish()
  assert.deepEqual(c.rows, [{ short: true }])
  assert.deepEqual(c.errors, [[], []])
})

async function fixture(t: TestContext) {
  const dir = await mkdtemp(join(tmpdir(), 'cockpit-tail-'))
  const path = join(dir, 'events.jsonl')
  const c = collector()
  const tail = new Tail(path, c.record, c.error, c.reset)
  t.after(async () => {
    await tail.close()
    await rm(dir, { recursive: true, force: true })
  })
  return { ...c, path, dir, tail }
}

test('tail waits for creation, follows complete lines, serializes polls, and reopens from history', async (t) => {
  const c = await fixture(t)
  assert.equal(await c.tail.poll(), 'waiting')
  const bytes = Buffer.from('{"id":1}\n{"id":"я"}')
  await writeFile(c.path, bytes.subarray(0, -3))
  assert.equal(await c.tail.poll(), 'ok')
  await appendFile(c.path, bytes.subarray(-3))
  await c.tail.poll()
  assert.deepEqual(c.rows, [{ id: 1 }])
  await appendFile(c.path, '\n{bad}\n{"id":3}\n{"id":4}')
  await Promise.all([c.tail.poll(), c.tail.poll(), c.tail.poll()])
  await c.tail.close()
  await appendFile(c.path, '\n')
  assert.equal(await c.tail.poll(), 'waiting')
  assert.deepEqual(c.rows, [{ id: 1 }, { id: 'я' }, { id: 3 }])
  assert.deepEqual(c.errors, [[]])
  assert.deepEqual(c.resetAt, [])
  const next = collector()
  const reopened = new Tail(c.path, next.record, next.error, next.reset)
  await reopened.poll()
  await reopened.close()
  assert.deepEqual(next.rows, [...c.rows, { id: 4 }])
})

test('truncation, replacement and longer in-place rewrites discard stale fragments', async (t) => {
  const c = await fixture(t)
  await writeFile(c.path, '{"id":1}\n{"old":')
  await c.tail.poll()
  await truncate(c.path, 0)
  await c.tail.poll()
  await appendFile(c.path, '{"id":2}\n')
  await c.tail.poll()
  await writeFile(c.path, '{"id":333}\n{"partial":')
  await c.tail.poll()
  await rename(c.path, c.path + '.previous')
  assert.equal(await c.tail.poll(), 'waiting')
  await writeFile(c.path, '{"id":4}\n')
  await c.tail.poll()
  assert.deepEqual(c.rows, [{ id: 1 }, { id: 2 }, { id: 333 }, { id: 4 }])
  assert.deepEqual(c.resetAt, [1, 2, 3])
  assert.deepEqual(c.errors, [])
})

test('large reads cross block boundaries and the trailing anchor detects a changed end', async (t) => {
  const c = await fixture(t)
  const first = JSON.stringify({ id: 'x'.repeat(100000) }) + '\n'
  await writeFile(c.path, first + '{"id":1}\n')
  await c.tail.poll()
  await appendFile(c.path, '{"id":2}\n')
  await c.tail.poll()
  await writeFile(c.path, first + '{"id":7}\n{"id":8}\n')
  await c.tail.poll()
  assert.equal(c.rows.length, 6)
  assert.deepEqual(c.rows.slice(-2), [{ id: 7 }, { id: 8 }])
  assert.deepEqual(c.resetAt, [3])
  assert.deepEqual(c.errors, [])
})

test('reject directories, devices and links without emitting any path or content', async (t) => {
  const c = await fixture(t)
  const original = join(c.dir, 'source')
  await writeFile(original, '{"id":42}\n')
  await symlink(original, c.path)
  await symlink(c.dir, join(c.dir, 'redirect'))
  const paths = [c.dir, c.path, join(c.dir, 'redirect', 'source'), '/dev/null']
  for (const path of paths) {
    const tail = new Tail(path, c.record, c.error, c.reset)
    assert.equal(await tail.poll(), 'waiting')
    assert.equal(await tail.poll(), 'waiting')
    await tail.close()
  }
  assert.deepEqual(c.rows, [])
  assert.deepEqual(c.errors, [[], [], [], []])
})
