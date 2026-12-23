"""Plan read-only identifier joins without guessing arguments or mixing unrelated records."""

import heapq
import itertools
import json
import math
import random
import re
from collections import defaultdict
from dataclasses import dataclass

from . import diagnosis, resolver
from .common import LIMIT, dump
from .discovery import READ_VERBS, WRITE_VERBS, words

_NAMES = {
    "op": "operation",
    "operationid": "operation",
    "attemptid": "attempt",
    "retryid": "retryid",
    "payment": "paymentid",
    "trace": "traceid",
    "contract": "contractid",
    "event": "eventid",
    "order": "orderid",
    "loan": "loanid",
    "transaction": "transactionid",
    "posting": "postingid",
}
_KEYS = {
    "operation",
    "attempt",
    "traceid",
    "contractid",
    "contractnumber",
    "loanid",
    "loannumber",
    "requestid",
    "paymentid",
    "transactionid",
    "postingid",
    "orderid",
    "eventid",
    "messageid",
    "outboxid",
    "retryid",
    "agreementid",
    "agreementnumber",
    "correlationid",
    "rrn",
    "claimid",
    "ticketid",
    "caseid",
    "referenceid",
}
_HINTS = {
    "contractid": r"contract[ _]?id",
    "loanid": r"loan[ _]?id",
    "requestid": r"request[ _]?id",
    "transactionid": r"transaction[ _]?id|транзакци[яию]",
    "contractnumber": r"договор(?:а|у|ом)?|contract(?:[ _]?number)?",
    "loannumber": r"кредит(?:а|у)?|loan(?:[ _]?number)?",
    "orderid": r"заказ(?:а|у)?|order(?:[ _]?id)?",
    "paymentid": r"плат[её]ж(?:а|у)?|payment(?:[ _]?id)?",
    "operation": r"(?:номер |id )?операци[яию]|operation(?:[ _]?id)?|op",
    "attempt": r"попытк[аиу]|attempt(?:[ _]?id)?",
    "traceid": r"trace(?:[ _]?id)?",
    "eventid": r"event(?:[ _]?id)?",
    "rrn": r"rrn",
    "correlationid": r"correlation[ _]?id",
    "postingid": r"posting[ _]?id",
    "messageid": r"message[ _]?id",
    "outboxid": r"outbox[ _]?id",
    "agreementid": r"agreement[ _]?id",
    "agreementnumber": r"agreement[ _]?number",
    "caseid": r"case[ _]?id",
    "claimid": r"claim[ _]?id",
    "ticketid": r"ticket[ _]?id",
    "referenceid": r"reference[ _]?id",
}
_ENVELOPES = (
    "rows",
    "results",
    "records",
    "items",
    "values",
    "hits",
    "data",
    "result",
    "record",
    "text",
    "content",
    "lines",
)
_BLOCK = {
    "query",
    "sql",
    "params",
    "payload",
    "request",
    "arguments",
    "input",
    "metadata",
    "echo",
    "filters",
    "schema",
    "command",
    "code",
}


def field(key):
    k = re.sub("[^a-z0-9]", "", key.lower())
    return _NAMES.get(k, k)


def identifier(value):
    return type(value) in (str, int) and resolver._identifier(value) is not None


