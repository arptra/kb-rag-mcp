"""Local retrieval of investigation strategies. Previous answers never enter the evidence set."""

import json
import math
import re
import sqlite3
import sys
from collections import defaultdict

from .common import ID, clean, digest, dump, read_json, write
from .roles import MODEL_ROLES
from .store import Case


def scope(cfg):
    return digest(cfg["sources"])


def features(quote, concepts):
    # Only fingerprints are persisted. Model-generated concepts bridge different wordings.
    terms = set()
    for token in re.findall(r"(?u)\b[^\W\d_]{4,}\b", quote.lower()):
        if token not in {
            "после",
            "почему",
            "когда",
            "если",
            "клиент",
            "клиента",
            "заказу",
            "договору",
        }:
            terms.add(digest(token[:7])[:24])
    tags = set()
    if isinstance(concepts, list):
        for value in concepts[:8]:
            if isinstance(value, str) and re.fullmatch(r"[^\W\d_ -][^\W\d_]{2,30}", value.strip()):
                tags.add(digest(value.lower().strip())[:24])
    return {"terms": sorted(terms)[:80], "tags": sorted(tags)}


def similarity(left, right):
    def overlap(key):
        a, b = set(left[key]), set(right[key])
        return len(a & b) / math.sqrt(max(1, len(a) * len(b)))

    return max(overlap("terms"), overlap("tags"))


def step_for(intent):
    job = intent["action"]
    source = intent["source"]
    if source.startswith("git-"):
        source = "git"
    action = job.get("tool") or job.get("check") or job["action"]
    return f"{source}/{action}" if ID.fullmatch(action) else f"{source}/{job['action']}"


def method_shape(intent):
    """Preserve the test contract, excluding account values, raw SQL, script text and paths."""
    action = intent["action"]
    fields = action.get("input", {}) if action["action"] == "test" else action.get("arguments", {})
    return {
        "verification": step_for(intent),
        "parameters": sorted(k for k in fields if re.fullmatch(r"[A-Za-z_]{1,40}", k))[:24],
        "test_languages": sorted({name.rsplit(".", 1)[-1] for name in action.get("files", {})}),
    }


def valid_hint(text):
    """Only explicitly submitted, short, general search guidance can cross case boundaries."""
    return (
        isinstance(text, str)
        and 3 <= len(text) <= 300
        and clean(text) == text
        and not re.search(
            r"(?i)https?://|git@|@|[/\\]|[\r\n]|\d{4,}|\b[A-Z]{2,}[-_]?[0-9]+\b|"
            r"\b(?:password|secret|token|bearer|ssh|select|insert|delete|update|drop|пароль|токен)\b",
            text,
        )
    )


def feedback(c, question, text):
    if c.get("status") != "готово":
        raise ValueError("Подсказку можно добавить после завершения дела")
    if not c.get("config").get("memory", True):
        raise ValueError("Для этого дела память была отключена")
    q = next((v for v in c.questions() if v["id"] == question), None)
    if not q:
        raise ValueError("Нет такого вопроса. Проверьте ID вопроса в отчёте")
    if text == "forget":
        q.pop("feedback", None)
    elif valid_hint(text):
        q["feedback"] = text
    else:
        raise ValueError(
            "Нужна общая подсказка на 3–300 знаков без ID, ключей, ссылок, путей и SQL"
        )
    c.save(q)
    archive(c)


def recall_hints(records, query, goal):
    matches = [
        (similarity(query, r["features"]), r["hint"])
        for r in records
        if r["goal"] == goal and valid_hint(r.get("hint"))
    ]
    return list(
        dict.fromkeys(hint for score, hint in sorted(matches, reverse=True) if score >= 0.3)
    )[:3]


