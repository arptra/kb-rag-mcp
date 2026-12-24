import json
import shlex

from . import (
    case_work,
    counterfactual,
    initiative,
    kb_route,
    mechanisms,
    metadata,
    reconciliation,
    source_focus,
)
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
    if not c.get("verification"):
        lines.extend(
            [
                "Итог расследования · "
                + case_work.RESULTS[case_work.status(list(questions.values()))]
                + ".",
                "",
            ]
        )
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
    if c.get("config", {}).get("data_mode") != "test":
        lines += [
            "## Границы расследования",
            "",
            "Инцидент в продакшене. Факты об операции проверяются только по локальным вложениям. "
            "Стенд используется для изучения структуры и синтетических проверок. "
            "Результат теста не устанавливает событие у клиента.",
            "",
        ]
        for name, reason in sorted(c.get("excluded_sources", {}).items()):
            lines.append(f"- {name} · {reason}")
        for qid, q in questions.items():
            for item in q.get("metadata_reads", []):
                ref = item["id"]
                state = "ошибка" if item["code"] else "метаданные"
                lines.append(f"- {qid} · {item['tool']} · {state} · [{ref}](evidence/{ref}.json)")
        lines.append("")
    lines += ["## Источники", ""]
    for warning in c.get("input_warnings", []):
        lines.append("- " + warning)
    if c.get("workbook_summaries"):
        from .workbook import report as workbook_report

        lines.extend(workbook_report(c.get("workbook_summaries")))
    if c.get("cli_unavailable"):
        lines += ["Модель CLI не запущена. Выполнены автономные проверки источников.", ""]
        if str(c.get("cli_unavailable")).startswith("GigaCode "):
            lines.extend([c.get("cli_unavailable"), ""])
    access = c.get("access", {})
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
        if c.get("access") is not None:
            stats = access.get(name, {})
            if "tools" in info:
                lines[-1] += f" · объявлено инструментов чтения {len(info['tools'])}"
            if stats:
                lines[-1] += (
                    f" · с данными {stats['data']} · пустых ответов {stats['empty']}"
                    f" · ошибок чтения {stats['errors']} · [{stats['last']}](evidence/{stats['last']}.json)"
                )
            else:
                lines[-1] += " · запрос данных не выполнялся"
    if not registry:
        lines.append("Источники для инструментальных проверок не настроены.")
    lines.append("")
    lines.extend(case_work.overview(c))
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
        if q.get("flow"):
            lines.extend([initiative.progress(q["flow"]), ""])
        if q.get("amount_observations"):
            lines.extend(["Сверка сумм в локальных выгрузках", ""])
            lines.extend("- " + line for line in q["amount_observations"])
            lines.append("")
        for section in (
            reconciliation.report,
            source_focus.narrative,
            kb_route.narrative,
            metadata.narrative,
            mechanisms.narrative,
            case_work.narrative,
        ):
            content = section(q)
            if content:
                lines.extend([*content, ""])
        if advice := mechanisms.recommendation(q):
            lines.extend([advice, ""])
        if q.get("test_gap") and not q.get("flow", {}).get("tests"):
            lines.extend([q["test_gap"], ""])
        if q.get("plsql_only"):
            lines.append("Область проверки кода · PL+ и PL/SQL.")
        for ref, entry in q.get("requirement_reads", {}).items():
            text = "выдержка, источник усечён" if entry["truncated"] else "ответ источника"
            names = ", ".join(entry.get("symbols", []))
            lines.append(
                f"- {entry['tool']} · {text} · [{ref}](evidence/{ref}.json)"
                + (f" · ориентиры для поиска в коде · {names}" if names else "")
            )
        if q.get("pl_declarations"):
            lines.extend(
                [
                    "",
                    "Имена из задания и документов. Объявление в исходниках само по себе не подтверждает вызов для этой операции.",
                    "",
                ]
            )
            for key, ids in q["pl_declarations"].items():
                refs = ", ".join(f"[{ref}](evidence/{ref}.json)" for ref in ids)
                lines.append(
                    f"- {key} · "
                    + (
                        "объявление найдено · " + refs
                        if ids
                        else "объявление не подтверждено в прочитанных строках"
                    )
                )
            lines.append("")
        if q.get("experience"):
            lines.append("Опыт похожих дел использован при выборе проверок.")
            for item in q["experience"]:
                lines.append(
                    f"- {', '.join(item['steps'])} · подтверждено {item['confirmed']}/{item['cases']}"
                )
            lines.append("")
        if q.get("code_status") and q["goal"] != "rule":
            lines.append("Проверка кода · " + q["code_status"])
        if q.get("sweeps"):
            from .repo_sweep import describe

            lines.extend(["", "Охват исходников", ""])
            for name, s in q["sweeps"].items():
                lines.append("- " + describe(name, s))
                if text := s.get("legacy_text"):
                    lines.append(
                        f"  Дополнительный текстовый индекс · файлов {text['indexed']}, отклонено {text['excluded']}, "
                        f"совпадений {text['matches']}. Только ориентиры. Первые {len(text['leads'])} ниже."
                    )
                    lines.extend(
                        f"  - {v['path']} · строка {v['line']} · {v['kind']}" for v in text["leads"]
                    )
                if s.get("ledger"):
                    lines.append(f"  Журнал файлов и цитат · [{s['ledger']}]({s['ledger']})")
                if s.get("reasons"):
                    lines.append(
                        "  Причины пропусков · "
                        + ", ".join(f"{k} {v}" for k, v in s["reasons"].items())
                    )
                r = s.get("reader", {})
                if r:
                    lines.append(
                        f"  Отмечено кандидатов моделью · {r['candidates']}. Неопределённых · {r['uncertain']}. Осталось файлов · {r['pending']}."
                    )
            lines.extend(
                [
                    f"Локальных запросов к графу · {len(q.get('graph_log', []))}. Совпадение символов и цитаты показывают места проверки. Для вывода об операции нужны отдельные доказательства.",
                    "",
                ]
            )
        if q.get("code_progress"):
            lines.extend([q["code_progress"], ""])
            lines.extend("- " + item for item in q["code_reads"])
            lines.extend("- Ошибка Git · " + item for item in q["code_failures"])
            if q.get("code_alternatives"):
                lines.extend(["", "Одноимённые реализации в прочитанном коде", ""])
                for group in q["code_alternatives"]:
                    defs = ", ".join(
                        f"{site['path']}:{site['line']}"
                        + (" (вызов подтверждён javac)" if site["linked"] else "")
                        for site in group["definitions"]
                    )
                    calls = ", ".join(f"{site['path']}:{site['line']}" for site in group["callers"])
                    lines.append(
                        f"- {group['name']} · {defs}. Возможные места вызова · "
                        + (calls or "не найдены")
                    )
            if q.get("code_conditions"):
                lines.extend(
                    [
                        "",
                        "Условия в исходниках. Срабатывание для операции требует отдельного подтверждения.",
                        "",
                    ]
                )
                lines.extend("- " + item for item in q["code_conditions"])
            if q.get("code_gap"):
                lines.append("Осталось проверить · " + q["code_gap"])
            lines.append("")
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
        if d and d["kind"] == "attempts":
            lines.append(f"Проверены попытки операции {q['operation']}.")
            for part in d["attempts"]:
                lines.append(f"- Попытка {part['attempt']} · {part['summary']}")
                for label, ref in (
                    ("Результат", {"id": part["evidence"], "quote": part["quote"]}),
                    ("История", part["history"]),
                    ("Условие", part["code"]),
                    ("Правило", part["rule"]),
                ):
                    lines.append(
                        f"  - {label} [{ref['id']}](evidence/{ref['id']}.json) · {ref['quote']}"
                    )
        elif d and d["kind"] in {"incident", "trace"}:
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
        if q.get("diagnosis", {}).get("candidates"):
            lines.extend(
                [
                    "",
                    "### Версии для проверки",
                    "",
                    "Предположения поискового алгоритма. Подтверждённые выводы приведены отдельно.",
                    "",
                ]
            )
            for candidate in q["diagnosis"]["candidates"][:8]:
                refs = " ".join(f"[{rid}](evidence/{rid}.json)" for rid in candidate["refs"][:4])
                lines.append(
                    f"- {candidate['description']}. {candidate['check'].rstrip('?')}. {refs}".rstrip()
                )
            lines.append("")
        path = q.get("data_path", {})
        if path.get("steps"):
            lines.extend(["", "### Как получены идентификаторы", ""])
            for step in path["steps"]:
                lines.append(
                    f"- {step['source']} · {step['tool']} · искали {step['target']} · [{step['id']}](evidence/{step['id']}.json)"
                )
        if path.get("truncated"):
            lines.append("Поиск пути получения данных ограничен бюджетом.")
        lines.extend(counterfactual.narrative(q))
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
            if "record_numbers" in r and r["record_numbers"]:
                numbers = ", ".join(str(n) for n in r["record_numbers"][:20])
                if len(r["record_numbers"]) > 20:
                    numbers += "…"
                lines.append(f"  Совпавшие записи локального снимка · {numbers}.")
            if r["command"]:
                lines.append(
                    "  Команда или источник: `" + shlex.join(str(a) for a in r["command"]) + "`."
                )
            if r["version"]:
                lines.append(f"  Версия: `{r['version']}`.")
            if "input" in i["action"]:
                lines.append(f"  JSON на stdin: `{dump(i['action']['input'])}`.")
            if i.get("artifact", "").startswith("replay:"):
                lines.append("  Синтетическая проверка воспроизводимости.")
                continue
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
