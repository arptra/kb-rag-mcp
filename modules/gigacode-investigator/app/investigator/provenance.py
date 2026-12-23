"""Trusted history schema and physical source identity, independent of model forecasts."""

import json
import re
from collections import defaultdict

from . import resolver, trial
from .common import ID, LIMIT, dump

_KEYS = {
    "operation": resolver._OP,
    "attempt": resolver._ATTEMPT,
    "sha": {"sha"},
    "service": {"service", "service_name", "serviceName"},
}


def validate_source(name, source):
    def valid(value):
        return isinstance(value, str) and ID.fullmatch(value)

    for key in ("origin", "service"):
        if key in source and not valid(source[key]):
            raise ValueError(f"{name}: неверный идентификатор {key}")
    tools = source.get("tool_origins", {})
    if (
        not isinstance(tools, dict)
        or (tools and source["kind"] != "mcp")
        or any(
            not valid(value) or not isinstance(k, str) or not k or len(k) > 560
            for k, value in tools.items()
        )
    ):
        raise ValueError(
            f"{name}: tool_origins должен связывать имена MCP-инструментов с источниками"
        )
    aliases = source.get("history_fields", {})
    if not isinstance(aliases, dict) or not aliases.keys() <= _KEYS.keys():
        raise ValueError(f"{name}: неверные ключи history_fields")
    for key, alias in aliases.items():
        reserved = set.union(*(values for k, values in _KEYS.items() if k != key))
        if (
            not isinstance(alias, str)
            or not re.fullmatch(resolver._FIELD, alias)
            or alias in reserved
            or (alias not in _KEYS[key] and not resolver._field(alias))
        ):
            raise ValueError(f"{name}: неверное имя поля {key}")
    if len(set(aliases.values())) != len(aliases):
        raise ValueError(f"{name}: алиасы history_fields должны быть различны")


def origin(source, job=None):
    """Only operator configuration, never a forecast or tool response, assigns an origin."""
    kind = source["kind"]
    tool = (job or {}).get("tool") or source.get("tool")
    label = source.get("tool_origins", {}).get(tool, source.get("origin"))
    if label:
        return ("origin", label)
    if kind == "mcp":
        return (kind, source["server"])
    if kind == "history_files":
        return (kind, source["path"])
    return (kind, dump(source.get("argv")))


def independent(source, job, other, other_job):
    """On a shared endpoint require two positive, distinct origin declarations."""
    a, b = origin(source, job), origin(other, other_job)
    if a == b:
        return False
    if source["kind"] != other["kind"]:
        return True
    if source["kind"] == "mcp" and source["server"] == other["server"]:
        return a[0] == b[0] == "origin" and (job.get("tool") or source.get("tool")) != (
            other_job.get("tool") or other.get("tool")
        )
    if source["kind"] == "history_files":
        return source["path"] != other["path"]
    if source["kind"] == "lookup":
        return source.get("argv") != other.get("argv")
    return True


def argument_names(source):
    fields = source.get("history_fields", {})
    return {k: names | {fields.get(k, k)} for k, names in _KEYS.items()}


def normalized(receipt, source):
    """Rename whole field names in a parser-only copy. Preserve the original cited output."""
    rename = {v: k for k, v in source.get("history_fields", {}).items() if v not in _KEYS[k]}
    text = receipt.get("out", "")
    if not rename or not isinstance(text, str) or len(text) >= LIMIT:
        return receipt

    def plain(line):
        def replace(m):
            name = m.group(1)
            return m[0].replace(name + "=", rename[name] + "=", 1) if name in rename else m[0]

        return resolver._PAIR.sub(replace, line)

    def convert(value):
        if isinstance(value, dict):
            return resolver._distinct([(rename.get(k, k), convert(v)) for k, v in value.items()])
        if isinstance(value, list):
            return [convert(v) for v in value]
        return value

    def transform(value):
        try:
            return dump(convert(json.loads(value, object_pairs_hook=resolver._distinct)))
        except json.JSONDecodeError:
            return plain(value)

    try:
        try:
            out = dump(convert(json.loads(text, object_pairs_hook=resolver._distinct)))
        except json.JSONDecodeError:
            out = "\n".join(transform(line) for line in text.splitlines())
        intent = receipt.get("intent", receipt)
        job = dict(intent.get("action", {}))
        if "arguments" in job:
            job["arguments"] = convert(job["arguments"])
        if "query" in job:
            job["query"] = transform(job["query"])
        return dict(receipt, out=out, intent=dict(intent, action=job))
    except (ValueError, RecursionError):
        return dict(receipt, out="")