def anchors(q):
    """Recognize labelled identifiers. A payment amount or date is not a search key."""
    seeds = {}
    for key, pattern in _HINTS.items():
        valid = set()
        for match in re.finditer(
            r"(?<!\w)(" + pattern + r""")(?=\W|$)["']?\s*(№|#|:|=)?\s*["']?([\w./-]+)""",
            q["quote"],
            re.I,
        ):
            label, marker, raw = match.groups()
            token = raw.rstrip(".")
            if not identifier(token) or not re.search(r"\d", token):
                continue
            if re.fullmatch(
                r"(?:\d{4}[-./]\d\d[-./]\d\d|\d{1,2}[-./]\d{1,2}[-./]\d{2,4}|\d+\.\d+)", token
            ):
                continue
            if re.match(
                r"\s*(?:[.,:]\d|руб\w*\b|₽|rub\b|usd\b|eur\b|копе\w+|\d{3}\b)",
                q["quote"][match.end() :],
                re.I,
            ):
                continue
            if token.isdecimal() and not (
                marker
                or key in {"loannumber", "contractnumber"}
                or re.search(r"(?:id|number|rrn)$|^(?:номер|id) ", label, re.I)
            ):
                continue
            valid.add(token)
        if len(valid) == 1:
            seeds[key] = valid.pop()
    for key in ("operation", "attempt"):
        value = q.get(key)
        if (
            identifier(value)
            and str(value) in q["quote"]
            and re.search(r"\d", str(value))
            and (
                seeds.get(key) == str(value) or re.fullmatch(r"[a-zA-Z]+[-_]?\d[\w-]*", str(value))
            )
        ):
            seeds.setdefault(key, value)
    return seeds


def _rows(value, level=0):
    if level > 8:
        return
    if isinstance(value, list):
        for v in value:
            yield from _rows(v, level + 1)
    elif isinstance(value, dict):
        if (
            value.get("error")
            or value.get("isError")
            or value.get("errors")
            or value.get("ok") is False
            or value.get("success") is False
            or value.get("row_count") == 0
            or value.get("result_count") == 0
        ):
            return
        for k in _ENVELOPES:
            if k in value and isinstance(value[k], (dict, list, str)):
                if (
                    k in {"text", "content", "result"}
                    and isinstance(value[k], str)
                    and any(field(n) in _KEYS for n in value)
                ):
                    continue
                yield from _rows(value[k], level + 1)
                return
        if {
            "query",
            "sql",
            "params",
            "request",
            "arguments",
            "input",
            "echo",
            "filters",
            "schema",
            "command",
        } & {field(n) for n in value}:
            return
        yield value
    elif isinstance(value, str):
        for line in value.splitlines():
            line = line.strip()
            if line.startswith(("{", "[")):
                try:
                    yield from _rows(
                        json.loads(line, object_pairs_hook=resolver._distinct), level + 1
                    )
                except (ValueError, RecursionError):
                    continue
            else:
                yield resolver._plain(line)


def _records(receipt, source):
    out = receipt.get("out", "")
    if receipt.get("code") or len(out) >= LIMIT or "[вывод усечён]" in out:
        return
    try:
        try:
            value = json.loads(out, object_pairs_hook=resolver._distinct)
        except json.JSONDecodeError:
            if out.lstrip().startswith(("{", "[")) and not all(
                s.strip().startswith("{") for s in out.splitlines() if s.strip()
            ):
                return
            value = out
        aliases = {v: k for k, v in source.get("history_fields", {}).items()}
        for raw in _rows(value):
            record = {}
            for name, v in raw.items():
                k = field(aliases.get(name, name))
                if (
                    not k
                    or k in _BLOCK
                    or type(v) not in (str, int, float, bool)
                    or len(str(v)) > 200
                ):
                    continue
                if k in record and record[k] != v:
                    break
                record[k] = v
            else:
                if record:
                    yield record
    except (ValueError, RecursionError):
        return


_BROAD = {
    "contractid",
    "contractnumber",
    "loanid",
    "loannumber",
    "agreementid",
    "agreementnumber",
    "ticketid",
    "caseid",
    "claimid",
}
_NOT_LINKS = {"attempt", "retryid", "eventid", "messageid", "outboxid", "postingid"}
_MAX_RECORDS = 512


