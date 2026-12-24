"""Static, line-attributed clues from Git blobs. Never execute or evaluate repository code."""

from __future__ import annotations

import hashlib
import io
import json
import re
import sqlite3
import subprocess
import time
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path, PurePosixPath

from . import repo_index, repo_plsql
from .code_search import terms

_VERSION = 2
_BATCH = 256
_KEEP = 8
_CONFIG = {".xml", ".json", ".gradle", ".properties", ".yaml", ".yml"}
# Numbering must survive multiline comments, text blocks and quoted literals.
_BLOCK = r"/\*.*?(?:\*/|\Z)|"
_TRIPLE = r'""".*?(?:"""|\Z)|'
_QUOTED = r""""(?:\\.|[^"\\])*(?:"|\Z)|'(?:\\.|[^'\\])*(?:'|\Z)"""
_CODE = re.compile(
    _BLOCK + _TRIPLE + r"//[^\n]*|\x60(?:\\.|[^\x60\\])*(?:\x60|\Z)|" + _QUOTED, re.S
)
_PY = re.compile(_TRIPLE + r"'''.*?(?:'''|\Z)|#[^\n]*|" + _QUOTED, re.S)
_SQL = re.compile(_BLOCK + r"--[^\n]*|\$\$.*?(?:\$\$|\Z)|" + _QUOTED, re.S)
_XML = re.compile(r"<!--.*?(?:-->|\Z)", re.S)

# We count matching lines, not independent findings. Combining related labels on the
# same line makes an amount comparison or a guarded status change easier to find.
_RULES = {
    "condition": (
        "условие",
        25,
        r"\b(?:if|elif|when|unless|switch|case|require|check|guard|where|having)\b|[!<>=]=|\b(?:compareto|isbefore|isafter|equals)\s*\(|\s[<>]\s",
    ),
    "duplicate": (
        "дубли",
        24,
        r"idempoten|dedup|duplicate|already(?:processed|handled|paid|sent)|existsby|putifabsent|on\s+conflict|\bunique\b",
    ),
    "retry": ("повтор", 19, r"retr(?:y|ies|ied)|redeliver|backoff|attempt|timeout"),
    "status": (
        "смена статуса",
        26,
        r"set(?:state|status)|transitionto|markas|(?:status|state)\s*=(?!=)|\b(?:approve|reject|decline|cancel|reverse|close)\s*\(",
    ),
    "error": (
        "отказ или ошибка",
        23,
        r"\b(?:throw|raise|catch|except|panic|reject|decline|fail)\b|exception\b|orelsethrow|onfailure|return\s+false\b",
    ),
    "transaction": (
        "транзакция",
        16,
        r"transactional|transactiontemplate|begintransaction|rollback|\b(?:commit|synchronized)\b|for\s+update|\block\s*\(|optimisticlock|pessimistic",
    ),
    "write": (
        "запись",
        18,
        r"\b(?:save(?:all|andflush)?|insert|persist|merge|update|delete|upsert|debit|charge|withdraw|transfer|flush)\s*\(|\b(?:update|delete\s+from|insert\s+into|merge\s+into)\s+\w",
    ),
    "event": (
        "событие",
        17,
        r"outbox|publishevent|sendmessage|\b(?:publish|emit|send|dispatch|enqueue|acknowledge)\s*\(|kafkatemplate",
    ),
    "entry": (
        "точка входа",
        12,
        r"@(?:\w*mapping|\w*listener|scheduled|restcontroller|endpoint|route|subscribe)\b|\b(?:consume|onmessage|onevent|handle)\s*\(",
    ),
    "money": (
        "сумма или срок",
        10,
        r"amount|balance|roundingmode|setscale|interest|principal|overdue|duedate|graceperiod|penalty|installment|repayment|creditlimit|paymentlimit",
    ),
    "declaration": (
        "объявление",
        2,
        r"\b(?:class|interface|record|func|function|def|fun|trait|struct|enum|object|method|procedure|package|trigger)\s+\w+|"
        r"\b(?:public|protected|private|internal)\s+(?:static\s+)?[\w<>.]+\s+\w+\(",
    ),
    "return": ("возврат", 3, r"\breturn\b"),
}
_PATTERNS = {key: re.compile(pattern, re.ASCII) for key, (_, _, pattern) in _RULES.items()}
_HIDDEN = re.compile(
    r"password|passwd|secret|api[_.-]?key|private[_. -]?key|credential|authorization|bearer|token|"
    r"jdbc:|://|(?<=\w)@\w|(?:[a-f0-9]-?){24}|(?:\d[ -]?){10}",
    re.I,
)
_ID = re.compile(
    r"(?:\bid|_id|(?-i:[a-z]Id|[a-z]ID)|uuid|guid|iban|phone|rrn|pan|card|account|client|customer|number|passport|mobile|email)\b"
    r"|(?:operation|payment|loan|person|account|client|customer|contract|agreement|card)_?(?:id|key|no|num)",
    re.I,
)
_LITERAL = re.compile(r"\b\d[\w.]*|[\w$]{50,}")
_SMALL = re.compile(r"\d{1,6}(?:\.\d{1,4})?[lLfFdD]?")
_CHANGE = re.compile(
    r"\b(?:\w+\.)?(?:debit|charge|withdraw|transfer|send|publish|publishevent|save)\s*\("
)
_STOP = {
    "this",
    "return",
    "public",
    "private",
    "class",
    "static",
    "void",
    "final",
    "case",
    "from",
    "where",
    "import",
    "service",
    "impl",
    "handler",
}


