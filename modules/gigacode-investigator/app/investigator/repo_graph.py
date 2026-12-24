"""A disk-backed, resumable work list over definitions, callers and integration keys.

A shared name is a *possible* connection. Never infer a production execution path from it.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from contextlib import closing

from . import code_walk, repo_plsql, repo_review, routing
from .code_search import terms
from .common import dump

_SCHEMA = """
CREATE TABLE IF NOT EXISTS candidates(
 task TEXT, file_id INTEGER, depth INTEGER, reason TEXT, focus TEXT, line INTEGER,
 state TEXT DEFAULT 'pending', summary TEXT DEFAULT '', PRIMARY KEY(task,file_id));
CREATE INDEX IF NOT EXISTS scan_state ON candidates(task,state,file_id);
CREATE TABLE IF NOT EXISTS frontier(
 task TEXT, name TEXT, depth INTEGER, via INTEGER, done INTEGER DEFAULT 0, PRIMARY KEY(task,name));
CREATE TABLE IF NOT EXISTS graph_pass(task TEXT PRIMARY KEY, phase TEXT);
CREATE TABLE IF NOT EXISTS ranks(
 task TEXT, file_id INTEGER, score REAL, line INTEGER, reason TEXT, PRIMARY KEY(task,file_id));
CREATE INDEX IF NOT EXISTS best_scan ON ranks(task,score DESC,file_id);
CREATE TABLE IF NOT EXISTS observations(
 task TEXT, file_id INTEGER, part INTEGER, line INTEGER, last INTEGER, verdict TEXT,
 quote TEXT, explanation TEXT, probe TEXT, receipt TEXT, PRIMARY KEY(task,file_id,part));
CREATE TABLE IF NOT EXISTS inspected(task TEXT, file_id INTEGER, PRIMARY KEY(task,file_id));
CREATE INDEX IF NOT EXISTS scan_depth ON candidates(task,depth,file_id);
CREATE INDEX IF NOT EXISTS frontier_queue ON frontier(task,done,depth,name);
CREATE TABLE IF NOT EXISTS scan_bookmarks(
 task TEXT, stage TEXT, position INTEGER, token TEXT, PRIMARY KEY(task,stage));
CREATE TABLE IF NOT EXISTS guard_owner(
 task TEXT, guard TEXT, file_id INTEGER, line INTEGER, PRIMARY KEY(task,guard));
