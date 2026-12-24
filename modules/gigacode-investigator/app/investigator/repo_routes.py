"""Versioned PL call candidates, independent of model ordering and lexical rank."""

from __future__ import annotations

from . import repo_plsql

CRITICAL = {
    "input",
    "condition",
    "assign",
    "pass",
    "rollback",
    "retry",
    "exception",
    "dynamic",
    "output",
    "round",
}


def required(q):
    explicit = repo_plsql.hints(q.get("code_hints") or q.get("quote", ""))
    keys = explicit + list(q.get("required_symbols", ()))
    return list(dict.fromkeys(k for k in keys if repo_plsql.lookup(k)))


def _targets(c, key):
    owner, dot, short = key.rpartition(".")
    if dot:
        for ident, path, line, target in c.execute(
            """SELECT p.file_id,f.path,p.line,p.target
            FROM pl_sites p JOIN files f ON f.id=p.file_id WHERE p.kind='alias' AND p.symbol=?""",
            (owner,),
        ):
            yield target + "." + short, (ident, path, line, owner)
    yield key, None


def _definitions(c, task, key):
    for target, alias in _targets(c, key):
        column = "target" if "." in target else "short"
        for row in c.execute(
            f"""SELECT f.path,s.line,s.file_id,p.target,s.kind FROM pl_symbols p
            JOIN symbols s ON s.rowid=p.symbol_id JOIN files f ON f.id=s.file_id
            JOIN ranks r ON r.file_id=f.id AND r.task=?
            WHERE p.{column}=? AND s.kind IN ('method','type')
            ORDER BY s.kind,r.score DESC,f.id,s.line""",
            (task, target),
        ):
            keypath, line, file_id, qualified, kind = row
            sites = list(
                c.execute(
                    """SELECT line,kind,target FROM pl_sites WHERE file_id=? AND decl=?
                                    AND symbol=? ORDER BY line""",
                    (file_id, line, qualified),
                )
            )
            yield dict(
                symbol=key,
                path=keypath,
                line=line,
                kind=kind,
                target=qualified,
                sites=sites,
                alias=alias,
            )


def plans(c, task, keys):
    """Give every entry a first turn before expanding namesakes and immediate call edges."""
    seen = set()
    locations = set()
    neighbours = {}

    def emit(row, related):
        identity = (row["symbol"], row["path"], row["line"], row["target"])
        if identity not in seen:
            seen.add(identity)
            locations.add((row["path"], row["line"]))
            if not related:
                for _, kind, target in row["sites"]:
                    if kind == "call" and target:
                        neighbours[target] = None
                for (caller,) in c.execute(
                    """SELECT DISTINCT p.caller FROM pl_symbols p
                    JOIN symbols s ON s.rowid=p.symbol_id
                    WHERE (p.target=? OR (p.short=? AND instr(s.name,'.')=0))
                    AND s.kind='call' AND p.scope<>''""",
                    (row["target"], row["target"].split(".")[-1]),
                ):
                    neighbours[caller] = None
            yield dict(row, related=related)

    rest = []
    for raw in keys:
        key = repo_plsql.lookup(raw)
        if not key:
            continue
        stream = _definitions(c, task, key)
        first = next(stream, None)
        if first:
            yield from emit(first, False)
            rest.append(stream)
    for stream in rest:
        for row in stream:
            yield from emit(row, False)
    # An unqualified call can resolve to another package. Keep all viable declarations.
    for key in neighbours:
        if key not in keys:
            for row in _definitions(c, task, key):
                if (row["path"], row["line"]) not in locations:
                    yield from emit(row, True)


def queue(c, task, keys):
    deferred = []
    for candidate in plans(c, task, keys):
        key = candidate["symbol"]
        if candidate["alias"]:
            _, path, line, _ = candidate["alias"]
            yield dict(path=path, line=line, reason="синоним PL · " + key)
        path = candidate["path"]
        yield dict(path=path, line=candidate["line"], reason="тело PL · " + key)
        for n, kind, _ in candidate["sites"]:
            if kind in CRITICAL or kind == "call":
                deferred.append(
                    dict(path=path, line=n, reason="участок PL · " + kind + " · " + key)
                )
    yield from deferred


def _identity(co, source, sha, ref=None):
    import re

    from . import routing

    config = co.sources.get(source, {}) if co else {}
    repository = (ref or {}).get("repository") or routing.slug(config.get("url", "")) or source
    branch = config.get("branch") or config.get("revision", "")
    if re.fullmatch("[a-f0-9]{40}|[a-f0-9]{64}", str(branch)):
        branch = ""
    if not isinstance(branch, str) or not re.fullmatch(r"[\w./-]+", branch):
        branch = ""
    if not routing.SLUG.fullmatch(repository):
        repository = source
    return dict(source=source, repository=repository, branch=branch, sha=sha)


