"""Small read-only pages from the case-local Git index. No caller-supplied SQL or paths on disk."""

from __future__ import annotations

import io
import json
import re
import sqlite3
from contextlib import closing
from itertools import tee
from pathlib import Path, PurePosixPath
from time import monotonic

from . import repo_index, repo_plsql, repo_review
from .common import clean
from .routing import CODE, code_path

CATALOG = {
    "excluded": "Пропущенные файлы и причины. term — причина, например unsupported.",
    "pl_sites": "Строки условий, присвоений, вызовов, ошибок PL+. term — пакет.метод или имя.",
    "symbols": "Точное имя. Для PL+ и PL/SQL допустимо Пакет.Процедура без учёта регистра.",
    "callers": "Имя или PL-пакет.метод. owner и scope показывают, откуда его вызывают.",
    "callees": "Какие методы вызывает указанный метод. term — метод или Класс.метод.",
    "implementations": "Имя интерфейса или базового класса. owner — возможная реализация.",
    "routes": "Точный ключ маршрута, очереди или топика. Без term перечисляет все ключи.",
    "sql": "Точное имя таблицы без схемы. Без term перечисляет все ссылки на таблицы.",
    "modules": "Состав модулей и строки кода. term необязателен и задаёт точное имя модуля.",
    "coverage": "Инвентарь Git, причины пропусков и объём проверки по данному вопросу.",
    "reviews": "Окна с проверенной цитатой. term — candidate, uncertain, exclude или пусто. Не доказывают исполнение.",
    "candidates": "Файлы по приоритету, причины и сигналы проверки. term — точный путь или пусто.",
    "path": "Путь по найденным связям до файла. Нужен полный относительный путь из индекса.",
    "file": "Строки исходника по пути или путь:строка. Литералы, комментарии и конфиги закрыты.",
    "search": "Подстрока в открытом коде. В PL+ и PL/SQL регистр не важен.",
}
_MAX = 5200
_STRIDE = 1 << 22  # larger than the maximum number of lines in a supported blob
_CODE = (CODE | {".kts"}) - {".gradle"}
_KINDS = {
    "callers": "call",
    "callees": "call",
    "implementations": "extends",
    "routes": "route",
    "sql": "sql",
}


class _RequestError(Exception):
    pass


def _check(until):
    if monotonic() >= until:
        raise TimeoutError


def _symbols(conn, tool, term, offset, plsql_only=False):
    where = ["f.state='indexed'"]
    args = []
    if tool in _KINDS:
        where.append("s.kind=?")
        args.append(_KINDS[tool])
    if plsql_only:
        where.append("EXISTS (SELECT 1 FROM pl_symbols p WHERE p.symbol_id=s.rowid)")
    if term:
        pl = repo_plsql.lookup(term)
        if tool == "callees":
            owner, _, scope = term.rpartition(".")
            exact = "s.scope=?"
            args.append(scope)
            if owner:
                exact += " AND s.owner=?"
                args.append(owner)
            column = "caller" if "." in pl else "scope"
        else:
            exact = "s.name=?"
            args.append(term)
            column = "target" if "." in pl else "short"
        if pl and tool in {"symbols", "callers", "callees", "sql"}:
            exact = f"(({exact}) OR s.rowid IN (SELECT symbol_id FROM pl_symbols WHERE {column}=?))"
            args.append(pl)
        where.append(exact)
    # Only fixed SQL fragments above can enter the statement. All terms are bound values.
    return conn.execute(
        "SELECT f.path,s.line,s.kind,s.name,s.owner,s.scope FROM symbols s JOIN files f ON f.id=s.file_id "
        "WHERE " + " AND ".join(where) + " ORDER BY s.rowid LIMIT -1 OFFSET ?",
        [*args, offset],
    )


