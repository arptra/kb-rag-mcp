"""Compare PL predicates on a single authorized harness contract, never as production facts."""

import operator
import re
from decimal import Decimal, InvalidOperation

from . import kb_route
from .common import digest

OPS = {
    ">": operator.gt,
    "<": operator.lt,
    "<=": operator.le,
    ">=": operator.ge,
    "=": operator.eq,
    "!=": operator.ne,
    "<>": operator.ne,
}
PROBES = {
    "condition": (
        "переход по условию",
        "контроль и граница дают предсказанные исходы",
        "расходится хотя бы один исход",
    ),
    "assign": (
        "расчёт в процедуре",
        "сумма на выходе равна выражению",
        "выход расходится при тех же операндах",
    ),
    "pass": (
        "передача готовой суммы",
        "сумма на входе равна переданной",
        "сумма изменилась до вызова",
    ),
    "call": (
        "вызов другого обработчика",
        "трасса содержит вход и выход вызываемой процедуры",
        "полная трасса проходит в обход",
    ),
    "round": (
        "округление",
        "результат меняется на половине младшего разряда",
        "другой результат при заданном масштабе",
    ),
    "retry": ("повтор", "повтор с тем же ключом меняет число записей", "новой проводки нет"),
    "rollback": ("откат", "после отката изменение не сохранено", "финальная запись осталась"),
    "exception": ("исключение", "путь переходит в обработчик ошибки", "исключение не перехвачено"),
}


def outcome(value, op, limit):
    if op in ("is null", "is not null"):
        return (value is None) == (op == "is null")
    if value is None or op not in OPS:
        return None
    try:
        a, b = Decimal(str(value).replace(",", ".")), Decimal(str(limit).replace(",", "."))
        if a.is_finite() and b.is_finite():
            return OPS[op](a, b)
    except InvalidOperation:
        return None


def hypotheses(q):
    unique = {}
    for f in q.get("pl_facts", []):
        kind = f["kind"]
        if kind not in PROBES:
            continue
        key = digest(
            [
                f.get(k)
                for k in ("source", "sha", "path", "declaration", "symbol", "kind", "expression")
            ]
        )
        title, expected, refute = PROBES[kind]
        unique.setdefault(
            key,
            dict(
                f,
                id=key,
                status="open",
                mechanism=title,
                expected=expected,
                refute=refute,
                check="Проверить на синтетическом входе и контроле, записать вход, выход и путь выполнения",
            ),
        )
    return sorted(
        unique.values(), key=lambda h: (h["kind"] != "condition", h["kind"] == "call", h["id"])
    )


def precommit(q, source, test, solution):
    """Freeze *before* dispatch, even if the model never produces competing explanations."""
    spec = source.get("fixture")
    if not spec or q.get("active", {}).get("design_source") != "fixture":
        return
    candidates = [
        h
        for h in hypotheses(q)
        if h["kind"] == "condition"
        and h["source"] == test["source"]
        and h["sha"] == test.get("revision")
    ]
    primary = [h for h in candidates if h["path"] == spec["path"] and h["line"] == spec["line"]]
    if len(primary) != 1:
        return
    guard = primary[0]
    name = guard["field"]
    var = spec.get("bind", {}).get(name, name)
    if not all(var in solution[k] for k in ("normal", "boundary")):
        return
    predictions = {}
    for h in candidates:
        if h["field"].casefold() != name.casefold():
            continue
        values = [outcome(solution[k][var], h["op"], h["value"]) for k in ("normal", "boundary")]
        if None in values:
            continue
        then, otherwise = spec["then"], spec["else"]
        if h["id"] != guard["id"]:
            if not h.get("simple") or not guard.get("simple"):
                continue
            labels = {str(label).casefold(): label for label in (then, otherwise)}
            then = labels.get(str(h.get("then_label", "")).casefold())
            otherwise = labels.get(str(h.get("else_label", "")).casefold())
            if then is None or otherwise is None or then == otherwise:
                continue
        predictions[h["id"]] = [then if flag else otherwise for flag in values]
    if guard["id"] not in predictions:
        return
    key = digest(
        [test["source"], test["revision"], test["check"], solution["normal"], solution["boundary"]]
    )
    q.setdefault("predicate_tests", {}).setdefault(
        key, dict(primary=guard["id"], predictions=predictions)
    )