def _observations(co, q, used):
    for row in co.c.rows(q["id"]):
        if row["q"] != q["id"] or row["kind"] not in ("call", "lookup") or not row["result"]:
            continue
        intent = json.loads(row["intent"])
        src, job = intent["source"], intent["action"]
        used.add((src, dump(job)))
        if not co.history(src, job):
            continue
        receipt = co.c.receipt(row)
        params = {
            field(k): v
            for k, v in job.get("arguments", {}).items()
            if field(k) in _KEYS and identifier(v)
        }
        for record in _records(receipt, co.sources[src]):
            ids = {k: v for k, v in record.items() if k in _KEYS and identifier(v)}
            if not ids or any(k in record and str(record[k]) != str(v) for k, v in params.items()):
                continue
            yield row["id"], src, record, ids, params


def _initial(q):
    path = q.get("data_path", {})
    return path.get("initial") or {
        k: ("" if path.get("binding") else q.get(k, "")) for k in ("operation", "attempt")
    }


def _specific(keys):
    keys = set(keys) - {"attempt", "retryid"}
    return keys - _BROAD or keys


def facts(co, q):
    """Separate tentative lookup scopes from explicit links in returned records."""
    root = anchors(dict(q, **_initial(q)))
    # A hint can start a lookup, but only ticket anchors can establish a binding.
    verified_keys = set(root)
    if not root and q.get("code_hints"):
        root = anchors({"quote": q["code_hints"]})
    focus = {"operation"} if "operation" in root else _specific(root)
    if not focus:
        return [], [], set(), False, {}
    used = set()
    rows = list(itertools.islice(_observations(co, q, used), _MAX_RECORDS + 1))
    overflow = len(rows) > _MAX_RECORDS
    rows = rows[:_MAX_RECORDS]
    # The adjacency index is independent of receipt order. IDs supplied only in
    # arguments allow planning, but never prove a ticket-to-operation link.
    index = defaultdict(list)
    for i, (_, _, _, ids, params) in enumerate(rows):
        if any(str(root[k]) != str(v) for k, v in (params | ids).items() if k in root):
            continue
        for k, v in (params | ids).items():
            if k not in {"attempt", "retryid"}:
                index[k, str(v)].append(i)
    seeds = {k: root[k] for k in sorted(focus)}
    if "attempt" in root:
        seeds["attempt"] = root["attempt"]
    scopes = [seeds]
    seen = {dump(seeds)}
    events = []
    recorded = set()
    for scope in scopes:
        keys = _specific(scope)
        for i in sorted({i for k in keys for i in index[k, str(scope[k])]}):
            ref, src, record, ids, params = rows[i]
            if params and not all(
                k in scope and str(scope[k]) == str(v) for k, v in params.items()
            ):
                continue
            if any(str(scope[k]) != str(ids[k]) for k in scope.keys() & ids.keys()):
                continue
            chain = params | ids
            # Keep each row local to its parent. Never join arbitrary sibling keys.
            if keys.isdisjoint(_BROAD):
                chain = {k: v for k, v in chain.items() if k not in _BROAD}
            stamp = dump(chain)
            if stamp not in seen:
                scopes.append(chain)
                seen.add(stamp)
            if i not in recorded and (ids.keys() - params.keys() or record.keys() - ids.keys()):
                events.append(dict(record, ref=ref, source=src))
                recorded.add(i)

    # A query may require two keys from separate records. Combine only unique
    # children of the same explicit order, payment or operation. Never cross
    # attempt boundaries or infer a link from an ambiguous one-to-many join.
    groups = defaultdict(lambda: defaultdict(dict))
    for i in sorted(recorded):
        ids = rows[i][3]
        for k in ("orderid", "paymentid", "operation"):
            if k not in ids:
                continue
            group = groups[k, str(ids[k])]
            for key, value in ids.items():
                if key not in _BROAD:
                    group[key][str(value)] = value
    for group in groups.values():
        if any(len(by_id) > 1 for by_id in group.values()):
            continue
        chain = {k: next(iter(v.values())) for k, v in group.items()}
        if len(chain) >= 3 and dump(chain) not in seen:
            seen.add(dump(chain))
            scopes.append(chain)

    # Traverse only explicit co-occurrences. Once a payment has been reached,
    # its contract can never be used to pivot into a sibling payment.
    links = {
        (k, str(root[k])): (str(root[k]), [], [str(root[k])])
        for k in sorted(focus & verified_keys)
        if str(root[k]) in q["quote"] and len(str(root[k])) >= 3 and re.search(r"\d", str(root[k]))
    }
    queue = list(links)
    for key in queue:
        kind, value = key
        if kind == "operation":
            continue
        anchor, refs, values = links[key]
        for i in index[key]:
            if i not in recorded:
                continue
            ref, _, _, ids, _ = rows[i]
            if kind not in ids or str(ids[kind]) != value:
                continue
            for k, v in ids.items():
                target = (k, str(v))
                if target in links or k in _NOT_LINKS or (kind not in _BROAD and k in _BROAD):
                    continue
                links[target] = (anchor, refs + [ref], values + [str(v)])
                queue.append(target)
    ops = [(k, v) for (key, k), v in links.items() if key == "operation" and v[1]]
    binding = {}
    multi_payment = focus <= _BROAD and len({v for k, v in links if k == "paymentid"}) > 1
    if overflow or len(ops) > 1 or multi_payment:
        binding = {"ambiguous": True}
    elif ops:
        op, (anchor, ids, values) = ops[0]
        binding = dict(operation=op, anchor=anchor, ids=ids, values=values)
    return scopes, events, used, overflow, binding


