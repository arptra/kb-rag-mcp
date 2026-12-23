"""Index immutable evidence by operation, attempt and deployed service."""

import re
from collections import defaultdict

from . import itinerary, provenance, resolver, solver
from .common import dump


def _source(co, name):
    return co.sources.get(name, {}) if isinstance(co.sources, dict) else {}


def _reference(name, receipt):
    job = receipt.get("intent", {}).get("action", {})
    return dict(source=name, id=receipt["id"], **({"tool": job["tool"]} if job.get("tool") else {}))


def _mark(q, s, rows):
    """Late history may reveal further retries. A ticket's explicit attempt always wins."""
    initial = (q.get("data_path") or {}).get("initial")
    explicit = s.setdefault(
        "ticket_identity",
        dict(initial)
        if initial
        else {k: q.get(k, "") if not s.get("binding") else "" for k in ("operation", "attempt")},
    )
    operation, attempt = explicit["operation"], explicit["attempt"]
    path = (q.get("data_path") or {}).get("binding") or {}
    text = q.get("quote", "")
    hints = itinerary.anchors(dict(quote=text, **explicit))
    if operation.isdecimal() and text and hints.get("operation") != operation:
        # A splitter can mistake a sum, day or year for an operation ID.
        operation = ""
    if path.get("ambiguous"):
        return operation, {}
    # Only use a chain already validated by the coordinator. No raw step or
    # model-supplied ID may act as a substitute for the confirmed operation.
    if (
        not operation
        and path.get("ids")
        and path.get("anchor")
        and path.get("operation") == q.get("operation")
    ):
        operation = q["operation"]
    hints.pop("attempt", None)
    tokens = {str(v) for v in hints.values() if len(str(v)) >= 3}
    if not tokens:
        tokens = set(re.findall(r"(?<![\w-])[a-zA-Z]+[-_]?\d[\w-]*(?![\w-])", text))
        if len(tokens) != 1 or len(next(iter(tokens))) < 3:
            tokens.clear()
    bindings = {}
    if operation and attempt:
        return operation, {attempt: None}
    for pair, entries in rows.items():
        if (attempt and pair[1] != attempt) or (operation and pair[0] != operation):
            continue
        for name, receipt, _, row in entries:
            anchors = {
                resolver._identifier(v)
                for key, v in row.items()
                if resolver._ANCHOR_KEY.fullmatch(key)
                and (not hints or str(hints.get(itinerary.field(key), "")) == str(v))
            }
            if not hints or hints.get("operation") == pair[0]:
                anchors.add(pair[0])
            match = {operation} if operation else tokens & anchors
            if match:
                bindings[pair] = dict(_reference(name, receipt), anchor=min(match))
                break
    ops = {op for op, _ in bindings}
    if len(ops) == 1:
        operation = ops.pop()
        # A ticket reference may occur only on attempt one. Follow the verified
        # operation ID across retry receipts without requiring the same reference.
        for pair, entries in rows.items():
            if pair[0] == operation and (not attempt or pair[1] == attempt):
                name, receipt, *_ = entries[0]
                bindings.setdefault(pair, dict(_reference(name, receipt), anchor=operation))
    if not operation:
        bindings = {}
    return operation, {a: b for (op, a), b in bindings.items() if op == operation}


def index(co, q, s, reads):
    rows = defaultdict(list)
    for name, r in reads:
        source = _source(co, name)
        for pair, event in provenance.events(r, source):
            rows[pair].append((name, r, source, event))
    operation, bindings = _mark(q, s, rows)
    q["operation"] = operation
    q["attempt"] = next(iter(bindings)) if len(bindings) == 1 else s["ticket_identity"]["attempt"]
    target = (s.get("branch") or s["model"].get("test", {})).get("source")
    services = {
        name: source.get("service", name)
        for name, source in (co.sources.items() if isinstance(co.sources, dict) else ())
        if source["kind"] == "git"
    }
    s["services"] = services
    if not target and len(services) == 1:
        target = next(iter(services))
    service = services.get(target, target)
    return {
        attempt: _facts(s, rows[operation, attempt], attempt, binding, service)
        for attempt, binding in (bindings or {q["attempt"]: None}).items()
    }


def _facts(s, rows, attempt, binding, target):
    spec = s["model"]
    fields = {key: spec.get("fields", {}).get(key, key) for key in spec["domains"]}
    probes = {p["id"] for p in s["probes"]}
    primary = [r for r in rows if r[1]["id"] not in probes]
    versions, refs, disputes = provenance.version_index(primary)
    if not target and len(versions) == 1:
        target = next(iter(versions))
    if not target:
        # Without a known handler never combine inputs from several services.
        owners = {
            provenance.service(row, source)
            for _, _, source, row in rows
            if row.keys() & set(fields.values())
        }
        owners.discard("")
        owners.discard(None)
        if len(owners) == 1:
            target = owners.pop()
        elif len(owners) > 1:
            disputes.append("service")
            rows = []
    conflicts = [v for v in disputes if v in ("service", "sha", "sha:" + str(target)) or not target]
    if any(v.startswith("sha:") for v in conflicts) or "service" in conflicts:
        conflicts.append("sha")
    grouped = defaultdict(list)
    evidence = {}
    for name, receipt, source, row in rows:
        svc = provenance.service(row, source)
        if svc is None or (target and svc and svc != target):
            continue
        rid = receipt["id"]
        grouped[rid].append(row)
        evidence[rid] = _reference(name, receipt)
    values = defaultdict(list)
    for rid, records in grouped.items():
        # Parse only rows already validated by _events. Use the same typed field
        # and conflict handling as the independent resolver.
        row = records[0]
        op = next(row[k] for k in resolver._OP if k in row)
        data = dict(code=0, out=dump(records), action={"action": "lookup"})
        scalars, disputed = resolver.observations(data, op, attempt, fields.values())
        for key, field in fields.items():
            if field in disputed:
                conflicts.append(key)
            if field in scalars:
                values[key].append(dict(evidence[rid], value=scalars[field]))
    observed = {}
    for key, measurements in values.items():
        if len({dump(v["value"]) for v in measurements}) > 1:
            conflicts.append(key)
        elif key not in conflicts:
            observed[key] = measurements[0]
    facts = {k: v["value"] for k, v in observed.items()}
    for constraint in spec.get("constraints", []):
        try:
            if solver.evaluate(constraint, facts) is False:
                conflicts.append("constraints")
        except ValueError:
            conflicts.append("constraints")
    result = dict(
        attempt=attempt,
        observed=observed,
        versions=versions,
        version_evidence=refs,
        version_conflicts=disputes,
        target_service=target,
        disputed_fields=list(dict.fromkeys(conflicts)),
        unknown=sorted(spec["domains"].keys() - observed.keys()),
        predictions=solver.predictions(spec, facts),
    )
    if binding:
        result["binding"] = binding
    if "sha" not in conflicts and (revision := provenance.revision(versions, target)):
        result["deployed"] = revision
    return result
