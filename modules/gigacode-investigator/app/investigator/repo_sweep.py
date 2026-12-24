"""Git coverage is local work, independent of a model's tool choices and MCP budget."""

from __future__ import annotations

import asyncio
import re
import sqlite3
import time
from contextlib import closing

from . import (
    code_walk,
    legacy_text,
    repo_graph,
    repo_index,
    repo_plsql,
    repo_review,
    repo_routes,
    routing,
    source_focus,
)
from .code_search import terms
from .common import clean, digest


def context(co, q):
    text = q.get("code_hints") or q.get("quote", "")
    learned = (
        [*q.get("required_symbols", []), *q.get("source_symbols", [])]
        if q.get("plsql_only") or q.get("required_symbols")
        else []
    )
    entries = list(dict.fromkeys([*repo_plsql.hints(text), *learned, *code_walk.entries(q)]))
    if co.production:
        entries = [s for s in entries if not co.scope.contains(s)]
    aliases = " ".join(
        eng for pattern, eng in routing._DOMAIN if re.search(r"\b(?:" + pattern + ")", text, re.I)
    )
    focus = " ".join(
        dict.fromkeys(
            [*entries, *aliases.split(), co.scope.topic(text) if co.production else text[:400]]
        )
    ).strip()
    paths = [pair for pair in routing._targets(text)[3] if source_focus.accepts(q, pair[0])]
    return entries, paths, focus


def database(case, name, sha):
    key = digest([case.get("epoch"), name, sha, repo_index._VERSION])
    return case.path / "survey" / (key + ".sqlite")


def deadline(co):
    return time.monotonic() + max(0, co.c.deadline - time.time())


def _scan(
    root,
    db,
    out,
    sha,
    task,
    entries,
    paths,
    focus,
    until,
    progress,
    plsql_only=False,
    extensions=(),
):
    summary = repo_index.build(root, sha, db, until, progress=progress)
    if not summary["complete"]:
        return summary
    if extensions:
        summary["legacy_text"] = legacy_text.scan(root, db, task, extensions, entries, until)
    summary["phase"] = "graph"
    if not repo_graph.expand(
        db, task, focus, entries, paths, terms(focus), until, progress, plsql_only=plsql_only
    ):
        return summary
    with closing(repo_graph.connect(db, until)) as con:
        summary["plsql"] = (
            plsql_only
            or any(
                con.execute(
                    "SELECT 1 FROM pl_symbols WHERE target=? OR short=? LIMIT 1", (key, key)
                ).fetchone()
                for key in (repo_plsql.lookup(e) for e in entries)
            )
            or any(repo_plsql.allowed(path) for path, _ in paths)
        )
    summary["phase"] = "static"
    repo_review.review(root, db, task, until, progress=progress)
    summary.update(repo_graph.statistics(db, task))
    if summary["remaining"] or not repo_graph.rank(db, task, until):
        return summary
    summary.update(phase="export", top=repo_graph.top(db, task))
    if repo_graph.export(db, task, out, sha, until=until):
        summary.update(phase="ready", ledger="survey/" + out.name)
    return summary


def describe(name, s):
    return (
        f"{name} · {s.get('sha', '')[:12]} · Git {s.get('tracked', 0)}, индекс {s.get('indexed', 0)}, "
        f"исключено {s.get('excluded', 0)}, ошибки {s.get('failed', 0) + s.get('review_failed', 0)}. "
        f"Модулей {s.get('modules', 0)}, по связям {s.get('related', 0)}. "
        f"Статически разобрано {s.get('reviewed', 0)} файлов, {s.get('scanned_lines', 0)} строк."
        + (
            f" Ответов модели с проверкой фрагмента · {s.get('llm_parts', 0)}, завершено файлов {s.get('llm_files', 0)}. "
            f"Только структура · {s.get('reader', {}).get('structural', 0)}, без открытого текста · {s.get('reader', {}).get('empty', 0)}."
            if s.get("full")
            else ""
        )
    )