@dataclass(frozen=True)
class Edge:
    source: str
    tool: str
    inputs: tuple
    outputs: frozenset
    cost: int = 1

    @property
    def needs(self):
        return frozenset(field(k) for k, _ in self.inputs)


def _properties(schema, level=0, root=None, seen=None):
    """Traverse local schema references only, with bounded recursion."""
    if not isinstance(schema, dict) or level > 8:
        return
    if root is None:
        root = schema
        seen = set()
    if id(schema) in seen or len(seen) >= 256:
        return
    seen.add(id(schema))
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/"):
        obj = root
        for part in ref[2:].split("/"):
            if not isinstance(obj, dict):
                break
            obj = obj.get(part.replace("~1", "/").replace("~0", "~"))
        else:
            yield from _properties(obj, level + 1, root, seen)
    for name in ("anyOf", "oneOf", "allOf"):
        variants = schema.get(name)
        if isinstance(variants, list):
            for part in variants[:64]:
                yield from _properties(part, level + 1, root, seen)
    props = schema.get("properties", {})
    if isinstance(props, dict):
        for k, v in props.items():
            if k in _ENVELOPES:
                yield from _properties(v, level + 1, root, seen)
            elif field(k) not in _BLOCK:
                yield field(k)
    yield from _properties(schema.get("items"), level + 1, root, seen)


def edges(co):
    result = []
    for src, entry in sorted(co.catalog.items()):
        s = co.sources[src]
        if s["kind"] != "mcp" or s.get("auto_reads") is False:
            continue
        for tool, info in sorted(entry.get("tools", {}).items()):
            tokens = words(tool)
            if (
                tokens & WRITE_VERBS
                or not tokens & READ_VERBS
                or not co.history(src, dict(action="call", tool=tool))
            ):
                continue
            schema = info.get("schema", {})
            required = schema.get("required", [])
            props = schema.get("properties", {})
            if (
                not required
                or not isinstance(props, dict)
                or not all(
                    isinstance(k, str) and field(k) in _KEYS and isinstance(props.get(k), dict)
                    for k in required
                )
            ):
                continue
            inputs = tuple((k, props[k].get("type", "string")) for k in sorted(required))
            if not all(t in ("integer", "string") for k, t in inputs):
                continue
            spec = s.get("tool_outputs", {}).get(tool)
            outputs = set(map(field, spec)) if spec else set(_properties(info.get("outputSchema")))
            if not outputs:
                # A name only predicts what a read might return. Replan on its actual output.
                for token in tokens:
                    k = field(token.removesuffix("s"))
                    if k in _KEYS:
                        outputs.add(k)
                if tokens & {"history", "logs", "audit", "trace"}:
                    outputs.update(("attempt", "operation", "traceid"))
            outputs -= set(field(k) for k, _ in inputs) | _BLOCK
            if outputs:
                result.append(
                    Edge(
                        src,
                        tool,
                        inputs,
                        frozenset(outputs),
                        1 if spec or info.get("outputSchema") else 3,
                    )
                )
    return result


