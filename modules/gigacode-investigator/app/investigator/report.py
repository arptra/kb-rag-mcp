import json
import shlex

from .active import narrative
from .common import dump, write
from .roles import MODEL_ROLES


def sentence(text):
    return text if text.endswith((".", "?", "!", "…")) else text + "."


def render(c):
    lines = [
        f"# Расследование {c.path.name}",
        "",
        f"Тикет [открыть](ticket.md). Редакция {c.get('epoch')}. "
        f"Версия инструкций `{c.get('instructions')}`. GigaCode `{c.get('cli_version')}`.",
        "",
    ]
    rows = c.rows()
    questions = {q["id"]: q for q in c.questions()}
    journals = {qid: q["active"] for qid, q in questions.items() if q.get("active")}
    if journals:
        path = f"experiments-v{c.get('epoch')}.json"
        write(c.path / path, json.dumps(journals, ensure_ascii=False, indent=2))
        lines.extend([f"[Машинные условия, прогнозы, входы и события экспериментов]({path})", ""])
    if c.get("summary_order"):
        lines += ["## Краткий итог", ""]
        for qid in c.get("summary_order"):
            q = questions[qid]
            d = q["decision"] or q["local"] or q.get("implementation")
            if d:
                lines.append(
                    f"- {qid} · {q['status']} · {d['summary']} [{d['evidence']}](evidence/{d['evidence']}.json)"
                )
            for ref, quote in c.get("highlights", {}).get(qid, {}).items():
                lines.append(f"  - «{quote}» [{ref}](evidence/{ref}.json)")
            if q["missing"]:
                lines.append(f"- {qid} · Требуется подтверждение · {q['missing']}")
        lines.append("")
    registry = c.get("catalog", {})
    reasons = c.get("unavailable", {})
    lines += ["## Источники", ""]
    for name in sorted(set(registry) | set(reasons)):
        info = registry.get(name, {})
        lines.append(
            f"- {name} · {info.get('kind', 'MCP')} · "
            + (
                reasons.get(name)
                or (info.get("revision", "") + " " + info.get("version", "")).strip()
                or "настроен"
            )
        )
    if not registry:
        lines.append("Источники для инструментальных проверок не настроены.")
    lines.append("")
    first = None
    repeats = 0
    for q in c.questions():
        lines.extend(
            [
                f"## {q['id']}. {q['quote']}",
                "",
                f"**Результат:** {q['status']}.",
                "",
                f"Ожидание · {sentence(q['expected'])} Источник правила по тикету · {sentence(q['rule_source'])}",
                f"Со слов автора · {sentence(q['observed'])} Критерий ответа · {sentence(q['criterion'])}",
                "",
            ]
        )
        if q.get("experience"):
            lines.append("Опыт похожих дел использован при выборе проверок.")
            for item in q["experience"]:
                lines.append(
                    f"- {', '.join(item['steps'])} · подтверждено {item['confirmed']}/{item['cases']}"
                )
            lines.append("")
        if q.get("code_status") and q["goal"] != "rule":
            lines.append("Проверка кода · " + q["code_status"])
        if q.get("stop"):
            lines.append("Остановка · " + q["stop"])
        if q.get("warning"):
            lines.extend([q["warning"], ""])
        d = q["decision"] or q["local"] or q.get("implementation")
        if d:
            if d["kind"] == "implementation":
                lines += [
                    "",
                    "### Механизм по коду",
                    "",
                    f"`{d['location']}` · версия `{d['version']}`.",
                ]
            lines += [
                d["summary"],
                "",
                f"Доказательство: [{d['evidence']}](evidence/{d['evidence']}.json). «{d['quote']}»",
                "",
            ]
            for k, label in (
                ("rule", "Правило"),
                ("code", "Код"),
                ("history", "Историческая запись"),
            ):
                ref = d.get(k)
                if ref:
                    lines.append(
                        f"- {label} [{ref['id']}](evidence/{ref['id']}.json) · {ref['quote']}"
                    )
            lines.append("")
        if d and d["kind"] in {"incident", "trace"}:
            lines.append(
                f"Связь с исходной операцией подтверждена: {q['operation']}, попытка {q['attempt']}."
            )
        elif q["goal"] != "rule":
            lines.append(
                "Дефект компонента воспроизведён, связь с этим инцидентом не установлена."
                if q["local"]
                else "Связь причины с исходной операцией не установлена."
            )
        if d and d["kind"] in {"component", "incident", "trace"}:
            row = next(r for r in rows if r["id"] == d["evidence"])
            method = {
                "question": q["quote"],
                "rule": d["rule"],
                "code": d["code"],
                "verification": json.loads(row["intent"]),
                "observed": d["quote"],
                "control": d.get("control"),
                "artifact": row["result"],
                "scope": d["kind"],
                "version": c.receipt(row)["version"],
                "remaining": q["missing"],
                "instructions": c.get("instructions"),
            }
            method_path = f"methods/v{c.get('epoch')}-{q['id']}.json"
            write(c.path / method_path, json.dumps(method, ensure_ascii=False, indent=2))
            lines.append(f"[Сохранённый пример с условиями применимости]({method_path}).")
        if q["missing"]:
            lines.append("Недостающее наблюдение: " + q["missing"])
        state = q.get("active", {})
        measured = {v["id"]: v for key in ("trials", "probes") for v in state.get(key, [])}
        if state:
            lines.extend(["", "### Что удалось различить", ""])
            lines.extend("- " + line for line in narrative(q))
            lines.append("")
        if q.get("experiment_count"):
            lines.append(f"Дополнительных раундов сравнения версий · {q['experiment_count']}.")
        lines += ["", "### Проверки и версии", ""]
        ruled = set()
        for row in rows:
            if row["q"] != q["id"] or row["kind"] in MODEL_ROLES:
                continue
            r = c.receipt(row)
            i = json.loads(row["intent"])
            if not r:
                continue
            link = f"[{r['id']}]({row['result']})"
            lines.append(
                f"- {link} · {i['source']} · {i['artifact'] or row['kind']} · код {r['code']} · {r['end'] - r['start']:.2f} с"
            )
            if r["command"]:
                lines.append(
                    "  Команда или источник: `" + shlex.join(str(a) for a in r["command"]) + "`."
                )
            if r["version"]:
                lines.append(f"  Версия: `{r['version']}`.")
            if "input" in i["action"]:
                lines.append(f"  JSON на stdin: `{dump(i['action']['input'])}`.")
            if r["id"] in measured:
                m = measured[r["id"]]
                if "predictions" in m:
                    lines.append(
                        f"  Прогнозы на контроле `{dump(m['control'])}`, на проверяемом входе `{dump(m['predictions'])}`."
                    )
                else:
                    lines.append(f"  Прогнозы для независимой проверки `{dump(m['expected'])}`.")
                if m["supported"]:
                    if first is None or r["end"] < first:
                        first = r["end"]
                    lines.append("  Совпадение с прогнозом · " + ", ".join(m["supported"]) + ".")
                else:
                    lines.append("  Результат не подтверждает ни один прогноз однозначно.")
                continue
            for h, p in zip(i["hypotheses"], i["predictions"], strict=True):
                lines.append(f"  Версия «{h}» предсказывает `{p}`.")
            matches = [p in r["out"] for p in i["predictions"]]
            if not matches and not r["code"]:
                lines.append(
                    "  Поиск источника · "
                    + ("получены данные" if r["out"].strip() else "нет совпадений")
                )
            elif not r["code"] and sum(matches) == 1:
                if first is None or r["end"] < first:
                    first = r["end"]
                winner = matches.index(True)
                lines.append("  Наблюдение совпало с прогнозом: " + i["predictions"][winner] + ".")
                if d and d["evidence"] == r["id"]:
                    loser = i["hypotheses"][1 - winner]
                    ruled.add(loser)
                    lines.append("  Опровергнута в проверенных условиях: " + loser + ".")
            elif r["code"]:
                lines.append("  Проверка не завершена: " + r["error"] + ".")
            else:
                lines.append("  Результат не разделяет версии.")
        # Active questions already list reconciled alternatives. Earlier free-text
        # guesses may duplicate them or have been contradicted by the primary record.
        if q["hypotheses"] and not state:
            established = set()
            if d:
                for row in rows:
                    if row["id"] == d["evidence"]:
                        intent = json.loads(row["intent"])
                        out = c.receipt(row)["out"]
                        established.update(
                            h
                            for h, p in zip(
                                intent["hypotheses"], intent["predictions"], strict=True
                            )
                            if p in out
                        )
            for h in q["hypotheses"]:
                if h not in ruled | established:
                    lines.append(
                        f"- Открыта: {h}. Условие возврата: {q['missing'] or 'появление отличающего прогноза для этой версии'}."
                    )
        lines.append("")
        repeats += q["repeats"]
    lines += ["## Журнал первичного поиска", ""]
    for row in rows:
        if row["q"] == "*" and row["kind"] in {"clone", "search"} and row["result"]:
            i = json.loads(row["intent"])
            r = c.receipt(row)
            lines.append(
                f"- {i['source']} · {i['action'].get('query', 'Git HEAD')} · [{r['id']}]({row['result']}) · код {r['code']} · {(r['error'] or r['out'] or 'пустая выдача')[:180]}"
            )
    receipts = [c.receipt(r) for r in rows if r["result"]]
    durations = {r["id"]: r["end"] - r["start"] for r in receipts}
    model_time = sum(durations.get(r["id"], 0) for r in rows if r["kind"] in MODEL_ROLES)
    lines.extend(
        [
            "",
            "## Время и повторы",
            "",
            f"Вызовы CLI: {model_time:.2f} с суммарно. Инструменты: {sum(durations.values()) - model_time:.2f} с суммарно.",
            f"Повторных предложений без нового входа: {repeats}.",
            f"До первого различающего результата: {first - c.get('created'):.2f} с."
            if first
            else "Различающий результат не получен.",
            "",
        ]
    )
    write(c.path / "report.md", "\n".join(lines))