def events(receipt, source):
    try:
        return list(resolver._events(normalized(receipt, source)))
    except (ValueError, RecursionError):
        return []


def service(row, source):
    names = {row[k] for k in _KEYS["service"] if k in row and isinstance(row[k], str)}
    if "service" in source:
        names.add(source["service"])
    if not names:
        return ""
    if len(names) == 1 and ID.fullmatch(name := names.pop()):
        return name
    return None


def version_index(rows):
    """A missing service is a separate legacy bucket, never equivalent to every service."""
    revisions = defaultdict(set)
    refs = defaultdict(list)
    conflicts = set()
    for name, receipt, source, row in rows:
        sha = row.get("sha")
        if not isinstance(sha, str) or not trial.SHA.fullmatch(sha):
            continue
        key = service(row, source)
        if key is None:
            conflicts.add("service")
            continue
        revisions[key].add(sha)
        refs[key].append(dict(source=name, id=receipt["id"], sha=sha))
    versions = {}
    for key, values in revisions.items():
        if len(values) == 1:
            versions[key] = values.pop()
        else:
            conflicts.add("sha:" + key if key else "sha")
    return versions, dict(refs), sorted(conflicts)


def revision(versions, target):
    if target and target in versions:
        return versions[target]
    if set(versions) == {""}:
        return versions[""]
    return None


def _record_prefix(receipt, anchor, quote):
    """Legacy MCP audit format: an explicit order argument echoed as a record prefix."""
    action = receipt.get("intent", {}).get("action", {})
    if (
        not anchor
        or not quote
        or not quote.startswith(anchor + " ")
        or action.get("action") != "call"
    ):
        return False
    if not any(
        resolver._ANCHOR_KEY.fullmatch(k) and resolver._identifier(v) == anchor
        for k, v in action.get("arguments", {}).items()
    ):
        return False
    try:
        body = json.loads(receipt["out"], object_pairs_hook=resolver._distinct)
    except (ValueError, RecursionError):
        return False
    return isinstance(body, dict) and body.get("record") == quote


def _matches_marker(row, marker):
    """A trace forecast must match the measured row, not a sibling or envelope."""
    if marker is None:
        return True
    key, sep, expected = marker.partition("=")
    if sep and resolver._field(key):
        value = row.get(key)
        return value is not None and (value if isinstance(value, str) else dump(value)) == expected
    try:
        decoded = json.loads("{" + marker + "}", object_pairs_hook=resolver._distinct)
    except (ValueError, RecursionError):
        return False
    if len(decoded) != 1:
        return False
    key, value = next(iter(decoded.items()))
    return resolver._field(key) and value is not None and dump(row.get(key)) == dump(value)


def matches_history(
    receipt,
    source,
    operation,
    attempt,
    sha,
    service_id=None,
    quote=None,
    anchor=None,
    marker=None,
    unique_attempt=False,
):
    """IDs, optional ticket anchor, forecast and SHA must co-occur on one parsed event.

    Check both the full output (including disagreements the quoted text could
    hide) and the literal quote. One physical JSON line may hold many rows.
    """
    if not operation or not attempt or not isinstance(sha, str) or not trial.SHA.fullmatch(sha):
        return False
    if quote is not None and (
        not isinstance(quote, str) or not quote or quote not in receipt.get("out", "")
    ):
        return False
    prefix = source.get("kind") == "mcp" and _record_prefix(receipt, anchor, quote)

    def matches(r):
        entries = events(r, source)
        if unique_attempt and any(op == operation and a != attempt for (op, a), _ in entries):
            return False
        rows = [event for pair, event in entries if pair == (operation, attempt)]
        if not rows:
            return False
        versions, _, conflicts = version_index(
            [("", dict(id=r.get("id")), source, row) for row in rows]
        )
        target = service_id
        if not target and len(versions) == 1 and not conflicts:
            target = next(iter(versions))
        if (
            revision(versions, target) != sha
            or "service" in conflicts
            or "sha" in conflicts
            or "sha:" + str(target) in conflicts
        ):
            return False
        for row in rows:
            if row.get("sha") != sha or service(row, source) != (
                target if target in versions else ""
            ):
                continue
            if not _matches_marker(row, marker):
                continue
            if (
                not anchor
                or anchor == operation
                or prefix
                or any(
                    resolver._ANCHOR_KEY.fullmatch(k) and resolver._identifier(v) == anchor
                    for k, v in row.items()
                )
            ):
                return True
        return False

    return matches(receipt) and (quote is None or matches(dict(receipt, out=quote)))
