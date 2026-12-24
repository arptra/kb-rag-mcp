"""Case obligations are derived from durable attempts, never from a planner's access claims."""

import json
import re
from collections import Counter

from . import experiments, routing
from .common import digest

LABELS = {
    "offline": "нет соединения",
    "denied": "отказано в доступе",
    "schema_error": "ошибка аргументов",
    "empty": "пустой ответ",
    "data": "есть данные",
    "available": "доступен, без чтения данных",
    "skipped": "исключён",
    "unexamined": "не проверен",
    "unknown": "исход неизвестен",
    "blocked": "заблокирован",
    "running": "выполняется",
}
RESULTS = {
    "running": "в работе",
    "partial": "частичное",
    "blocked": "заблокировано",
    "confirmed": "подтверждено",
}


def classify(result, action):
    if not result:
        return "running", ""
    if result["code"]:
        err = result.get("error", "") or result.get("out", "")
        for pattern, state, remedy in (
            (
                "publickey|identity file|ssh key|ssh-ключ",
                "denied",
                "проверить привязку существующего SSH-ключа к репозиторию",
            ),
            (
                "401|403|forbidden|permission denied|access denied|отказано",
                "denied",
                "проверить разрешение на чтение у владельца",
            ),
            (
                "remote branch|not a git repository|repository .*not found|invalid url|ветк",
                "blocked",
                "сверить URL, видимость репозитория и ветку",
            ),
            (
                "max_tokens|validation|schema|invalid param|invalid arg|unknown service|between [0-9]",
                "schema_error",
                "сверить параметры с контрактом и индексом",
            ),
            (
                "could not resolve|network|connection|connect to|timed out|offline|no such file|unreachable|подключ|соединен",
                "offline",
                "проверить адрес, транспорт и запуск сервера",
            ),
        ):
            if re.search(pattern, err, re.I):
                return state, remedy
        if result["code"] in (75, 124):
            return "unknown", "сверить квитанцию прерванного запуска"
        return "blocked", "проверить диагностику в квитанции"
    if action in ("discover", "describe", "clone"):
        return "available", ""
    return ("data", "") if experiments.meaningful(result) else ("empty", "совпадений в ответе нет")


def inventory(co):
    sources = {}
    for name in sorted(co.sources.keys() | co.cfg.get("unmapped", {}).keys()):
        src = co.sources.get(name, {})
        entry = co.catalog.get(name, {})
        kind = src.get("kind", "mcp")
        reason = (
            co.excluded.get(name) or co.reasons.get(name) or co.cfg.get("unmapped", {}).get(name)
        )
        scope = (
            "локальная выгрузка"
            if src.get("attachment")
            else "исходники"
            if kind == "git"
            else "история стенда"
            if src.get("role") == "history"
            else "структура стенда"
            if src.get("role") in ("database", "db", "schema")
            else src.get("contour") or src.get("role") or "справочный"
        )
        tools = {
            t: {
                "parameters": sorted(s.get("schema", {}).get("properties", {})),
                "required": s.get("schema", {}).get("required", []),
            }
            for t, s in entry.get("tools", {}).items()
        }
        sources[name] = dict(
            kind=kind,
            contour=scope,
            version=entry.get("version", ""),
            contracts=tools,
            declared=[],
            events=[],
            state="skipped" if name in co.excluded else "blocked" if reason else "unexamined",
            reason=reason or "нет запроса по теме или не настроено автоматическое чтение",
        )
    for row in co.c.rows():
        intent = json.loads(row["intent"])
        name = intent.get("source")
        if name not in sources:
            continue
        item = sources[name]
        receipt = co.c.receipt(row)
        state, reason = classify(receipt, row["kind"])
        action = intent.get("action", {})
        op = action.get("tool") or action.get("check") or row["kind"]
        if receipt:
            if row["kind"] == "discover":
                item["declared"] = sorted(receipt.get("tools", {}))
            item["version"] = (
                item["version"] or receipt.get("version") or intent.get("source_version", "")
            )
        item["events"].append(
            dict(
                id=row["id"],
                op=op,
                action=row["kind"],
                state=state,
                reason=reason,
                key=digest([name, action])[:16],
            )
        )
        if state == "available" and (
            name in co.excluded and not item["contracts"] or row["kind"] == "describe"
        ):
            continue
        item.update(
            state=state,
            reason=reason or ("запрос данных не выполнялся" if state == "available" else ""),
        )
    return sources


def status(qs):
    if not qs or any(q["status"] == "открыт" for q in qs):
        return "running"
    if all(q.get("decision") and q["status"] != "частичный" for q in qs):
        return "confirmed"
    if any(
        q.get("stop", "").startswith("Исчерпан")
        or q.get("scan_pending")
        or q.get("code_required")
        and q.get("code_gap")
        and not q.get("code_reads")
        for q in qs
    ):
        return "blocked"
    return "partial"


def repair(q, name, before, after, key):
    for field in ("max_tokens", "top_k"):
        old = before.get("arguments", {}).get(field)
        new = after.get("arguments", {}).get(field)
        if type(old) is int and old != new and (new is None or type(new) is int):
            q.setdefault("argument_repairs", {})[key] = dict(
                source=name,
                tool=before["tool"],
                field=field,
                proposed=old,
                sent=new,
                reason="контракт чтения или предел индекса",
            )