def gap(q):
    scans = q.get("sweeps", {})
    if q.get("full_code") and not scans:
        return "Для полного обхода нужна локальная копия Git с известным SHA."
    for name, s in scans.items():
        if s.get("error"):
            return name + " · " + s["error"]
        if s.get("legacy_text", {}).get("matches"):
            return f"{name} · есть совпадения в дополнительном текстовом индексе. Нужен исходник с подтверждением версии."
        if s.get("phase") != "ready":
            return f"{name} · не завершён этап {s.get('phase', 'inventory')}. Доступно продолжение."
        if s.get("failed") or s.get("review_failed"):
            return f"{name} · ошибки чтения или разбора · {s['failed'] + s['review_failed']}. См. журнал файлов."
        if s["full"] and (not s.get("reader") or s["reader"].get("pending")):
            return f"{name} · не все окна имеют проверенную цитату модели. Завершено файлов {s.get('llm_files', 0)} из {s['reviewed']}. Доступно продолжение."
    return ""


async def ensure(co, q, name):
    if not (
        q.get("code_required")
        and getattr(co, "adaptive", False)
        and co.sources[name].get("auto_reads", True)
        and not q.get("skip_code")
    ):
        return
    sha = co.catalog[name].get("version", "")
    if not re.fullmatch("[a-f0-9]{40}|[a-f0-9]{64}", sha):
        return
    db = database(co.c, name, sha)
    entries, paths, focus = context(co, q)
    plsql_only = bool(q.get("plsql_only"))
    extensions = co.sources[name].get("legacy_text_extensions", []) if plsql_only else []
    task = digest(
        [db.name, q["id"], entries, paths, focus, repo_review._VERSION, plsql_only, *extensions]
    )
    async with co.scan_locks.setdefault(name, asyncio.Lock()):
        if task in co.scanned and q.get("sweeps", {}).get(name, {}).get("task") == task:
            return
        co.scanned.add(task)
        s = q.setdefault("sweeps", {})[name] = dict(
            task=task, sha=sha, phase="inventory", full=bool(q.get("full_code"))
        )
        loop = asyncio.get_running_loop()
        last = [time.monotonic()]

        def progress(state):
            if time.monotonic() - last[0] < 8:
                return
            last[0] = time.monotonic()
            msg = " · ".join(
                f"{k} {state[k]}"
                for k in ("tracked", "indexed", "related", "reviewed", "pending")
                if k in state
            )
            loop.call_soon_threadsafe(co.c.event, q["id"], "Обход Git " + name + " · " + msg)

        co.c.event(q["id"], f"Строю граф исходников {name} · {sha[:12]}")
        co.c.save(q)
        try:
            data = await asyncio.to_thread(
                _scan,
                co.repos / name,
                db,
                db.with_name(task + ".jsonl"),
                sha,
                task,
                entries,
                paths,
                focus,
                deadline(co),
                progress,
                plsql_only,
                extensions,
            )
            s.update(data)
            # Use paginated graph tools instead of re-running whole-tree search per symbol.
            s["indexed_route"] = s["phase"] == "ready" and (
                s["full"] or s.get("plsql") or s["indexed"] > 128 or s["lines"] > 20000
            )
            co.c.event(q["id"], describe(name, s))
        except (ValueError, OSError, sqlite3.Error) as exc:
            s["error"] = clean(str(exc))[:240]
            co.c.event(q["id"], "Не завершён обход · " + s["error"])
        co.c.save(q)


def _pl_locations(c, task, anchors):
    """Look up actual definitions before callers, including distant routines in the same package."""
    keys = list(
        dict.fromkeys(
            repo_plsql.key(x)
            for x in anchors
            if not routing.code_path(x.partition(":")[0]) and re.fullmatch(r"[\w$.#]+", x)
        )
    )
    parts = {name for entry in keys if "." in entry for name in entry.split(".")}
    keys = [key for key in keys if key and key not in parts]
    for kind, reason in (
        ("method", "тело PL"),
        ("call", "вызов PL"),
        ("type", "пакет PL"),
        ("ref", "объявление PL"),
    ):
        for key in keys:
            column = "target" if "." in key else "short"
            yield from c.execute(
                f"""SELECT f.path,s.line,? reason FROM pl_symbols p
                JOIN symbols s ON s.rowid=p.symbol_id JOIN files f ON f.id=s.file_id
                JOIN ranks r ON r.file_id=f.id AND r.task=?
                WHERE p.{column}=? AND s.kind=? ORDER BY r.score DESC,f.id,s.line""",
                (reason + " · " + key, task, key, kind),
            )
    for key in keys:
        for stem in key.split("."):
            yield from c.execute(
                """SELECT f.path,1 AS line,'имя файла PL' reason
                FROM pl_files p JOIN files f ON f.id=p.file_id
                WHERE p.stem=? ORDER BY f.id""",
                (stem,),
            )


