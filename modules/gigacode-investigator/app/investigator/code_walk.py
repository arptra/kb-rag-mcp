"""Plan one verifiable Git read at a time. Lexical joins are leads, never execution proof."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import NamedTuple

from . import routing
from .code_search import terms
from .trial import SHA

_PREFIX = "Обход кода · "
_TEST = re.compile(r"(?:^|/)(?:tests?/|fixtures?/|mocks?/|test_|[^/]*Test(?:Case|s)?\.)", re.I)
_NAME = r"[A-Za-z_][A-Za-z_0-9]{1,99}"
_CLASS = re.compile(rf"\b(?:class|interface|object|record|trait|enum)\s+({_NAME})")
_CALL = re.compile(rf"(?<![\w@])(?:({_NAME})\s*\.\s*)?({_NAME})\s*\(")
_TYPE = re.compile(r"(?<!\S)([\w.$<>\[\]?]+)\s+$")
_SKIP = routing._METHOD | set(
    "compareTo valueOf of if while for switch catch return throw super this when with len "
    "print str int range isinstance append add put map filter orElse orElseThrow collect "
    "requireNonNull".split()
)
_NON_TYPE = set("return new throw await yield if elif else while and or not".split())
_GENERIC = set(
    "run apply process accept handle execute call save send reject approve validate error "
    "debug warn info trace write read close build print format filter parse fetch find".split()
)
_LITERAL = re.compile(r""""(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|//.*|#.*|/\*.*?(?:\*/|$)""")


class _Row(NamedTuple):
    path: str
    line: int
    classes: tuple
    methods: tuple
    calls: tuple
    receipt: str


def _keys(text, required, directed=False):
    text = re.sub(r"(?:[\w+.-]+://|git@)\S+", " ", text)
    services, repos, methods, paths = routing._targets(text)
    keys = [f"{path}:{line}" if line else path for path, line in paths]
    # Lists like "классы LoanApi и ScheduledDebit" only label their first item.
    if (
        required
        or methods
        or paths
        or re.search(r"\b(?:классы|методы|функции|classes|methods|functions)\b", text, re.I)
    ):
        symbols = re.findall(
            r"(?<![\w./])([A-Z][a-z][A-Za-z0-9]*[A-Z][A-Za-z0-9]+)(?![\w/]|\.\w)", text
        )
        methods += [
            name
            for name in symbols
            if name not in services + repos
            and name.lower()
            not in {"bitbucket", "github", "gitlab", "gigacode", "deepseek", "postgresql"}
        ]
        for line in text.splitlines():
            if directed or re.search(r"\b(?:методы|функции|methods|functions)\b", line, re.I):
                methods += [
                    m
                    for m in re.findall(
                        r"(?<![\w./])([a-z][a-z0-9_]*[A-Z]\w+|[a-z]+_\w+)(?![\w/]|\.\w)", line
                    )
                    if m not in services + repos
                    and not m.endswith(("Id", "_id", "ID", "Key", "_key"))
                ]
    names = [
        m
        for m in methods
        if len(m) <= 200 and re.fullmatch(rf"(?:{_NAME}\.)*{_NAME}", m) and m not in _SKIP
    ]
    parts = {piece for m in names if "." in m for piece in m.split(".")[-2:]}
    keys += [m for m in names if m not in parts]
    return list(dict.fromkeys(keys))


def entries(q):
    """Operator directions newest first. The extracted keys confer no access."""
    texts = [
        *reversed(q.get("code_directions", ())),
        q.get("prior_code_hint") or q.get("code_hints") or "",
        q.get("quote") or "",
    ]
    return list(
        dict.fromkeys(
            key
            for text in dict.fromkeys([*texts, *q.get("source_symbols", [])])
            for key in _keys(text, q.get("code_required"), text in q.get("code_directions", ()))
        )
    )


def _usable(path):
    return routing.code_path(path) and not _TEST.search(path)


def _rows(event):
    job = event["action"]
    reading = job["action"] == "read"
    block = False
    for path, n, line in routing._ROW.findall(event["out"]):
        number = int(n)
        if reading and (path != job["path"] or not job["line"] <= number < job["line"] + 40):
            continue
        if not number or not _usable(path):
            continue
        if block and reading:
            _, sep, line = line.partition("*/")
            block = not sep
        line = line.strip()
        if reading and "/*" in line and "*/" not in line:
            block = True
        code = (
            ""
            if line.startswith(("*", "import ", "package ", "from "))
            else _LITERAL.sub(" ", line)
        )
        methods, calls = [], []
        for m in _CALL.finditer(code):
            receiver, name = m.groups()
            prefix = code[: m.start()]
            dtype = _TYPE.search(prefix)
            if not receiver and dtype and dtype[1] not in _NON_TYPE:
                methods.append(name)
            elif (
                name not in _SKIP
                and not re.match(r"^(?:get|set)[A-Z]", name)
                and not name[0].isupper()
                and (receiver or "").lower() not in routing._UTILITY
            ):
                calls.append(name)
        yield _Row(
            path, number, tuple(_CLASS.findall(code)), tuple(methods), tuple(calls), event["id"]
        )