def reserve(q, limit, prior, src, job):
    """Ring-fence the end of a question budget from unrelated exploration."""
    if limit < 6 or not q.get("code_required") or q.get("code_reads"):
        return False
    if (
        src.get("attachment")
        or src.get("kind") == "git"
        or job["action"] in {"read", "test", "lookup"}
    ):
        return False
    if re.search("code|repo|file|bitbucket|scm|git", job.get("tool", ""), re.I):
        return False
    return len(prior) >= limit - 2


def sync(co, q, scoped, history, reads, tests):
    work = []
    terminal = q["status"] != "открыт"

    def task(kind, owner, fact, ids=(), *, ok=False, reason="", state=None, identity=None):
        ids = list(dict.fromkeys(i for i in ids if i))
        key = digest([kind, owner, identity or fact])[:16]
        state = state or ("verified" if ok else "blocked" if reason or terminal else "pending")
        work.append(
            dict(
                id=key,
                owner=owner,
                kind=kind,
                expected=fact,
                receipts=ids,
                state=state,
                reason=(reason or q.get("stop") or "нет подтверждения")
                if state == "blocked"
                else "",
            )
        )

    inventory = co.c.get("inventory", {})
    for name, src in co.sources.items():
        if src.get("attachment"):
            ids = [e["id"] for e in history if e["source"] == name]
            task("lookup", name, "Строки локальной выгрузки для сопоставления", ids, ok=bool(ids))
        elif name not in co.excluded or co.catalog.get(name, {}).get("tools"):
            access = inventory.get(name, {})
            events = [r for r in access.get("events", []) if r["action"] in {"clone", "discover"}]
            ok = any(r["state"] == "available" for r in events)
            if not events:
                ok = bool(co.catalog.get(name, {}).get("version")) or any(
                    e["source"] == name and not e["code"] for e in scoped
                )
            task(
                "discovery",
                name,
                "Доступ на чтение",
                [r["id"] for r in events] or [e["id"] for e in scoped if e["source"] == name],
                ok=ok,
                reason="" if ok else co.reasons.get(name, ""),
            )
    for e in scoped:
        job = e["action"]
        state, why = classify(e, job["action"])
        if state in ("unknown", "schema_error", "offline", "denied", "blocked"):
            task(
                "diagnostic",
                e["source"],
                job.get("tool", job["action"]),
                [e["id"]],
                reason=why,
                identity=e["id"],
            )
        key = digest([e["source"], job, e["source_version"]])
        if record := q.get("argument_repairs", {}).get(key):
            record["receipt"] = e["id"]
    for ref, doc in q.get("requirement_reads", {}).items():
        task(
            "lookup",
            doc.get("source", "kb"),
            "Первоисточник " + str(doc.get("document_id", ref)),
            [ref],
            ok=not doc.get("truncated") or doc.get("covered"),
            identity=ref,
        )
    for gap in q.get("document_gaps", []):
        task("lookup", "kb", gap)
    if q.get("code_required"):
        task(
            "read",
            "code",
            "Исходники обязательных маршрутов с версией",
            [e["id"] for e in reads],
            ok=bool(reads and not q.get("code_gap")),
            reason=q.get("code_gap", "") if terminal else "",
        )
    for route in q.get("pl_routes", []):
        task(
            "alternative",
            route.get("source", "code"),
            route["symbol"] + " " + str(route.get("path", "")) + "#" + str(route.get("line", "")),
            route.get("receipts", []),
            state=route["state"],
            reason=route.get("reason", ""),
        )
    for h in q.get("mechanisms", []):
        if h["kind"] == "condition" or h.get("test"):
            outcome = h["status"]
            task(
                "prediction",
                h["symbol"] or h["path"],
                h["expression"],
                [h["receipt"], h.get("test")],
                identity=h["id"],
                state={"falsified": "falsified", "compatible": "verified"}.get(outcome),
                reason="Нет различающего теста для этого условия"
                if terminal and outcome == "open"
                else "",
            )
    for branch in q.get("local_match", {}).get("branches", []):
        task(
            "evidence",
            "local",
            "Связать попытку с исходным событием",
            branch.get("refs", []),
            identity=[branch.get("operation"), branch.get("attempt")],
            ok=bool(
                q.get("decision")
                and (q.get("local_match", {}).get("state") == "unambiguous")
                and q.get("operation") == branch.get("operation")
                and q.get("attempt") == branch.get("attempt")
            ),
        )
    if q["goal"] == "incident":
        done = [r["id"] for r in tests if experiments.meaningful(r)]
        matched = any(
            t.get("status") == "matched" and t.get("id") in done
            for t in q.get("active", {}).get("trials", [])
        )
        task(
            "experiment",
            "harness",
            "Результат теста с контролем",
            done or [e["id"] for e in tests],
            ok=bool(
                done
                and (
                    q.get("local")
                    or q.get("decision")
                    or matched
                    or any(h.get("test") in done for h in q.get("mechanisms", []))
                )
            ),
            reason=q.get("test_gap", "") if not done else "",
        )
        task(
            "evidence",
            "history",
            "Исходное событие и версия исполнения",
            [e["id"] for e in history],
            ok=bool(q.get("decision") and history),
        )
    task(
        "review",
        "review",
        "Вывод выдержал проверку доказательств",
        [(q.get("decision") or {}).get("evidence")],
        ok=bool(q.get("decision")),
        reason=q.get("missing", "") if terminal else "",
    )
    q["work_queue"] = work
    files = {(e["source"], e["version"], routing.read_target(e)) for e in reads}
    attempts = Counter(classify(e, "call")[0] for e in scoped if e["action"]["action"] == "call")
    q["coverage"] = dict(
        files=len(files),
        sources=sorted({f[0] for f in files}),
        mcp=dict(attempts),
        substantive=sum(
            experiments.meaningful(e)
            and e["action"]["action"] not in {"describe", "discover", "clone"}
            for e in scoped
        ),
        unknown=sum(e["code"] in (75, 124) for e in tests),
    )


