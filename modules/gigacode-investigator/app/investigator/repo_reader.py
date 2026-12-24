"""Optional model pass over a fixed Git snapshot, with a receipt per accepted segment."""

from __future__ import annotations

import asyncio
import io
import json
import re
import sqlite3
import time
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import NamedTuple

from . import code_request, repo_review
from .common import ID, clean, digest, dump

_PACKET = 24_000
_WINDOW = 20_000
_MAX_PARTS = 24
_SECRET = re.compile(
    r"(?i)-----BEGIN|(?:\d[ -]?){7}|(?:client|customer|operation|loan|payment)_?id\s*[:=]\s*[\w-]*\d"
)
_MASK = "[скрыто]"


class Segment(NamedTuple):
    ident: int
    part: int
    packet: dict
    raw: list[str]


def _safe(text, limit):
    if not isinstance(text, str):
        return ""
    value = clean(text).strip()
    return _MASK if repo_review._HIDDEN.search(value) or _SECRET.search(value) else value[:limit]


def _lines(path, data):
    """The model sees structure alone for settings. Do not transmit comments or strings."""
    text = data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    suffix = Path(path).suffix.lower()
    structural = (
        suffix in repo_review._CONFIG
        or path.endswith(".gradle.kts")
        or bool(
            re.search(
                r"-----BEGIN|private[_. -]?key|password|passwd|api[_-]?key|secret", text, re.I
            )
        )
    )
    if structural:
        for raw in io.StringIO(text):
            key = re.split(r"[:=]", raw, maxsplit=1)[0].lower()
            labels = [
                repo_review._RULES[k][0]
                for k, rx in repo_review._PATTERNS.items()
                if rx.search(key)
            ]
            line = ("структура · " + (", ".join(labels) or "параметр")) if raw.strip() else ""
            yield line, line, True
        return
    mask = (
        repo_review._SQL
        if suffix == ".sql"
        else repo_review._PY
        if suffix == ".py"
        else repo_review._CODE
    )
    shown = mask.sub(repo_review._mask, text)
    for raw, view in zip(io.StringIO(text), io.StringIO(shown), strict=True):
        yield raw.rstrip("\n"), _safe(view, len(view)), False


def _windows(ident, path, data, until=float("inf")):
    """Never discard the tail of a long line. Split only at deterministic offsets."""
    result = []
    lines = []
    original = []
    first = 1
    structural = False
    empty = 0
    size = 0
    shown_path = _safe(path, 1000)

    def close():
        nonlocal empty, size
        if not lines:
            return
        if any(line and line not in {"…", _MASK} for line in lines):
            part = len(result) + 1
            item = dict(
                key=f"F{ident}P{part}",
                path=shown_path,
                start=first,
                last=first + len(lines) - 1,
                lines=lines.copy(),
                structural=structural,
            )
            result.append(Segment(ident, part, item, original.copy()))
        else:
            empty += 1
        lines.clear()
        original.clear()
        size = 0

    for number, (raw, view, structural) in enumerate(_lines(path, data), 1):
        if number % 256 == 0 and time.monotonic() >= until:
            raise TimeoutError
        while True:
            # JSON escape sequences count towards the budget as well.
            length = len(dump(view)) + 2
            if size + length > _WINDOW:
                close()
            if not lines:
                first = number
            take = len(view) if length <= _WINDOW else _WINDOW // 2 - 8
            lines.append(view[:take])
            original.append(raw)
            size += len(dump(lines[-1])) + 2
            if take >= len(view):
                break
            view = view[take:]
            close()
    close()
    return result, empty if result else max(empty, 1), structural


