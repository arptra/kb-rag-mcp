"""Deterministic retrieval, check scheduling and per-revision coverage hints."""

import json
import math
import re
from collections import Counter, defaultdict


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _items(value):
    if isinstance(value, (str, bytes, dict)):
        return []
    try:
        return list(value)
    except TypeError:
        return []


def _json(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError, RecursionError, OverflowError):
        return ""


def _tokens(value):
    if isinstance(value, dict):
        # Receipt IDs, repeated query echoes and versions are poor similarity features.
        if value.get("out") or value.get("graph_hits"):
            value = [value.get("out"), value.get("graph_hits"), value.get("code_ref")]
        elif "quote" in value:
            keys = (
                "quote",
                "operation",
                "attempt",
                "observed",
                "expected",
                "missing",
                "goal",
                "criterion",
            )
            value = [value.get(k) for k in keys]
    text = (value if isinstance(value, str) else _json(value))[:12000]
    text = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", text)
    return set(re.findall(r"[^\W_]{2,}", text.casefold())) - {
        "null",
        "true",
        "false",
        "как",
        "что",
        "или",
        "почему",
        "при",
        "для",
        "после",
    }


def _priority(item):
    if not isinstance(item, dict):
        return 0
    if item.get("code"):
        return -1
    action = item.get("action")
    if isinstance(action, dict):
        action = action.get("action")
    if item.get("code_ref") or (item.get("git") and action == "read"):
        return 3
    if item.get("graph_hits") or item.get("repositories"):
        return 2
    return int(bool(item.get("git") or item.get("kind") in ("git", "graph_http")))


def diverse(items, query, limit):
    """Fuse lexical, evidence and recency ranks, then penalize redundant matches."""
    rows = _items(items)
    if type(limit) is not int or limit <= 0:
        return []
    if len(rows) <= limit:
        return rows
    wanted = _tokens(query)
    documents = [_tokens(item) for item in rows]
    frequency = Counter(word for doc in documents for word in doc & wanted)
    idf = {word: math.log1p(len(rows) / count) for word, count in frequency.items()}
    lexical = [math.fsum(idf[word] for word in doc & wanted) for doc in documents]
    priority = [_priority(item) for item in rows]
    weights = [0.0] * len(rows)
    # Weighted reciprocal rank fusion, assigning ties the same rank.
    for scores, weight in ((lexical, 3.0), (priority, 1.5), (range(len(rows)), 1.0)):
        rank = 1
        previous = None
        for position, i in enumerate(
            sorted(range(len(rows)), key=scores.__getitem__, reverse=True), 1
        ):
            if previous != scores[i]:
                rank = position
                previous = scores[i]
            if scores is not lexical or scores[i]:
                weights[i] += weight / (10 + rank)
    scale = max(weights)
    remaining = set(range(len(rows)))
    redundancy = [0.0] * len(rows)
    selected = []
    for _ in range(limit):
        # Maximal marginal relevance. Keep the maximum overlap incrementally.
        best = max(remaining, key=lambda i: (weights[i] / scale - 0.65 * redundancy[i], i))
        selected.append(rows[best])
        remaining.remove(best)
        a = documents[best]
        for i in remaining:
            b = documents[i]
            shared = len(a & b)
            total = len(a) + len(b) - shared
            overlap = shared / total if total else float(rows[best] == rows[i])
            redundancy[i] = max(redundancy[i], overlap)
    return selected


def context_window(evidence, q):
    """Keep a diverse older history, a chronological tail and separately pinned rows."""
    q = q if isinstance(q, dict) else {}
    rows = [r for r in _items(evidence) if isinstance(r, dict)]
    initial = diverse([r for r in rows if r.get("owner") == "*"], q, 48)
    others = [r for r in rows if r.get("owner") != "*"]
    recent = diverse(others[:-4], q, 6) + others[-4:]
    shown = {_text(r.get("id")) for r in initial + recent}
    pins = {_text(v) for v in _items(q.get("pin"))} - shown - {""}
    pinned = [r for r in rows if _text(r.get("id")) in pins][-8:]

    def compact(row, trim=False):
        result = dict(row)
        # Typed references drive the coordinator locally, without repeating the entire
        # document and file queues in every model call.
        result.pop("kb_refs", None)
        result.pop("scm_files", None)
        if trim:
            out = row.get("out")
            result["out"] = out[:650] if isinstance(out, str) else ""
        if "graph_hits" in row:
            hits = row["graph_hits"]
            result["graph_hits"] = hits[:12] if isinstance(hits, list) else []
        return result

    return (
        [compact(r, True) for r in initial],
        [compact(r) for r in recent],
        [compact(r) for r in pinned],
    )


