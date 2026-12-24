"""Recognize source constraints separately from the symptoms being investigated."""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from pathlib import PurePosixPath

from . import repo_plsql

_LANGUAGE = r"(?:pl\s*\+|пл\s*\+|pl\s*/?\s*sql|plplus)(?![\w+])"
_VERB = (
    r"(?:ищи(?:те)?|искать|поищи|найди|смотри(?:те)?|смотреть|посмотр(?:и|еть)|"
    r"проверь(?:те)?|проверить|изучи(?:ть)?|читай|прочитай|прочитать|разбери)"
)
_LEAD = r"(?:(?:прошу|пожалуйста|нужно|надо|обязательно|сначала|только|просьба|именно)\s+){0,4}"
_SCOPE = re.compile(
    rf"^{_LEAD}{_VERB}\s+(?:(?:код|исходники|реализацию|причину|ошибку|процедуру|пакет|функцию|"
    rf"в|на|по|только|именно|нужно|надо|языке)\s+){{0,6}}{_LANGUAGE}",
    re.I,
)
_ONLY = re.compile(
    rf"(?:\bтолько\s+(?:(?:в|на)\s+)?{_LANGUAGE}|{_LANGUAGE}.{{0,80}}\bне\s+(?:в\s+|на\s+)?(?:java|джава|джаве)\b|"
    rf"\bне\s+(?:в\s+|на\s+)?(?:java|джава|джаве)\b.{{0,40}}{_LANGUAGE})",
    re.I,
)
_SIMPLE = re.compile(
    rf"^{_LEAD}{_VERB}\s+(?:(?:в|по|исходный|только)\s+){{0,2}}"
    r"(?:код[еу]?|исходники|реализацию|репозиторий)(?:\s+[\w./#-]+)?[.!]?$",
    re.I,
)
_SYMPTOM = re.compile(
    r"(?i)\b(?:почему|ошибк[аи]|дважды|неверн\w*|некорректн\w*|пропал\w*|завис\w*|"
    r"сбой|лишн\w*|отклонил\w*|не\s+(?!(?:(?:в|на)\s+)?(?:java|джава|джаве)\b)\w+)\b"
)


def pl_request(text):
    return bool(_SCOPE.match(text))


def directive(quote):
    """Only remove standalone instructions. Keep questions with their own observations."""
    line = " ".join(quote.split()).strip(" .,!")
    if len(line) > 340 or "?" in line or _SYMPTOM.search(line):
        return False
    return bool(_SIMPLE.fullmatch(line) or _SCOPE.match(line))


def symptoms(questions):
    real = [q for q in questions if not directive(q["quote"])]
    return real or questions


def apply(q):
    if q.get("skip_code") or (q.get("goal") == "rule" and not q.get("code_directed")):
        return
    text = q.get("code_hints") or q["quote"]
    if re.search(r"(?i)" + _LANGUAGE + r"\s+(?:и|или)\s+(?:в\s+)?java\b", text):
        return
    for line in re.split(r"[\n;]|[.!?](?=\s)|,\s+|\s+и\s+", text):
        line = line.strip(" \t-•")
        if _SCOPE.match(line) or _ONLY.search(line):
            q.update(code_required=True, code_directed=True, goal="incident", plsql_only=True)
            return


def accepts(q, path):
    return not q.get("plsql_only") or PurePosixPath(path).suffix.lower() in repo_plsql.EXT


def _indexed_owner(co, scan, row, path, number, name):
    """Recover only the qualifier of an already-read definition, never infer a read."""
    from . import repo_sweep

    sha = row.get("version", "")
    source = row.get("source", "")
    if (
        co is None
        or scan.get("phase") != "ready"
        or not scan.get("task")
        or not isinstance(sha, str)
        or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", sha)
        or scan.get("sha") != sha
        or co.catalog.get(source, {}).get("version") != sha
        or co.sources.get(source, {}).get("kind") != "git"
    ):
        return ""
    try:
        db = repo_sweep.database(co.c, source, sha)
        if db.is_symlink() or not db.is_file():
            return ""
        with closing(
            sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.05)
        ) as c:
            c.execute("PRAGMA trusted_schema=OFF")
            rows = c.execute(
                """SELECT DISTINCT s.owner FROM files f
                JOIN symbols s ON s.file_id=f.id
                JOIN candidates a ON a.file_id=f.id AND a.task=?
                WHERE f.path=? AND f.state='indexed' AND a.state='reviewed'
                AND s.kind='method' AND s.line=? AND upper(s.name)=?
                AND (SELECT value FROM meta WHERE key='sha')=? LIMIT 2""",
                (scan["task"], path, number, name.upper(), sha),
            ).fetchall()
            return rows[0][0] if len(rows) == 1 else ""
    except (OSError, sqlite3.Error, ValueError):
        return ""


def coverage(q, reads, co=None):
    """Identify a declaration separately from a use. Only explicit names are obligations."""
    import json

    from . import routing

    if not q.get("plsql_only"):
        return ""
    requested = repo_plsql.hints(q.get("code_hints") or q["quote"])
    wanted = list(dict.fromkeys([*requested, *q.get("source_symbols", [])]))
    matches = {x: [] for x in wanted}
    for row in reads:
        path = routing.read_target(row)
        if not path or not accepts(q, path) or row.get("owner", q.get("id")) != q.get("id"):
            continue
        body = row["out"]
        if row.get("git"):
            source = row.get("source", "")
            scan = q.get("sweeps", {}).get(source, {})
            sha = row.get("version", "")
            job = row["action"]
            expected = [scan.get("sha"), row.get("source_version"), job.get("revision")]
            if co is not None:
                expected.append(co.catalog.get(source, {}).get("version"))
            if (
                job.get("action") != "read"
                or job.get("path") != path
                or any(x and x != sha for x in expected)
            ):
                continue
            lines = [
                (int(n), line) for target, n, line in routing._ROW.findall(body) if target == path
            ]
            if not lines:
                continue
            start = job.get("line", lines[0][0])
            if (
                type(start) is not int
                or start < 1
                or len(lines) > 40
                or any(n != start + i for i, (n, _) in enumerate(lines))
            ):
                continue
            body = "\n".join(line for _, line in lines)
        else:
            try:
                doc = json.loads(body)
            except (ValueError, RecursionError):
                doc = None
            if isinstance(doc, dict):
                body = next(
                    (
                        doc[key]
                        for key in ("content", "code", "text", "source")
                        if isinstance(doc.get(key), str)
                    ),
                    "",
                )
        for name, kind, n, owner, _ in repo_plsql.extract(path, body):
            if kind not in {"type", "method"}:
                continue
            verified = None
            for key in wanted:
                package, _, routine = key.upper().rpartition(".")
                if routine != name.upper():
                    continue
                if package and not owner and kind == "method" and row.get("git"):
                    if verified is None:
                        verified = _indexed_owner(co, scan, row, path, start + n - 1, name)
                    owner = verified
                if not package or package == owner.upper():
                    matches[key].append(row["id"])
    q["pl_declarations"] = {key: list(dict.fromkeys(ids)) for key, ids in matches.items()}
    missing = [key for key in requested if not matches[key]]
    return "Не прочитаны определения PL+ · " + ", ".join(missing) if missing else ""
