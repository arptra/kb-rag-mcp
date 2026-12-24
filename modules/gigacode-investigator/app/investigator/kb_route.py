"""Follow typed, same-provider references from the corporate KB.

The KB returns bounded excerpts. Neither an excerpt nor a symbol extracted from
a document is source code or an observation of an operation.
"""

from __future__ import annotations

import json
import re

from . import mcp_recovery, repo_plsql, scm_read, stand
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
        if not isinstance(obj, dict) or obj.get("error"):
            continue
        if field == "services" and obj.get("status") == "needs_service":
            services = []
            for item in _items(obj, "candidate_services"):
                if item.get("module_state", "active") == "active" and (sid := _id(item.get("id"))):
                    title = item.get("name")
                    services.append(
                        dict(id=sid, name=clean(title[:140]) if isinstance(title, str) else "")
                    )
                    if len(services) >= 64:
                        break
            return dict(status="needs_service", candidate_services=services)
        if not isinstance(obj.get(field), list):
            continue
        record = {field: []}
        if field == "services":
            record["status"] = "ready"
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
        if not isinstance(data, dict) or data.get("error"):
            continue
        params = job.get("arguments", {})
        index = _id(data.get("index_id", params.get("index_id", "default")))
        if not index or ("index_id" in params and index != params["index_id"]):
            continue
        if tool in _READ and any(
            params.get(k) is not None and params[k] != data.get(k)
            for k in ("chunk_id", "document_id", "page_id")
        ):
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


def _graph(q, rows, name):
    from .routing import _DOMAIN

    graph = {
        r["id"]: r
        for r in rows
        if r["source"] == name
        and r["action"].get("action") == "call"
        and r["action"].get("tool") == "kb_system_graph"
    }
    blocked = any(
        r["code"]
        and re.search(
            r"\b(401|403|forbidden|denied|unauthorized)\b",
            str(r.get("error") or r.get("out")),
            re.I,
        )
        for r in graph.values()
    )
    attempted = {r["action"]["arguments"].get("start_service"): r for r in graph.values()}
    options = {}
    responses = list(_objects(graph.values(), name))
    ready = {
        rid
        for rid, _, data, _ in responses
        if data.get("status") == "ready"
        and any(item.get("role") == "root" for item in _items(data, "services"))
    }
    for ref, _, data, _index in responses:
        if data.get("status") != "needs_service":
            continue
        feature = graph[ref]["action"]["arguments"].get("feature")
        if not isinstance(feature, str) or not feature.strip():
            continue
        text = feature + " " + q["quote"]
        keywords = terms(text)
        for pattern, english in _DOMAIN:
            if re.search(r"\b(?:" + pattern + ")", text, re.I):
                keywords.update(english.split())
        for item in _items(data, "candidate_services"):
            sid = _id(item.get("id"))
            if not sid or item.get("module_state", "active") != "active":
                continue
            title = item.get("name", "")
            title = title if isinstance(title, str) else ""
            matches = keywords & terms(sid + " " + title)
            explicit = bool(re.search(r"(?<![\w.-])" + re.escape(sid) + r"(?![\w.-])", text, re.I))
            score = 100 * explicit + len(matches)
            reason = (
                "явно назван"
                if explicit
                else "совпадения: " + ", ".join(sorted(matches))
                if score
                else "нет совпадений"
            )
            status = (
                "доступ запрещён" if blocked else "кандидат" if score else "недостаточно оснований"
            )
            if not blocked and sid in attempted:
                result = attempted[sid]
                state = (
                    "ошибка"
                    if result["code"]
                    else "получен корневой маршрут"
                    if result["id"] in ready
                    else "маршрут не подтверждён"
                )
                status = f"{result['id']} · {state}"
            options[sid] = (
                score,
                feature,
                dict(source=name, ref=ref, id=sid, name=title, reason=reason, status=status),
            )
    return sorted(options.values(), key=lambda entry: -entry[0])


def _chunks(data, index, doc):
    rows = data.get("chunk_ids", data.get("chunks", []))
    if not isinstance(rows, list):
        return []
    result = []
    for row in rows:
        if isinstance(row, dict):
            if row.get("index_id", index) != index or row.get("document_id", doc) != doc:
                continue
            row = row.get("chunk_id")
        if cid := _id(row):
            result.append(cid)
    return result


