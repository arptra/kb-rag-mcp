"""Public progress from coordinator events and durable attempt start/finish records."""

import asyncio
import json
import re
import time
from pathlib import Path

from .access import WAITING
from .common import clean
from .roles import LABELS

INTERVAL = 5
RUNNING = {"запускается", "работает"}
ACTIONS = {
    **LABELS,
    "split": "Разбираю жалобу на вопросы",
    "plan": "Выбираю следующую проверку",
    "review": "Проверяю вывод по доказательствам",
    "discover": "Получаю список инструментов MCP",
    "describe": "Читаю схему инструмента MCP",
    "call": "Вызываю инструмент MCP",
    "clone": "Клонирую репозиторий",
    "search": "Ищу в источнике",
    "lookup": "Проверяю запись",
    "read": "Читаю файл или документ",
    "test": "Запускаю проверку",
}


def brief(value, limit=120):
    return " ".join(clean(str(value)).split())[:limit]


def describe(kind, intent):
    job = intent.get("action", {})
    verb = ACTIONS.get(kind, kind)
    if kind == "review" and intent.get("redirect"):
        verb = "Ищу другой способ проверить гипотезу"
    target = job.get("tool") or job.get("check") or job.get("path") or job.get("query")
    if kind == "lookup" and intent.get("local_attachment"):
        target = "сверка полей" if target == "@fields" else "по ключу внутри выгрузки"
    parts = [verb, intent.get("source_label") or intent.get("source") or "GigaCode"]
    if target:
        parts.append(target)
    return " · ".join(brief(p) for p in parts)


def activity(q, kind, intent):
    # Do not pass through document names, repository URLs, prompts, SQL or tool arguments.
    label = ACTIONS.get(kind, "Проверка")
    if kind == "review" and intent.get("redirect"):
        label = "Поиск другой версии"
    tool = intent.get("action", {}).get("tool")
    if (
        kind in {"call", "describe"}
        and isinstance(tool, str)
        and re.fullmatch(r"[\w.-]{1,64}", tool)
    ):
        label = tool
    prefix = f"{q} · " if re.fullmatch(r"[QC]\d+", q) else ""
    return prefix + label


def active_tasks(c, now):
    rows = c.db.execute(
        "SELECT id,q,kind,intent,started,deadline FROM attempts "
        "WHERE epoch=? AND result IS NULL ORDER BY started",
        (c.get("epoch"),),
    )
    tasks = []
    for r in rows:
        intent = json.loads(r["intent"])
        tasks.append(
            {
                "id": r["id"],
                "question": r["q"],
                "action": r["kind"],
                "source": intent.get("source", "GigaCode"),
                "detail": describe(r["kind"], intent),
                "public_activity": activity("*", r["kind"], intent),
                "elapsed_seconds": max(0, int(now - r["started"])),
                "deadline": r["deadline"],
            }
        )
    return tasks


def task_line(task):
    q = task["question"]
    prefix = "" if q == "*" else q + " · "
    return f"{prefix}{task['detail']} · ожидание {task['elapsed_seconds']} с"


async def heartbeat(c):
    while True:
        await asyncio.sleep(INTERVAL)
        tasks = active_tasks(c, time.time())
        if tasks:
            for task in tasks:
                c.output(task_line(task))
        else:
            stage = c.get("stage", {})
            elapsed = max(0, int(time.time() - stage.get("since", time.time())))
            c.output(f"{stage.get('label', 'Подготовка')} · ожидание {elapsed} с")


def snapshot(c):
    from . import case_work

    now = time.time()
    owned = c.owned()
    # Read a consistent view while parallel workers may be finishing.
    c.db.execute("BEGIN")
    try:
        state = c.get("status", "запускается")
        stage = c.get("stage", {})
        latest = c.get("last_event")
        tasks = active_tasks(c, now)
        qs = c.questions()
        case_work.in_flight(c, qs)
        attempts = c.db.execute(
            "SELECT COUNT(*) FROM attempts WHERE epoch=?", (c.get("epoch"),)
        ).fetchone()[0]
        if state in RUNNING and not owned and not c.owned():
            state = "прервано"
        report = c.path / ("verify.md" if c.get("verification") else "report.md")
        return {
            "case": c.path.name,
            "data_mode": c.get("config", {}).get("data_mode", "production"),
            "excluded_sources": c.get("excluded_sources", {}),
            "ssh_request": c.get("ssh_request") if state == WAITING else None,
            "state": state,
            "investigation_status": None if c.get("verification") else case_work.status(qs),
            "inventory": c.get("inventory", {}),
            "resources": c.get("resources", {}),
            "stage": "Проверка завершена"
            if report.name == "verify.md" and state == "готово"
            else stage.get("label"),
            "stage_since": stage.get("since"),
            "last_event": latest,
            "questions": qs,
            "questions_finished": sum(q["status"] != "открыт" for q in qs),
            "active": tasks if state in RUNNING else [],
            "attempts": attempts,
            "progress_log": str(c.path / "progress.log"),
            "report": str(report) if state == "готово" and report.is_file() else None,
        }
    finally:
        c.db.execute("COMMIT")


def show(state, show_questions=True):
    print(f"{state['case']} · {state['state']}", flush=True)
    if result := state.get("investigation_status"):
        from .case_work import RESULTS

        print("Итог расследования · " + RESULTS[result], flush=True)
    if state.get("data_mode") == "production":
        print(
            "Продакшен · записи из приложений · на стенде только структура и синтетические проверки",
            flush=True,
        )
    elif state.get("data_mode") == "test":
        print("Тестовый инцидент · разрешена история стенда", flush=True)
    if state["stage"]:
        print(f"Этап: {state['stage']}", flush=True)
    qs = state["questions"]
    if qs:
        subject = "тезисов" if qs[0]["id"].startswith("C") else "вопросов"
        print(f"Обработано {subject}: {state['questions_finished']}/{len(qs)}", flush=True)
        if show_questions:
            from .verify_view import LABELS as verdicts

            for q in qs:
                status = verdicts.get(q["status"], q["status"])
                print(f"{q['id']} · {status} · {brief(q['quote'])}", flush=True)
                if q.get("flow"):
                    from .initiative import progress

                    print(progress(q["flow"]), flush=True)
                if state_q := q.get("active"):
                    print(
                        f"Экспериментов {len(state_q['trials'])} · независимых проверок {len(state_q['probes'])} · версий по операции {len(state_q['alive'])}",
                        flush=True,
                    )
                if q.get("missing") and q["status"] == "частичный":
                    print("Нужно подтвердить · " + brief(q["missing"], 350), flush=True)
                if q.get("stop"):
                    print(q["stop"], flush=True)
    for task in state["active"]:
        print(task_line(task), flush=True)
    if state["last_event"]:
        print("Последнее событие:", state["last_event"]["text"], flush=True)
    if state["state"] == WAITING:
        print(f"Укажи путь к приватному SSH-ключу для {state['ssh_request']}.", flush=True)
        print(f"investigate resume {state['case']} --ssh-key /path/to/key", flush=True)
    if state["state"] == "прервано":
        print(f"Для продолжения: investigate resume {state['case']}", flush=True)
    if state["report"]:
        report = Path(state["report"])
        if report.name == "verify.md":
            print("Результат проверки:", report.with_suffix(".html"), flush=True)
            print("Данные проверки:", report.with_suffix(".json"), flush=True)
        print("Отчёт:", state["report"], flush=True)