def _matches(key, row):
    path, _, number = key.partition(":")
    if PurePosixPath(path).suffix.lower() in routing.CODE:
        return ("/" + row.path).endswith("/" + path) and (not number or int(number) == row.line)
    owner, _, name = key.rpartition(".")
    if owner:
        owner = owner.rsplit(".", 1)[-1]
        return name in row.methods and (
            owner == PurePosixPath(row.path).stem or owner in row.classes
        )
    return name in row.methods or name in row.classes


def _scope(rows, keys, start):
    # Neighbouring unrelated methods are often present within a read window.
    declarations = [r.line for r in rows if r.methods]
    focus = {r.line for r in rows if r.methods and any(_matches(key, r) for key in keys)}
    if declarations and not focus:
        focus.add(min(declarations, key=lambda n: abs(start + 4 - n)))
    active = True
    for row in rows:
        if row.methods:
            active = row.line in focus
        if active:
            yield row


def _groups(catalog, sources, evidence, q):
    groups = {}
    spent = 0
    for event in evidence:
        source = event.get("source")
        cfg = sources.get(source, {})
        version = catalog.get(source, {}).get("version")
        job = event.get("action", {})
        if (
            event.get("owner") != q["id"]
            or not event.get("git")
            or cfg.get("kind") != "git"
            or cfg.get("auto_reads") is False
            or not isinstance(version, str)
            or not SHA.fullmatch(version)
            or event.get("source_version", version) != version
            or job.get("revision", version) != version
            or job.get("action") not in ("search", "read")
        ):
            continue
        if not event.get("code") and event.get("version") != version:
            continue
        spent += int((event.get("artifact") or "").startswith(_PREFIX))
        groups.setdefault(source, []).append(event)
    opened = {}
    paths = routing._targets(routing._request(q))[3]
    for source, events in groups.items():
        reads = {}
        hits = []
        seen = set()
        for event in events:
            job = event["action"]
            if job["action"] == "read":
                seen.add((job["path"], job["line"]))
                if event.get("code") == 0 and (rows := list(_rows(event))):
                    reads[event["id"]] = rows
            else:
                seen.add(job["query"])
                if event.get("code") == 0:
                    hits.extend(
                        row
                        for row in _rows(event)
                        if not routing.harness_entry(sources[source], row.path, paths)
                    )
        if reads:
            opened[source] = (reads, hits, seen)
    return spent, groups, opened


def _walk(catalog, sources, evidence, q):
    """Rebuild the frontier from this question's same-checkout receipts on every call."""
    spent, groups, opened = _groups(catalog, sources, evidence, q)
    options = {}
    keys = entries(q)
    latest = (q.get("code_directions") or [""])[-1]
    priority = set(_keys(latest, True, directed=True)) if latest else set()
    remaining = [
        key
        for key in keys
        if not any(
            _matches(key, r)
            for reads, _, _ in opened.values()
            for rows in reads.values()
            for r in rows
        )
    ]
    for source, (reads, hits, seen) in opened.items():
        visited = {(r.path, r.line) for rows in reads.values() for r in rows}
        start = next(iter(reads))

        def offer(score, job, reason, important=False):
            target = job.get("query") or (job["path"], job["line"])
            if target in seen and not important:
                return
            job.update(source=source, artifact=(_PREFIX + reason)[:300])
            previous = options.get((source, target))
            if not previous or score > previous[0]:
                options[source, target] = (
                    score,
                    None if target in seen else job,
                    reason if important else "",
                )

        def read(score, path, n, reason, important=False):
            if (path, n) in visited:
                return
            offer(
                score,
                dict(action="read", path=path, line=max(1, n - 4)),
                f"{reason} · {path}:{n}",
                important,
            )

        for key in remaining:
            boost = 30 if key in priority else 0
            query = key.partition(":")[0]
            reason = f"{start} · точка входа {key}"
            for hit in hits:
                if _matches(key, hit):
                    read(
                        120 + boost, hit.path, hit.line, f"{hit.receipt} · точка входа {key}", True
                    )
                elif ":" in key and ("/" + hit.path).endswith("/" + query):
                    read(
                        120 + boost,
                        hit.path,
                        int(key.partition(":")[2]),
                        f"{hit.receipt} · точка входа {key}",
                        True,
                    )
            offer(110 + boost, dict(action="search", query=query), reason, True)

        # A broad text search can land on a comment or a preview screen.
        # Only follow another declaration when the very same search located
        # the first read and two of its words occur in the declared symbol.
        if q.get("code_required"):
            linked = {r.receipt for r in hits if (r.path, r.line) in visited}
            probes = {
                event["id"]: terms(event["action"]["query"]) - {"service", "handler", "process"}
                for event in groups[source]
                if event["id"] in linked and " " in event["action"].get("query", "")
            }
            for hit in hits:
                words = probes.get(hit.receipt)
                if not words or len(words) < 2:
                    continue
                for symbol in hit.classes + hit.methods:
                    if len(terms(symbol) & words) >= 2:
                        read(
                            88,
                            hit.path,
                            hit.line,
                            f"{hit.receipt} · другое объявление по запросу {symbol}",
                            True,
                        )
                        break

        bound = {
            (link["path"], link["line"])
            for event in groups[source]
            if event["id"] in reads
            for link in event.get("java_links", ())
            if link["kind"] == "CALLS"
        }
        for event in reversed(groups[source]):
            if event["id"] not in reads:
                continue
            rows = reads[event["id"]]
            scope = list(_scope(rows, keys, event["action"]["line"]))
            typed = set()
            for link in event.get("java_links", ()):
                kind, path, n = link["kind"], link["path"], link["line"]
                if (
                    kind not in {"CALLS", "OVERRIDES", "DECLARES"}
                    or not _usable(path)
                    or not any(r.line == link["at"] for r in scope)
                ):
                    continue
                name = link["signature"].rsplit("#", 1)[-1].partition("(")[0]
                if kind == "CALLS":
                    typed.add((link["at"], name))
                read(
                    105,
                    path,
                    n,
                    f"{event['id']} · javac {kind} {link['signature']}",
                    kind != "DECLARES",
                )

            for row in scope:
                for name in dict.fromkeys(row.calls + row.methods):
                    forward = name in row.calls
                    if (row.line, name) in typed:
                        continue
                    requested = any(key.rsplit(".", 1)[-1] == name for key in keys)
                    distinctive = len(name) >= 4 and name not in _SKIP and name not in _GENERIC
                    if not (distinctive or requested):
                        continue
                    direction = "реализация вызова" if forward else "вызывающий код и альтернативы"
                    reason = f"{row.receipt}:{row.line} · {direction} {name}"
                    # A qualified target or resolved javac dispatch is not
                    # evidence for every homonym in the checkout.
                    qualified = (row.path, row.line) in bound or any(
                        key.endswith("." + name) and _matches(key, row) for key in keys
                    )
                    for hit in hits:
                        if name in hit.methods:
                            if not forward and qualified and hit.path != row.path:
                                continue
                            label = "возможная реализация" if forward else "одноимённое объявление"
                            score = 97 if forward else 91
                        elif not forward and name in hit.calls:
                            label, score = "возможный вызов", 93
                        else:
                            continue
                        read(
                            score,
                            hit.path,
                            hit.line,
                            f"{row.receipt}:{row.line} → {hit.receipt} · {label} {name}",
                            distinctive,
                        )
                    if (
                        not forward
                        and not requested
                        and not q.get("code_required")
                        and len(name) < 6
                    ):
                        continue
                    offer(85 if forward else 70, dict(action="search", query=name), reason)
    return spent, sorted(options.values(), key=lambda option: -option[0])