def _coverage(conn, task, result, offset):
    result["tracked"], result["indexed"], result["lines"] = conn.execute(
        "SELECT count(*),count(CASE WHEN state='indexed' THEN 1 END),coalesce(sum(lines),0) FROM files"
    ).fetchone()
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='candidates'"
    ).fetchone():
        result["review"] = dict(
            conn.execute(
                """SELECT count(*) total,count(CASE WHEN depth>=0 THEN 1 END) related,
               count(CASE WHEN state='reviewed' THEN 1 END) reviewed,
               count(CASE WHEN state='pending' THEN 1 END) pending,
               count(CASE WHEN state='failed' THEN 1 END) failed FROM candidates WHERE task=?""",
                (task,),
            ).fetchone()
        )
    return conn.execute(
        """SELECT state,reason,count(*) files,sum(lines) lines FROM files GROUP BY state,reason
           ORDER BY state,reason LIMIT -1 OFFSET ?""",
        (offset,),
    )


def _candidates(conn, task, term, offset):
    cursor = conn.execute(
        """SELECT f.path,coalesce(r.line,c.line) line,c.depth,c.state,coalesce(r.reason,c.reason) reason,
           r.score,c.summary FROM candidates c JOIN files f ON f.id=c.file_id
           LEFT JOIN ranks r ON r.task=c.task AND r.file_id=c.file_id
           WHERE c.task=? AND f.state='indexed' AND (?='' OR f.path=?)
           ORDER BY r.score DESC,c.file_id LIMIT -1 OFFSET ?""",
        (task, term, term, offset),
    )
    for row in cursor:
        item = dict(row)
        summary = json.loads(item.pop("summary") or "{}")
        item["signals"] = [
            clean(value) if not repo_review._HIDDEN.search(value) else "значения скрыты"
            for value in summary.get("signals", ())
            if isinstance(value, str)
        ]
        if item["score"] is None:
            item["score"] = summary.get("score")
        yield item


def _path(conn, task, term, offset):
    # repo_graph records 'kind name ← parent/path' on each discovered candidate.
    # Resolve its predecessor from the same task and BFS layer, never by basename alone.
    row = conn.execute(
        """SELECT c.file_id,c.depth FROM candidates c JOIN files f ON f.id=c.file_id
           WHERE c.task=? AND f.path=? AND f.state='indexed'""",
        (task, term),
    ).fetchone()
    if not row:
        raise _RequestError("Для этого пути ещё нет записи обхода.")
    return conn.execute(
        """WITH RECURSIVE chain(file_id,depth,reason,line) AS (
            SELECT file_id,depth,reason,line FROM candidates WHERE task=? AND file_id=?
            UNION ALL
            SELECT prev.file_id,prev.depth,prev.reason,prev.line FROM chain x
            JOIN frontier edge ON edge.task=? AND edge.depth=x.depth
                AND edge.name=substr(x.reason,instr(x.reason,' ')+1,
                    instr(x.reason,' ← ')-instr(x.reason,' ')-1)
            JOIN candidates prev ON prev.task=edge.task AND prev.file_id=edge.via
                AND prev.depth=x.depth-1
            WHERE x.depth>0 AND edge.via>0
        ) SELECT f.path,x.line,x.depth,x.reason FROM chain x JOIN files f ON f.id=x.file_id
          ORDER BY x.depth LIMIT -1 OFFSET ?""",
        (task, row["file_id"], task, offset),
    )