def _locations(c, task, paths, query, fixture, external, pl_anchors=(), required=(), money=False):
    # An exact file or declaration must never be displaced by a relevance score.
    for target, line in paths:
        for row in c.execute(
            """SELECT path FROM files WHERE state='indexed'
                               AND (path=? OR substr(path,-length(?)-1)='/'||?) ORDER BY id""",
            (target, target, target),
        ):
            yield dict(path=row[0], line=line or 1, reason="файл из обращения")
    if required:
        yield from repo_routes.queue(c, task, required)
    if pl_anchors:
        yield from _pl_locations(c, task, pl_anchors)
    if (
        isinstance(fixture, dict)
        and isinstance(fixture.get("path"), str)
        and type(fixture.get("line")) is int
    ):
        if c.execute(
            "SELECT id FROM files WHERE path=? AND state='indexed'", (fixture["path"],)
        ).fetchone():
            yield dict(
                path=fixture["path"], line=fixture["line"], reason="обработчик настроенного теста"
            )
    for path, line in external:
        if c.execute("SELECT id FROM files WHERE path=? AND state='indexed'", (path,)).fetchone():
            yield dict(path=path, line=line or 1, reason="путь из CodeGraph найден в данном SHA")
    if query and re.fullmatch(r"[\w$.]+", query):
        owner, _, name = query.rpartition(".")
        yield from c.execute(
            """SELECT f.path,s.line,'объявление из графа' reason FROM symbols s
        JOIN files f ON f.id=s.file_id JOIN ranks r ON r.file_id=f.id AND r.task=?
        WHERE s.name=? AND s.kind IN ('method','type') AND (?='' OR s.owner=?)
        ORDER BY r.score DESC,f.id,s.line""",
            (task, name, owner, owner),
        )
    if money:
        # A symptom can describe a wrong amount without naming any routine.
        # Read the implementation header, then the actual assignment or transfer.
        for path, decl, n in c.execute(
            """SELECT f.path,p.decl,p.line FROM pl_sites p JOIN files f ON f.id=p.file_id
            JOIN ranks r ON r.file_id=p.file_id AND r.task=?
            WHERE p.kind IN ('assign','pass') ORDER BY r.score DESC,p.file_id,p.line""",
            (task,),
        ):
            if decl:
                yield dict(path=path, line=decl, reason="обработчик суммы PL")
            yield dict(path=path, line=n, reason="назначение или передача суммы PL")
    # Stream pages beyond the context preview, including candidates found by a later review.
    yield from c.execute(
        """SELECT f.path,o.line,'цитата модели' reason FROM observations o
        JOIN inspected i USING(task,file_id) JOIN files f ON f.id=o.file_id
        JOIN ranks r ON r.task=o.task AND r.file_id=o.file_id
        WHERE o.task=? AND o.verdict='candidate' ORDER BY r.score DESC,f.id,o.part""",
        (task,),
    )
    # Even a hint (before the next KB page arrives) can already resolve to a body.
    # The full static sweep is intact. Keep room for the next source and an experiment.
    connected = bool(
        pl_anchors
        and c.execute(
            "SELECT 1 FROM candidates WHERE task=? AND depth>=0 LIMIT 1", (task,)
        ).fetchone()
    )
    yield from c.execute(
        """SELECT f.path,r.line,r.reason FROM ranks r JOIN files f ON f.id=r.file_id
        JOIN candidates x ON x.task=r.task AND x.file_id=r.file_id
        WHERE r.task=? AND (?=0 OR x.depth>=0 OR r.reason LIKE 'Редкое условие%')
        ORDER BY r.score DESC,r.file_id""",
        (task, int(connected)),
    )


