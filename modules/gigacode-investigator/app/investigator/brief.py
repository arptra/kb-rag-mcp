"""An opt-in narrative report, isolated from the original evidence and memory."""

import json
import os
import re

from .common import clean, write
from .roles import MODEL_ROLES
from .sources import mcp_request
from .worker import model

INSTRUCTIONS = {
    "brief": """Напиши связный разбор для владельца продукта и инженера поддержки. Читатель должен
понять, что произошло, как это проверили и что делать. Пиши по-русски, обычными короткими
предложениями, без списков, канцелярита, вводных фраз и жаргона. Переход от факта к выводу
объясняй словами. Не пересказывай работу агентов. Не используй Markdown и метки A, B, C.
Жалоба описывает слова автора. Только verdict задаёт границу доказанного. Если нет подтверждения
по конкретной попытке, опиши предел проверки и что именно остаётся выяснить. Успех теста говорит
только об условиях теста. Не подменяй историю сведениями из справочника. Не придумывай числа,
имена и события. Не переноси технические идентификаторы и данные клиентов в текст.
Все специальные термины бери только из документов kb сервера corp-kb. Для каждого укажи точную
форму из документа и используй её в тексте. Остальное объясняй общеупотребительными словами.
Отвечай JSON {"title":"о чём вопрос","finding":"что наблюдали и как это отличается от ожидаемого",
"steps":[{"id":"ID факта","quote":"дословная часть output","why":"что нужно было выяснить",
"action":"какую проверку провели","inference":"что из этого следует и почему нужен следующий шаг"}],
"conclusion":"прямой ответ по существу, с границами доказанного",
"proposal":"одно конкретное предложение, кому и как проверить эффект или получить недостающий факт",
"terms":[{"name":"термин","source":"K1"}]}.
Покажи 2–5 ключевых шагов в порядке facts. Если фактов меньше двух, используй все. Включи
verdict.evidence и подтверждение истории, когда они есть. Шаги должны складываться в рассказ.
Каждое поле прозы — законченное предложение, кроме короткого заголовка. Учитывай corrections.""",
    "audit_brief": """Проверь готовый текст draft независимо от автора. Каждое утверждение должно
следовать из соответствующих facts и verdict. Проверь, что шаги объясняют переход от наблюдения к
выводу и предложение не выдано за выполненное действие. Не разрешай приписывать причину конкретной
операции по коду, моделированию, мнению или одной жалобе. Для неполного результата проверь, что
прямо сказано, чего не хватает. Каждый отраслевой термин должен быть в terms и встречаться в kb
с тем же смыслом. Проверь также термины, пропущенные автором. Общеупотребительные слова допустимы.
Текст должен быть понятным без кода и написан связными предложениями. Верни только
{"accept":true,"reason":"обоснование"} либо {"accept":false,"reason":"точные замечания для автора"}.""",
}

LEVELS = {
    "attempts": "Проверены результаты нескольких попыток одной операции",
    "incident": "Причина подтверждена для этой операции",
    "trace": "Причина подтверждена по истории операции",
    "rule": "Правило подтверждено",
    "component": "Поведение воспроизведено в тесте. Связь с этой операцией пока не доказана.",
    "implementation": "Установлено поведение кода. Причина конкретной операции пока не подтверждена.",
    "partial": "Причину установить не удалось.",
}


def plain(value, size=600):
    return " ".join(clean(value).split())[:size] if isinstance(value, str) else ""


def report_cli(cfg):
    """Use GigaCode's existing profile unless a specific backend model ID was supplied."""
    cli = cfg["cli"]
    model_id = os.environ.get("INVESTIGATE_REPORT_MODEL") or cfg.get("report_model")
    if not model_id:
        return cli
    if (
        not isinstance(model_id, str)
        or model_id.startswith("-")
        or not model_id.strip()
        or any(ord(c) < 32 for c in model_id)
    ):
        raise ValueError("Укажите точный ID модели GigaCode в report_model")
    args = iter(cli["args"])
    keep = []
    for arg in args:
        if arg in {"--model", "-m"}:
            next(args, None)
        elif not arg.startswith(("--model=", "-m=")):
            keep.append(arg)
    return dict(cli, args=[*keep, "--model", model_id])


def kb_source(cfg):
    name = cfg.get("report_kb", "corp-kb")
    if not isinstance(name, str) or not name:
        raise ValueError("Укажите название MCP в report_kb")
    sources = [
        s
        for s in cfg["sources"].values()
        if s.get("kind") == "mcp"
        and s.get("server", "").lower().replace("_", "-") == name.lower().replace("_", "-")
    ]
    if not sources:
        raise ValueError(
            f"В профиле дела не найден MCP {name}. Проверьте report_kb или передайте актуальный профиль через investigate --config ПУТЬ report ID."
        )
    source = next(
        (s for s in sources if not s.get("tool") or s["tool"] in {"kb_search", "kb_search_index"}),
        None,
    )
    if not source:
        raise ValueError(f"Нужен доступ к kb_search или kb_search_index в {name}")
    return source