def _sql(conn, task, tool, term, offset, result):
    if tool == "excluded":
        return conn.execute(
            """SELECT CASE WHEN reason IN ('sensitive','hidden','unsafe_path')
               THEN '…' ELSE path END AS path,state,reason FROM files
               WHERE state IN ('failed','excluded') AND (?='' OR reason=?)
               ORDER BY id LIMIT -1 OFFSET ?""",
            (term, term, offset),
        )
    if tool == "pl_sites":
        key = repo_plsql.lookup(term)
        if term and not key:
            raise _RequestError("Нужно имя процедуры или пакета и процедуры")
        return conn.execute(
            """SELECT f.path,p.symbol,p.decl,p.line,p.kind,p.target
            FROM pl_sites p JOIN files f ON f.id=p.file_id
            WHERE f.state='indexed' AND (?='' OR p.symbol=? OR substr(p.symbol,-length(?)-1)='.'||?)
            ORDER BY p.file_id,p.decl,p.line LIMIT -1 OFFSET ?""",
            (key, key, key, key, offset),
        )
    if tool == "modules":
        return conn.execute(
            """SELECT module,count(*) files,sum(lines) lines,
               count(CASE WHEN state='indexed' THEN 1 END) AS "indexed",
               count(CASE WHEN state='failed' THEN 1 END) failed
               FROM files WHERE module<>'' AND (?='' OR module=?) GROUP BY module
               ORDER BY module LIMIT -1 OFFSET ?""",
            (term, term, offset),
        )
    if tool == "coverage":
        return _coverage(conn, task, result, offset)
    if tool == "reviews":
        if term not in ("", "candidate", "uncertain", "exclude"):
            raise _RequestError("Выберите candidate, uncertain или exclude.")
        return conn.execute(
            """SELECT f.path,o.part,o.line,o.verdict,o.quote,o.explanation AS why,
                          o.probe AS probe,o.receipt,i.file_id IS NOT NULL AS file_complete
                   FROM observations o JOIN files f ON f.id=o.file_id
                   LEFT JOIN inspected i ON i.file_id=o.file_id AND i.task=o.task
                   WHERE o.task=? AND (?='' OR o.verdict=?) ORDER BY o.file_id,o.part
                   LIMIT -1 OFFSET ?""",
            (task, term, term, offset),
        )
    if tool == "candidates":
        return _candidates(conn, task, term, offset)
    if tool == "path":
        return _path(conn, task, term, offset)
    return _symbols(conn, tool, term, offset, result.get("plsql_only", False))


def _visible(path):
    return (
        PurePosixPath(path).suffix.lower() in _CODE
        and (code_path(path) or path.endswith(".kts"))
        and not path.lower().endswith(".gradle.kts")
    )


def _lines(data, path, until):
    """Mask entire literals first, including multiline strings crossing page boundaries."""
    ext = PurePosixPath(path).suffix.lower()
    text = repo_plsql.source(data, ext)
    if ext in repo_plsql.EXT:
        masked = repo_plsql.mask(text)
    else:
        pattern = repo_review._PY if ext == ".py" else repo_review._CODE
        masked = pattern.sub(repo_review._mask, text)
    for n, line in enumerate(io.StringIO(masked), 1):
        if n % 64 == 1:
            _check(until)
        line = line.rstrip("\n")
        if repo_review._HIDDEN.search(line):
            line = "…"
        else:
            numbers = not repo_review._ID.search(line)
            line = repo_review._LITERAL.sub(
                lambda m, visible=numbers: (
                    m[0] if visible and repo_review._SMALL.fullmatch(m[0]) else "…"
                ),
                line,
            )
        yield n, clean(line)


def _file(root, conn, term, offset, until, plsql_only=False):
    match = re.fullmatch(r"([^:]+)(?::([1-9]\d{0,8}))?", term)
    if not match or not _visible(match[1]) or (plsql_only and not repo_plsql.allowed(match[1])):
        raise _RequestError(
            "Нужен путь к исходнику. Для конфигурации доступны только символы и связи."
        )
    path, first = match[1], int(match[2] or 1)
    entry = conn.execute(
        "SELECT oid FROM files WHERE path=? AND state='indexed'", (path,)
    ).fetchone()
    if not entry:
        raise _RequestError("Файл не входит в индекс доступных исходников.")
    with closing(repo_index.blobs(root, [entry[0]], until)) as blobs:
        data = next(blobs, None)
    if data is None:
        raise _RequestError("Объект Git недоступен для чтения.")
    skip = offset
    for n, line in _lines(data[1], path, until):
        if n < first:
            continue
        for start in range(0, max(1, len(line)), 512):
            if skip:
                skip -= 1
                continue
            row = {"path": path, "line": n, "text": line[start : start + 512]}
            if len(line) > 512:
                row["column"] = start + 1
            yield row


