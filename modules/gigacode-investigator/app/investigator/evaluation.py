"""Score closed incident journals or rank isolated snapshots. Labels stay outside the planner."""

import json
import math
import sqlite3
import statistics
from contextlib import closing
from pathlib import Path

from . import diagnosis, itinerary, provenance, trial
from .common import ID, read_json
from .roles import MODEL_ROLES


def _names(item, key):
    values = item.get(key, [])
    if not isinstance(values, list) or not all(isinstance(s, str) and s.strip() for s in values):
        raise ValueError(f"В {key} требуется список непустых строк")
    if len(set(values)) != len(values):
        raise ValueError(f"Повтор в разметке {key}")
    return set(values)


def _closed(home, case, qid):
    if not all(isinstance(s, str) and ID.fullmatch(s) for s in (case, qid)):
        raise ValueError("Неверный ID контрольного дела или вопроса")
    folder = home / case
    path = folder / "state.sqlite"
    if folder.is_symlink() or path.is_symlink() or not path.is_file():
        raise ValueError("Не найден локальный журнал контрольного дела")
    uri = path.resolve().as_uri() + "?mode=ro"
    if not path.with_name("state.sqlite-wal").exists():
        uri += "&immutable=1"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            db.execute("BEGIN")
            db.row_factory = sqlite3.Row
            meta = {
                r["k"]: json.loads(r["v"])
                for r in db.execute(
                    "SELECT k,v FROM meta WHERE k IN ('epoch','status','config','catalog','verification')"
                )
            }
            if meta.get("status") != "готово" or "verification" in meta:
                raise ValueError("Нужно законченное расследование")
            row = db.execute("SELECT data FROM questions WHERE id=?", (qid,)).fetchone()
            if not row:
                raise ValueError("Не найден вопрос контрольного дела")
            q = json.loads(row[0])
            if (
                q.get("id") != qid
                or q.get("goal") != "incident"
                or q.get("status") not in {"частичный", "установлен"}
            ):
                raise ValueError("Нужен завершённый вопрос об инциденте")
            calls = list(
                db.execute(
                    "SELECT id,q,kind,started,intent,result FROM attempts "
                    "WHERE epoch=? AND q IN (?, '*') ORDER BY started,rowid",
                    (meta["epoch"], qid),
                )
            )
    except sqlite3.Error as exc:
        raise ValueError("Не удалось прочитать журнал оценки") from exc
    return folder, meta, q, calls


def _receipt(folder, row):
    rid = row["id"]
    if not row["result"]:
        return {}
    if not ID.fullmatch(rid) or row["result"] not in (
        f"evidence/{rid}.json",
        f"evidence/{rid}.unknown.json",
    ):
        raise ValueError("Некорректная ссылка на квитанцию")
    path = folder / row["result"]
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("Ссылка вне журнала оценки")
    if not path.is_file():
        return {}
    receipt = read_json(path)
    if not isinstance(receipt, dict) or receipt.get("id") != rid:
        raise ValueError("Не совпадает идентификатор квитанции")
    return receipt


def _observed(folder, meta, q, calls):
    """Use successful code reads for attribution. A search hit is not a diagnosis."""
    sources = meta.get("config", {}).get("sources", {})
    catalog = meta.get("catalog", {})
    mapping = (q.get("active") or {}).get("services", {})
    by_id, services, ends = {}, [], []
    for row in calls:
        receipt = _receipt(folder, row)
        end = receipt.get("end")
        if type(end) in (float, int) and math.isfinite(end) and end >= row["started"]:
            ends.append(end)
        if row["q"] != q["id"] or receipt.get("code") != 0:
            continue
        intent = json.loads(row["intent"])
        name = intent.get("source")
        if not name or intent.get("artifact", "").startswith("replay:"):
            continue
        if receipt.get("intent", intent) != intent:
            raise ValueError("Действие в квитанции не совпадает с журналом")
        source = sources.get(name, {})
        kind = source.get("kind") or catalog.get(name, {}).get("kind")
        sha = receipt.get("version")
        ref = receipt.get("code_ref") or {}
        code = (row["kind"] == "read" and kind == "git") or (
            row["kind"] == "call" and ref.get("repository") and ref.get("revision") == sha
        )
        service = None
        if code and isinstance(sha, str) and trial.SHA.fullmatch(sha):
            service = source.get("service") or mapping.get(name) or ref.get("repository") or name
            if service not in services:
                services.append(service)
        by_id[row["id"]] = (dict(receipt, intent=intent), source, service)
    elapsed = None
    if calls and len(ends) == len(calls):
        elapsed = round(max(ends) - calls[0]["started"], 3)
    return by_id, services, elapsed


