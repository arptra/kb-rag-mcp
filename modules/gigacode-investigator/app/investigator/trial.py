"""Bind solver assignments to an approved Git check and interpret its worker receipt."""

import json
import math
import re

from .common import ID, LIMIT, clean, digest, dump

FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}")
SHA = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")


def _fixture(template, solution):
    """Every varying input must reach the same leaf of the two cases."""
    if not isinstance(template, dict) or not all(
        isinstance(template.get(k), dict) for k in ("normal", "boundary")
    ):
        raise ValueError("В input нужны normal и boundary")
    paths = {"normal": {}, "boundary": {}}
    seen = set()

    def bind(node, path):
        if len(path) > 16:
            raise ValueError("Слишком глубокий шаблон input")
        if isinstance(node, (dict, list)) and not node:
            raise ValueError("Пустое поле input")
        if isinstance(node, dict):
            return {k: bind(v, (*path, k)) for k, v in node.items()}
        if isinstance(node, list):
            return [bind(v, (*path, i)) for i, v in enumerate(node)]
        case, _, var = node.partition(".") if isinstance(node, str) else ("", "", "")
        scope = path[0] if path[0] in paths else "normal"
        if case != "$" + scope or var not in solution[scope]:
            raise ValueError("В input допустимы ссылки $normal.имя и $boundary.имя своего случая")
        if path[0] in paths:
            paths[scope][path[1:]] = var
        elif dump(solution["normal"][var]) != dump(solution["boundary"][var]):
            raise ValueError("Общее поле input должно быть одинаковым в обоих случаях")
        seen.add(var)
        return solution[scope][var]

    data = bind(template, ())
    if (
        not paths["normal"]
        or paths["normal"] != paths["boundary"]
        or seen != solution["normal"].keys()
        or dump(data["normal"]) == dump(data["boundary"])
    ):
        raise ValueError(
            "Передайте все переменные и одинаковые поля контрольного и граничного входа"
        )
    encoded = dump(data)
    if len(encoded) > 8000 or clean(encoded) != encoded:
        raise ValueError("Требуется небольшая синтетическая фикстура без секретов")
    return data


def build(test, solution, *, artifact_prefix=""):
    """Construct data only. Coordinator.normalize still enforces the configured check list."""
    if not isinstance(test, dict) or set(test) - {
        "source",
        "check",
        "input",
        "control_field",
        "result_field",
        "revision",
    }:
        raise ValueError("Для теста разрешены только источник, имя проверки, вход, поля и SHA")
    control, result = test.get("control_field", "normal"), test.get("result_field", "boundary")
    if (
        not all(isinstance(test.get(k), str) and ID.fullmatch(test[k]) for k in ("source", "check"))
        or not all(isinstance(x, str) and FIELD.fullmatch(x) for x in (control, result))
        or control == result
        or {control, result} & {"events", "event"}
    ):
        raise ValueError("Нужны source, check и два разных поля результата")
    pred = solution["predictions"]
    by_outcome = {pred[key]: key for key in sorted(pred)}
    if len(by_outcome) < 2:
        raise ValueError("Прогнозы не различаются")
    # The existing check wire format expects two representatives. Commit to the
    # full set, including the control predictions, before the worker starts.
    pair = list(by_outcome)[:2]
    raw = {
        "action": "test",
        "source": test["source"],
        "check": test["check"],
        "input": _fixture(test.get("input"), solution),
        "hypotheses": [by_outcome[value] for value in pair],
        "predictions": [f"{result}={value}" for value in pair],
        "artifact": artifact_prefix
        + "Сравнение прогноза и результата на двух входах "
        + digest([solution, control, result]),
    }
    if "revision" in test:
        if not isinstance(test["revision"], str) or not SHA.fullmatch(test["revision"]):
            raise ValueError("Для проверки указан неполный SHA")
        raw["revision"] = test["revision"]
    return raw


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Повтор поля JSON")
    return obj


def _marker(value):
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and math.isfinite(value):
        return dump(value)
    return None