def _packets(con, root, task, until):
    """Only metadata is stored for unverified windows. Raw text lives for one batch."""
    con.execute(
        """CREATE TEMP TABLE queue AS
        SELECT c.file_id,f.oid,f.path FROM candidates c JOIN files f ON f.id=c.file_id
        LEFT JOIN ranks r ON r.task=c.task AND r.file_id=c.file_id
        LEFT JOIN inspected i ON i.task=c.task AND i.file_id=c.file_id
        LEFT JOIN scan_files s ON s.task=c.task AND s.file_id=c.file_id
        WHERE c.task=? AND c.state='reviewed' AND i.file_id IS NULL AND coalesce(s.parts,-1)<>0
        ORDER BY r.score DESC,c.file_id""",
        (task,),
    )
    queue = con.execute("SELECT * FROM queue ORDER BY rowid")
    batch = []
    size = 0
    while page := queue.fetchmany(128):
        by_oid = {}
        for ident, oid, path in page:
            by_oid.setdefault(oid, []).append((ident, path))
        with closing(repo_review._stream(root, by_oid, until)) as stream:
            for oid, data in stream:
                for ident, path in by_oid.pop(oid):
                    if time.monotonic() >= until:
                        raise TimeoutError
                    windows, empty, structural = _windows(ident, path, data, until)
                    with con:
                        con.execute(
                            "INSERT OR REPLACE INTO scan_files VALUES(?,?,?,?,?)",
                            (task, ident, len(windows), empty, int(structural)),
                        )
                    seen = {
                        r[0]
                        for r in con.execute(
                            "SELECT part FROM observations WHERE task=? AND file_id=?",
                            (task, ident),
                        )
                    }
                    for window in windows:
                        if window.part in seen:
                            continue
                        length = len(dump(window.packet)) + 2
                        if batch and (size + length > _PACKET or len(batch) >= _MAX_PARTS):
                            yield batch
                            batch = []
                            size = 0
                        batch.append(window)
                        size += length
    if batch:
        yield batch


def _validated(result, windows):
    """A returned line must contain the same quote in this window and in the Git blob."""
    if not isinstance(result, dict) or result.get("code") != 0:
        return {}
    receipt = result.get("id")
    if not isinstance(receipt, str) or not ID.fullmatch(receipt):
        return {}
    try:
        body = json.loads(result["out"])
    except (ValueError, TypeError, KeyError, RecursionError):
        return {}
    if not isinstance(body, dict) or not isinstance(body.get("reviews"), list):
        return {}
    rows = [
        row for row in body["reviews"] if isinstance(row, dict) and isinstance(row.get("key"), str)
    ]
    freq = Counter(row["key"] for row in rows)
    accepted = {}
    for row in rows:
        key = row["key"]
        if key not in windows or freq[key] != 1:
            continue
        w = windows[key]
        p = w.packet
        line = row.get("line")
        verdict = row.get("verdict")
        if (
            type(line) is not int
            or not p["start"] <= line <= p["last"]
            or verdict not in ("candidate", "exclude", "uncertain")
        ):
            continue
        i = line - p["start"]
        quote = row.get("quote")
        why = _safe(row.get("why"), 480)
        check = _safe(row.get("check"), 360)
        if (
            not isinstance(quote, str)
            or not 1 <= len(quote) <= 600
            or not quote.strip()
            or quote not in p["lines"][i]
            or quote not in w.raw[i]
            or not why
            or (verdict == "candidate" and not check)
            or len(quote.strip()) < min(3, len(p["lines"][i].strip()))
        ):
            continue
        # A setting's masked category is not a literal quotation of repository code.
        if p["structural"]:
            verdict = "uncertain"
        accepted[key] = (w.ident, w.part, line, p["last"], verdict, quote, why, check, receipt)
    return accepted


def _save(con, task, accepted):
    with con:
        con.executemany(
            "INSERT OR IGNORE INTO observations VALUES(?,?,?,?,?,?,?,?,?,?)",
            ((task, *row) for row in accepted.values()),
        )
        con.executemany(
            """INSERT OR IGNORE INTO inspected
            SELECT task,file_id FROM scan_files s WHERE task=? AND file_id=? AND parts>0 AND
            parts=(SELECT count(*) FROM observations o WHERE o.task=s.task AND o.file_id=s.file_id)""",
            ((task, i) for i in {row[0] for row in accepted.values()}),
        )