def _attributed(part, operation, attempt, service, by_id):
    """Require a matching code citation and original event for the reference service."""
    code, history = part.get("code", {}), part.get("history", {})
    origin = by_id.get(code.get("id"))
    event = by_id.get(history.get("id"))
    if not origin or not event or origin[2] != service:
        return False
    if not code.get("quote") or code["quote"] not in origin[0].get("out", ""):
        return False
    if not history.get("quote"):
        return False
    return provenance.matches_history(
        event[0], event[1], operation, attempt, origin[0]["version"], service, history["quote"]
    )


def _journal(home, item):
    folder, meta, q, calls = _closed(home, item["case"], item.get("question", "Q1"))
    by_id, services, elapsed = _observed(folder, meta, q, calls)
    decision = q.get("decision") or {}
    parts = decision.get("attempts", [decision])
    accepted = bool(
        q["status"] == "установлен"
        and decision.get("kind") in {"incident", "trace", "attempts"}
        and parts
        and all(p.get("kind") in {"trace", "incident"} for p in parts)
    )
    actual = {p.get("hypothesis_id") for p in parts if p.get("hypothesis_id")}
    ranked = [h["id"] for h in (q.get("diagnosis") or {}).get("candidates", [])]
    active = q.get("active") or {}
    formal = {h["id"] for h in active.get("model", {}).get("hypotheses", [])}
    ids = _names(item, "confirmed_ids")
    summaries = {" ".join(s.split()) for s in _names(item, "accepted_summaries")}
    attempts = _names(item, "attempts")
    operation, service = item.get("operation"), item.get("service")
    if not (ids or summaries):
        raise ValueError("Для журналов нужны confirmed_ids или accepted_summaries")
    for key in ("operation", "service"):
        if key in item and (not isinstance(item[key], str) or not item[key].strip()):
            raise ValueError(f"Неправильная метка {key}")
    # Generated hypothesis IDs may differ across runs. They never decide correctness.
    correct = None
    if summaries and operation and attempts and service:
        actual_attempts = [p.get("attempt", q.get("attempt")) for p in parts]
        correct = bool(
            accepted
            and " ".join(decision.get("summary", "").split()) in summaries
            and q.get("operation") == decision.get("operation", operation) == operation
            and len(actual_attempts) == len(attempts)
            and set(actual_attempts) == attempts
            and all(
                p.get("operation", operation) == operation
                and _attributed(p, operation, attempt, service, by_id)
                for p, attempt in zip(parts, actual_attempts, strict=True)
            )
        )
    tools = sum(r["kind"] not in MODEL_ROLES for r in calls)
    return ranked, dict(
        accepted=accepted,
        correct=correct,
        id_match=(accepted and ids == actual) if ids else None,
        tools=tools,
        model_calls=len(calls) - tools,
        elapsed_seconds=elapsed,
        partial_with_missing=bool(not accepted and (q.get("missing") or "").strip()),
        repeats=q.get("repeats", 0),
        formal_recall=ids <= formal if ids else None,
        service_top5=service in services[:5] if service else None,
    )