def documents(objects):
    """Read actual passages only. A search query echoed by the server is never a citation."""
    rows = []
    for obj in objects:
        if not isinstance(obj, dict):
            continue
        entries = obj.get("results", [obj])
        if not isinstance(entries, list):
            continue
        for item in entries[:5]:
            if not isinstance(item, dict):
                continue
            doc = plain(item.get("document_id") or item.get("page_id"), 200)
            title = plain(item.get("title"), 200)
            if not doc and not title:
                continue
            row = {
                "document": doc,
                "title": title,
                "index": plain(item.get("index_id") or obj.get("index_id"), 120),
                "excerpt": plain(
                    item.get("excerpt") or item.get("content") or item.get("text"), 1800
                ),
            }
            if row not in rows:
                rows.append(row)
        if rows:
            break
    return rows


def terminology(source, question, initial, timeout, cache, *, scope=None):
    # Only search words, no raw case, SQL, dossier, trace or code payload.
    phrase = " ".join((question["quote"], initial, question.get("expected", "")))
    words = re.findall(r"(?u)\b[^\W\d_]{4,}\b", phrase)
    query = " ".join(dict.fromkeys(w.lower() for w in words if not w.isupper()))[:180]
    if source.get("_production"):
        query = initial
    if not query:
        raise ValueError("Нет поисковых слов для сверки терминов с corp-kb")
    if query in cache:
        return cache[query]

    def read(tool, args):
        if scope and scope.contains(args):
            raise ValueError("Параметры запроса к БЗ содержат реквизиты обращения")
        r = mcp_request(
            source, {"action": "call", "tool": tool, "arguments": args, "report": True}, timeout
        )
        if r["code"]:
            raise ValueError(f"corp-kb · {tool} · {r['error'][:350]}")
        return json.loads(r["out"])

    tool = source.get("tool") or "kb_search"
    args = dict(source.get("arguments", {}))
    if tool == "kb_search_index" and not args.get("index_id"):
        raise ValueError("Для kb_search_index укажите arguments.index_id в настройках источника")
    args[source.get("query_field", "query")] = query
    docs = read(tool, args)
    if not any(row["excerpt"] for row in docs) and docs and docs[0]["document"]:
        params = {"document_id": docs[0]["document"]}
        index = docs[0]["index"] or args.get("index_id")
        if index:
            params["index_id"] = index
        docs = read("kb_get_document", params)
    kb = {f"K{i}": d for i, d in enumerate(docs, 1) if d["excerpt"]}
    if not kb:
        raise ValueError("В corp-kb нет подходящих фрагментов. Термины не подтверждены.")
    cache[query] = kb
    return kb


def case_facts(case, q, verdict):
    primary = {verdict.get("evidence")}
    primary.update(v["id"] for v in verdict.values() if isinstance(v, dict) and "id" in v)
    for part in verdict.get("attempts", []):
        primary.add(part["evidence"])
        primary.update(v["id"] for v in part.values() if isinstance(v, dict) and "id" in v)
    rows = []
    for row in case.rows(q["id"]):
        if row["kind"] in MODEL_ROLES | {"discover", "describe", "clone"} or not row["result"]:
            continue
        receipt = case.receipt(row)
        if receipt["code"] or not receipt["out"].strip():
            continue
        intent = json.loads(row["intent"])
        output = receipt["out"]
        quotes = [
            v.get("quote")
            for v in verdict.values()
            if isinstance(v, dict) and v.get("id") == row["id"]
        ]
        if row["id"] == verdict.get("evidence"):
            quotes += [verdict.get("quote"), verdict.get("control")]
        if not any(quotes):
            quotes = [output[:850]]
        rows.append(
            {
                "id": row["id"],
                "source": intent["source_label"] if "source_label" in intent else intent["source"],
                "action": intent["action"].get("tool") or row["kind"],
                "purpose": intent.get("artifact", "")[:240],
                "output": "\n".join(dict.fromkeys(v for v in quotes if v and v in output))[:3200],
            }
        )
    # Retain decisive references even in cases with dozens of reads.
    return [r for i, r in enumerate(rows) if r["id"] in primary or i < 3 or i >= len(rows) - 10]