def _call(edge, scope):
    args = {}
    for name, kind in edge.inputs:
        v = scope.get(field(name))
        if not identifier(v):
            return
        if kind == "integer":
            if not re.fullmatch(r"0|[1-9]\d{0,17}", str(v)):
                return
            v = int(v)
        else:
            v = str(v)
        args[name] = v
    return dict(action="call", tool=edge.tool, arguments=args)


def routes(options, known, goals, budget=384, *, usage=None):
    """Backward uniform-cost AND/OR search. Prerequisites may be useful even at zero immediate gain."""
    index = defaultdict(list)
    for edge in options:
        for output in edge.outputs:
            index[output].append(edge)
    count = itertools.count()
    queue = [(0, next(count), frozenset({target}), target, ()) for target in sorted(goals - known)]
    best = {}
    found = []
    visits = 0
    while queue and visits < budget:
        cost, _, needs, target, path = heapq.heappop(queue)
        visits += 1
        if not needs:
            found.append((cost, target, path))
            continue
        k = min(needs, key=lambda f: (len(index[f]), f))
        for edge in index[k]:
            if edge in path:
                continue
            before = (needs - edge.outputs) | (edge.needs - known)
            step = cost + edge.cost
            mark = (before, target, edge)
            if best.get(mark, math.inf) <= step:
                continue
            best[mark] = step
            heapq.heappush(queue, (step, next(count), before, target, (edge,) + path))
            if len(queue) >= budget:
                break
    if usage is not None:
        usage.append(visits)
    return found, bool(queue)


def mcts(paths, iterations, observations=()):
    """UCT over alternative tool prefixes. Rollouts sample assumed read availability offline."""
    if len(paths) < 2 or iterations == 0:
        return paths[0]
    # Estimate availability from this question's completed actions. With no
    # history give explicit schemas a modest preference over guessed outputs.
    records = defaultdict(list)
    for step in observations:
        if "yielded" in step:
            records[step["source"], step["tool"]].append(bool(step["yielded"]))

    def availability(edge):
        outcomes = records[edge.source, edge.tool]
        prior = 2 if edge.cost == 1 else 1
        return (prior + sum(outcomes)) / (prior + 1 + len(outcomes))

    tree = {}
    for path in paths:
        branch = tree
        for edge in path[2]:
            branch = branch.setdefault(edge, {})
        branch[None] = path
    rng = random.Random(47)
    stats = defaultdict(lambda: [0, 0.0])
    for _ in range(iterations):
        branch = tree
        prefix = ()
        trail = [prefix]
        fresh = False
        while True:

            def uct(e):
                n, score = stats[prefix + (e,)]
                return (
                    math.inf
                    if not n
                    else score / n + math.sqrt(2 * math.log(1 + stats[prefix][0]) / n)
                )

            e = rng.choice(list(branch)) if fresh else max(branch, key=uct)
            prefix = prefix + (e,)
            trail.append(prefix)
            fresh |= not stats[prefix][0]
            if e is None:
                cost, _, path = branch[e]
                # No network or model calls during rollouts.
                reward = (
                    1 / (1 + cost / 5)
                    if all(rng.random() < availability(item) for item in path)
                    else 0
                )
                break
            branch = branch[e]
        for k in trail:
            stats[k][0] += 1
            stats[k][1] += reward
    best = max(tree, key=lambda edge: stats[(edge,)][0])
    return next(row for row in paths if row[2][0] == best)


