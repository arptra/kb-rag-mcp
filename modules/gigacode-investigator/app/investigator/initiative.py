"""Small, auditable next steps when the model cannot drive the harness."""

import json
import re
from collections import defaultdict

from . import experiments, itinerary, kb_route
from .common import digest, dump
from .discovery import READ_VERBS, WRITE_VERBS, words

GUIDANCE = """
operator_prompt и code_hints содержат неподтверждённые ориентиры. У тебя нет прямого
доступа к инструментам. Координатор сам вызовет их по checks. Смотри access и catalog.
Не объявляй источник недоступным по своему опыту. Разделяй ошибку запроса, отсутствие
строк и отсутствие вызова. Передай имя источника и точные поля схемы. Сначала получи
первичный документ, код и запись исходной операции, затем предложи различающий тест
с контролем. После ошибки измени конкретный аргумент или источник. Если передано repair,
отдай ровно один исправленный checks с реальными аргументами из входа либо назови одно
недостающее поле. Не повторяй вывод и не подменяй проверку новой гипотезой.
"""

_DENIAL = re.compile(
    r"недоступ|нет (?:\w+ ){0,3}доступ|отсутствует доступ|не (?:умею|могу|уда[её]тся|получилось|удалось)"
    r".{0,80}(?:доступ|проч|чита|инструмент|выз|подключ|mcp|мсп|клонир|запуст)"
    r"|(?:инструмент|доступ|mcp|мсп).{0,60}(?:отсутств|не (?:пред|настро|подключ|работ))"
    r"|access denied|no access|unavailable|(?:can't|cannot|unable to).{0,40}(?:tool|access|call|read)",
    re.I,
)
_SEARCH = {
    "query",
    "q",
    "question",
    "term",
    "text",
    "keywords",
    "keyword",
    "search",
    "searchtext",
    "searchquery",
    "searchterm",
    "querytext",
    "searchstring",
}
_KB = {"kb", "docs", "documents", "knowledge", "wiki", "rag", "confluence", "article", "policy"}
_UNSAFE = {
    "shell",
    "cmd",
    "command",
    "sql",
    "script",
    "path",
    "file",
    "uri",
    "url",
    "host",
    "password",
    "secret",
    "token",
    "authorization",
    "apikey",
    "privatekey",
    "keyfile",
    "headers",
    "auth",
    "credentials",
    "body",
    "payload",
}


def denial(value):
    return bool(isinstance(value, str) and _DENIAL.search(value))


def access(evidence):
    """Report transport outcomes separately from relevance or evidentiary value."""
    stats = {}
    for e in evidence:
        if e["action"]["action"] in {"clone", "describe", "test"}:
            continue
        row = stats.setdefault(e["source"], dict(data=0, empty=0, errors=0))
        state = "errors" if e["code"] else "data" if experiments.meaningful(e) else "empty"
        row[state] += 1
        row["last"] = e["id"]
    return stats


def _named(name, text):
    return bool(re.search(r"(?<![\w-])" + re.escape(name) + r"(?![\w-])", text, re.I))


def _arg(key, prop, text, anchors, query, named):
    if not isinstance(prop, dict) or words(key) & _UNSAFE:
        return None
    kind = prop.get("type", "string")
    norm = itinerary.field(key)
    if kind not in ("string", "integer") or norm in _UNSAFE:
        return None
    values = set(
        re.findall(
            r"""(?<!\w)["']?"""
            + re.escape(key)
            + r"""["']?\s*[:=]\s*["']?([\w][\w.-]{0,119})(?=["'\s,;)}\]]|$)""",
            text,
            re.I,
        )
    )
    values = {v.rstrip(".") for v in values}
    if norm in anchors:
        values.add(str(anchors[norm]))
    if len(values) > 1:
        return None
    if norm in _SEARCH:
        value = next(iter(values), query)
    elif named or norm in anchors:
        value = next(iter(values), None)
    else:
        return None
    if not value:
        return None
    if kind == "integer":
        if not re.fullmatch(r"0|[1-9][0-9]{0,17}", value):
            return None
        value = int(value)
    if "enum" in prop and (not isinstance(prop["enum"], list) or value not in prop["enum"]):
        return None
    return value