def _symbols(co, text):
    for token in repo_plsql.hints("PL+ " + text):
        if (
            re.fullmatch(r"[a-zA-Z_]{2,80}(?:\.[a-zA-Z_]{2,80})?", token)
            and ("_" in token or "." in token)
            and not (co.production and co.scope.contains(token))
        ):
            yield token


def _manifest(data, index, doc):
    ids = _chunks(data, index, doc)
    count = data.get("chunk_count")
    raw = data.get("chunk_ids", data.get("chunks"))
    if type(count) is int and count > 0 and count == len(ids) == len(set(ids)) == len(raw):
        return ids
    return []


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
    follow = []
    targets = {}
    for ref, tool, data, index in _objects(rows, name):
        if tool == "kb_system_graph":
            if data.get("status") != "ready":
                continue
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
            if not (doc := _id(data.get("document_id"))):
                continue
            partial = data.get("truncated") is True
            if tool == "kb_get_document":
                opened[index, doc] = partial
            if (
                partial
                or tool == "kb_get_chunk"
                or data.get("linked_documents")
                or data.get("related_documents")
            ):
                chunks = _chunks(data, index, doc)
                if cid := _id(data.get("next_chunk_id")):
                    chunks.append(cid)
                for cid in chunks:
                    follow.append(
                        (
                            "kb_get_chunk",
                            dict(chunk_id=cid),
                            ref + " · продолжение документа",
                            index,
                        )
                    )
                for key in ("linked_documents", "related_documents"):
                    for link in _items(data, key):
                        if link.get("index_id", index) != index:
                            continue
                        for field in ("document_id", "page_id"):
                            if linked := _id(link.get(field)):
                                follow.append(
                                    (
                                        "kb_get_document",
                                        {field: linked},
                                        ref + " · явная ссылка",
                                        index,
                                    )
                                )
                                break
            if partial and not _manifest(data, index, doc):
                text = data.get("content", data.get("text"))
                symbol = next(_symbols(co, text), "") if isinstance(text, str) else ""
                if symbol:
                    targets.setdefault((index, doc), (ref, "Исключения " + symbol))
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
        if tool not in tools or mcp_recovery.acl_blocked(tool, args, rows):
            return
        if tool == "kb_system_graph" and not mcp_recovery.approved(source, tool, tools[tool]):
            return
        props = tools[tool].get("schema", {}).get("properties", {})
        if index != "default" or tool == "kb_search_index":
            args = dict(args, index_id=index)
        if (
            not set(args) <= props.keys()
            or not set(tools[tool]["schema"].get("required", [])) <= args.keys()
        ):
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
        seen.append((tool, args))

    for _, feature, candidate in _graph(q, rows, name)[:2]:
        if candidate["status"] == "кандидат":
            offer(
                "kb_system_graph",
                dict(feature=feature, start_service=candidate["id"]),
                candidate["ref"] + " · кандидат графа, " + candidate["reason"],
            )
    for args in follow:
        offer(*args)
    ranked = sorted(docs, key=lambda key: -docs[key]["score"])
    for idx, doc in ranked:
        row = docs[idx, doc]
        if (idx, doc) not in opened and len(docs) > 1 and not row["score"]:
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
                if opened.get((idx, doc)) or score or len(row["chunks"]) == 1:
                    offer(
                        "kb_get_chunk",
                        {"chunk_id": chunk},
                        row["ref"] + " · фрагмент первоисточника",
                        idx,
                    )
    for (idx, doc), (ref, query) in targets.items():
        if opened.get((idx, doc), True):
            tool = "kb_search" if idx == "default" and "kb_search" in tools else "kb_search_index"
            offer(tool, dict(query=query), ref + " · поиск исключений в том же индексе", idx)
    if "kb_search_index" in tools:
        for idx, ref in services.items():
            offer(
                "kb_search_index",
                {"query": _search_terms(co, q)},
                ref + " · индекс сервиса из графа",
                idx,
            )
    return offered


def full_receipt(co, q, row):
    """The context window can cut a valid JSON reply in the middle."""
    if len(row["out"]) in {1800, 12000} and hasattr(co.c, "rows"):
        original = next((r for r in co.c.rows(q["id"]) if r["id"] == row["id"]), None)
        receipt = co.c.receipt(original) if original else None
        if receipt:
            return dict(row, out=receipt["out"])
    return row


def _revision(data):
    for field in ("revision_id", "source_version", "page_version", "version"):
        value = data.get(field)
        if type(value) is int and 0 <= value <= 10**15:
            value = str(value)
        if _id(value):
            return field + "=" + value
    return ""