def next_observation(q):
    """Offer one actionable next observation even if no model proposed a plan."""
    path = q.get("data_path", {})
    if path.get("binding", {}).get("ambiguous"):
        return "Нужна запись, которая однозначно связывает платёж из жалобы с operationId. Сверить номер платежа, сумму и время, затем разделить операции."
    if path.get("route"):
        return f"Проверить поле {path['target']} через {path['route'][0]}. Маршрут не завершён."
    dossier = q.get("diagnosis", {})
    candidates = dossier.get("candidates", [])
    signals = dossier.get("signals", {})
    if not candidates:
        return ""
    if not q.get("operation") and not path.get("records"):
        return "Нужна запись с идентификатором исходного платежа и operationId, чтобы отделить жалобу от соседних операций."
    if "postings" in signals and "duplicate" in dossier.get("goals", []):
        if not path.get("posting_status_complete"):
            return "Для каждого postingId нужны итоговый статус проводки и связь со сторно (reversalOf). Две записи ещё не доказывают два списания."
        if "reversed" in signals:
            return "Сопоставить проведённую сумму и сумму сторно по reversalOf с итоговым изменением остатка."
        if "keys" in signals:
            return "Проверить на SHA каждой попытки, где формируется idempotencyKey и почему повтор события получил другой ключ."
    return candidates[0]["check"].rstrip(".") + "."


