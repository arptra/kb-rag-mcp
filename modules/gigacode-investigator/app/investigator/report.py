import json
import shlex

from .common import dump, write


def status(c):
    rows = c.rows()
    tasks = [
        {
            "id": r["id"],
            "question": r["q"],
            "action": r["kind"],
            "source": json.loads(r["intent"]).get("source", "GigaCode"),
        }
        for r in rows
        if not r["result"]
    ]
    return {
        "case": c.path.name,
        "state": c.get("status"),
        "questions": c.questions(),
        "active": tasks,
        "attempts": len(rows),
        "report": str(c.path / "report.md") if (c.path / "report.md").exists() else None,
    }


def render(c):
    lines = [
        f"# Расследование {c.path.name}",
        "",
        f"Тикет [открыть](ticket.md). Редакция {c.get('epoch')}. "
        f"Версия инструкций `{c.get('instructions')}`. GigaCode `{c.get('cli_version')}`.",
        "",
    ]
    rows = c.rows()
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
                f"Ожидание: {q['expected']}. Источник правила по тикету: {q['rule_source']}.",
                f"Со слов автора: {q['observed']}. Критерий ответа: {q['criterion']}.",
                "",
            ]
        )
        if q.get("warning"):
            lines.extend([q["warning"], ""])
        d = q["decision"] or q["local"]
        if d:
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
        lines += ["", "### Проверки и версии", ""]
        ruled = set()
        for row in rows:
            if row["q"] != q["id"] or row["kind"] in {"plan", "review"}:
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
            for h, p in zip(i["hypotheses"], i["predictions"], strict=True):
                lines.append(f"  Версия «{h}» предсказывает `{p}`.")
            matches = [p in r["out"] for p in i["predictions"]]
            if not r["code"] and sum(matches) == 1:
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
        if q["hypotheses"]:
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
    model_time = sum(
        durations.get(r["id"], 0) for r in rows if r["kind"] in {"split", "plan", "review"}
    )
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