def _significant(text, token):
    # Standalone table names, flags and example constants remain search hints.
    if re.search(
        r"(?:поле|таблиц\w*|констант\w*|флаг|параметр|column|table)\s+[`«\[]?"
        + re.escape(token)
        + r"\b",
        text,
        re.I,
    ):
        return False
    return "." in token or bool(
        re.search(
            r"(?:обработчик|процедур|рассчит|расч[её]т|сумм|вызыв|возвращ|формир|функци|исключени|альтернатив|procedure|function|call)[^\n.!?]{0,92}\b"
            + re.escape(token)
            + r"\b|\b"
            + re.escape(token)
            + r"\s*\(",
            text,
            re.I,
        )
    )


def collect_symbols(co, q):
    """A doc can be used for navigation even when its coverage is insufficient for proof."""
    old = q.get("source_symbols", [])
    symbols = dict.fromkeys(old)
    old_required = q.get("required_symbols", [])
    required = dict.fromkeys(old_required)
    docs, graph, gaps = {}, [], []
    single = len(co.c.questions()) == 1
    rows = [
        full_receipt(co, q, r)
        for r in co.evidence(q)
        if r["action"].get("action") == "call"
        and r["action"].get("tool") in TOOLS
        and (single or r["owner"] == q["id"])
    ]
    for name, src in co.sources.items():
        if src["kind"] != "mcp":
            continue
        graph.extend(item for _, _, item in _graph(q, rows, name))
        for ref, tool, data, index in _objects(rows, name):
            if tool not in _READ:
                continue
            doc = _id(data.get("document_id"))
            chunk = _id(data.get("chunk_id")) if tool == "kb_get_chunk" else ""
            text = data.get("content" if tool == "kb_get_document" else "text")
            if (
                not doc
                or not isinstance(text, str)
                or not text.strip()
                or (tool == "kb_get_chunk" and not chunk)
            ):
                continue
            found = (
                list(_symbols(co, text))
                if q.get("plsql_only") and src.get("auto_reads", True)
                else []
            )
            docs[ref] = dict(
                source=name,
                index_id=index,
                document_id=doc,
                chunk_id=chunk,
                version=_revision(data),
                tool=tool,
                truncated=data.get("truncated") is True,
                complete=data.get("truncated") is False,
                symbols=found,
                manifest=_manifest(data, index, doc) if not chunk else [],
            )
            for token in found:
                symbols.setdefault(token, None)
                if _significant(text, token):
                    required.setdefault(token, None)
    for row in rows:
        if row["action"].get("tool") in _READ and not row["code"] and row["id"] not in docs:
            gaps.append(f"{row['id']} · не удалось проверить привязку или полноту первоисточника")
    for ref, item in docs.items():
        if not item["truncated"]:
            continue
        matching = {
            r["chunk_id"]
            for r in docs.values()
            if r["complete"]
            and item["version"]
            and all(item[k] == r[k] for k in ("source", "index_id", "document_id", "version"))
        }
        item["covered"] = (
            "" in matching
            or item["chunk_id"] in matching
            or bool(item["manifest"] and set(item["manifest"]) <= matching)
        )
        if not item["covered"]:
            gaps.append(
                f"{ref} · {item['index_id']}/{item['document_id']} · первоисточник усечён, "
                "исключения и продолжение той же версии проверены не полностью"
            )
    q["graph_candidates"] = graph
    q["document_gaps"] = gaps
    q["requirement_reads"] = docs
    q["required_symbols"] = list(required)
    q["source_symbols"] = list(symbols)
    return old != q["source_symbols"] or old_required != q["required_symbols"]


def gap(q):
    return next(iter(q.get("document_gaps", [])), "")


def narrative(q):
    lines = []
    for row in q.get("graph_candidates", []):
        lines.append(
            f"{row['ref']} · {row['source']} · кандидат графа {row['id']} · "
            f"{row['status']} ({row['reason']})."
        )
    for ref, item in q.get("requirement_reads", {}).items():
        if "document_id" not in item:
            continue
        chunk = " · фрагмент " + item["chunk_id"] if item["chunk_id"] else ""
        version = item["version"] or "версия документа не указана"
        state = " · все части этой версии получены" if item.get("covered") else ""
        lines.append(
            f"{ref} · {item['source']} · индекс {item['index_id']} · "
            f"документ {item['document_id']}{chunk} · {version}{state}."
        )
    return lines + q.get("document_gaps", [])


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