def next_step(catalog, sources, evidence, q, *, fallback=False, permitted=None):
    """A normal Git action, still subject to coordinator policy, budget and deadline."""
    spent, options = _walk(catalog, sources, evidence, q)
    for _, job, reason in options:
        if not job:
            continue
        # Limit incidental exploration. Concrete open locations and explicit
        # code inspections are bounded by the coordinator's budget alone.
        if not reason and not q.get("code_required") and spent >= (8 if fallback else 5):
            continue
        action = {k: v for k, v in job.items() if k not in {"source", "artifact"}}
        if not permitted or permitted(job["source"], action):
            return job
    return None


def pending(catalog, sources, evidence, q):
    """Describe one known gap. An empty result never implies repository-wide coverage."""
    _, options = _walk(catalog, sources, evidence, q)
    reason = next((reason for _, _, reason in options if reason), "")
    return ("Не проверено в исходниках: " + reason)[:300] if reason else ""


def comparisons(reads, q):
    """Group competing declarations by checkout. Lexical calls alone don't resolve dispatch."""
    declarations, callers, resolved = {}, {}, {}
    wanted = {key.rsplit(".", 1)[-1] for key in entries(q)}
    for event in reads:
        if not event.get("git") or event["action"]["action"] != "read":
            continue
        group = (event["source"], event["version"])
        for row in _rows(event):
            loc = (row.path, row.line)
            for name in row.methods:
                if name in wanted or (
                    name not in _GENERIC and name not in _SKIP and len(name) >= 4
                ):
                    declarations.setdefault((*group, name), {})[loc] = event["id"]
            for name in row.calls:
                callers.setdefault((*group, name), {})[loc] = event["id"]
        for link in event.get("java_links", ()):
            if link["kind"] == "CALLS":
                name = link["signature"].rsplit("#", 1)[-1].partition("(")[0]
                resolved.setdefault((*group, name), set()).add((link["path"], link["line"]))
    result = []
    for key, sites in declarations.items():
        if len({path for path, _ in sites}) < 2:
            continue
        result.append(
            {
                "name": key[2],
                "source": key[0],
                "version": key[1],
                "definitions": [
                    dict(path=path, line=n, id=i, linked=(path, n) in resolved.get(key, ()))
                    for (path, n), i in sites.items()
                ],
                "callers": [
                    dict(path=path, line=n, id=i) for (path, n), i in callers.get(key, {}).items()
                ],
            }
        )
    return result