def archive(c):
    records = []
    for q in c.questions():
        steps, failures, inconclusive = [], [], []
        measurements = {
            r["id"]: r["supported"]
            for key in ("trials", "probes")
            for r in q.get("active", {}).get(key, [])
        }
        decision = q["decision"] or q["local"]
        method = None
        elapsed = 0.0
        for row in c.rows(q["id"]):
            if row["kind"] in MODEL_ROLES | {"discover", "describe"} or not row["result"]:
                continue
            intent = json.loads(row["intent"])
            result = c.receipt(row)
            step = step_for(intent)
            if decision and decision["evidence"] == row["id"]:
                method = method_shape(intent)
            predictions = intent.get("predictions", [])
            if (
                predictions
                and not result["code"]
                and (
                    not measurements[row["id"]]
                    if row["id"] in measurements
                    else sum(p in result["out"] for p in predictions) != 1
                )
            ):
                if step not in inconclusive:
                    inconclusive.append(step)
            elapsed += max(0, result["end"] - result["start"])
            if result["code"] or not result["out"].strip():
                if step not in failures:
                    failures.append(step)
            elif step not in steps:
                steps.append(step)
        if not steps and not failures and not q.get("feedback"):
            continue
        records.append(
            {
                "method": method,
                **({"hint": q["feedback"]} if q.get("feedback") else {}),
                "inconclusive": inconclusive[:12],
                "features": q.get("features") or features(q["quote"], []),
                "goal": q["goal"],
                "outcome": decision["kind"] if decision else "partial",
                "steps": steps[:24],
                "failures": failures[:12],
                "seconds": round(elapsed, 2),
            }
        )
    write(
        c.path / "experience.json",
        dump(
            {
                "scope": scope(c.get("config")),
                "epoch": c.get("epoch"),
                "records": records,
            }
        ),
    )
    return len(records)


def load_experience(home, cfg, current=None):
    fingerprint = scope(cfg)
    records = []
    for file in home.glob("*/experience.json"):
        if file.parent == current:
            continue
        try:
            data = read_json(file)
            if data["scope"] != fingerprint:
                continue
            for item in data["records"]:
                if not isinstance(item, dict) or not isinstance(item.get("features"), dict):
                    continue
                if not isinstance(item.get("seconds"), (float, int)) or item.get("outcome") not in {
                    "rule",
                    "incident",
                    "trace",
                    "partial",
                    "component",
                }:
                    continue
                fields = [item.get(k) for k in ("steps", "failures", "inconclusive")]
                fields += [item["features"].get(k) for k in ("terms", "tags")]
                if (
                    item.get("goal") in {"rule", "incident"}
                    and "method" in item
                    and all(
                        isinstance(values, list) and all(isinstance(v, str) for v in values)
                        for values in fields
                    )
                ):
                    records.append(item)
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return records


def rank(records, query=None, goal=None):
    groups = defaultdict(list)
    for record in records:
        if goal and record["goal"] != goal:
            continue
        sim = similarity(query, record["features"]) if query else 1.0
        if sim >= 0.3:
            groups[(record["goal"], tuple(record["steps"]))].append((sim, record))
    ranked = []
    for (goal, steps), rows in groups.items():
        count = len(rows)
        wins = sum(row["outcome"] in {"rule", "incident", "trace"} for _, row in rows)
        local = sum(row["outcome"] == "component" for _, row in rows)
        failed = sorted({step for _, row in rows for step in row["failures"]})
        avg = sum(row["seconds"] for _, row in rows) / count
        sim = max(value for value, _ in rows)
        score = sim * (wins + 0.5 * local + 1) / (count + 2)
        ranked.append(
            {
                "goal": goal,
                "steps": list(steps),
                "failed_steps": failed[:12],
                "inconclusive_steps": sorted(
                    {step for _, row in rows for step in row["inconclusive"]}
                )[:12],
                "verified_method": next(
                    (
                        row["method"]
                        for _, row in sorted(rows, key=lambda pair: -pair[0])
                        if row["method"]
                    ),
                    None,
                ),
                "operator_hints": sorted(
                    {row["hint"] for _, row in rows if valid_hint(row.get("hint"))}
                ),
                "cases": count,
                "confirmed": wins,
                "local_only": local,
                "partial": count - wins - local,
                "mean_tool_seconds": round(avg, 2),
                "score": round(score, 4),
            }
        )
    return sorted(ranked, key=lambda row: (-row["score"], row["mean_tool_seconds"]))


def rebuild(home, cfg, *, missing_only=False):
    count = 0
    for path in home.glob("*/state.sqlite"):
        if missing_only and (path.parent / "experience.json").is_file():
            continue
        c = Case(path.parent)
        try:
            if c.get("status") != "готово" or c.owned():
                continue
            config = c.get("config")
            if not config.get("memory", True) or scope(config) != scope(cfg):
                continue
            with c.lock():
                if c.get("status") == "готово":
                    count += archive(c)
        except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
            print(f"Пропущено {path.parent.name} · {exc}", file=sys.stderr)
        finally:
            c.db.close()
    return count