async def _ask(co, q, name, task, focus, until, con, packet):
    missing = {w.packet["key"]: w for w in packet}
    changed = False
    for retry in range(2):
        left = until - time.monotonic()
        if left <= 0 or not missing or code_request.pending(getattr(co, "c", {})):
            break
        tag = "scan-" + digest(
            {"task": task, "pass": q.get("scan_pass", 0), "keys": list(missing), "retry": retry}
        )
        payload = dict(
            scan_packet=[w.packet for w in missing.values()], source=name, focus=_safe(focus, 1200)
        )
        try:
            res = await asyncio.wait_for(co.model(q["id"], "code", tag, payload), timeout=left)
        except (TimeoutError, OSError):
            continue
        accepted = _validated(res, missing)
        if accepted:
            _save(con, task, accepted)
            changed = True
            for key in accepted:
                del missing[key]
        elif isinstance(res, dict) and res.get("code") == 127:
            break
    return changed


def _stats(con, task):
    total = con.execute(
        "SELECT count(*) FROM candidates WHERE task=? AND state='reviewed'", (task,)
    ).fetchone()[0]
    inspected = con.execute("SELECT count(*) FROM inspected WHERE task=?", (task,)).fetchone()[0]
    empty, windows, structural = con.execute(
        """SELECT count(CASE WHEN parts=0 THEN 1 END),
        coalesce(sum(empty),0),coalesce(sum(structural),0) FROM scan_files WHERE task=?""",
        (task,),
    ).fetchone()
    counts = dict(
        con.execute(
            """SELECT verdict,count(*) FROM observations o JOIN inspected USING(task,file_id)
        WHERE task=? GROUP BY verdict""",
            (task,),
        )
    )
    highlights = [
        dict(row)
        for row in con.execute(
            """SELECT f.path,o.line,o.quote,o.explanation AS why,
        o.probe AS 'check',o.receipt FROM observations o JOIN inspected USING(task,file_id)
        JOIN files f ON f.id=o.file_id LEFT JOIN ranks r ON r.task=o.task AND r.file_id=o.file_id
        WHERE o.task=? AND o.verdict='candidate' ORDER BY r.score DESC,o.file_id,o.part LIMIT 10""",
            (task,),
        )
    ]
    return dict(
        inspected=inspected,
        pending=total - inspected - empty,
        empty=empty,
        empty_windows=windows,
        candidates=counts.get("candidate", 0),
        uncertain=counts.get("uncertain", 0),
        structural=structural,
        highlights=highlights,
    )


async def read(co, q, name: str, root: Path, db: Path, task: str, until: float, focus: str) -> dict:
    """Resume on verified segments. Stop after a failed wave rather than looping on a silent CLI."""
    with closing(sqlite3.connect(db, timeout=1)) as con:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute("PRAGMA temp_store=FILE")
        con.execute("""CREATE TABLE IF NOT EXISTS scan_files(task TEXT,file_id INTEGER,
             parts INTEGER,empty INTEGER,structural INTEGER,PRIMARY KEY(task,file_id))""")
        # Check the output contract once before filling the operator's worker pool.
        parallel = 1
        with closing(_packets(con, root, task, until)) as packets:
            while time.monotonic() < until and not code_request.pending(getattr(co, "c", {})):
                wave = []
                try:
                    for _ in range(parallel):
                        if packet := next(packets, None):
                            wave.append(packet)
                except TimeoutError:
                    break
                if not wave:
                    break
                outcomes = await asyncio.gather(
                    *(_ask(co, q, name, task, focus, until, con, p) for p in wave)
                )
                if not any(outcomes):
                    break
                parallel = max(1, getattr(co, "cfg", {}).get("workers", 1))
        return _stats(con, task)
