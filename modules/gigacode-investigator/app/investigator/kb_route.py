"""Follow typed, same-provider references from the corporate KB.

The KB returns bounded excerpts. Neither an excerpt nor a symbol extracted from
a document is source code or an observation of an operation.
"""

from __future__ import annotations

import json
import re

from . import repo_plsql, scm_read, stand
from .code_search import terms

_SEARCH = {"kb_search", "kb_search_versions", "kb_search_index"}
_READ = {"kb_get_document", "kb_get_chunk"}
TOOLS = _SEARCH | _READ | {"kb_system_graph"}
_ID = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,179}")


def _id(value):
    return value if isinstance(value, str) and _ID.fullmatch(value) and ".." not in value else ""


def references(tool, objects):
    """Preserve typed relationships before large search/graph replies are clipped for the model."""
    from .common import clean

    if tool not in _SEARCH | {"kb_system_graph"}:
        return {}
    field = "services" if tool == "kb_system_graph" else "results"
    for obj in objects:
        if not isinstance(obj, dict) or not isinstance(obj.get(field), list) or obj.get("error"):
            continue
        record = {field: []}
        if "index_id" in obj:
            record["index_id"] = _id(obj["index_id"])
        if field == "services" and obj.get("status") != "ready":
            return {}
        for item in _items(obj, field):
            if field == "services":
                route = item.get("index_route")
                if (
                    item.get("role") == "root"
                    and isinstance(route, dict)
                    and (idx := _id(route.get("index_id")))
                ):
                    record[field].append(dict(role="root", index_route=dict(index_id=idx)))
            elif doc := _id(item.get("document_id")):
                hit = dict(document_id=doc, chunk_id=_id(item.get("chunk_id")))
                if "index_id" in item:
                    hit["index_id"] = _id(item["index_id"])
                for key in ("title", "heading_path", "excerpt"):
                    if isinstance(item.get(key), str):
                        hit[key] = clean(item[key][:400])
                record[field].append(hit)
            if len(record[field]) >= 64:
                break
        return record
    return {}


def _objects(rows, name):
    for e in rows:
        job = e["action"]
        tool = job.get("tool")
        if e["source"] != name or job["action"] != "call" or tool not in TOOLS or e["code"]:
            continue
        try:
            data = e.get("kb_refs") or json.loads(e["out"])
        except (ValueError, RecursionError):
            continue
        if not isinstance(data, dict):
            continue
        params = job.get("arguments", {})
        index = _id(data.get("index_id", params.get("index_id", "default")))
        if not index or ("index_id" in params and index != params["index_id"]):
            continue
        yield e["id"], tool, data, index


def _items(data, key):
    rows = data.get(key)
    if isinstance(rows, list):
        yield from (item for item in rows if isinstance(item, dict))


def _search_terms(co, q):
    text = q["quote"]
    return co.scope.initial(text) if getattr(co, "production", False) else text[:230]


def _match(text, item):
    keys = terms(text)
    relevant = " ".join(
        item[k] for k in ("title", "heading_path", "excerpt") if isinstance(item.get(k), str)
    )
    return len(keys & terms(relevant))


