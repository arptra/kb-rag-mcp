"""Local retrieval of investigation strategies. Previous answers never enter the evidence set."""

import json
import math
import re
import sqlite3
import sys
from collections import Counter, defaultdict

from .common import ID, clean, digest, dump, read_json, write
from .roles import MODEL_ROLES
from .store import Case


def scope(cfg):
    return digest(
        [
            cfg.get("data_mode", "production"),
            {k: v for k, v in cfg["sources"].items() if not v.get("attachment")},
        ]
    )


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
    # Keep exact code symbols distinct even when their seven-letter prefixes match.
    symbols = {
        digest(name.casefold())[:24]
        for name in re.findall(r"\b[A-Za-z][A-Za-z_]{2,79}\b", quote)
        if "_" in name or re.search("[a-z][A-Z]", name)
    }
    return {"terms": sorted(terms)[:80], "tags": sorted(tags), "symbols": sorted(symbols)[:40]}


_AXES = ("terms", "tags", "symbols")


def similarity(left, right, *, df=None, size=0):
    """Cosine on binary TF-IDF vectors. Earlier case indexes have no symbol field."""

    def overlap(key):
        a, b = set(left.get(key, ())), set(right.get(key, ()))

        def norm2(vector):
            if not df:
                return len(vector)
            return sum((1 + math.log((1 + size) / (1 + df[key, t]))) ** 2 for t in vector)

        return norm2(a & b) / math.sqrt(max(1, norm2(a) * norm2(b)))

    words = overlap("terms")
    if left.get("tags") and right.get("tags"):
        tags = overlap("tags")
        if not words and len(set(left["tags"]) & set(right["tags"])) < 2:
            tags *= 0.5
        score = 0.6 * words + 0.4 * tags
    else:
        score = words
    if left.get("symbols") and right.get("symbols"):
        score = 0.5 * score + 0.5 * overlap("symbols")
    return score


def _candidates(records, query, goal):
    pool = [record for record in records if not goal or record["goal"] == goal]
    df = Counter()
    if query:
        for record in pool:
            for key in _AXES:
                df.update((key, term) for term in set(record["features"].get(key, ())))
    for record in pool:
        if query:
            sim = similarity(query, record["features"], df=df, size=len(pool))
        else:
            sim = 1.0
        if sim >= 0.3:
            yield sim, record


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
            r"(?i)https?://|git@|@|[/\\]|[\r\n]|\d{4,}|\b[A-Z]+[-_]?[0-9]+\b|"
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
    elif valid_hint(text) and not any(
        q.get(key) and re.search(r"(?<![\w-])" + re.escape(str(q[key])) + r"(?![\w-])", text, re.I)
        for key in ("operation", "attempt")
    ):
        q["feedback"] = text
    else:
        raise ValueError(
            "Нужна общая подсказка на 3–300 знаков без ID, ключей, ссылок, путей и SQL"
        )
    c.save(q)
    archive(c)


def recall_hints(records, query, goal):
    return _hints(_candidates(records, query, goal))


def _hints(rows):
    matches = [(score, r["hint"]) for score, r in rows if valid_hint(r.get("hint"))]
    return list(dict.fromkeys(hint for _, hint in sorted(matches, reverse=True)))[:3]