def in_flight(c, questions):
    """Project the SQLite intent persisted *before* worker spawn into the live queue."""
    for row in c.db.execute(
        "select id,q,kind,intent from attempts where epoch=? and result is null", (c.get("epoch"),)
    ):
        intent = json.loads(row["intent"])
        action = intent.get("action", {})
        kind = {
            "discover": "discovery",
            "clone": "discovery",
            "lookup": "lookup",
            "read": "read",
            "search": "read",
            "call": "lookup",
            "test": "experiment",
            "review": "review",
        }.get(row["kind"])
        if not kind:
            continue
        for q in questions:
            if row["q"] in ("*", q["id"]):
                q.setdefault("work_queue", []).append(
                    dict(
                        id=row["id"],
                        kind=kind,
                        owner=intent.get("source", row["kind"]),
                        state="running",
                        reason="",
                        receipts=[],
                        expected=action.get("tool") or action.get("check") or row["kind"],
                    )
                )


def overview(c):
    inventory = c.get("inventory", {})
    if not inventory:
        return []
    lines = ["### Доступ по журналу", ""]
    if use := c.get("resources"):
        lines.extend(
            [f"Вызовов исполнителей {use['calls']}, вход CLI {use['input_bytes']} байт.", ""]
        )
    calls = []
    for name, item in inventory.items():
        events = item["events"]
        calls.extend(r for r in events if r["action"] == "call")
        lines.append(
            f"- {name} · {item['contour']} · {LABELS[item['state']]} · {item['version'] or 'версия неизвестна'}"
            + (" · " + str(item["reason"]) if item["reason"] else "")
        )
        for event in events:
            ref = event["id"]
            lines.append(
                f"  - {event['op']} · {LABELS[event['state']]} · [{ref}](evidence/{ref}.json)"
                + (" · " + event["reason"] if event["reason"] else "")
            )
    git = {n for n, i in inventory.items() if i["kind"] == "git"}
    opened = {n for n in git if inventory[n]["version"]}
    read = {n for q in c.questions() for n in q.get("coverage", {}).get("sources", [])}
    total = len(calls)
    good = sum(r["state"] == "data" for r in calls)
    empty = sum(r["state"] == "empty" for r in calls)
    lines.extend(
        [
            "",
            f"Git настроено {len(git)}, подключено с версией {len(opened)}, прочитано {len(read & git)}. "
            f"Источников с чтением кода через SCM {len(read - git)}.",
            f"MCP tools/call · с данными {good}, пустых {empty}, ошибок или неизвестных {total - good - empty}, "
            f"повторов с теми же параметрами {total - len({r['key'] for r in calls})}.",
            "",
        ]
    )
    return lines


def narrative(q):
    if not q.get("work_queue"):
        return []
    coverage = q["coverage"]
    routes = q.get("pl_routes", [])
    ok = sum(r["state"] == "verified" for r in routes)
    counts = Counter(t["state"] for t in q["work_queue"])
    lines = [
        f"Содержательных ответов {coverage['substantive']}. Прочитано файлов с версией {coverage['files']}. "
        f"Маршрутов PL+ {len(routes)}, прочитано {ok}, осталось {len(routes) - ok}. "
        f"Тестов с неизвестным исходом {coverage['unknown']}.",
        "Очередь · " + ", ".join(f"{key} {value}" for key, value in sorted(counts.items())),
        "",
    ]
    if q.get("reserved"):
        lines.extend(["После резервирования проверок для исходников отложен вторичный поиск.", ""])
    for r in q.get("argument_repairs", {}).values():
        lines.append(
            f"- {r['source']} · {r['tool']} · {r['field']} предложено {r['proposed']}, "
            f"отправлено {r['sent'] if r['sent'] is not None else 'по умолчанию'} · {r.get('receipt', 'без квитанции')}"
        )
    for t in q["work_queue"]:
        if t["state"] in ("blocked", "pending", "running") and t["kind"] != "diagnostic":
            lines.append(f"- {t['owner']} · {t['expected']} · {t['state']} · {t['reason']}")
    return lines + [""]