_CONDITION = re.compile(r"\b(?:if|elif|when|require|guard|check)\s*\(", re.I)


def _conditions(line, position=0):
    """Separate balanced guards on one line without rescanning nested parentheses."""
    start = 0
    while match := _CONDITION.search(line, start):
        depth = 1
        for i in range(match.end(), len(line)):
            if line[i] == "(":
                depth += 1
            elif line[i] == ")":
                depth -= 1
                if not depth:
                    start = i + 1
                    yield line[match.start() : start], 0
                    break
        else:
            if start:
                yield line[match.start() :], 0
            break
    if not start:
        yield line, position


def _fragment(line, position, numeric):
    if _HIDDEN.search(line):
        return "значения скрыты"
    start = max(0, position - 50)
    snippet = line[start : start + 160]
    if start:
        snippet = re.sub(r"^\w+", "…", snippet)
    if start + 160 < len(line):
        snippet = re.sub(r"\w+$", "…", snippet)
    snippet = _LITERAL.sub(lambda m: m[0] if numeric and _SMALL.fullmatch(m[0]) else "…", snippet)
    return " ".join(snippet.split())[:140]


def _mask(match):
    text = match[0]
    # Keep the closing line even when a file ends inside a multiline literal.
    return "…" + "\n" * text.count("\n") + ("…" if "\n" in text and not text.endswith("\n") else "")