def _snapshot(ticket, events):
    if not isinstance(ticket, str) or not ticket.strip() or not isinstance(events, list):
        raise ValueError("Для ретеста нужны ticket и массив events")
    scoped = []
    for index, event in enumerate(events):
        if not isinstance(event, dict):
            raise ValueError("Ожидаются плоские записи одного дела")
        row = {}
        for name, value in event.items():
            key = itinerary.field(name)
            if key in {
                "expected",
                "exclude",
                "confirmedids",
                "acceptedsummaries",
                "gold",
                "label",
                "ref",
            }:
                continue
            if type(value) not in (str, int, float, bool) or (
                type(value) is float and not math.isfinite(value)
            ):
                raise ValueError("Ожидаются плоские записи одного дела")
            if key in row and (row[key] != value or type(row[key]) is not type(value)):
                raise ValueError("Противоречивые имена полей снимка")
            row[key] = value
        row.setdefault("source", "fixture")
        scoped.append(dict(row, ref=f"E{index}"))
    result = diagnosis.diagnose({"quote": ticket}, scoped)
    ranked = [h["id"] for h in result["candidates"]]
    return ranked, dict(
        predicted=ranked[:5], sets=[x["causes"] for x in result["explanations"]["sets"]]
    )


def _rate(group, key):
    values = [r[key] for r in group if r.get(key) is not None]
    return round(sum(values) / len(values), 4) if values else None


def evaluate(home, path):
    items = read_json(Path(path))
    if not isinstance(items, list) or not items or not all(isinstance(i, dict) for i in items):
        raise ValueError("Ожидается непустой массив контрольных примеров")
    journals = "case" in items[0]
    rows = []
    seen = set()
    for number, item in enumerate(items, 1):
        if journals != ("case" in item):
            raise ValueError("Оценивайте снимки и реальные журналы раздельно")
        required = _names(item, "expected")
        exclude = _names(item, "exclude")
        if required & exclude:
            raise ValueError("Противоречивая разметка")
        if journals:
            key = (item["case"], item.get("question", "Q1"))
            ranked, details = _journal(Path(home), item)
            if key in seen:
                raise ValueError("Повтор одного вопроса в контрольной выборке")
            seen.add(key)
        else:
            if not (required or exclude):
                raise ValueError("Для ретеста нужна разметка expected или exclude")
            ranked, details = _snapshot(item.get("ticket"), item.get("events", []))
        rows.append(
            dict(
                index=number,
                top5=required <= set(ranked[:5]) if required else None,
                recall=len(required.intersection(ranked)) / len(required) if required else None,
                unexpected=sorted(exclude.intersection(ranked)),
                **details,
            )
        )
    totals = dict(
        mode="journal" if journals else "candidates",
        cases=len(rows),
        recall=_rate(rows, "recall"),
        top5=_rate(rows, "top5"),
        unexpected_cases=sum(bool(r["unexpected"]) for r in rows),
    )
    if journals:
        scored = [r for r in rows if r["correct"] is not None]
        accepted = [r for r in scored if r["accepted"]]
        totals.update(
            correct=_rate(scored, "correct"),
            scored=len(scored),
            id_match=_rate(rows, "id_match"),
            formal_recall=_rate(rows, "formal_recall"),
            false_confirmation=round(sum(not r["correct"] for r in accepted) / len(accepted), 4)
            if accepted
            else None,
            accepted=sum(r["accepted"] for r in rows),
            scored_accepted=len(accepted),
            service_top5=_rate(rows, "service_top5"),
            partial_with_missing=sum(r["partial_with_missing"] for r in rows),
        )
        for key in ("tools", "model_calls", "repeats", "elapsed_seconds"):
            values = sorted(r[key] for r in rows if r[key] is not None)
            totals[key] = (
                {
                    "median": statistics.median(values),
                    "p95": values[math.ceil(0.95 * len(values)) - 1],
                }
                if values
                else None
            )
    return dict(summary=totals, results=rows)