def document_id(evidence, source, text=""):
    """Follow a single unambiguous result within the KB that returned it."""
    for e in reversed(evidence):
        job = e["action"]
        if (
            e["source"] != source
            or e["code"]
            or not (job["action"] == "search" or words(job.get("tool", "")) & {"search", "find"})
        ):
            continue
        try:
            body = json.loads(e["out"])
        except (ValueError, RecursionError):
            continue
        if isinstance(body, dict):
            body = next(
                (body[k] for k in ("results", "items", "documents", "hits") if k in body), [body]
            )
        if isinstance(body, list) and len(body) > 1:
            # Follow one result only if its title is a uniquely strong match.
            def terms(line):
                return set(re.findall(r"[\w-]{4,60}", line.casefold()))

            keywords = terms(text)
            scored = []
            for item in body:
                if isinstance(item, dict):
                    title = item.get("title") or item.get("name") or ""
                    if isinstance(title, str):
                        scored.append((len(keywords & terms(title)), item))
            scored.sort(key=lambda pair: pair[0], reverse=True)
            if len(scored) < 2 or scored[0][0] < 2 or scored[0][0] == scored[1][0]:
                return
            body = [scored[0][1]]
        if isinstance(body, list) and len(body) == 1 and isinstance(body[0], dict):
            row = body[0]
            key = next(
                (
                    row[k]
                    for k in ("document_id", "documentId", "pageId", "page_id", "id")
                    if k in row
                ),
                None,
            )
            if type(key) in (str, int) and re.fullmatch(r"[\w-]{1,120}", str(key)):
                return str(key)
        break