def _analyse(data, suffix, focus, anchor, until):
    """Bound retained snippets per file, but score every line, including the last one."""
    if b"\0" in data:
        raise ValueError("binary")
    text = repo_plsql.source(data, suffix)
    config = suffix in _CONFIG
    if suffix == ".xml":
        text = _XML.sub(_mask, text)
    elif suffix in repo_plsql.EXT:
        text = repo_plsql.mask(text)
    elif not config:
        pattern = _PY if suffix == ".py" else _CODE
        text = pattern.sub(_mask, text)
    counts = Counter()
    best = {}
    ranked = {}
    number = 0
    recent = {}
    for number, raw in enumerate(io.StringIO(text, newline=None), 1):
        if number % 256 == 0 and time.monotonic() >= until:
            raise TimeoutError
        line = raw.strip()
        if not line:
            continue
        if config:
            # Never retain a raw setting, even when it looks like a symbol.
            if line.startswith(("#", "!", "//")):
                continue
            if suffix != ".xml":
                line = re.split(r"[:=]", line, maxsplit=1)[0]
        lower = line.lower()
        hits = {k: m.start() for k, rx in _PATTERNS.items() if (m := rx.search(lower))}
        if line == "}" or "declaration" in hits:
            recent.clear()
        if not hits:
            continue
        counts.update(hits.keys())
        change = _CHANGE.search(lower) if not config else None
        repeat = False
        if change:
            key = change[0]
            repeat = number - recent.get(key, -100) <= 10
            recent[key] = number
        base = max(_RULES[k][1] for k in hits) + min(18, 6 * (len(hits) - 1))
        if focus and not config:
            base += min(20, 5 * len(focus & terms(line)))
        base += 4 * (number == anchor) + 12 * repeat
        tags = [_RULES[k][0] for k in hits]
        if repeat:
            counts["repeated_call"] += 1
            tags.append("проверить повтор вызова")
        guard = not config and "condition" in hits and not _HIDDEN.search(line)
        parts = _conditions(line, hits["condition"]) if guard else ((line, min(hits.values())),)
        for index, (excerpt, pos) in enumerate(parts):
            if index and index % 256 == 0 and time.monotonic() >= until:
                raise TimeoutError
            numeric = guard and not _ID.search(excerpt)
            threshold = numeric and any(_SMALL.fullmatch(m[0]) for m in _LITERAL.finditer(excerpt))
            weight = base + 21 * threshold
            if (
                len(ranked) >= _KEEP
                and weight <= min(ranked.values())[0]
                and all(k in best and best[k][0] >= weight for k in hits)
            ):
                continue
            fragment = "настройки скрыты" if config else _fragment(excerpt, pos, numeric)
            label = f"{', '.join(tags)} · {fragment}"
            item = (weight, -number, f"L{number} · {label}")
            for k in hits:
                if k not in best or item > best[k]:
                    best[k] = item
            if label not in ranked or item > ranked[label]:
                ranked[label] = item
                if len(ranked) > _KEEP:
                    del ranked[min(ranked, key=ranked.get)]
    leaders = sorted(set(best.values()), reverse=True)
    extras = sorted(set(ranked.values()) - set(leaders), reverse=True)
    chosen = (leaders + extras)[:_KEEP]
    return {
        "mode": "static",
        "scanned_lines": number,
        "counts": dict(counts),
        "line": -chosen[0][1] if chosen else anchor if 0 < anchor <= number else 1,
        "score": chosen[0][0] if chosen else 0,
        "signals": [s for _, _, s in chosen],
    }


