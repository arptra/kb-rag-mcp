"""Case-local, resumable symbol index over immutable Git objects, never the worktree."""

from __future__ import annotations

import fcntl
import os
import re
import sqlite3
import stat
import subprocess
import threading
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path, PurePosixPath
from time import monotonic, sleep

from . import repo_plsql
from .attachments import _PRIVATE, _SECRET
from .routing import CODE
from .sources import MAX_FILE, SKIP

_VERSION = "4"
_OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
_EXT = CODE | {".xml", ".kts", ".properties", ".yml", ".yaml", ".json", ".gradle"}
_PRIVATE_FIELD = re.compile(
    r"(?i)://[^/\s:@]{1,128}:[^/\s@]+@|"
    r"<(?:password|credential|secret|token|private[-_]?key|api[-_]?key)\b|"
    r"\b(?:aws_access_key_id|aws_secret_access_key|access[-_]?key|client[-_]?secret)\b\s*[:=]"
)
# Keep the working set independent of the number of files and symbols.
_BATCH = 128
_INVENTORY_BATCH = 512
_MAX_LINE = 65536
_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files(
    id INTEGER PRIMARY KEY, path TEXT UNIQUE, oid TEXT, module TEXT,
    state TEXT, reason TEXT, lines INTEGER
);
CREATE INDEX IF NOT EXISTS files_state ON files(state, id);
CREATE TABLE IF NOT EXISTS symbols(
    file_id INTEGER, name TEXT, kind TEXT, line INTEGER, owner TEXT, scope TEXT
);
CREATE INDEX IF NOT EXISTS symbols_name ON symbols(name);
CREATE INDEX IF NOT EXISTS symbols_scope ON symbols(file_id, scope);
CREATE INDEX IF NOT EXISTS symbols_callees ON symbols(scope) WHERE kind='call';
CREATE TABLE IF NOT EXISTS pl_files(file_id INTEGER PRIMARY KEY, stem TEXT);
CREATE INDEX IF NOT EXISTS pl_file_name ON pl_files(stem);
CREATE TABLE IF NOT EXISTS pl_symbols(
    symbol_id INTEGER PRIMARY KEY, short TEXT, target TEXT, caller TEXT, scope TEXT
);
CREATE INDEX IF NOT EXISTS pl_short ON pl_symbols(short);
CREATE INDEX IF NOT EXISTS pl_target ON pl_symbols(target);
CREATE INDEX IF NOT EXISTS pl_caller ON pl_symbols(caller);
CREATE INDEX IF NOT EXISTS pl_scope ON pl_symbols(scope);
CREATE TABLE IF NOT EXISTS pl_sites(file_id INTEGER, decl INTEGER, symbol TEXT,
    line INTEGER, kind TEXT, target TEXT);
