"""Local aggregate counts. Never emit case labels, ticket hashes, quotes or evidence."""

import hashlib
import json
import math
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from .common import dump

_COUNTERS = (
    "cases",
    "questions",
    "partial",
    "needs_data",
    "with_trial",
    "trials",
    "matched",
    "error",
    "inconclusive",
    "ssh_prompts",
    "ssh_untracked_cases",
)


def _question(q):
    # active._run appends these only after receiving a worker receipt. A
    # pending input, design or rejected proposal never counts as a run.
    trials = {
        t["id"]: t["status"]
        for t in (q.get("active") or {}).get("trials", [])
        if isinstance(t.get("id"), str)
        and t["id"]
        and t.get("status") in ("matched", "error", "inconclusive")
    }
    partial = q["status"] == "частичный"
    return Counter(
        trials.values(),
        questions=1,
        partial=int(partial),
        needs_data=int(partial and bool((q.get("missing") or "").strip())),
        trials=len(trials),
        with_trial=int(bool(trials)),
    )


def _read(path):
    # A mode=ro connection alone can leave -wal and -shm files behind on
    # closed journals. Include a live WAL when one already exists.
    uri = path.as_uri() + "?mode=ro"
    if not path.with_name(path.name + "-wal").exists():
        uri += "&immutable=1"
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
        db.execute("BEGIN")
        meta = {
            k: json.loads(v)
            for k, v in db.execute(
                "SELECT k,v FROM meta WHERE k IN "
                "('status','verification','config','created','ssh_prompts','ticket_text')"
            )
        }
        if meta.get("status") != "готово" or "verification" in meta:
            return None
        questions = {}
        for (data,) in db.execute("SELECT data FROM questions"):
            q = json.loads(data)
            if q.get("goal") == "incident" and q.get("status") in ("частичный", "установлен"):
                questions[q["quote"]] = _question(q)
        if not questions:
            return None
        config = meta.get("config", {})
        enabled = (
            config.get("active_experiments") is True and config.get("experiment_passes", 2) > 0
        )
        created = meta["created"]
        if not math.isfinite(created):
            raise ValueError
        # The 1800-character ticket_context may be common to different cases.
        # Never use it as a substitute for the complete ticket.
        file = path.parent / "ticket.md"
        content = meta.get("ticket_text", "").encode()
        if not content and file.is_file() and not file.is_symlink():
            content = file.read_bytes()
        ticket = hashlib.sha256(content).digest() if content else None
        return (
            "active" if enabled else "baseline",
            created,
            ticket,
            questions,
            meta.get("ssh_prompts"),
        )


def summary(home):
    """Count all complete incident runs. Compare only the newest per scenario and mode."""
    modes = ("baseline", "active")
    totals = {mode: dict.fromkeys(_COUNTERS, 0) for mode in modes}
    latest = {mode: {} for mode in modes}
    skipped = 0
    for path in sorted(Path(home).absolute().glob("*/state.sqlite")):
        if path.parent.name.startswith(".") or path.parent.is_symlink() or path.is_symlink():
            continue
        try:
            result = _read(path)
        except (
            OSError,
            sqlite3.Error,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OverflowError,
            RecursionError,
        ):
            skipped += 1
            continue
        if not result:
            continue
        mode, created, ticket, questions, ssh = result
        counts = totals[mode]
        counts["cases"] += 1
        if type(ssh) is int and ssh >= 0:
            counts["ssh_prompts"] += ssh
        else:
            counts["ssh_untracked_cases"] += 1
        for quote, stats in questions.items():
            for key, value in stats.items():
                counts[key] += value
            key = (ticket, quote)
            previous = latest[mode].get(key)
            if ticket and quote and (not previous or created > previous[0]):
                latest[mode][key] = (created, stats)

    paired = dict(questions=0, baseline_needs_data=0, now_with_trial=0, now_closed_with_trial=0)
    for key in latest["baseline"].keys() & latest["active"].keys():
        paired["questions"] += 1
        if latest["baseline"][key][1]["needs_data"]:
            paired["baseline_needs_data"] += 1
            current = latest["active"][key][1]
            paired["now_with_trial"] += current["with_trial"]
            paired["now_closed_with_trial"] += int(
                not current["partial"] and current["matched"] > 0
            )
    return dict(**totals, paired=paired, skipped=skipped)


def display(home, as_json=False):
    result = summary(home)
    if as_json:
        print(dump(result))
        return
    for mode, label in (("baseline", "Без решателя"), ("active", "С решателем")):
        c = result[mode]
        print(
            f"{label} · дел {c['cases']} · вопросов {c['questions']} · частичных {c['partial']} · "
            f"нужны данные {c['needs_data']} · запросов SSH-ключа {c['ssh_prompts']} · "
            f"дел без счётчика SSH {c['ssh_untracked_cases']}"
        )
    c = result["active"]
    print(
        f"Автоматические эксперименты · вопросов {c['with_trial']} · запусков {c['trials']} · "
        f"совпало с прогнозом {c['matched']} · ошибок {c['error']} · без вывода {c['inconclusive']}"
    )
    p = result["paired"]
    print(
        f"Пар с одинаковой жалобой и вопросом · {p['questions']} (последний запуск в каждом режиме)"
    )
    print(
        f"Раньше требовались данные · {p['baseline_needs_data']} · из них с экспериментом "
        f"{p['now_with_trial']} · причина установлена и прогноз совпал {p['now_closed_with_trial']}"
    )
    print(
        "Потребность в данных оценена по частичным выводам. Обращения к человеку за фактами не измерялись."
    )
    if result["skipped"]:
        print(f"Не удалось прочитать журналов · {result['skipped']}")