def _search(root, conn, term, offset, until, result):
    """A numeric continuation points to the last examined line, even on a sparse search."""
    if not term or not term.strip():
        raise _RequestError("Укажите непустой фрагмент кода.")
    start, skipped = divmod(offset, _STRIDE)
    files = conn.execute(
        "SELECT id,path,oid FROM files WHERE state='indexed' AND id>? ORDER BY id", (start,)
    )
    rows, ids = tee(
        row
        for row in files
        if _visible(row["path"])
        and (not result.get("plsql_only") or repo_plsql.allowed(row["path"]))
    )
    with closing(repo_index.blobs(root, (r["oid"] for r in ids), until)) as blobs:
        for row in rows:
            ident, path, oid = row
            base = (ident - 1) * _STRIDE
            result["next_offset"] = max(base, offset)
            _check(until)
            blob = next(blobs, None)
            if not blob or blob[0] != oid:
                raise _RequestError("Объект Git недоступен. Поиск неполон.")
            for n, line in _lines(blob[1], path, until):
                if ident == start + 1 and n <= skipped:
                    continue
                position = (
                    line.lower().find(term.lower()) if repo_plsql.allowed(path) else line.find(term)
                )
                if position >= 0:
                    left = max(0, position - 80)
                    yield {"path": path, "line": n, "text": line[left : position + len(term) + 100]}
                result["next_offset"] = base + n
            result["next_offset"] = ident * _STRIDE


def _page(lookup, tool, offset, result, until):
    used = len(json.dumps(result, ensure_ascii=False))
    rows = result["rows"]
    for row in lookup:
        _check(until)
        item = dict(row)
        size = len(json.dumps(item, ensure_ascii=False)) + 2
        if used + size > _MAX:
            if not rows:
                raise _RequestError("Запись слишком велика для страницы.")
            return
        rows.append(item)
        used += size
        if tool != "search":
            result["next_offset"] = offset + len(rows)
    result["next_offset"] = None


def query(
    root: Path,
    db: Path,
    task: str,
    tool: str,
    term: str = "",
    offset: int = 0,
    until: float | None = None,
) -> dict:
    """Read a single page. Pass back next_offset unchanged with the same tool, task and term."""
    result = {"rows": [], "next_offset": None}
    try:
        if (
            not isinstance(tool, str)
            or tool not in CATALOG
            or not isinstance(task, str)
            or not isinstance(term, str)
            or len(term) > (400 if tool == "search" else 4096)
            or any(ord(c) < 32 for c in term)
            or type(offset) is not int
            or not 0 <= offset < 2**63 - 1
        ):
            raise _RequestError("Проверьте имя инструмента, поисковый ключ и номер позиции.")
        result.update(tool=tool, next_offset=offset)
        until = monotonic() + 5 if until is None else until
        _check(until)
        path = Path(db)
        if path.is_symlink() or not path.is_file():
            raise _RequestError("Сначала постройте индекс репозитория.")
        uri = path.resolve().as_uri() + "?mode=ro"
        with closing(
            sqlite3.connect(uri, uri=True, timeout=max(0, min(until - monotonic(), 1)))
        ) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.set_progress_handler(lambda: int(monotonic() >= until), 1000)
            conn.execute("BEGIN")
            meta = dict(conn.execute("SELECT key,value FROM meta"))
            result.update(sha=meta["sha"], inventory_complete=meta.get("inventory_complete") == "1")
            if (
                conn.execute("SELECT 1 FROM sqlite_master WHERE name='scan_bookmarks'").fetchone()
                and conn.execute(
                    "SELECT 1 FROM scan_bookmarks WHERE task=? AND stage='plsql_only'", (task,)
                ).fetchone()
            ):
                result["plsql_only"] = True
            if tool == "file":
                lookup = _file(root, conn, term, offset, until, result.get("plsql_only", False))
            elif tool == "search":
                lookup = _search(root, conn, term, offset, until, result)
            else:
                lookup = _sql(conn, task, tool, term, offset, result)
            with closing(lookup):
                _page(lookup, tool, offset, result, until)
    except _RequestError as exc:
        result.update(error=str(exc), next_offset=None)
    except TimeoutError:
        result["timed_out"] = True
    except sqlite3.Error as exc:
        if getattr(exc, "sqlite_errorcode", 0) == sqlite3.SQLITE_INTERRUPT or monotonic() >= until:
            result["timed_out"] = True
        else:
            result.update(error="Индекс или обход графа пока недоступен.", next_offset=None)
    except (KeyError, OSError, ValueError):
        result.update(error="Не удалось прочитать данные этой версии Git.", next_offset=None)
    return result