CREATE INDEX IF NOT EXISTS pl_decl ON pl_sites(file_id,decl,line);
CREATE INDEX IF NOT EXISTS pl_alias ON pl_sites(symbol) WHERE kind='alias';
CREATE INDEX IF NOT EXISTS pl_call ON pl_sites(target) WHERE kind='call';
"""


def _check(until):
    left = until - monotonic()
    if left <= 0:
        raise TimeoutError("Время индексации исходников истекло")
    return left


def _validated(value):
    if not isinstance(value, str) or not _OID.fullmatch(value):
        raise ValueError("Нужен полный Git SHA")
    return value


def _root(root):
    root = Path(root)
    if root.is_symlink() or not root.is_dir() or (root / ".git").is_symlink():
        raise ValueError("Нужен локальный каталог Git без символических ссылок")
    return root.resolve(strict=True)


@contextmanager
def _git(root, until, *args, batch=False):
    """One bounded child per stream. No checkout, replacement refs, filters or lazy fetches."""
    _check(until)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        LC_ALL="C",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CEILING_DIRECTORIES=str(root.parent),
        GIT_NO_LAZY_FETCH="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_ALLOW_PROTOCOL="",
    )
    with subprocess.Popen(
        [
            "git",
            "--no-replace-objects",
            "-c",
            "core.hooksPath=" + os.devnull,
            "-c",
            "core.fsmonitor=false",
            *args,
        ],
        cwd=root,
        env=env,
        stdin=subprocess.PIPE if batch else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:
        # A blocked read (e.g. slow pack on a network volume) must also obey the deadline.
        timer = threading.Timer(max(0, until - monotonic()), proc.kill)
        timer.daemon = True
        timer.start()
        try:
            yield proc
            if not batch:
                try:
                    code = proc.wait(timeout=_check(until))
                except subprocess.TimeoutExpired:
                    raise TimeoutError("Истекло время чтения Git") from None
                if code:
                    _check(until)
                    raise ValueError("Git не подтвердил ревизию или не вернул полное дерево")
        finally:
            timer.cancel()
            if proc.poll() is None:
                proc.kill()


def _verify(root, sha, until):
    with _git(root, until, "rev-parse", "--verify", "--end-of-options", sha + "^{commit}") as git:
        resolved = git.stdout.readline(80).strip()
        _check(until)
        if resolved != sha.encode():
            raise ValueError("Git не подтвердил SHA коммита")


def _tree(root, sha, until):
    """Read a NUL-delimited inventory stream. --long gives sizes without loading giant blobs."""
    with _git(root, until, "ls-tree", "-rz", "--long", "--full-tree", sha) as git:
        rest = b""
        while chunk := git.stdout.read1(65536):
            _check(until)
            *records, rest = (rest + chunk).split(b"\0")
            yield from records
            if len(rest) > 65536:
                raise ValueError("Превышена длина записи Git")
        _check(until)
        if rest:
            raise ValueError("Неполная запись дерева Git")


def _batch(root, oids, until):
    """One request at a time, keeping the request and response in sync even on misses."""
    with _git(root, until, "cat-file", "--batch", batch=True) as git:
        for oid in oids:
            _check(until)
            key = _validated(oid).encode("ascii")
            git.stdin.write(key + b"\n")
            git.stdin.flush()
            header = git.stdout.readline(128).split()
            _check(until)
            if header == [key, b"missing"]:
                yield oid, None, "missing_blob"
                continue
            if len(header) != 3 or header[0] != key or not header[2].isdigit():
                raise ValueError("Неожиданный ответ git cat-file")
            size = int(header[2])
            reason = "not_blob" if header[1] != b"blob" else "too_large" if size > MAX_FILE else ""
            data = None
            if reason:
                # Public blobs() can also be called with an ID outside the selected files.
                while size:
                    _check(until)
                    part = git.stdout.read(min(65536, size))
                    if not part:
                        _check(until)
                        raise ValueError("Неполный объект Git")
                    size -= len(part)
            else:
                data = git.stdout.read(size)
            if git.stdout.read(1) != b"\n" or (data is not None and len(data) != size):
                _check(until)
                raise ValueError("Неполный объект Git")
            yield oid, data, reason


_SOURCE = re.compile(
    r"(?m)^\s*(?:(?:export|public|internal|abstract|final|async|static|private|protected)\s+)*"
    r"(?:def|class|function|interface|trait|object|record|fun|struct|fn|func)\s+\w+"
)
_HARD_SECRET = re.compile(r"(?i)-----BEGIN|(?:basic|bearer)\s+[a-z0-9._+/=-]{12,}|(?:^|/)\.ssh/")


def _text(data, *, source=True, legacy=False):
    if b"\0" in data:
        return None, "binary"
    if data.startswith(b"version https://git-lfs.github.com/spec/v1"):
        return None, "lfs_pointer"
    try:
        text = repo_plsql.decode(data) if legacy else data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None, "encoding"
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if _SECRET.search(text) or _PRIVATE_FIELD.search(text):
        # Typed token parameters, e.g. a pagination token, must not hide every other
        # method. Keep the line numbers but remove the complete affected lines.
        if (
            not source
            or _PRIVATE_FIELD.search(text)
            or _HARD_SECRET.search(text)
            or not _SOURCE.search(text)
        ):
            return None, "sensitive"
        parts = text.split("\n")
        for i, line in enumerate(parts):
            if not _SECRET.search(line):
                continue
            if line.rstrip().endswith((":", "=", "\\")) or any(q * 3 in line for q in ('"', "'")):
                return None, "sensitive"
            parts[i] = " "  # retain even an unterminated final line
        text = "\n".join(parts)
        if _SECRET.search(text):
            return None, "sensitive"
    if len(text) > _MAX_LINE and any(len(line) > _MAX_LINE for line in text.split("\n")):
        return None, "long_line"
    return text, ""


def blobs(root: Path, oids: Iterable[str], until: float) -> Iterator[tuple[str, bytes]]:
    """Stream eligible objects by full ID in caller order. Match these IDs to indexed files."""
    with closing(_batch(_root(root), oids, until)) as stream:
        for oid, data, reason in stream:
            if not reason:
                text, reason = _text(data, legacy=True)
                if not reason:
                    _check(until)
                    yield oid, text.encode("utf-8")


def _entry(ordinal, record):
    head, raw = record.split(b"\t", 1)
    mode, kind, oid, size = head.split()
    oid = _validated(oid.decode("ascii"))
    try:
        path = raw.decode("utf-8")
    except UnicodeDecodeError:
        # An impossible absolute path is a unique placeholder, never a candidate for reading.
        return ordinal, f"/invalid-utf8/{ordinal}", oid, "", "excluded", "path_encoding", 0
    parts = path.split("/")
    suffix = PurePosixPath(path).suffix.lower()
    if mode == b"120000":
        reason = "symlink"
    elif mode == b"160000":
        reason = "submodule"
    elif kind != b"blob" or mode not in (b"100644", b"100755"):
        reason = "mode"
    elif (
        len(path) > 4096
        or any(not p or p in {".", ".."} for p in parts)
        or re.search(r"[:\\\x00-\x1f\x7f]", path)
    ):
        reason = "unsafe_path"
        path = f"/unsafe-path/{ordinal}"
    elif _PRIVATE.search(path) or any(p.lower().startswith(".env") for p in parts):
        reason = "sensitive"
    elif any(p.startswith(".") for p in parts):
        reason = "hidden"
    elif any(p in SKIP for p in parts[:-1]):
        reason = "generated"
    elif suffix not in _EXT:
        reason = "unsupported"
    else:
        reason = ""
    if reason:
        return ordinal, path, oid, "", "excluded", reason, 0
    # A Maven or Gradle module may be nested several levels deep.
    module = "/".join(parts[: parts.index("src")]) if "src" in parts else "/".join(parts[:-1][:1])
    if not size.isdigit():
        reason = "missing_blob"
    elif int(size) > MAX_FILE:
        reason = "too_large"
    return ordinal, path, oid, module or ".", "failed" if reason else "pending", reason, 0


@contextmanager
def _database(path, root, until):
    """Serialize builders for this case only. Checkpoints are open to independent readers."""
    path = Path(path)
    if path.is_symlink() or path.resolve().is_relative_to(root):
        raise ValueError("Для индекса нужен отдельный файл дела вне Git")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR | os.O_NONBLOCK
    lock = os.open(str(path) + ".lock", flags, 0o600)
    try:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                sleep(min(_check(until), 0.05))
        fd = os.open(path, flags, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Недопустимый файл индекса")
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with closing(sqlite3.connect(path, timeout=min(2, _check(until)))) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA cache_size=-4096")
            db.executescript(_SCHEMA)
            yield db
    finally:
        os.close(lock)


def _init(db, sha):
    meta = dict(db.execute("SELECT key,value FROM meta"))
    reuse = meta.get("version") == _VERSION and meta.get("sha") == sha
    if not reuse:
        with db:
            db.execute("DELETE FROM symbols")
            db.execute("DELETE FROM files")
            db.execute("DELETE FROM meta")
            db.executemany(
                "INSERT INTO meta VALUES(?,?)",
                (("version", _VERSION), ("sha", sha), ("inventory_complete", "0")),
            )
    return reuse, reuse and meta.get("inventory_complete") == "1"


def _status(sha):
    return {
        "sha": sha,
        "tracked": 0,
        "indexed": 0,
        "excluded": 0,
        "failed": 0,
        "pending": 0,
        "lines": 0,
        "reasons": {},
        "failed_reasons": {},
        "reused": False,
        "inventory_complete": False,
        "complete": False,
        "phase": "inventory",
    }


def _record(stats, state, reason, lines, count=1):
    stats[state] += count
    stats["lines"] += lines
    if reason:
        reasons = stats["reasons"]
        reasons[reason] = reasons.get(reason, 0) + count
        if state == "failed":
            failures = stats["failed_reasons"]
            failures[reason] = failures.get(reason, 0) + count


def _notify(stats, progress):
    stats["complete"] = stats["inventory_complete"] and not stats["pending"]
    if stats["inventory_complete"]:
        stats["phase"] = "complete" if stats["complete"] else "symbols"
    if progress is not None:
        progress(
            dict(
                stats, reasons=dict(stats["reasons"]), failed_reasons=dict(stats["failed_reasons"])
            )
        )


def _inventory(root, db, stats, until, progress):
    rows = []
    previous = stats["tracked"]

    def flush():
        if rows:
            with db:
                db.executemany("INSERT INTO files VALUES(?,?,?,?,?,?,?)", rows)
            for *_, state, reason, lines in rows:
                _record(stats, state, reason, lines)
            stats["tracked"] += len(rows)
            rows.clear()

    with closing(_tree(root, stats["sha"], until)) as stream:
        try:
            count = 0
            for count, record in enumerate(stream, 1):
                if count <= previous:  # immutable SHA, identical order after restart
                    continue
                _check(until)
                rows.append(_entry(count, record))
                if len(rows) == _INVENTORY_BATCH:
                    flush()
                    _notify(stats, progress)
            if count < previous:
                raise ValueError("Часть дерева Git отсутствует")
        finally:
            flush()
    # Never set this marker until ls-tree exited successfully and every record was committed.
    with db:
        db.execute("UPDATE meta SET value='1' WHERE key='inventory_complete'")
    stats["inventory_complete"] = True
    _notify(stats, progress)


def _analyze(db, file_id, path, data, reason, until, extract):
    lines = 0
    if not reason:
        text, reason = _text(
            data, source=PurePosixPath(path).suffix.lower() in CODE, legacy=repo_plsql.allowed(path)
        )
    if not reason:
        lines = text.count("\n") + int(bool(text) and not text.endswith("\n"))

        def symbols():
            for i, (name, kind, line, owner, scope) in enumerate(extract(path, text)):
                if i % 64 == 0:
                    _check(until)
                yield file_id, name, kind, line, owner, scope

        db.execute("SAVEPOINT one_file")
        try:
            db.executemany("INSERT INTO symbols VALUES (?,?,?,?,?,?)", symbols())
            if repo_plsql.allowed(path):
                stem = PurePosixPath(path).stem.upper()
                db.execute("INSERT INTO pl_files VALUES(?,?)", (file_id, stem))

                def aliases():
                    records = db.execute(
                        "SELECT rowid,name,kind,owner,scope FROM symbols WHERE file_id=?",
                        (file_id,),
                    )
                    for i, (rowid, name, kind, owner, scope) in enumerate(records):
                        if i % 64 == 0:
                            _check(until)
                        yield (
                            rowid,
                            *repo_plsql.identifiers(name, kind, owner, scope),
                            scope.upper(),
                        )

                db.executemany("INSERT INTO pl_symbols VALUES (?,?,?,?,?)", aliases())

                def sites():
                    for i, (symbol, decl, fact) in enumerate(repo_plsql.sites(path, text)):
                        if i % 64 == 0:
                            _check(until)
                        # No source text, values or untrusted SQL persist in the index.
                        target = (
                            fact.get("target", "").upper()
                            if fact["kind"] in {"call", "alias"}
                            else ""
                        )
                        yield file_id, decl, symbol, fact["line"], fact["kind"], target

                db.executemany("INSERT INTO pl_sites VALUES (?,?,?,?,?,?)", sites())
            _check(until)
        except Exception as exc:
            db.execute("ROLLBACK TO one_file")
            if isinstance(exc, (TimeoutError, sqlite3.Error, MemoryError)):
                raise
            # Do not store parser diagnostics: an exception may contain the entire source line.
            reason, lines = "extract", 0
        finally:
            db.execute("RELEASE one_file")
    state = "indexed" if not reason else "excluded" if reason == "sensitive" else "failed"
    db.execute(
        "UPDATE files SET state=?,reason=?,lines=? WHERE id=?", (state, reason, lines, file_id)
    )
    return state, reason, lines


def _pending(db):
    while batch := db.execute(
        "SELECT id,path,oid FROM files WHERE state='pending' ORDER BY id LIMIT ?", (_BATCH,)
    ).fetchall():
        yield from batch


def _index(root, db, stats, until, progress):
    from itertools import tee

    from .repo_symbols import extract

    # tee holds at most one row: each request is paired immediately with its response.
    rows, requests = tee(_pending(db))
    stream = _batch(root, (oid for _, _, oid in requests), until)
    with closing(stream):
        try:
            last = monotonic()
            for i, ((file_id, path, oid), (key, data, reason)) in enumerate(
                zip(rows, stream, strict=True), 1
            ):
                if oid != key:
                    raise ValueError("Несовпадение объекта Git с инвентарём")
                _check(until)
                if not db.in_transaction:
                    db.execute("BEGIN IMMEDIATE")
                state, reason, lines = _analyze(db, file_id, path, data, reason, until, extract)
                stats["pending"] -= 1
                _record(stats, state, reason, lines)
                if i % _BATCH == 0 or monotonic() - last >= 1:
                    db.commit()
                    _notify(stats, progress)
                    last = monotonic()
        except TimeoutError:
            db.commit()
            raise
        db.commit()


def build(root: Path, sha: str, db: Path, until: float, *, progress=None) -> dict:
    """Inventory and index a verified commit within a monotonic deadline.

    'complete' describes traversal. Inspect 'failed' for relevant files without usable symbols.
    All counts describe committed rows; a partial inventory is never reported as exhaustive.
    """
    root = _root(root)
    stats = _status(_validated(sha))
    try:
        _verify(root, sha, until)
        with _database(db, root, until) as conn:
            stats["reused"], stats["inventory_complete"] = _init(conn, sha)
            for state, reason, count, lines in conn.execute(
                "SELECT state,reason,count(*),sum(lines) FROM files GROUP BY state,reason"
            ):
                stats["tracked"] += count
                _record(stats, state, reason, lines, count)
            if not stats["inventory_complete"]:
                _inventory(root, conn, stats, until, progress)
            if stats["pending"]:
                _check(until)
                _index(root, conn, stats, until, progress)
    except TimeoutError:
        # A callback may itself ask us to stop. Do not call it again after cancellation.
        progress = None
    _notify(stats, progress)
    return stats