def refresh(co, q):
    initial = _initial(q)
    scopes, events, used, truncated, binding = facts(co, q)
    previous = q.get("data_path", {}).get("binding")
    if previous and not binding:
        binding = {"ambiguous": True}
    if binding.get("operation") and not q.get("operation"):
        q["operation"] = binding["operation"]
    if (
        previous
        and previous.get("operation")
        and previous.get("operation") != binding.get("operation")
    ):
        binding = {"ambiguous": True}
        if q.get("operation") == previous.get("operation"):
            q["operation"] = initial["operation"]
    evidence = co.evidence(q)
    from .branches import mine

    dossier = diagnosis.diagnose(
        q,
        [] if binding.get("ambiguous") else events,
        mine(evidence, q["id"]),
        [row for row in evidence if row["owner"] == q["id"]],
    )
    prior = q.get("diagnosis", {})
    if dossier != prior:
        q["diagnosis"] = dossier
        if dossier["candidates"]:
            co.c.event(
                q["id"],
                f"Версий для проверки · {len(dossier['candidates'])} · "
                + ", ".join(r["id"] for r in dossier["candidates"][:4]),
            )
    q["data_path"] = {
        "initial": initial,
        "records": len(events),
        "truncated": truncated,
        "steps": q.get("data_path", {}).get("steps", []),
    }
    if binding:
        q["data_path"]["binding"] = binding
    postings = {str(r["postingid"]) for r in events if identifier(r.get("postingid"))}
    checked = {
        str(r["postingid"])
        for r in events
        if identifier(r.get("postingid"))
        and (r.get("status") or r.get("state"))
        and "reversalof" in r
    }
    if postings:
        q["data_path"]["posting_status_complete"] = postings <= checked
    refs = {row["ref"] for row in events}
    for step in q["data_path"]["steps"]:
        step["yielded"] = step["id"] in refs
    if binding.get("ambiguous") or truncated or not scopes or not (options := edges(co)):
        return
    state = q.get("active") or {}
    model = state.get("model", {})
    missing = {field(model.get("fields", {}).get(k, k)) for k in state.get("unknown", [])}
    needed = {field(k) for k in state.get("needed_fields", [])}
    targets = needed | missing | {"operation", "attempt"}
    for c in dossier["candidates"][:5]:
        targets.update(field(f) for f in c["fields"])
    if "postings" in dossier["signals"] and "duplicate" in dossier["goals"]:
        targets.update({"status", "reversalof"})
    if model.get("outcome_field"):
        targets.discard(field(model["outcome_field"]))
    options = [
        e
        for e in options
        if not model.get("outcome_field") or field(model["outcome_field"]) not in e.outputs
    ]
    routes_by_input = {}
    remaining = co.cfg.get("planner_nodes", 512)
    # Reserve the most specific known chains first. A short alternative can recover from a failed lookup.
    strategy = co.cfg.get("planner", "cost")
    if strategy == "off":
        return
    for scope in sorted(scopes, key=len, reverse=True):
        if remaining <= 0:
            q["data_path"]["truncated"] = True
            break
        usable = []
        for edge in options:
            if edge.needs <= scope.keys():
                job = _call(edge, scope)
                if not job or (edge.source, dump(job)) in used:
                    continue
            usable.append(edge)
        share = min(remaining, 96)
        usage = []
        # Skip fields already observed on this attempt. A field in one
        # posting says nothing about another posting of the same operation.
        known = set(scope)
        for record in events:
            if all(str(record.get(k, "")) == str(v) for k, v in scope.items()):
                known.update(record.keys() - _KEYS - {"source", "ref"})
        paths, cut = routes(usable, known, targets, share, usage=usage)
        q["data_path"]["truncated"] |= cut
        remaining -= max(1, usage[0])
        for cost, target, path in paths:
            edge = path[0]
            job = _call(edge, scope)
            if not job:
                continue
            # A guessed terminal read could consume the only witness before
            # the planner has registered its forecasts. Give it a turn first.
            if (edge.cost > 1 or "sha" in edge.outputs) and len(path) == 1 and not q.get("stalls"):
                continue
            # A linked ID is useful even if no two hypotheses yet predict different values.
            priority = (
                0
                if target in needed
                else 1
                if target in missing
                else 2
                if target in ("operation", "attempt")
                else 3
            )
            key = (
                (edge.source, dump(job), path, target)
                if strategy == "mcts"
                else (edge.source, dump(job))
            )
            # At equal cost choose the read that resolves more unanswered fields.
            score = (priority, cost, -len((edge.outputs & targets) - known), target)
            if key not in routes_by_input or score < routes_by_input[key][0]:
                routes_by_input[key] = (score, path, job)
    if not routes_by_input:
        return
    choices = sorted(routes_by_input.values(), key=lambda x: x[0])
    paths = [(c, t, p) for (a, c, _, t), p, _ in choices if a == choices[0][0][0]]
    _, target, path = (
        mcts(paths, co.cfg.get("mcts_iterations", 128), q["data_path"]["steps"])
        if strategy == "mcts"
        else paths[0]
    )
    job = next(j for (_, _, _, t), p, j in choices if p == path and t == target)
    q["data_path"].update(target=target, route=[e.tool for e in path], strategy=strategy)
    return dict(job, source=path[0].source, artifact="Поиск связанного поля " + target)


async def advance(co, q):
    progress = False
    for _ in range(co.cfg.get("joins_per_round", 3)):
        raw = refresh(co, q)
        if not raw or len(q["data_path"]["steps"]) >= co.cfg.get("join_budget", 8):
            break
        if sum(r["owner"] == q["id"] for r in co.evidence(q)) >= co.cfg["checks_per_question"] - 2:
            break
        receipts = []
        progress |= await co.checks(q, {"checks": [raw]}, batch=1, receipts=receipts)
        if not receipts:
            break
        r = receipts[0]
        q["data_path"]["steps"].append(
            dict(
                id=r["id"],
                source=raw["source"],
                tool=raw["tool"],
                target=q["data_path"]["target"],
                code=r["code"],
            )
        )
        co.c.save(q)
    if progress or q.get("data_path", {}).get("steps"):
        refresh(co, q)
    return progress