def _assess(route, windows):
    """Every indexed location needs its own actual declaration, not just a matching name."""
    ids = []
    hits = set()
    seen_declaration = False
    path, n = route["path"], route["line"]
    for read in windows:
        if read["source"] != route["source"] or read["sha"] != route["sha"] or read["path"] != path:
            continue
        if (route["target"], n) in read["defs"]:
            seen_declaration = True
            ids.append(read["id"])
        for fact in read["facts"]:
            pair = fact["line"], fact["kind"]
            if pair in route["points"]:
                hits.add(pair)
                ids.append(read["id"])
                fact.update(symbol=route["target"], declaration=n)
    missing = route.pop("points") - hits
    alias = route.pop("alias", None)
    if alias:
        _, p, line, owner = alias
        alias_ids = [
            r["id"]
            for r in windows
            if r["path"] == p
            and r["sha"] == route["sha"]
            and r["source"] == route["source"]
            and any(
                f["kind"] == "alias" and f["line"] == line and f["symbol"] == owner
                for f in r["facts"]
            )
        ]
        if not alias_ids:
            route.update(state="pending", reason="Нужно прочитать определение синонима")
        ids.extend(alias_ids)
    if not seen_declaration:
        route.update(state="pending", reason="Нужно прочитать тело этой реализации")
    elif missing:
        route.update(
            state="pending",
            reason="Нужны строки с условиями или передачей суммы",
            missing_lines=sorted({line for line, _ in missing}),
        )
    if any(kind == "dynamic" for _, kind in hits | missing):
        route.update(
            state="blocked", reason="Динамический SQL или макрос требует фактической цели вызова"
        )
    route["receipts"] = list(dict.fromkeys(ids))
    return route


def audit(q, co, windows, wanted, required):
    import sqlite3
    from contextlib import closing

    from . import repo_sweep

    routes = []
    indexed = set()
    limits = []
    required = {repo_plsql.lookup(k): k for k in required}
    labels = {repo_plsql.lookup(k): k for k in wanted}
    for source, scan in q.get("sweeps", {}).items():
        sha = scan.get("sha", "")
        if (
            not co
            or scan.get("phase") != "ready"
            or co.catalog.get(source, {}).get("version") != sha
        ):
            continue
        indexed.add(source)
        try:
            db = repo_sweep.database(co.c, source, sha)
            if db.is_symlink() or not db.is_file():
                raise ValueError
            with closing(
                sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)
            ) as c:
                c.execute("PRAGMA trusted_schema=OFF")
                if c.execute("SELECT value FROM meta WHERE key='sha'").fetchone() != (sha,):
                    raise ValueError
                for row in plans(c, scan["task"], required):
                    symbol = row["symbol"]
                    route = dict(
                        _identity(co, source, sha),
                        symbol=labels.get(symbol, symbol),
                        required=not row["related"],
                        state="verified",
                        reason="Прочитано определение",
                        path=row["path"],
                        line=row["line"],
                        kind=row["kind"],
                        target=row["target"],
                        related=row["related"],
                        alias=row["alias"],
                        points={
                            (n, kind)
                            for n, kind, _ in row["sites"]
                            if kind in CRITICAL or kind == "call"
                        },
                    )
                    # Calls identify a possible path. Only require a missing call window when
                    # the target itself is a known alternative, not for unrelated utilities.
                    route["points"] -= {
                        (n, "call")
                        for n, k, target in row["sites"]
                        if k == "call"
                        and target not in required
                        and target.split(".")[-1] not in required
                    }
                    routes.append(_assess(route, windows))
        except (OSError, sqlite3.Error, ValueError, KeyError):
            limits.append(source + " · нет проверяемого индекса этого SHA")
    for read in windows:
        info = _identity(co, read["source"], read["sha"], read.get("ref"))
        for target, n in read["defs"]:
            for key, label in labels.items():
                if key not in {target, target.split(".")[-1]}:
                    continue
                if any(
                    r["source"] == info["source"]
                    and r["sha"] == info["sha"]
                    and r["path"] == read["path"]
                    and r["line"] == n
                    and r["symbol"] == label
                    for r in routes
                ):
                    continue
                if read["source"] in indexed and key in required:
                    continue
                routes.append(
                    dict(
                        info,
                        symbol=label,
                        required=key in required,
                        state="verified",
                        reason="Прочитано определение",
                        target=target,
                        path=read["path"],
                        line=n,
                        kind="method",
                        receipts=[read["id"]],
                    )
                )
        for fact in read["facts"]:
            if fact["kind"] == "dynamic":
                limits.append(
                    f"{read['path']}:{fact['line']} · динамическая цель вызова неизвестна"
                )
                for r in routes:
                    if (r["source"], r["sha"], r["path"]) == (
                        info["source"],
                        info["sha"],
                        read["path"],
                    ) and (fact["symbol"] in {"", r["target"]} or fact["declaration"] == r["line"]):
                        r.update(
                            state="blocked", reason="Нужна фактическая цель динамического вызова"
                        )
    for key, label in required.items():
        if not any(repo_plsql.lookup(r["symbol"]) == key for r in routes):
            routes.append(
                dict(
                    symbol=label,
                    required=True,
                    state="pending",
                    kind="unresolved",
                    reason="Не прочитано определение",
                    source="",
                    repository="",
                    branch="",
                    sha="",
                    path="",
                    line=0,
                    receipts=[],
                )
            )
    q["pl_routes"] = routes
    q["pl_facts"] = [f for r in windows for f in r["facts"]]
    q["pl_limits"] = list(dict.fromkeys(limits))
    q["pl_windows"] = [
        dict(
            _identity(co, r["source"], r["sha"], r.get("ref")),
            **{k: r[k] for k in ("path", "start", "last", "id")},
        )
        for r in windows
    ]
    return routes