CREATE INDEX IF NOT EXISTS guard_file ON guard_owner(task,file_id,line);
"""

# Avoid joining every service via Object methods. No file leaves the static audit.
_SKIP = code_walk._SKIP | {
    "equals",
    "hashCode",
    "toString",
    "values",
    "getClass",
    "logger",
    "Object",
    "String",
    "Exception",
    "List",
    "Optional",
    "System",
    "Long",
    "Integer",
    "Boolean",
    "BigDecimal",
    "Logger",
    "Collection",
    "RuntimeException",
}

_BATCH = 256


def connect(db, until=None):
    timeout = 20 if until is None else min(20, max(0, until - time.monotonic()))
    con = sqlite3.connect(db, timeout=timeout)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA temp_store=FILE")
    if until is not None:
        con.set_progress_handler(lambda: int(time.monotonic() >= until), 1000)
    return con


def _check(until):
    if until is not None and time.monotonic() >= until:
        raise TimeoutError


def _run(db, until, action, *args):
    """SQL and Python share one budget. An interrupted transaction is retried on resume."""
    try:
        _check(until)
        with closing(connect(db, until)) as c:
            c.executescript(_SCHEMA)
            return action(c, until, *args) is not False
    except TimeoutError:
        return False
    except sqlite3.OperationalError as exc:
        if (
            until is not None
            and time.monotonic() >= until
            and str(exc) in ("interrupted", "database is locked", "database table is locked")
        ):
            return False
        raise


def _mark(c, task, stage, position, token=""):
    c.execute(
        "INSERT OR REPLACE INTO scan_bookmarks VALUES(?,?,?,?)", (task, stage, position, token)
    )


def _position(c, task, stage):
    return c.execute(
        "SELECT position,token FROM scan_bookmarks WHERE task=? AND stage=?", (task, stage)
    ).fetchone() or (0, "")


def _phase(c, task, phase):
    c.execute("INSERT OR REPLACE INTO graph_pass VALUES(?,?)", (task, phase))


def _seeds(c, until, task, focus, entries, paths, topics):
    names = set()
    for key in entries:
        if routing.code_path(key.partition(":")[0]):
            continue
        pl_key = repo_plsql.key(key)
        if (
            "." in pl_key
            and c.execute("SELECT 1 FROM pl_symbols WHERE target=? LIMIT 1", (pl_key,)).fetchone()
        ):
            # A qualified PL call must not seed unrelated packages with a namesake.
            names.add(pl_key)
        else:
            names.update(key.split(".")[-2:])
            with c:
                c.execute(
                    """INSERT OR IGNORE INTO frontier(task,name,depth,via)
                    SELECT ?,target,0,0 FROM pl_symbols WHERE short=?""",
                    (task, pl_key),
                )
    with c:
        c.executemany(
            "INSERT OR IGNORE INTO frontier(task,name,depth,via) VALUES(?,?,0,0)",
            ((task, k) for k in sorted(names)),
        )
    position, token = _position(c, task, "seeds")
    while paths or (not names and topics):
        _check(until)
        with c:
            if paths:
                rows = c.execute(
                    "SELECT id,path FROM files WHERE state='indexed' AND id>? ORDER BY id LIMIT ?",
                    (position, _BATCH),
                ).fetchall()
                for position, path in rows:
                    match = next(((p, n) for p, n in paths if ("/" + path).endswith("/" + p)), None)
                    if match:
                        c.execute(
                            """INSERT OR IGNORE INTO candidates
                            (task,file_id,depth,reason,focus,line)
                            VALUES(?,?,0,'Запрошен файл',?,?)""",
                            (task, position, focus, match[1] or 1),
                        )
            else:
                # Topic searches without a symbol work across the entire vocabulary.
                rows = c.execute(
                    "SELECT DISTINCT name FROM symbols WHERE name>? ORDER BY name LIMIT ?",
                    (token, _BATCH),
                ).fetchall()
                for (token,) in rows:
                    if terms(token) & topics:
                        c.execute(
                            "INSERT OR IGNORE INTO frontier(task,name,depth,via) VALUES(?,?,0,0)",
                            (task, token),
                        )
            _mark(c, task, "seeds", position, token)
        if len(rows) < _BATCH:
            break
    with c:
        _phase(c, task, "walk:0")


_ORDER = {"method": 0, "type": 1, "extends": 2, "call": 3}


def _earlier(reason, line, old_reason, old_line):
    # Preserve the preferred definition across pages, tie-breaking on the original symbol.
    def key(value, number):
        kind, _, name = value.partition(" ")
        return _ORDER.get(kind, 4), number, name.partition(" ← ")[0]

    return key(reason, line) < key(old_reason, old_line)


def _walk(c, until, task, focus, depth):
    # A single common name can have hundreds of thousands of occurrences. The rowid
    # after the last match and the new candidates are committed in the same transaction.
    after, partial = _position(c, task, "walk")
    budget = _BATCH
    names = c.execute(
        """SELECT f.name,v.path FROM frontier f LEFT JOIN files v ON v.id=f.via
        WHERE f.task=? AND f.done=0 AND f.depth=? ORDER BY f.name LIMIT ?""",
        (task, depth, budget),
    ).fetchall()
    for name, path in names:
        _check(until)
        start = after if name == partial else 0
        rows = c.execute(
            """SELECT s.rowid,s.file_id,s.kind,s.line FROM symbols s
               WHERE s.name=? AND s.rowid>? AND NOT EXISTS(
                   SELECT 1 FROM pl_symbols p WHERE p.symbol_id=s.rowid AND p.target=?)
               UNION ALL
               SELECT p.symbol_id,s.file_id,s.kind,s.line FROM pl_symbols p
               CROSS JOIN symbols s ON s.rowid=p.symbol_id
               WHERE p.target=? AND p.symbol_id>? ORDER BY 1 LIMIT ?""",
            (name, start, name, name, start, budget),
        ).fetchall()
        via = " ← " + path if path else ""
        c.executemany(
            """INSERT INTO candidates(task,file_id,depth,reason,focus,line)
            VALUES(?,?,?,?,?,?) ON CONFLICT(task,file_id) DO UPDATE SET
            reason=excluded.reason,line=excluded.line
            WHERE candidates.depth=excluded.depth AND candidates.reason!='Запрошен файл'
            AND earlier(excluded.reason,excluded.line,candidates.reason,candidates.line)""",
            (
                (task, r["file_id"], depth, r["kind"] + " " + name + via, focus, r["line"])
                for r in rows
            ),
        )
        budget -= len(rows)
        if not budget:
            _mark(c, task, "walk", rows[-1]["rowid"], name)
            return
        c.execute("UPDATE frontier SET done=1 WHERE task=? AND name=?", (task, name))
    if len(names) < _BATCH:
        _phase(c, task, f"enqueue:{depth}")


def _enqueue(c, task, depth):
    after, _ = _position(c, task, "enqueue")
    rows = c.execute(
        """SELECT file_id FROM candidates WHERE task=? AND depth=? AND file_id>?
                      ORDER BY file_id LIMIT ?""",
        (task, depth, after, _BATCH),
    ).fetchall()
    if rows:
        last = rows[-1][0]
        c.execute(
            """INSERT OR IGNORE INTO frontier(task,name,depth,via)
             SELECT ?,coalesce(p.target,s.name),?,x.file_id FROM candidates x
             CROSS JOIN symbols s ON s.file_id=x.file_id
             LEFT JOIN pl_symbols p ON p.symbol_id=s.rowid
             WHERE x.task=? AND x.depth=? AND x.file_id>? AND x.file_id<=?
             AND length(s.name)>1 AND s.name NOT IN (SELECT name FROM ignored)
             ORDER BY x.file_id""",
            (task, depth + 1, task, depth, after, last),
        )
        _mark(c, task, "enqueue", last)
    if len(rows) == _BATCH:
        return False
    _mark(c, task, "enqueue", 0)
    next_depth = c.execute(
        "SELECT min(depth) FROM frontier WHERE task=? AND done=0", (task,)
    ).fetchone()[0]
    _phase(c, task, "fill" if next_depth is None else f"walk:{next_depth}")
    return True


def _fill(c, task, focus):
    # A disconnected handler can be registered by a feature flag, XML or reflection.
    after, _ = _position(c, task, "fill")
    rows = c.execute(
        "SELECT id FROM files WHERE state='indexed' AND id>? ORDER BY id LIMIT ?", (after, _BATCH)
    ).fetchall()
    if rows:
        c.executemany(
            """INSERT OR IGNORE INTO candidates(task,file_id,depth,reason,focus,line)
                         VALUES(?,?,-1,'Вне найденных связей',?,1)""",
            ((task, row[0], focus) for row in rows),
        )
        _mark(c, task, "fill", rows[-1][0])
    if len(rows) < _BATCH:
        _phase(c, task, "complete")


def _expand(c, until, task, focus, entries, paths, topics, progress, plsql_only):
    if plsql_only:
        # The permanent Git inventory remains complete. Only these files may enter
        # this question's worklist, static review and model windows.
        c.executescript("""
            CREATE TEMP VIEW files AS SELECT f.* FROM main.files f
                JOIN main.pl_files p ON p.file_id=f.id;
            CREATE TEMP VIEW symbols AS SELECT s.rowid AS rowid,s.* FROM main.symbols s
                JOIN main.pl_symbols p ON p.symbol_id=s.rowid;
        """)
        with c:
            _mark(c, task, "plsql_only", 1)

    c.create_function("earlier", 4, _earlier)
    c.execute("CREATE TEMP TABLE ignored(name TEXT PRIMARY KEY)")
    with c:
        c.executemany("INSERT OR IGNORE INTO ignored VALUES (?)", ((v,) for v in _SKIP))
    while True:
        _check(until)
        phase = c.execute("SELECT phase FROM graph_pass WHERE task=?", (task,)).fetchone()
        if not phase:
            _seeds(c, until, task, focus, entries, paths, topics)
            continue
        stage, _, num = phase[0].partition(":")
        if stage == "complete":
            return
        if stage == "walk" and not num:  # An older scan committed one whole depth at a time.
            depth = (
                c.execute(
                    "SELECT min(depth) FROM frontier WHERE task=? AND done=0", (task,)
                ).fetchone()[0]
                or 0
            )
        else:
            depth = int(num or 0)
        finished = False
        with c:
            if stage == "walk":
                _walk(c, until, task, focus, depth)
            elif stage == "enqueue":
                finished = _enqueue(c, task, depth)
            elif stage == "fill":
                _fill(c, task, focus)
            else:
                raise ValueError("Неизвестный этап обхода графа")
        if finished and progress:
            progress(
                dict(
                    depth=depth,
                    related=c.execute(
                        "SELECT count(*) FROM candidates WHERE task=?", (task,)
                    ).fetchone()[0],
                )
            )


def expand(db, task, focus, entries, paths, topics, until, progress=None, *, plsql_only=False):
    """Breadth-first, with an auditable predecessor and checkpoints inside a layer."""
    return _run(db, until, _expand, task, focus, entries, paths, topics, progress, plsql_only)


def _guards(summary):
    for text in summary.get("signals", []):
        if not isinstance(text, str):
            continue
        match = re.search(r"(?i)^(?:L|строка\s*)?(\d+)\b(.*)", text)
        if match and re.search(r"(?:>=|<=|!=|==|>|<|услови|if\s*\()", match[2], re.I):
            fragment = match[2].rsplit("·", 1)[-1].strip()
            if not fragment or fragment in {"значения скрыты", "настройки скрыты"}:
                continue
            for guard, _ in repo_review._conditions(fragment):
                # Distinguish > from >= and keep all numeric constants left by the safe review.
                yield int(match[1]), re.sub(r"\s+", "", guard).casefold()


def _score(c, task, row, summary):
    unusual = c.execute(
        "SELECT min(line) FROM guard_owner WHERE task=? AND file_id=?", (task, row["file_id"])
    ).fetchone()[0]
    score = float(summary.get("score", 0))
    depth = row["depth"]
    bonus = 0 if depth < 0 else 40 / (1 + depth)
    reason = row["reason"]
    line = summary.get("line", 0) or row["line"]
    if unusual:
        line = unusual
        reason = "Редкое условие · " + reason
        bonus += 55
    if row["reason"] == "Запрошен файл":
        bonus += 150
        line = row["line"]
    c.execute(
        "INSERT OR REPLACE INTO ranks VALUES(?,?,?,?,?)",
        (task, row["file_id"], score + bonus, max(1, line), reason),
    )


def _rank(c, until, task):
    # The index and static summaries are immutable for this task once review finishes.
    if c.execute(
        "SELECT 1 FROM candidates WHERE task=? AND state='pending' LIMIT 1", (task,)
    ).fetchone():
        return False
    for stage in ("guards", "rank"):
        position, _ = _position(c, task, stage)
        while position >= 0:
            _check(until)
            with c:
                rows = c.execute(
                    """SELECT * FROM candidates WHERE task=? AND state='reviewed'
                    AND file_id>? ORDER BY file_id LIMIT ?""",
                    (task, position, _BATCH),
                ).fetchall()
                for row in rows:
                    _check(until)
                    ident = row["file_id"]
                    summary = json.loads(row["summary"] or "{}")
                    if stage == "guards":
                        # -1 is sticky once a guard belongs to more than one file.
                        c.executemany(
                            """INSERT INTO guard_owner VALUES(?,?,?,?)
                           ON CONFLICT(task,guard) DO UPDATE SET
                           file_id=CASE WHEN guard_owner.file_id=excluded.file_id
                                     THEN excluded.file_id ELSE -1 END,
                           line=min(guard_owner.line,excluded.line)""",
                            ((task, guard, ident, n) for n, guard in _guards(summary)),
                        )
                    else:
                        _score(c, task, row, summary)
                position = rows[-1]["file_id"] if len(rows) == _BATCH else -1
                _mark(c, task, stage, position)


def rank(db, task, until):
    """Promote outlying conditions among similar implementations, without dropping the rest."""
    return _run(db, until, _rank, task)


def statistics(db, task):
    with closing(connect(db)) as c:
        stats = dict(
            c.execute(
                """SELECT count(*) AS total,count(DISTINCT module) AS modules,
                count(CASE WHEN depth>=0 THEN 1 END) AS related, max(depth) AS depth,
                count(CASE WHEN c.state='reviewed' THEN 1 END) AS reviewed,
                count(CASE WHEN c.state='pending' THEN 1 END) AS remaining,
                count(CASE WHEN c.state='failed' THEN 1 END) AS review_failed,
                coalesce(sum(CASE WHEN c.state='reviewed' THEN f.lines ELSE 0 END),0)
                  AS scanned_lines
                FROM candidates c JOIN files f ON f.id=c.file_id WHERE task=?""",
                (task,),
            ).fetchone()
        )
        stats["llm_files"] = c.execute(
            "SELECT count(*) FROM inspected WHERE task=?", (task,)
        ).fetchone()[0]
        stats["llm_parts"] = c.execute(
            "SELECT count(*) FROM observations WHERE task=?", (task,)
        ).fetchone()[0]
        stats["llm_candidates"] = c.execute(
            "SELECT count(*) FROM observations WHERE task=? AND verdict='candidate'", (task,)
        ).fetchone()[0]
        return stats


def top(db, task, limit=10):
    with closing(connect(db)) as c:
        return [
            dict(x)
            for x in c.execute(
                """SELECT f.path,f.module,r.line,r.reason,r.score FROM ranks r
           JOIN files f ON f.id=r.file_id WHERE task=? ORDER BY r.score DESC,r.file_id LIMIT ?""",
                (task, limit),
            )
        ]


def _array(stream, rows, until):
    stream.write(b"[")
    for i, row in enumerate(rows):
        if i % 128 == 0:
            _check(until)
        if i:
            stream.write(b",")
        stream.write(dump(dict(row)).encode())
    stream.write(b"]")


def _entry(c, stream, task, sha, row, until):
    entry = dict(row, sha=sha)
    ident = entry.pop("id")
    entry["summary"] = json.loads(entry["summary"] or "{}")
    # Serialize symbols as a stream. One generated source file may contain most of the index.
    stream.write(dump(entry)[:-1].encode())
    if entry["state"] == "indexed":
        stream.write(b',"symbols":')
        _array(
            stream,
            c.execute(
                "SELECT name,kind,line,owner,scope FROM symbols WHERE file_id=? ORDER BY line",
                (ident,),
            ),
            until,
        )
        stream.write(b',"reviews":')
        _array(
            stream,
            c.execute(
                """SELECT part,line,last,verdict,quote,explanation,probe,receipt
                                   FROM observations WHERE task=? AND file_id=? ORDER BY part""",
                (task, ident),
            ),
            until,
        )
    stream.write(b"}\n")


def _export(c, until, task, out, sha):
    _check(until)
    # Static data are frozen before export. The optional reader only appends rows.
    signature = [
        sha,
        *c.execute(
            """SELECT (SELECT count(*) FROM files),
        (SELECT count(*) FROM ranks WHERE task=?),(SELECT count(*) FROM observations WHERE task=?),
        (SELECT count(*) FROM inspected WHERE task=?)""",
            (task, task, task),
        ).fetchone(),
    ]
    stage = "export:" + str(out)
    position, token = _position(c, task, stage)
    offset = 0
    if token:
        previous, size, stamp = json.loads(token)
        if previous != signature:
            position = 0
        elif position == -1:
            if (
                out.is_file()
                and not out.is_symlink()
                and (out.stat().st_size, out.stat().st_mtime_ns) == (size, stamp)
            ):
                return
            position = 0
        else:
            offset = size
    tmp = out.with_name("." + out.name + ".part")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        # Discard writes beyond the last committed complete row on a hard interruption.
        if os.fstat(fd).st_size < offset:
            offset = position = 0
        stream.truncate(offset)
        stream.seek(offset)
        while True:
            _check(until)
            rows = c.execute(
                """SELECT f.*,x.depth,x.reason AS via,x.state AS review,x.summary,
                r.line AS priority_line,r.score, i.file_id IS NOT NULL AS model_read
                FROM files f LEFT JOIN candidates x ON x.task=? AND x.file_id=f.id
                LEFT JOIN ranks r ON r.task=x.task AND r.file_id=x.file_id
                LEFT JOIN inspected i ON i.task=x.task AND i.file_id=x.file_id
                WHERE f.id>? ORDER BY f.id LIMIT ?""",
                (task, position, _BATCH),
            ).fetchall()
            if not rows:
                break
            start = stream.tell()
            for row in rows:
                _check(until)
                _entry(c, stream, task, sha, row, until)
                position = row["id"]
                if stream.tell() - start >= 2_000_000:
                    break
            stream.flush()
            os.fsync(fd)
            with c:
                _mark(c, task, stage, position, dump([signature, stream.tell(), 0]))
    _check(until)
    tmp.replace(out)
    stat = out.stat()
    with c:
        _mark(c, task, stage, -1, dump([signature, stat.st_size, stat.st_mtime_ns]))


def export(db, task, out, sha, until=None):
    """Atomically publish a complete ledger or return False with the old ledger intact."""
    return _run(db, until, _export, task, out, sha)
