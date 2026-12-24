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


_BOTH = re.compile(
    rf"(?i)(?:{_LANGUAGE}|java|джав[уае])\s*(?:,?\s*(?:но\s+)?и(?:ли)?|/|,|а также)\s*(?:на\s+|в\s+)?(?:java|джав[уае]|{_LANGUAGE})"
    r"|(?:java|джав[уае])\s+(?:тоже|также|допустим|разреш|можно)"
    r"|(?:разреш|допустим|можно)\w*\s+(?:также\s+|и\s+)?(?:java|джав[уае])\b"
)
_META = re.compile(
    rf"(?i)^(?:(?:{_LEAD}{_VERB}|используй|возьми|сверь|приложены?)\s+)?"
    rf"(?:(?:в|из|по|на|только|оба|обе|файлы?|язык|код|два|две)\s*[:=]?\s+)*"
    rf"(?:{_LANGUAGE}|java\b|вложени\w*|выгрузк\w*|источник\w*|репозитор\w*|репо\b|"
    r"bitbucket\b|git\b|xlsx\b|\S+\.xlsx\b|приложени\w*)"
)
_BOUNDARY = re.compile(r"\n+|(?<=[.!?;])\s+")
_IDENTIFIERS = re.compile(r"(?i)\b(?:Q\d+|[A-Z]+[-_]\d+|\d{6,})\b")


def directive(quote):
    """Only remove standalone instructions. Keep questions with their own observations."""
    line = " ".join(quote.split()).strip(" .,!-•")
    if len(line) > 400 or "?" in line or _SYMPTOM.search(line):
        return False
    return bool(
        _SIMPLE.fullmatch(line)
        or _SCOPE.match(line)
        or _META.match(line)
        or (_ONLY.search(line) and len(line) < 100)
    )


def instructions(text):
    return [s.strip() for s in _BOUNDARY.split(text) if directive(s) and not _IDENTIFIERS.search(s)]


def symptoms(questions, ticket=""):
    real = [q for q in questions if not directive(q["quote"])]
    if not ticket:
        return real or questions
    shared = instructions(ticket)
    result = []
    for q in real or questions:
        original = q["quote"]
        parts = [s.strip() for s in _BOUNDARY.split(original) if s.strip() and not directive(s)]
        # Recover separate, explicit observations in a passive or over-merged split.
        if (
            len(parts) > 1
            and all(_SYMPTOM.search(s) for s in parts)
            and (q.get("passive_split") or any(directive(x) for x in _BOUNDARY.split(original)))
        ):
            pieces = parts
        elif len(parts) == 1:
            pieces = parts
        else:
            pieces = [original]
        for piece in pieces:
            if any(prev["quote"] == piece for prev in result):
                continue
            copy = dict(q, quote=piece, scope_instructions=shared)
            if piece != original:
                copy["original_quote"] = original
                for field in ("operation", "attempt"):
                    if copy.get(field) and copy[field] not in piece:
                        copy[field] = ""
            result.append(copy)
    return result