def candidates(co, q, *, fallback):
    evidence = co.evidence(q)
    text = q.get("code_hints") or q["quote"]
    anchored = itinerary.anchors({"quote": text})
    specific = []
    single = not any(e["owner"] == "*" for e in evidence) or len(co.c.questions()) == 1
    for e in evidence:
        if e["owner"] == "*" and not single:
            continue
        if (
            len(e["out"]) == 1800
            and e["action"]["action"] in {"search", "call"}
            and co.sources[e["source"]]["kind"] == "mcp"
        ):
            # Read the full local receipt. The model window often cuts a JSON list in half.
            row = next((r for r in co.c.rows(q["id"]) if r["id"] == e["id"]), None)
            if row:
                e = dict(e, out=co.c.receipt(row)["out"])
        specific.append(e)
    issues = set(re.findall(r"(?<![\w-])[A-Z][A-Z0-9_]{1,14}-[1-9]\d{0,10}(?![\w-])", text))
    used = defaultdict(list)
    for e in evidence:
        if e["action"]["action"] == "call":
            used[e["source"], e["action"]["tool"]].append(e)
    query = " ".join(re.findall(r"[\w-]{3,48}", q["quote"])[:14])
    if getattr(co, "production", False):
        query = co.scope.initial(query)
    choices, missing = [], []
    names = defaultdict(set)
    for name, entry in co.catalog.items():
        for tool in entry.get("tools", {}):
            names[tool].add(name)
    for name, entry in sorted(co.catalog.items()):
        source = co.sources[name]
        if not source.get("auto_reads", True):
            continue
        if (
            fallback
            and not getattr(co, "production", False)
            and not q.get("active")
            and not q.get("data_path", {}).get("binding", {}).get("ambiguous")
        ):
            if source["kind"] in {"history_files", "lookup"} or (
                source.get("role") == "history" and source.get("tool")
            ):
                if not any(
                    e["source"] == name and e["action"]["action"] == "lookup" for e in evidence
                ):
                    term = q.get("operation") or anchored.get("operation")
                    if not term and source["kind"] == "history_files" and len(anchored) == 1:
                        term = next(iter(anchored.values()))
                    if term:
                        choices.append(
                            (
                                1,
                                dict(
                                    source=name,
                                    action="lookup",
                                    query=term,
                                    artifact="Поиск записи по идентификатору",
                                ),
                            )
                        )
        if source["kind"] != "mcp":
            continue
        tools = entry.get("tools", {})
        choices.extend((-1, job) for job in kb_route.candidates(co, q, name, tools, specific))
        if source.get("read_tool") and source.get("read_tool") not in tools:
            doc = document_id(specific, name, text)
            if doc and not any(
                e["source"] == name and e["action"].get("path") == doc for e in evidence
            ):
                choices.append(
                    (
                        1,
                        dict(
                            source=name,
                            action="read",
                            path=doc,
                            artifact="Чтение документа из выдачи",
                        ),
                    )
                )
            continue
        for tool, info in sorted(entry.get("tools", {}).items()):
            if tool in {"kb_get_document", "kb_get_chunk"}:
                # Both document_id and page_id are optional in the published schema.
                # Use the exact reference and index from the successful search instead.
                continue
            tokens = words(tool)
            if tokens & WRITE_VERBS or not tokens & READ_VERBS or info.get("database"):
                continue
            named = _named(tool, text)
            kb = bool(words(source["server"] + "_" + tool) & _KB)
            search = bool(tokens & {"search", "find"})
            previous = used.get((name, tool), [])
            term = query
            if previous:
                first = previous[0]
                if (
                    not fallback
                    or not kb
                    or not search
                    or len(previous) != 1
                    or first["code"]
                    or experiments.meaningful(first)
                    or co.history(name, {"action": "call", "tool": tool})
                ):
                    continue
                # One empty KB search may be too broad. Use a short expression from the
                # complaint, not the failed planner query or its restatement.
                terms = [
                    v
                    for v in re.findall(r"[^\W\d_]{4,48}", q["quote"])
                    if v.casefold()
                    not in {
                        "почему",
                        "проверь",
                        "найди",
                        "посмотри",
                        "можно",
                        "через",
                        "после",
                        "когда",
                        "нужно",
                    }
                ]
                term = " ".join(dict.fromkeys(terms[:4]))
                if getattr(co, "production", False):
                    term = co.scope.topic(term)
                if not term or any(
                    isinstance(v, str) and v.casefold().strip() == term.casefold()
                    for v in first["action"].get("arguments", {}).values()
                ):
                    continue
            if len(names[tool]) > 1 and named:
                selected = [
                    s
                    for s in names[tool]
                    if _named(s, text) or _named(co.sources[s]["server"], text)
                ]
                if len(selected) == 1 and name not in selected:
                    continue
                if len(selected) != 1:
                    missing.append(
                        f"Для {tool} уточнить сервер из каталога ({', '.join(sorted(names[tool]))})."
                    )
                    continue
            schema = info["schema"]
            props = schema.get("properties", {})
            required = schema.get("required", [])
            if not isinstance(props, dict) or not isinstance(required, list):
                continue
            if co.history(name, {"action": "call", "tool": tool}):
                # Typed joins and pre-registered outcome probes have their own budgets.
                if (
                    not named
                    or q.get("active")
                    or q.get("data_path", {}).get("route")
                    or q.get("data_path", {}).get("binding", {}).get("ambiguous")
                    or len(q.get("data_path", {}).get("steps", [])) >= co.cfg.get("join_budget", 8)
                ):
                    continue
            doc = None
            if (
                kb
                and not search
                and tokens & {"read", "get", "fetch"}
                and tokens & {"document", "article", "page"}
            ):
                doc = document_id(specific, name, text)
            issue = (
                len(issues) == 1
                and "jira" in words(source["server"] + "_" + tool)
                and tokens & {"get", "read", "fetch"}
                and tokens & {"issue", "ticket"}
                and (named or re.search(r"(?i)\bjira\b|/browse/|\bтикет\w*", text))
            )
            if not (named or doc or issue or (fallback and search and kb)):
                continue
            args = {}
            for key, prop in props.items():
                if not isinstance(key, str):
                    continue
                norm = itinerary.field(key)
                if key not in required and not (
                    search and norm in _SEARCH or named and _named(key, text)
                ):
                    continue
                value = _arg(key, prop, text, anchored, term if search and kb else "", named)
                if issue and norm in {"issuekey", "issueidorkey", "key", "ticketkey"}:
                    value = _arg(key, prop, "", {norm: next(iter(issues))}, "", True)
                if doc and norm in {"id", "documentid", "articleid", "pageid"} and not value:
                    value = _arg(key, prop, "", {norm: doc}, "", True)
                if value is not None:
                    args[key] = value
            absent = [str(k) for k in required if not isinstance(k, str) or k not in args]
            if absent:
                if named:
                    missing.append(
                        f"Для вызова {name}.{tool} нужны однозначные параметры по схеме: {', '.join(absent)}."
                    )
                continue
            if any(e["action"].get("arguments") == args for e in previous):
                continue
            if not args or (
                not named and search and not any(itinerary.field(k) in _SEARCH for k in args)
            ):
                continue
            choices.append(
                (
                    0 if named else 1 if doc else 2,
                    dict(
                        source=name,
                        action="call",
                        tool=tool,
                        arguments=args,
                        artifact=f"Чтение через {tool} по схеме MCP",
                    ),
                )
            )
    q["schema_gaps"] = list(dict.fromkeys(missing))[:8]
    return [job for _, job in sorted(choices, key=lambda x: x[0])]