def archive(c):
    records = []
    for q in c.questions():
        steps, failures, inconclusive = [], [], []
        receipts, unknown = [], []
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
            sha = result.get("version", "")
            receipts.append(
                dict(
                    id=row["id"],
                    step=step,
                    sha=sha if re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", sha or "") else "",
                    status="unknown"
                    if result["code"] in (75, 124)
                    else "error"
                    if result["code"]
                    else "observed"
                    if result["out"].strip()
                    else "empty",
                )
            )
            if result["code"] in (75, 124):
                unknown.append(step)
                continue
            if decision and decision["evidence"] == row["id"]:
                method = method_shape(intent)
                method.update(version=receipts[-1]["sha"], receipt=row["id"], revalidate=True)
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
        if not steps and not failures and not unknown and not q.get("feedback"):
            continue
        records.append(
            {
                "method": method,
                "unknown": unknown,
                "receipts": receipts,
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
                    "attempts",
                    "partial",
                    "component",
                }:
                    continue
                fields = [item.get(k) for k in ("steps", "failures", "inconclusive")]
                fields += [item["features"].get(k) for k in ("terms", "tags")]
                fields.append(item["features"].get("symbols", []))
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
    return _rank(_candidates(records, query, goal))


def _statistics(rows):
    """Shrink sparse scores toward a common prior and discount repeated fingerprints."""
    keys = [tuple(tuple(sorted(row["features"].get(k, ()))) for k in _AXES) for _, row in rows]
    counts = Counter(keys)
    total = successful = similarity_sum = 0.0
    for (sim, row), key in zip(rows, keys):
        weight = sim**2 * math.log2(1 + counts[key]) / counts[key]
        total += weight
        similarity_sum += sim * weight
        if row["outcome"] in {"rule", "incident", "trace", "attempts"}:
            successful += weight
        elif row["outcome"] == "component":
            successful += 0.5 * weight
    # Beta(1,1) mean minus one posterior standard deviation. Ranking heuristic only.
    mean = (1 + successful) / (2 + total)
    reliability = mean - math.sqrt(mean * (1 - mean) / (3 + total))
    return (similarity_sum / total) * reliability, reliability


def _rank(matches):
    groups = defaultdict(list)
    for sim, record in matches:
        groups[(record["goal"], tuple(record["steps"]))].append((sim, record))
    ranked = []
    for (goal, steps), rows in groups.items():
        count = len(rows)
        wins = sum(row["outcome"] in {"rule", "incident", "trace", "attempts"} for _, row in rows)
        local = sum(row["outcome"] == "component" for _, row in rows)
        failed = sorted({step for _, row in rows for step in row["failures"]})
        avg = sum(row["seconds"] for _, row in rows) / count
        score, reliability = _statistics(rows)
        best = max(
            ((sim, r) for sim, r in rows if r["method"] and r["outcome"] != "partial"),
            key=lambda pair: (pair[1]["outcome"] != "component", pair[0]),
            default=(0, {}),
        )[1]
        ranked.append(
            {
                "goal": goal,
                "steps": list(steps),
                "failed_steps": failed[:12],
                "unknown_steps": sorted(
                    {s for _, r in rows for s in r.get("unknown", []) if isinstance(s, str)}
                ),
                "inconclusive_steps": sorted(
                    {step for _, row in rows for step in row["inconclusive"]}
                )[:12],
                "verified_method": best.get("method"),
                "method_scope": best.get("outcome"),
                "operator_hints": sorted(
                    {row["hint"] for _, row in rows if valid_hint(row.get("hint"))}
                ),
                "cases": count,
                "confirmed": wins,
                "local_only": local,
                "partial": count - wins - local,
                "mean_tool_seconds": round(avg, 2),
                "reliability": round(reliability, 4),
                "score": round(score, 4),
            }
        )
    return sorted(
        ranked, key=lambda row: (-row["score"], row["mean_tool_seconds"], row["goal"], row["steps"])
    )


def recall(records, query, goal):
    """Retrieve once, then use maximal marginal relevance for the three model slots."""
    matches = list(_candidates(records, query, goal))
    pending = _rank(matches)
    selected, paths = [], []
    scale = (pending[0]["score"] if pending else 0) or 1.0

    def utility(row):
        path = set(row["steps"])
        overlap = max(
            (len(path & prior) / max(1, len(path | prior)) for prior in paths),
            default=0,
        )
        return 0.8 * row["score"] / scale - 0.2 * overlap

    while pending and len(selected) < 3:
        pos = max(range(len(pending)), key=lambda i: utility(pending[i]))
        chosen = pending.pop(pos)
        paths.append(set(chosen["steps"]))
        # Approved hints are sent once through their own bounded field.
        chosen.pop("operator_hints", None)
        selected.append(chosen)
    return selected, _hints(matches)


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