def _summary(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _failed(reason):
    return _summary(
        dict(mode="static", scanned_lines=0, line=0, score=0, signals=[], counts={}, error=reason)
    )


def _stream(root, group, until):
    try:
        yield from repo_index.blobs(root, tuple(group), until)
    except TimeoutError:
        raise
    except (OSError, ValueError, subprocess.SubprocessError):
        # Fixed error code for unreadable blobs; Git diagnostics may contain credentials.
        return


def _totals(con, task):
    totals = dict(reviewed=0, failed=0, pending=0, lines=0)
    for state, count, lines in con.execute(
        "SELECT c.state,count(*),sum(f.lines) FROM candidates c "
        "LEFT JOIN files f ON c.file_id=f.id "
        "WHERE c.task=? GROUP BY c.state",
        (task,),
    ):
        if state in {"pending", "failed", "reviewed"}:
            totals[state] = count
        if state == "reviewed":
            totals["lines"] = lines or 0
    return totals


def review(root: Path, db: Path, task: str, until: float, *, progress=None) -> dict:
    """Checkpoint batches of complete files; a partially read blob remains pending."""
    with closing(sqlite3.connect(db, timeout=1)) as con:
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute(
            "CREATE TABLE IF NOT EXISTS repo_reviews "
            "(oid TEXT, profile TEXT, summary TEXT NOT NULL, "
            "PRIMARY KEY (oid, profile)) WITHOUT ROWID"
        )
        totals = _totals(con, task)

        def checkpoint(rows):
            # Do not hold a database write lock while Git is reading or while analysing.
            if not rows:
                return
            refresh = False
            with con:
                con.executemany(
                    "INSERT OR IGNORE INTO repo_reviews VALUES(?,?,?)",
                    (
                        (oid, profile, data)
                        for _, oid, profile, state, data in rows
                        if state == "reviewed"
                    ),
                )
                for ident, _, _, state, data in rows:
                    saved = con.execute(
                        "UPDATE candidates SET state=?,summary=? "
                        "WHERE task=? AND file_id=? AND state='pending'",
                        (state, data, task, ident),
                    )
                    if saved.rowcount:
                        totals[state] += 1
                        totals["pending"] -= 1
                        totals["lines"] += json.loads(data)["scanned_lines"]
                    else:
                        refresh = True
            rows.clear()
            if refresh:
                totals.update(_totals(con, task))
            if progress:
                progress(totals.copy())

        cursor = -1
        while totals["pending"] and time.monotonic() < until:
            page = con.execute(
                "SELECT c.file_id,c.focus,c.line,f.path,f.oid,f.state "
                "FROM candidates c LEFT JOIN files f ON c.file_id=f.id "
                "WHERE c.task=? AND c.state='pending' AND c.file_id>? ORDER BY c.file_id LIMIT ?",
                (task, cursor, _BATCH),
            ).fetchall()
            if not page:
                break
            cursor = page[-1][0]
            group = defaultdict(lambda: defaultdict(list))
            completed = []
            profiles = {}
            for row in page:
                ident, focus, anchor, path, oid, state = row
                if state != "indexed" or not path or not oid:
                    completed.append((ident, oid, "", "failed", _failed("not_indexed")))
                    continue
                suffix = (
                    ".gradle"
                    if path.endswith(".gradle.kts")
                    else PurePosixPath(path).suffix.lower()
                )
                anchor = anchor or 0
                focus = focus or ""
                if focus not in profiles:
                    profiles[focus] = (
                        terms(focus) - _STOP,
                        hashlib.sha256(focus.encode()).hexdigest(),
                    )
                key = f"{_VERSION}:{suffix}:{anchor}:{profiles[focus][1]}"
                cached = con.execute(
                    "SELECT summary FROM repo_reviews WHERE oid=? AND profile=?", (oid, key)
                ).fetchone()
                if cached:
                    completed.append((ident, oid, key, "reviewed", cached[0]))
                else:
                    group[oid][(key, suffix, focus, anchor)].append(ident)
            if group:
                try:
                    # One cat-file stream per page, independent of how many paths
                    # share a blob. Each analysis consumes a complete Git object.
                    for oid, data in _stream(root, group, until):
                        for (key, suffix, focus, anchor), ids in group.pop(oid).items():
                            if time.monotonic() >= until:
                                raise TimeoutError
                            try:
                                summary = _summary(
                                    _analyse(data, suffix, profiles[focus][0], anchor, until)
                                )
                                state = "reviewed"
                            except ValueError:
                                state, summary = "failed", _failed("not_utf8_text")
                            completed.extend((i, oid, key, state, summary) for i in ids)
                        if len(completed) >= 64:
                            checkpoint(completed)
                except TimeoutError:
                    checkpoint(completed)
                    break
                if time.monotonic() < until:
                    for oid, variants in group.items():
                        for ids in variants.values():
                            completed.extend(
                                (i, oid, "", "failed", _failed("missing_blob")) for i in ids
                            )
            checkpoint(completed)
        return _totals(con, task)
