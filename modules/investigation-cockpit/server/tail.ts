import { constants } from 'node:fs'
import { lstat, open, realpath, type FileHandle } from 'node:fs/promises'
import { basename, dirname, join, resolve } from 'node:path'

type RecordHandler = (record: Record<string, unknown>) => void
type Signal = () => void
type PollState = 'waiting' | 'ok'
const MAX_LINE = 4 * 1024 * 1024
const BLOCK = 64 * 1024
const ANCHOR = 256

/** Frame bytes before decoding so a split UTF-8 character is never replaced. */
export class JsonLines {
  private readonly onRecord: RecordHandler
  private readonly onError: Signal
  private readonly decoder = new TextDecoder('utf-8', { fatal: true })
  private pending = Buffer.alloc(0)
  private length = 0
  private dropping = false

  constructor(onRecord: RecordHandler, onError: Signal) {
    this.onRecord = onRecord
    this.onError = onError
  }

  push(chunk: Buffer): void {
    let start = 0
    while (start < chunk.length) {
      const newline = chunk.indexOf(10, start)
      const end = newline === -1 ? chunk.length : newline
      const size = this.length + end - start
      if (!this.dropping && size > MAX_LINE) {
        this.length = 0
        this.dropping = true
        this.onError()
      }
      if (!this.dropping) {
        if (newline !== -1 && !this.length) {
          this.parse(chunk.subarray(start, end))
        } else {
          if (size > this.pending.length) {
            const growth = Math.max(size, 1024, this.pending.length * 2)
            const next = Buffer.allocUnsafe(Math.min(growth, MAX_LINE))
            this.pending.copy(next, 0, 0, this.length)
            this.pending = next
          }
          chunk.copy(this.pending, this.length, start, end)
          this.length = size
          if (newline !== -1) this.parse(this.pending.subarray(0, size))
        }
      }
      if (newline === -1) return
      this.dropping = false
      this.length = 0
      start = newline + 1
    }
  }

  /** Only finite, closed inputs may treat EOF as a line terminator. */
  finish(): void {
    if (this.length && !this.dropping) this.parse(this.pending.subarray(0, this.length))
    this.pending = Buffer.alloc(0)
    this.length = 0
    this.dropping = false
  }

  private parse(bytes: Buffer): void {
    try {
      const line = this.decoder.decode(bytes).trim()
      if (!line) return
      const value: unknown = JSON.parse(line)
      if (value && typeof value === 'object' && !Array.isArray(value)) {
        this.onRecord(value as Record<string, unknown>)
        return
      }
    } catch {
      // Parser errors may contain client data. Only send a countable signal.
    }
    this.onError()
  }
}

// On macOS these system paths are aliases of directories under /private.
function localPath(path: string): string {
  const absolute = resolve(path)
  return process.platform === 'darwin' && /^\/(tmp|var|etc)\//.test(absolute)
    ? '/private' + absolute
    : absolute
}

async function regularFile(path: string): Promise<FileHandle> {
  const directory = await realpath(dirname(path))
  if (directory !== dirname(path)) throw new Error('Unsafe directory')
  const full = join(directory, basename(path))
  const before = await lstat(full, { bigint: true })
  if (!before.isFile()) throw new Error('Not a regular file')
  const file = await open(full, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK)
  try {
    const after = await file.stat({ bigint: true })
    if (!after.isFile() || before.dev !== after.dev || before.ino !== after.ino) {
      throw new Error('Source changed')
    }
    return file
  } catch (error) {
    await file.close()
    throw error
  }
}

/**
 * Follows a single operator-selected source. Position is a byte offset, including
 * the unfinished line. Reopening on each poll also handles atomic renames.
 */
export class Tail {
  private readonly path: string
  private readonly onRecord: RecordHandler
  private readonly onError: Signal
  private readonly onReset: Signal
  private lines: JsonLines
  private identity?: string
  private position = 0
  private prefix = Buffer.alloc(0)
  private suffix = Buffer.alloc(0)
  private closed = false
  private failed = false
  private queue: Promise<PollState> = Promise.resolve('waiting')

  constructor(path: string, onRecord: RecordHandler, onError: Signal, onReset: Signal) {
    this.path = localPath(path)
    this.onRecord = onRecord
    this.onError = onError
    this.onReset = onReset
    this.lines = new JsonLines(onRecord, onError)
  }

  async poll(): Promise<PollState> {
    this.queue = this.queue.then(() => this.read())
    return this.queue
  }

  async close(): Promise<void> {
    this.closed = true
    await this.queue
    this.clear()
  }

  private clear(): void {
    this.lines = new JsonLines(this.onRecord, this.onError)
    this.position = 0
    this.prefix = Buffer.alloc(0)
    this.suffix = Buffer.alloc(0)
  }

  // Detect truncation followed by a rewrite that already passed the cursor.
  private async matches(file: FileHandle): Promise<boolean> {
    if (!this.position) return true
    const sample = Buffer.allocUnsafe(ANCHOR)
    const check = async (bytes: Buffer, offset: number) => {
      const { bytesRead } = await file.read(sample, 0, bytes.length, offset)
      return bytesRead === bytes.length && sample.subarray(0, bytesRead).equals(bytes)
    }
    return (
      (await check(this.prefix, 0)) &&
      (this.position <= ANCHOR || (await check(this.suffix, this.position - this.suffix.length)))
    )
  }

  private async read(): Promise<PollState> {
    if (this.closed) return 'waiting'
    try {
      const file = await regularFile(this.path)
      try {
        const info = await file.stat({ bigint: true })
        const identity = String(info.dev) + ':' + String(info.ino)
        const size = Number(info.size)
        if (
          this.identity !== undefined &&
          (identity !== this.identity || size < this.position || !(await this.matches(file)))
        ) {
          this.clear()
          this.onReset()
        }
        this.identity = identity
        if (this.position < size) {
          const block = Buffer.allocUnsafe(BLOCK)
          while (!this.closed && this.position < size) {
            const count = Math.min(BLOCK, size - this.position)
            const { bytesRead } = await file.read(block, 0, count, this.position)
            if (!bytesRead || this.closed) break
            const bytes = block.subarray(0, bytesRead)
            if (this.position < ANCHOR) {
              this.prefix = Buffer.concat([this.prefix, bytes.subarray(0, ANCHOR - this.position)])
            }
            this.suffix =
              bytesRead >= ANCHOR
                ? Buffer.from(bytes.subarray(-ANCHOR))
                : Buffer.concat([this.suffix, bytes]).subarray(-ANCHOR)
            this.position += bytesRead
            this.lines.push(bytes)
          }
        }
      } finally {
        await file.close()
      }
      this.failed = false
      return 'ok'
    } catch (error) {
      if ((error as NodeJS.ErrnoException)?.code !== 'ENOENT' && !this.failed) {
        this.failed = true
        this.onError()
      }
      return 'waiting'
    }
  }
}