def validate(draft, context):
    if not isinstance(draft, dict):
        raise ValueError("Ожидается JSON отчёта")

    def prose(obj, key, limit=600):
        v = obj.get(key) if isinstance(obj, dict) else None
        if not isinstance(v, str) or not v.strip() or len(v) > limit or clean(v) != v or "\n" in v:
            raise ValueError("Нужно короткое поле без разметки и секретов · " + key)
        return v.strip()

    result = {
        k: prose(draft, k, 120 if k == "title" else 600)
        for k in ("title", "finding", "conclusion", "proposal")
    }
    body = list(result.values())
    facts = {r["id"]: r for r in context["facts"]}
    steps = draft.get("steps")
    if not isinstance(steps, list) or not min(2, len(facts)) <= len(steps) <= 5:
        raise ValueError("Укажи от двух до пяти шагов или все имеющиеся факты")
    order = list(facts)
    checked = []
    prev = -1
    for step in steps:
        ref = prose(step, "id", 50)
        quote = prose(step, "quote", 500)
        if ref not in facts or order.index(ref) <= prev or quote not in facts[ref]["output"]:
            raise ValueError("Проверь порядок, ID и точную цитату шага " + ref)
        prev = order.index(ref)
        data = {k: prose(step, k, 350) for k in ("why", "action", "inference")}
        checked.append(dict(data, id=ref, quote=quote))
        body.extend(data.values())
    verdict = context["verdict"]
    used = {s["id"] for s in checked}
    for ref in (verdict.get("evidence"), verdict.get("history", {}).get("id")):
        if ref and ref not in used:
            raise ValueError("Пропущена решающая проверка " + ref)
    text = " ".join(body)
    terms = draft.get("terms")
    if not isinstance(terms, list) or not 1 <= len(terms) <= 12:
        raise ValueError("Укажи до 12 использованных терминов и их источники в corp-kb")
    glossary = []
    for term in terms:
        name = prose(term, "name", 100)
        key = prose(term, "source", 12)
        doc = context["kb"].get(key)
        match = re.compile(r"(?<!\w)" + re.escape(name) + r"(?!\w)", re.I)
        if (
            len(name) < 2
            or not doc
            or not match.search(text)
            or not any(match.search(doc[k]) for k in ("title", "excerpt"))
        ):
            raise ValueError("Нужна дословная форма термина из документа corp-kb · " + name)
        if (name, key) not in glossary:
            glossary.append((name, key))
    basis = " ".join(facts[s["id"]]["output"] for s in checked)
    # Keep times and dates intact. Seeing 10:01 and 09:59 does not imply 10:59.
    numeric = re.compile(r"\d+(?:[:.,/-]\d+)*")
    if set(numeric.findall(text)) - set(numeric.findall(basis)):
        raise ValueError("Исключи числа, которых нет в приведённых наблюдениях")
    for abbreviation in re.findall(r"\b(?:[a-zA-Z][a-zA-Z_-]+|[А-ЯЁ]{2,})\b", text):
        if not any(
            re.search(r"(?<!\w)" + re.escape(abbreviation) + r"(?!\w)", name, re.I)
            for name, _ in glossary
        ):
            raise ValueError("Раскрой сокращение или укажи термин из corp-kb · " + abbreviation)
    return dict(
        result, steps=checked, terms=[{"name": name, "source": key} for name, key in glossary]
    )


def compose(cli, timeout, context):
    def ask(role, payload):
        result = model(cli, role, payload, timeout)
        if result["code"]:
            raise ValueError(f"GigaCode · {role} · {result['error'][:250]}")
        return json.loads(result["out"])

    reason = ""
    for attempt in range(2):
        print(
            "Редактирую текст по замечаниям" if attempt else "Составляю связный разбор", flush=True
        )
        response = ask("brief", dict(context, corrections=reason))
        try:
            draft = validate(response, context)
        except ValueError as exc:
            reason = str(exc)
            continue
        print("Проверяю терминологию, ссылки и границы вывода", flush=True)
        audit = ask("audit_brief", dict(context, draft=draft))
        reason = plain(audit.get("reason"))
        if audit.get("accept") is True and reason:
            return draft
    raise ValueError("Отчёт не прошёл проверку · " + (reason or "нет обоснования"))


def generate(case, cfg):
    from .active import narrative
    from .brief_view import render

    if case.get("status") != "готово" or not case.questions():
        raise ValueError("Для отчёта нужно завершённое дело с вопросами")
    source = kb_source(cfg)
    from .boundary import Scope

    scope = Scope(case) if case.get("config", {}).get("data_mode") != "test" else None
    if scope:
        source = dict(source, _production=True)
    cli = report_cli(cfg)
    sections = []
    cache = {}
    for q in case.questions():
        print(f"{q['id']} · Сверяю термины с MCP {source['server']}", flush=True)
        query = scope.initial(q["quote"]) if scope else case.get("initial_query", "")
        kb = terminology(source, q, query, cfg["timeout"], cache, scope=scope)
        verdict = q["decision"] or q.get("local") or q.get("implementation") or {"kind": "partial"}
        level = LEVELS[verdict["kind"]]
        context = {
            "question": q["id"],
            "complaint": q["quote"][:1200],
            "verdict": verdict,
            "scope": level,
            "missing": q.get("missing", ""),
            "facts": case_facts(case, q, verdict),
            "experiment_results": narrative(q),
            "kb": kb,
        }
        draft = compose(cli, cfg["timeout"], context)
        sections.append(
            dict(
                draft,
                question=q["id"],
                level=level,
                confirmed=bool(q["decision"]),
                kb=kb,
                experiment_results=narrative(q),
                required_fact=q.get("missing", "") if q.get("active") or q.get("diagnosis") else "",
            )
        )
    md, html = render(case.path.name, sections)
    # Nothing is published until all questions and their citations have passed review.
    write(case.path / "brief.md", md)
    write(case.path / "brief.html", html)
    for name in ("brief.html", "brief.md"):
        print(case.path / name)