def lead(co, q, owned, only=None, query=""):
    """Read through the evidence pipeline, retaining capacity for experiments."""
    owned = list(owned)
    for name, s in q.get("sweeps", {}).items():
        if not s.get("indexed_route") or (only and name != only) or name not in co.catalog:
            continue
        reads = [
            r
            for r in owned
            if r.get("source") == name and routing.read_target(r) and r.get("version") == s["sha"]
        ]
        paths = [
            pair
            for pair in routing._targets(q.get("code_hints", ""))[3]
            if source_focus.accepts(q, pair[0])
        ]
        pl_anchors = []
        if s.get("plsql") or q.get("plsql_only"):
            reads = [r for r in reads if source_focus.accepts(q, routing.read_target(r))]
            pl_anchors = [*context(co, q)[0], query]
        required = repo_routes.required(q) if pl_anchors else []
        promoted = any(
            (r.get("artifact") or "").startswith("Граф исходников · цитата модели") for r in reads
        )
        new_candidate = bool(s.get("reader", {}).get("highlights")) and not promoted
        if (
            reads
            and not new_candidate
            and not required
            and len(reads) >= max(1, co.cfg["checks_per_question"] // 3)
            and not any(not any(routing._covers(r, p, n) for r in reads) for p, n in paths)
        ):
            continue
        external = []
        for r in owned:
            if r.get("id") == q.get("external_graph", {}).get("receipt"):
                external.extend(routing._targets(r["out"])[3])
        db = database(co.c, name, s["sha"])
        try:
            with closing(repo_graph.connect(db)) as c:
                c.execute("PRAGMA query_only=ON")
                c.set_progress_handler(lambda: int(time.time() >= co.c.deadline), 2000)
                for site in _locations(
                    c,
                    s["task"],
                    paths,
                    query,
                    co.sources[name].get("fixture"),
                    external,
                    pl_anchors,
                    required,
                    money=bool(
                        q.get("plsql_only")
                        and not required
                        and re.search(
                            r"(?i)\b(?:сумм\w*|начисл\w*|переплат\w*|округл\w*|amount|balance)\b",
                            q.get("quote", ""),
                        )
                    ),
                ):
                    path = site["path"]
                    if (
                        not source_focus.accepts(q, path)
                        or not routing.code_path(path)
                        or routing.harness_entry(co.sources[name], path, paths)
                    ):
                        continue
                    if (
                        (new_candidate or required)
                        and not site["reason"].startswith(
                            ("тело PL · ", "участок PL · ", "синоним PL · ")
                        )
                        and site["reason"]
                        not in {
                            "цитата модели",
                            "файл из обращения",
                            "обработчик настроенного теста",
                        }
                        and len(reads) >= max(1, co.cfg["checks_per_question"] // 3)
                    ):
                        continue
                    if any(
                        routing.read_target(r) == path and routing._covers(r, path, site["line"])
                        for r in reads
                    ):
                        continue
                    job = dict(action="read", path=path, line=max(1, site["line"] - 4))
                    if any(r.get("source") == name and r.get("action") == job for r in owned):
                        continue
                    if co.permitted(name, job):
                        return dict(
                            source=name, **job, artifact="Граф исходников · " + site["reason"][:180]
                        )
        except sqlite3.Error:
            s["error"] = "Не удалось прочитать очередь графа"
            s["phase"] = "queue"


def check_dispatch(co, q, decision, reads):
    """A checkout-wide overload can be outside the set of short model-facing source reads."""
    if decision.get("kind") not in {"incident", "component", "trace"}:
        return
    citation = decision.get("code")
    if not isinstance(citation, dict) or not isinstance(citation.get("quote"), str):
        return
    row = next((r for r in reads if r["id"] == citation.get("id")), None)
    if not row:
        return
    source = row["source"]
    s = q.get("sweeps", {}).get(source)
    if not s or not s.get("indexed_route"):
        return
    if row["version"] != s["sha"]:
        if s.get("full"):
            raise ValueError(
                "Обход и цитата относятся к разным ревизиям. Нужен обход фактического SHA."
            )
        return
    path = routing.read_target(row)
    at = next(
        (
            int(n)
            for p, n, body in routing._ROW.findall(row["out"])
            if p == path and citation["quote"] in body
        ),
        None,
    )
    if not at:
        raise ValueError("Цитата должна принадлежать строке выбранного файла")
    db = database(co.c, source, s["sha"])
    with closing(repo_graph.connect(db)) as c:
        method = c.execute(
            """SELECT name,line,owner FROM symbols s JOIN files f ON f.id=s.file_id
            WHERE f.path=? AND s.kind='method' AND s.line<=? ORDER BY s.line DESC LIMIT 1""",
            (path, at),
        ).fetchone()
        if not method:
            return
        name, line, owner = method
        if repo_plsql.allowed(path):
            count, distinct_owner = c.execute(
                """SELECT count(*),sum(upper(s.owner)=?)
                FROM pl_symbols p JOIN symbols s ON s.rowid=p.symbol_id
                WHERE p.short=? AND s.kind='method'""",
                (owner.upper(), name.upper()),
            ).fetchone()
        else:
            count, distinct_owner = c.execute(
                """SELECT count(*),sum(owner=?) FROM symbols WHERE name=? AND kind='method'""",
                (owner, name),
            ).fetchone()
    if count < 2:
        return
    if any(
        link["kind"] == "CALLS" and link["path"] == path and link["line"] == line
        for r in reads
        if r["source"] == source and r["version"] == row["version"]
        for link in r.get("java_links", ())
    ):
        return
    active = q.get("active") or {}
    branch = active.get("branch") or {}
    if (
        active.get("design_source") == "fixture"
        and branch.get("path") == path
        and branch.get("source") == source
        and branch.get("sha") == s["sha"]
        and any(
            t["id"] == decision.get("evidence") and t.get("supported")
            for t in active.get("trials", ())
        )
    ):
        return
    history = decision.get("history")
    quote = history.get("quote") if isinstance(history, dict) else ""
    if (
        decision["kind"] in {"incident", "trace"}
        and owner
        and distinct_owner == 1
        and isinstance(quote, str)
        and re.search(
            r"(?<![\w$])" + re.escape(owner) + r"(?![\w$])",
            quote,
            re.I if repo_plsql.allowed(path) else 0,
        )
    ):
        return
    raise ValueError(
        f"Индекс содержит {count} объявлений {name}. Нужна связь вызова, записи операции или теста с конкретной реализацией."
    )


async def advance(co, q):
    """Resume interrupted scans even when an earlier run consumed the last Git read."""
    for name in list(q.get("sweeps", {})):
        if co.catalog.get(name, {}).get("version"):
            await ensure(co, q, name)
    if not q.get("full_code") or co.c.get("cli_unavailable"):
        return False
    from . import repo_reader

    changed = False
    for name, s in q.get("sweeps", {}).items():
        if s.get("phase") != "ready" or s["task"] in co.model_scans or time.time() >= co.c.deadline:
            continue
        co.model_scans.add(s["task"])
        task = s["task"]
        db = database(co.c, name, s["sha"])
        co.c.event(q["id"], "Проверяю участки кода с привязкой цитат · " + name)
        try:
            reader = await repo_reader.read(
                co, q, name, co.repos / name, db, task, deadline(co), context(co, q)[2]
            )
            s["reader"] = reader
            stats = await asyncio.to_thread(repo_graph.statistics, db, task)
            changed |= stats["llm_parts"] > s.get("llm_parts", 0)
            s.update(stats)
            if stats["llm_parts"] and changed:
                if not await asyncio.to_thread(
                    repo_graph.export, db, task, co.c.path / s["ledger"], s["sha"], deadline(co)
                ):
                    s["phase"] = "export"
                    s.pop("ledger", None)
            co.c.event(q["id"], describe(name, s))
        except (ValueError, OSError, sqlite3.Error) as exc:
            s["error"] = clean(str(exc))[:240]
        co.c.save(q)
    return changed


def resume(case):
    if case.get("verification") or case.get("status") != "готово":
        return False
    pending = [
        q for q in case.questions() if q.get("status") == "частичный" and q.get("scan_pending")
    ]
    if not pending:
        return False
    case.db.execute("BEGIN IMMEDIATE")
    with case.db:
        for q in pending:
            q["code_offset"] = sum(
                row["q"] == q["id"]
                and row["kind"] in {"read", "search", "test", "lookup", "call", "describe"}
                for row in case.rows(q["id"])
            )
            q.update(
                status="открыт",
                stalls=0,
                scan_pass=q.get("scan_pass", 0) + 1,
                round_offset=q["round"],
                missing="",
            )
            for key in ("stop", "passive_plan", "scan_pending"):
                q.pop(key, None)
            case.save(q)
        case.put("deadline", time.time() + case.get("config")["case_seconds"])
        case.put("status", "запускается")
    case.event("*", "Продолжаю обход с сохранённых файлов и цитат")
    return True