def _parse(out, fields):
    """Only top-level fields count. Never search event bodies, input echoes or substrings."""
    values = {field: [] for field in fields}
    events = []
    if out.lstrip().startswith("{"):
        try:
            rows = [json.loads(out, object_pairs_hook=_unique)]
        except ValueError:
            rows = [
                json.loads(line, object_pairs_hook=_unique)
                for line in out.splitlines()
                if line.strip()
            ]
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("events", []), list):
                raise ValueError("Ожидаются объекты JSON и список events")
            events.extend(row.get("events", []))
            if "event" in row:
                events.append(row)
                continue
            for field in fields:
                if field in row:
                    values[field].append(_marker(row[field]))
    else:
        for line in out.splitlines():
            key, sep, value = line.partition("=")
            if sep and key in values:
                values[key].append(value)
    return events, [v[0] if len(v) == 1 else None for v in values.values()]


def record(test, solution, receipt, contour, *, artifact_prefix=""):
    """Keep observed outcome and provenance distinct from the synthetic assignments."""
    raw = build(test, solution, artifact_prefix=artifact_prefix)
    r = receipt if isinstance(receipt, dict) else {}
    intent = r["intent"] if isinstance(r.get("intent"), dict) else {}
    job = intent["action"] if isinstance(intent.get("action"), dict) else {}
    sha, out = r.get("version", ""), r.get("out", "")
    fields = test.get("control_field", "normal"), test.get("result_field", "boundary")
    entry = {
        "id": r.get("id"),
        "source": raw["source"],
        "check": raw["check"],
        "contour": contour,
        "sha": sha,
        "start": r.get("start"),
        "end": r.get("end"),
        "input": job.get("input"),
        "control_field": fields[0],
        "result_field": fields[1],
        **{k: solution[k] for k in ("normal", "boundary", "control", "predictions", "score")},
        "events": [],
        "stdout": out,
        "code": r.get("code"),
        "error": r.get("error", ""),
        "actual_control": None,
        "actual": None,
        "supported": [],
        "status": "inconclusive",
    }
    if entry["code"]:
        entry["status"] = "error"
    expected = {k: raw[k] for k in ("action", "check", "input")}
    if "revision" in job and "revision" in raw:
        expected["revision"] = raw["revision"]
    if (
        not entry["id"]
        or not contour
        or type(entry["code"]) is not int
        or not all(
            type(t) in (int, float) and math.isfinite(t) for t in (entry["start"], entry["end"])
        )
        or entry["start"] > entry["end"]
        or not isinstance(sha, str)
        or not SHA.fullmatch(sha)
        or sha != intent.get("source_version")
        or sha != raw.get("revision", sha)
        or dump(job) != dump(expected)
        or any(intent.get(k) != raw[k] for k in ("source", "artifact", "predictions", "hypotheses"))
        or not isinstance(out, str)
        or len(out) >= LIMIT
        or "[вывод усечён]" in out
    ):
        entry["error"] = (
            entry["error"] or "Неполный вывод или нет привязки к запланированному тесту и SHA"
        )
        return entry
    try:
        entry["events"], (entry["actual_control"], entry["actual"]) = _parse(out, fields)
    except (ValueError, OverflowError, RecursionError):
        entry["error"] = entry["error"] or "Не удалось однозначно прочитать результат теста"
        return entry
    if entry["code"]:
        return entry
    entry["supported"] = [
        key
        for key, prediction in entry["predictions"].items()
        if prediction == entry["actual"] and entry["control"][key] == entry["actual_control"]
    ]
    if entry["supported"]:
        entry["status"] = "matched"
    else:
        entry["error"] = "Контроль и результат вместе не подтвердили ни один прогноз"
    return entry


def quotes(test, record, quote, control):
    """Validate the exact two cited observations, including fields in one JSON line."""
    if record["status"] != "matched":
        return False
    for text, field, actual in (
        (quote, test.get("result_field", "boundary"), record["actual"]),
        (control, test.get("control_field", "normal"), record["actual_control"]),
    ):
        if not text or text not in record["stdout"]:
            return False
        if record["stdout"].lstrip().startswith("{"):
            try:
                obj = json.loads("{" + text + "}", object_pairs_hook=_unique)
                if list(obj) != [field] or _marker(obj[field]) != actual:
                    return False
            except (ValueError, OverflowError, RecursionError):
                return False
        elif text != f"{field}={actual}":
            return False
    return True