async def read(co, q, *, fallback=False):
    if not getattr(co, "guided", False):
        return False
    options = candidates(co, q, fallback=fallback)
    if not options:
        return False
    room = co.cfg["checks_per_question"] - sum(e["owner"] == q["id"] for e in co.evidence(q))
    if room < 1:
        return False
    receipts = []
    found = await co.checks(
        q, {"checks": options[:2]}, batch=min(room, 2), receipts=receipts, exploratory=True
    )
    co.pin(q, {"pin": [r["id"] for r in receipts if experiments.meaningful(r)]})
    return found


def repair(co, q):
    """Do not repeat a schema repair just because unrelated files were read."""
    evidence = co.evidence(q)
    signature = digest(
        [
            q.get("schema_gaps", []),
            [
                (e["source"], e["action"].get("tool"), e["code"])
                for e in evidence
                if e["action"]["action"] in {"call", "describe"}
            ],
        ]
    )
    if q.get("repair_after") == signature:
        return None
    q["repair_after"] = signature
    examples = []
    text = q.get("code_hints") or q["quote"]
    for name, entry in co.catalog.items():
        for tool, info in entry.get("tools", {}).items():
            if any(
                e["source"] == name
                and e["action"].get("tool") == tool
                and experiments.meaningful(e)
                and e["action"]["action"] == "call"
                for e in evidence
            ):
                continue
            schema = info["schema"]
            keys = schema.get("required", []) or list(schema.get("properties", {}))[:3]
            if len(dump(schema)) > 6000:
                schema = {
                    "required": keys,
                    "properties": {
                        k: str(schema.get("properties", {}).get(k, ""))[:280] for k in keys[:12]
                    },
                }
            example = {
                "source": name,
                "action": "call",
                "tool": tool,
                "arguments": {k: "<значение из контекста>" for k in keys},
            }
            examples.append((not _named(tool, text), {"check": example, "schema": schema}))
    return {
        "examples": [x for _, x in sorted(examples, key=lambda pair: pair[0])[:2]],
        "missing_fields": q.get("schema_gaps", []),
        "reason": "Координатор не получил новой исполнимой проверки. Используй схему и ошибки из журнала.",
    }


def canonical(raw, catalog):
    """Repair formatting only. Never infer a server if the tool name is ambiguous."""
    if isinstance(raw, dict):
        raw = [raw]
    output = []
    for job in raw if isinstance(raw, list) else []:
        if not isinstance(job, dict):
            continue
        job = dict(job)
        tool = job.get("tool", job.get("name"))
        if isinstance(tool, str) and tool and job.get("action") in (None, "call", "tools/call"):
            names = [name for name, entry in catalog.items() if tool in entry.get("tools", {})]
            if not job.get("source") and len(names) == 1:
                job["source"] = names[0]
            args = job.get("arguments", job.get("args", {}))
            if isinstance(args, str) and len(args) <= 8000:
                try:
                    args = json.loads(args)
                except (ValueError, RecursionError):
                    continue
            job.update(action="call", tool=tool, arguments=args)
        output.append(job)
    return output


def progress(flow):
    budget = (
        f" ({flow['origin']}) · раунды {flow['round']}/{flow['round_limit']}"
        if "origin" in flow
        else ""
    )
    return (
        f"Проверки вопроса {flow['checks']}/{flow['limit']}{budget} · вызовы MCP с общим поиском {flow['calls']} · "
        f"ответы истории с данными {flow['records']} · чтения кода {flow['files']} · "
        f"запуски тестов {flow['tests']} (ошибок {flow['test_errors']}) · повторные запросы к модели {flow['repairs']}"
    )


def next_fact(q, evidence, reasons):
    """Use the last transport state only when the model supplied no actionable gap."""
    failed = [e for e in evidence if e["code"] and e["owner"] == q["id"]]
    if failed:
        e = failed[-1]
        job = e["action"]
        label = job.get("tool") or job.get("check") or job["action"]
        return (
            f"Нужен успешный результат {e['source']}.{label}. Проверить причину сбоя в {e['id']}."
        )
    if (
        not any(experiments.meaningful(e) and e["action"]["action"] != "clone" for e in evidence)
        and reasons
    ):
        return f"Проверить подключение {sorted(reasons)[0]} по диагностике источников и получить первичную запись."
    if q["goal"] == "rule":
        return "Нужен первоисточник с формулировкой правила и датой его действия."
    if not q.get("operation"):
        return "Нужна запись, связывающая договор или платёж из обращения с operationId и попыткой."
    if not q.get("attempt"):
        return f"Нужна запись операции {q['operation']} с attemptId, входными полями и SHA обработчика."
    return f"Сверить вход и результат попытки {q['attempt']} операции {q['operation']} с кодом на историческом SHA."