def refresh(co, q, tests):
    if not q.get("pl_facts"):
        q.pop("mechanisms", None)
        return
    cases = hypotheses(q)
    completed = {e["id"] for e in tests if not e.get("code")}
    for run in q.get("active", {}).get("trials", []):
        if run["id"] not in completed or run.get("status") != "matched":
            continue
        key = digest([run["source"], run["sha"], run["check"], run["normal"], run["boundary"]])
        predictions = q.get("predicate_tests", {}).get(key, {}).get("predictions", {})
        if len({tuple(v) for v in predictions.values()}) < 2:
            continue
        actual = [run["actual_control"], run["actual"]]
        for case in cases:
            expected = predictions.get(case["id"])
            if expected is None:
                continue
            status = "compatible" if expected == actual else "falsified"
            case.setdefault("observations", []).append(
                dict(id=run["id"], predicted=expected, observed=actual)
            )
            case.update(
                test=run["id"],
                status=status
                if case["status"] == "open"
                else "falsified"
                if "falsified" in (case["status"], status)
                else "compatible",
            )
    for run in q.get("amount_tests", {}).values():
        if not run.get("observed") or run.get("receipt") not in completed:
            continue
        for case in cases:
            if expected := run["predictions"].get(case["id"]):
                case["observations"] = [
                    dict(id=run["receipt"], predicted=expected, observed=run["observed"])
                ]
                case.update(
                    test=run["receipt"],
                    status="compatible" if expected == run["observed"] else "falsified",
                )
    q["mechanisms"] = cases


def validate(q, d):
    text = str(d.get("summary", ""))
    if re.search(
        r"(?i)\b(?:сторнируйте|верните|спишите|зачислите|скорректируйте|проведите\s+(?:возврат|плат[её]ж)|(?:рекоменд\w*|следует|нужно|необходимо)\s+(?:вернуть|зачислить|списать|сторнировать|скорректировать))\b",
        text,
    ):
        raise ValueError("Решения о финансовой операции остаются за уполномоченным сотрудником")
    if d.get("kind") not in {"incident", "trace", "attempts", "rule"}:
        return
    if gap := kb_route.gap(q):
        raise ValueError(gap)
    if q.get("plsql_only") and d.get("kind") == "trace":
        raise ValueError(
            "Для причины в PL+ нужен тест обработчика с контролем и историей на том же SHA"
        )
    if d.get("kind") in {"incident", "trace"}:
        match = q.get("local_match", {})
        if match.get("state") in {"ambiguous", "blocked"}:
            raise ValueError("Связь локальных записей неоднозначна или неполна")
        if any(b.get("kind") == "conflict" for b in match.get("branches", [])):
            raise ValueError("Обнаружены противоречия в локальных записях")


def recommendation(q):
    decision = q.get("decision") or {}
    match = q.get("local_match", {})
    branches = match.get("branches", [])
    if (
        decision.get("kind") != "incident"
        or match.get("state") != "unambiguous"
        or len(branches) != 1
        or branches[0].get("kind") != "multiple_final_postings"
        or branches[0].get("reversed_ids")
        or not decision.get("control")
        or not decision.get("history")
        or decision["history"].get("id") not in branches[0].get("refs", [])
        or q.get("operation") != branches[0].get("operation")
        or q.get("attempt") != branches[0].get("attempt")
        or not q.get("attempt")
        or not decision.get("code")
    ):
        return ""
    if not re.search(r"(?i)дважды|повторн|дубл|двойн", decision.get("summary", "")) or re.search(
        r"(?i)\b(?:нет|не|без|исключ\w*|отсутств\w*)\b", decision.get("summary", "")
    ):
        return ""
    return (
        f"Передать сотруднику на проверку основания для корректировки. "
        f"Код {decision['code']['id']}, тест с контролем {decision['evidence']}, "
        f"событие {decision['history']['id']}. Финансовые действия не выполнялись."
    )


def narrative(q):
    if not q.get("mechanisms"):
        return []
    lines = [
        "### Проверяемые механизмы",
        "",
        "Статус относится к прогнозу в контракте теста. Выбор обработчика исторической операции требует отдельной трассы.",
        "",
    ]
    if q.get("amount_gap"):
        lines.append(q["amount_gap"])
    for test in q.get("amount_tests", {}).values():
        lines.append(
            f"Проба суммы · {test['source']} · SHA {test['sha']} · {test['input']} · {test.get('receipt', 'нет запуска')}"
        )
    for h in q["mechanisms"]:
        lines.append(
            f"- {h['symbol'] or h['path']} · {h['mechanism']} · {h['expression']} · {h['receipt']} · {h['status']}. "
            f"Ожидается, что {h['expected']}. Опровержение · {h['refute']}."
        )
        if h.get("observations"):
            for o in h["observations"]:
                lines.append(
                    f"  - {o['id']} · контроль и граница · прогноз {o['predicted']}, получено {o['observed']}."
                )
        else:
            lines.append("  - " + h["check"] + ".")
    return lines