def candidates(co, q, name, tools, rows):
    """Return eligible, previously unrequested reads in relevance order."""
    if not TOOLS.intersection(tools):
        return []
    source = co.sources[name]
    seen = [
        (r["action"].get("tool"), r["action"].get("arguments", {}))
        for r in rows
        if r["source"] == name and r["action"]["action"] == "call"
    ]
    opened, docs, services = {}, {}, {}
    for ref, tool, data, index in _objects(rows, name):
        if tool == "kb_system_graph":
            for item in _items(data, "services"):
                route = item.get("index_route")
                if (
                    isinstance(route, dict)
                    and item.get("role") == "root"
                    and (idx := _id(route.get("index_id")))
                ):
                    services[idx] = ref
            continue
        if tool in _READ:
            if (doc := _id(data.get("document_id"))) and tool == "kb_get_document":
                opened[index, doc] = data.get("truncated") is True
            continue
        for item in _items(data, "results"):
            doc = _id(item.get("document_id"))
            idx = _id(item.get("index_id", index))
            if not doc or idx != index:
                continue
            level = _match(q["quote"], item)
            key = idx, doc
            if key not in docs:
                docs[key] = dict(ref=ref, score=level, chunks={})
            docs[key]["score"] = max(level, docs[key]["score"])
            if chunk := _id(item.get("chunk_id")):
                docs[key]["chunks"][chunk] = level

    offered = []

    def offer(tool, args, why, index="default"):
        if tool not in tools:
            return
        props = tools[tool].get("schema", {}).get("properties", {})
        if index != "default" or tool == "kb_search_index":
            args = dict(args, index_id=index)
        if not set(args) <= props.keys():
            return
        if any(
            t == tool
            and all(a.get(k) == v for k, v in args.items())
            and a.get("index_id", "default") == index
            for t, a in seen
        ):
            return
        job = dict(action="call", tool=tool, arguments=args)
        if not stand.permitted(source, job, tools[tool]):
            return
        if getattr(co, "production", False) and not co.permitted(name, job):
            return
        offered.append(dict(job, source=name, artifact=why))

    ranked = sorted(docs, key=lambda key: -docs[key]["score"])
    for idx, doc in ranked:
        row = docs[idx, doc]
        if len(docs) > 1 and not row["score"]:
            continue
        if (idx, doc) not in opened:
            offer(
                "kb_get_document",
                {"document_id": doc},
                row["ref"] + " · первоисточник из выдачи",
                idx,
            )
        if opened.get((idx, doc)) or "kb_get_document" not in tools:
            for chunk, score in sorted(row["chunks"].items(), key=lambda pair: -pair[1]):
                if score or len(row["chunks"]) == 1:
                    offer(
                        "kb_get_chunk",
                        {"chunk_id": chunk},
                        row["ref"] + " · фрагмент первоисточника",
                        idx,
                    )
    if "kb_search_index" in tools:
        for idx, ref in services.items():
            offer(
                "kb_search_index",
                {"query": _search_terms(co, q)},
                ref + " · индекс сервиса из графа",
                idx,
            )
    return offered


def collect_symbols(co, q):
    """Extract only code identifiers. Never execute a suggested action or URL from KB text."""
    if not q.get("plsql_only"):
        return False
    old = q.get("source_symbols", [])
    symbols = dict.fromkeys(old)
    docs = {}
    rows = co.evidence(q)
    if len(co.c.questions()) != 1:
        rows = [row for row in rows if row["owner"] == q["id"]]
    for name, src in co.sources.items():
        if src["kind"] != "mcp" or not src.get("auto_reads", True):
            continue
        for ref, tool, data, _ in _objects(rows, name):
            if tool not in _READ:
                continue
            text = data.get("content" if tool == "kb_get_document" else "text")
            if not isinstance(text, str) or not text.strip():
                continue
            docs[ref] = dict(tool=tool, truncated=data.get("truncated") is True)
            for token in repo_plsql.hints("PL+ " + text):
                if (
                    not re.fullmatch(r"[a-zA-Z_]{2,80}(?:\.[a-zA-Z_]{2,80})?", token)
                    or ("_" not in token and "." not in token)
                    or (co.production and co.scope.contains(token))
                ):
                    continue
                symbols.setdefault(token, None)
                docs[ref].setdefault("symbols", []).append(token)
    q["requirement_reads"] = docs
    q["source_symbols"] = list(symbols)
    return old != q["source_symbols"]


async def prime(co, q):
    """Supply the search key that code-only routing otherwise skips on this incident."""
    if not q.get("plsql_only") or not co.guided:
        return False
    rows = co.evidence(q)
    known = {row["source"] for row in rows if row["action"].get("tool") in _SEARCH}
    # With no local checkout or file-read provider, look for a resolved service
    # and its repository-scoped index rather than waiting for a model to guess one.
    tool = "kb_search"
    param = "query"
    if known:
        if scm_read.available(co) or any(
            r["action"].get("tool") == "kb_system_graph" for r in rows
        ):
            return False
        tool, param = "kb_system_graph", "feature"
    for name, entry in sorted(
        co.catalog.items(), key=lambda pair: (pair[0] != "corporate-kb", pair[0])
    ):
        source = co.sources[name]
        tools = entry.get("tools", {})
        if source["kind"] != "mcp" or not source.get("auto_reads", True) or tool not in tools:
            continue
        job = dict(action="call", tool=tool, arguments={param: _search_terms(co, q)})
        if not stand.permitted(source, job, tools[tool]) or not co.permitted(name, job):
            continue
        if await co.checks(
            q,
            {"checks": [dict(job, source=name, artifact="Бизнес-правило и имена процедур PL+")]},
            exploratory=True,
        ):
            return True
    return False