def apply(q, sources=None):
    from . import routing

    text = q.get("code_hints") or q["quote"]
    directions = q.get("code_directions", [])
    latest = next(
        (s for s in reversed(directions) if re.search(_LANGUAGE, s, re.I) or _BOTH.search(s)), text
    )
    both = bool(
        _BOTH.search(latest)
        and re.search(r"(?i)java|джав", latest)
        and re.search(_LANGUAGE, text, re.I)
    )
    active = any(
        _SCOPE.match(line.strip(" \t-•"))
        or _ONLY.search(line)
        or (_META.match(line.strip()) and re.search(_LANGUAGE, line, re.I))
        for line in re.split(r"[\n;]|[.!?](?=\s)|,\s+|\s+и\s+", latest)
    )
    if both:
        q.pop("plsql_only", None)
    if (
        not q.get("skip_code")
        and (active or both)
        and (q.get("goal") != "rule" or q.get("code_directed") or _SYMPTOM.search(q["quote"]))
    ):
        q.update(code_required=True, code_directed=True, goal="incident")
        if not both:
            q["plsql_only"] = True
    previous = q.get("source_scope", {})
    configured = sources or {}
    q["source_scope"] = dict(
        quote=q["quote"],
        instructions=list(
            dict.fromkeys([*q.get("scope_instructions", []), *instructions(text), *directions])
        ),
        languages=(["PL+", "PL/SQL"] if q.get("plsql_only") or both else [])
        + (["Java"] if both else []),
        repositories=routing._targets(text)[1],
        sources=[
            name
            for name in configured
            if re.search(r"(?<![\w-])" + re.escape(name) + r"(?![\w-])", text, re.I)
        ]
        if configured
        else previous.get("sources", []),
        attachments=[name for name, src in configured.items() if src.get("attachment")]
        if configured
        else previous.get("attachments", []),
    )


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

    from . import repo_routes, routing

    if (
        not q.get("plsql_only")
        and not q.get("required_symbols")
        and "PL+" not in q.get("source_scope", {}).get("languages", [])
    ):
        return ""
    requested = repo_routes.required(q)
    wanted = list(dict.fromkeys([*requested, *q.get("source_symbols", [])]))
    windows = []
    matches = {x: [] for x in wanted}
    for row in reads:
        path = routing.read_target(row)
        if not path or not repo_plsql.allowed(path) or row.get("owner", q.get("id")) != q.get("id"):
            continue
        body = row["out"]
        source = row.get("source", "")
        sha = row.get("version", "")
        if co and (not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", sha)):
            continue
        ref = row.get("code_ref") or {}
        start = 1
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
            if ref.get("revision") != sha or not ref.get("repository"):
                continue
            try:
                doc = json.loads(body)
            except (ValueError, RecursionError):
                if body.lstrip().startswith(("{", "[")):
                    continue
                doc = None
            if isinstance(doc, dict):
                if doc.get("truncated") or doc.get("isLastPage") is False:
                    continue
                body = next(
                    (
                        doc[key]
                        for key in ("content", "code", "text", "source")
                        if isinstance(doc.get(key), str)
                    ),
                    "",
                )
                if not body and isinstance(doc.get("lines"), list):
                    body = "\n".join(
                        r["text"]
                        for r in doc["lines"]
                        if isinstance(r, dict) and isinstance(r.get("text"), str)
                    )
                if type(doc.get("start")) is int:
                    start = doc["start"] + 1
        definitions = []
        for name, kind, n, owner, _ in repo_plsql.extract(path, body):
            if kind not in {"type", "method"}:
                continue
            if (
                not owner
                and kind == "method"
                and row.get("git")
                and any(key.upper().endswith("." + name.upper()) for key in wanted)
            ):
                owner = _indexed_owner(co, scan, row, path, start + n - 1, name)
            full = ((owner + "." if owner and kind == "method" else "") + name).upper()
            definitions.append((full, start + n - 1))
            for key in wanted:
                if key.upper() in {full, name.upper()}:
                    matches[key].append(row["id"])
        facts = []
        for symbol, decl, fact in repo_plsql.sites(path, body, start):
            symbol = next(
                (full for full, n in definitions if n == decl and full.split(".")[-1] == symbol),
                symbol,
            )
            facts.append(
                dict(
                    fact,
                    symbol=symbol,
                    declaration=decl,
                    source=source,
                    sha=sha,
                    path=path,
                    receipt=row["id"],
                )
            )
        windows.append(
            dict(
                source=source,
                sha=sha,
                path=path,
                id=row["id"],
                start=start,
                last=start + max(0, len(body.splitlines()) - 1),
                ref=ref,
                defs=definitions,
                facts=facts,
            )
        )
    routes = repo_routes.audit(q, co, windows, wanted, requested)
    for route in routes:
        if route["state"] == "verified" and route["symbol"] in matches:
            matches[route["symbol"]].extend(route["receipts"])
    q["pl_declarations"] = {key: list(dict.fromkeys(ids)) for key, ids in matches.items()}
    missing = list(
        dict.fromkeys(r["symbol"] for r in routes if r["required"] and r["state"] != "verified")
    )
    if missing:
        return "Не завершена проверка определений PL+ · " + ", ".join(missing)
    return next(iter(q["pl_limits"]), "")


def narrative(q):
    """Report navigation receipts separately from a conclusion about the incident."""
    rows = []
    for route in q.get("pl_routes", []):
        site = f"{route['path']}:{route['line']}" if route["path"] else ""
        rows.append(
            " · ".join(
                p
                for p in (
                    route["symbol"],
                    route["reason"],
                    route["repository"],
                    route["branch"],
                    route["sha"],
                    site,
                    ", ".join(route["receipts"]),
                )
                if p
            )
        )
    kinds = {
        "input": "вход",
        "output": "выход",
        "assign": "присвоение",
        "pass": "передача без изменения в выражении",
        "retry": "возможный повтор",
        "rollback": "откат или сторно",
        "condition": "условие",
        "round": "округление",
        "exception": "обработка ошибки",
        "dynamic": "динамический вызов",
        "alias": "синоним",
        "call": "возможный вызов",
    }
    for fact in q.get("pl_facts", []):
        rows.append(
            f"{fact['symbol'] or fact['path']} · {kinds.get(fact['kind'], fact['kind'])} · {fact['expression']} · "
            f"{fact['path']}:{fact['line']} · {fact['receipt']}"
        )
    for r in q.get("pl_windows", []):
        location = " · ".join(
            dict.fromkeys(s for s in (r["source"], r.get("repository"), r.get("branch")) if s)
        )
        rows.append(
            f"Чтение {location} · {r['path']}:{r['start']}–{r['last']} · {r['sha']} · {r['id']}"
        )
    for source, s in q.get("sweeps", {}).items():
        unknown = s.get("reasons", {}).get("unsupported", 0)
        if unknown:
            rows.append(
                f"{source} · неизвестный формат у {unknown} файлов. Перечень доступен через excluded с фильтром unsupported. Для анализа нужен разрешённый текстовый экспорт в поддерживаемом формате."
            )
    rows.extend(q.get("pl_limits", []))
    if rows:
        rows.append(
            "Статический анализ показывает возможные ветки. Для выбора фактического вызова нужны данные операции или тест."
        )
    return rows