def _job(row):
    # Prior receipts nest the action, while model proposals have flat fields.
    source = _text(row.get("source"))
    raw = row.get("action")
    fields = raw if isinstance(raw, dict) else row
    action = _text(fields.get("action"))
    job = {"action": action}
    if action == "read":
        job.update(path=fields.get("path"), line=fields.get("line", 1))
    elif action in ("call", "describe"):
        job["tool"] = fields.get("tool")
        if action == "call":
            job["arguments"] = fields.get("arguments", {})
    elif action == "test":
        job.update(check=fields.get("check"), input=fields.get("input", {}))
        if fields.get("files"):
            job["files"] = fields["files"]
    else:
        job["query"] = fields.get("query")
    if _text(fields.get("revision")):
        job["revision"] = _text(fields["revision"])
    return source, _json(job)


def _mentions(text, value):
    token = _text(value)
    return bool(token and re.search(r"(?<![\w-])" + re.escape(token) + r"(?![\w-])", text))


def ordered(options, q, prior, catalog):
    """Order distinct jobs, leaving normalization and authorization to Coordinator."""
    options = _items(options)
    if len(options) <= 2:
        return options
    catalog = catalog if isinstance(catalog, dict) else {}
    q = q if isinstance(q, dict) else {}
    previous = {_job(r) for r in _items(prior) if isinstance(r, dict)}
    visited = {source for source, _ in previous}
    terms = _tokens(q)
    unique = {}
    for item in options:
        if not isinstance(item, dict):
            continue
        key = _job(item)
        source, job = key
        if key in unique:
            continue
        entry = catalog.get(source)
        known = bool(source and source in catalog and _text(item.get("action")))
        if isinstance(entry, dict) and isinstance(entry.get("tools"), dict):
            known = known and _text(item.get("tool")) in entry["tools"]
        operation = _mentions(job, q.get("operation"))
        attempt = _mentions(job, q.get("attempt"))
        hits = len(terms & _tokens(job + " " + _text(item.get("artifact"))))
        rank = (known, key not in previous, operation, attempt, hits, source not in visited)
        unique[key] = rank, item

    jobs = sorted(unique, key=lambda k: unique[k][0], reverse=True)
    if len(jobs) > 1:
        # Prefer an independent second read without promoting unknown or repeated jobs.
        first = jobs[0][0]
        for i in range(1, len(jobs)):
            if jobs[i][0] != first and unique[jobs[i]][0][:2] == (True, True):
                jobs.insert(1, jobs.pop(i))
                break
    return [unique[key][1] for key in jobs]


def ochiai(trials):
    """Rank lines hit by failing tests, counting each unambiguous test once per SHA."""
    groups = defaultdict(lambda: defaultdict(lambda: defaultdict(set)))
    for run in _items(trials):
        if not isinstance(run, dict) or type(run.get("code")) is not int or run["code"] != 0:
            continue
        source, sha = _text(run.get("source")), _text(run.get("sha"))
        if not source or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
            continue
        for event in _items(run.get("events")):
            if not isinstance(event, dict) or event.get("event") != "coverage":
                continue
            path = _text(event.get("file")).replace("\\", "/")
            line = event.get("line")
            test, outcome = _text(event.get("test")), _text(event.get("outcome"))
            if (
                not test
                or outcome not in ("pass", "fail")
                or not path
                or ":" in path
                or not path.isprintable()
                or any(part in ("", ".", "..") for part in path.split("/"))
                or type(line) is not int
                or not 0 < line <= 10_000_000
            ):
                continue
            groups[source, sha][test][outcome].add((path, line))

    rows = []
    for (source, sha), tests in groups.items():
        failures, passes = Counter(), Counter()
        failed = passed = 0
        for outcomes in tests.values():
            if len(outcomes) != 1:
                continue
            if "fail" in outcomes:
                failed += 1
                failures.update(outcomes["fail"])
            else:
                passed += 1
                passes.update(outcomes["pass"])
        if not failed or not passed:
            continue
        for (path, line), count in failures.items():
            hits = passes[path, line]
            score = count / math.sqrt(failed * (count + hits))
            rows.append(
                dict(
                    source=source,
                    sha=sha,
                    path=path,
                    line=line,
                    score=score,
                    failed=count,
                    passed=hits,
                )
            )
    return sorted(
        rows,
        key=lambda r: (-r["score"], -r["failed"], r["source"], r["sha"], r["path"], r["line"]),
    )
