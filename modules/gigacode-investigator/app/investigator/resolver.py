"""Rank independent reads and resolve only explicit fields on the original attempt."""

import json
import math
import re
from itertools import combinations

from .common import ID, LIMIT, dump

CHANNELS = {"posting", "peer_log", "outbox", "consumer"}
_OP = {"op", "operation", "operation_id", "operationId"}
_ATTEMPT = {"attempt", "attempt_id", "attemptId"}
_RESERVED = {key.lower() for key in _OP | _ATTEMPT} | {
    "query",
    "search",
    "sql",
    "prompt",
    "echo",
    "request",
    "arguments",
    "params",
    "metadata",
    "error",
    "errors",
    "iserror",
    "row_count",
    "result_count",
}
_FIELD = r"[^\W\d][\w.-]{0,63}"
_PAIR = re.compile(rf'(?:^|[\s,;|])({_FIELD})=("[^"]*"|[^\s,;|"]+)(?=$|[\s,;|])')
_ECHO = re.compile(r"(?i)\b(query|sql|prompt|request|echo|запрос|error|ошибка)\s*[:=]|^select\s")
_EMPTY = {"", "null", "none", "unknown", "неизвестно", "[скрыто]"}
_COLLECTIONS = ("results", "rows", "records", "items", "hits", "values", "data")
_IDENTIFIER = re.compile(r"[\w][\w./:-]{0,159}")
_ANCHOR_KEY = re.compile(
    r"(?i:order|contract|ticket|case|trace|reference|payment|transaction|tx|claim|complaint|"
    r"loan|agreement|application|document|account|anchor|id|ref|number|rrn|uuid)"
    r"|[\w.-]+(?:Id|ID|Number|No|[_.-](?i:id|number|no|ref))"
)


def _text(value, limit):
    return (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and value.strip() == value
        and value.isprintable()
    )


def _field(key):
    return isinstance(key, str) and re.fullmatch(_FIELD, key) and key.lower() not in _RESERVED


def _forecast(expected):
    # A single observation must be able to discriminate between *all* predictions.
    if not isinstance(expected, dict) or not 2 <= len(expected) <= 32:
        return None
    fields = set()
    for name, marker in expected.items():
        if not _text(name, 100) or not _text(marker, 400):
            return None
        key, _, value = marker.partition("=")
        if not _field(key) or not _text(value, 320) or value.casefold() in _EMPTY:
            return None
        fields.add(key)
    return fields.pop() if len(fields) == 1 else None


def _job(probe):
    if probe.get("action") == "lookup" and _text(probe.get("query"), 240):
        return dict(action="lookup", query=probe["query"])
    if probe.get("action") == "call" and _text(probe.get("tool"), 560):
        args = probe.get("arguments", {})
        if isinstance(args, dict) and len(dump(args)) <= 8000:
            return dict(action="call", tool=probe["tool"], arguments=args)
    return None


def rank(probes, alive, excluded_sources=()):
    """Only accept comparable predictions. Keep a contrasting pair for Coordinator.checks."""
    active = sorted(set(alive))
    if not active or not isinstance(probes, list):
        return []
    options = []
    for candidate in probes[:32]:
        if not isinstance(candidate, dict):
            continue
        source, fact, channel = (candidate.get(k) for k in ("source", "fact", "channel"))
        if (
            not isinstance(source, str)
            or not ID.fullmatch(source)
            or source in excluded_sources
            or not _text(channel, 16)
            or channel not in CHANNELS
            or not _text(fact, 560)
        ):
            continue
        expected = candidate.get("expected")
        field = _forecast(expected)
        job = _job(candidate)
        if not field or not job or not set(active) <= expected.keys():
            continue
        split = [(a, b) for a, b in combinations(active, 2) if expected[a] != expected[b]]
        if split:
            pair = split[0]
        elif len(active) == 1:
            # Independently test the last explanation against a discarded alternative.
            other = next((b for b in expected if expected[b] != expected[active[0]]), None)
            if not other:
                continue
            pair = (active[0], other)
        else:
            continue
        options.append(
            dict(
                job,
                fact=fact,
                artifact=fact,
                source=source,
                channel=channel,
                expected=expected,
                field=field,
                hypotheses=list(pair),
                predictions=[expected[h] for h in pair],
                score=len(split),
            )
        )
    return sorted(options, key=lambda option: -option["score"])


def _distinct(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("Неоднозначные поля записи")
    return row


def _plain(line):
    if _ECHO.search(line):
        return {}
    row = {}
    for key, value in _PAIR.findall(line):
        if key in row:
            return {}
        try:
            row[key] = json.loads(value)
        except ValueError:
            row[key] = value
    return row


def _records(value, echoes):
    if isinstance(value, list):
        for item in value:
            yield from _records(item, echoes)
    elif isinstance(value, dict):
        if (
            value.get("error")
            or value.get("errors")
            or value.get("isError")
            or value.get("ok") is False
            or value.get("success") is False
            or value.get("result_count") == 0
            or value.get("row_count") == 0
        ):
            return
        # Do not combine query parameters from the envelope with a row in the results.
        event = _OP.intersection(value) and _ATTEMPT.intersection(value)
        for key in _COLLECTIONS:
            if key == "data" and event and isinstance(value.get(key), dict):
                continue
            if isinstance(value.get(key), (list, dict)):
                yield from _records(value[key], echoes)
                return
        if event:
            yield value
        else:
            for key in ("record", "result", "content", "text", "lines", "data"):
                if key in value:
                    yield from _records(value[key], echoes)
                    return
    elif isinstance(value, str):
        for line in value.splitlines():
            line = line.strip()
            if not line or line.casefold() in echoes:
                continue
            if line.startswith(("{", "[")) and not re.match(r"^\[[^\[\]{}\"]+\]\s", line):
                yield from _records(json.loads(line, object_pairs_hook=_distinct), echoes)
            else:
                yield _plain(line)


def _lines(text, job):
    args = job.get("arguments", {})
    echoes = {
        x.strip().casefold() for x in [job.get("query"), *args.values()] if isinstance(x, str)
    }
    if text.strip().casefold() in echoes:
        return
    try:
        data = json.loads(text, object_pairs_hook=_distinct)
    except json.JSONDecodeError:
        # file_action prefixes individual matching rows with the source and line number.
        data = re.sub(r"(?m)^.+?\.\w+:\d+: ", "", text) if job["action"] == "lookup" else text
    for row in _records(data, echoes):
        if row and any(k not in args or args[k] != v for k, v in row.items()):
            yield row


def _identifier(value):
    if (
        type(value) in (str, int)
        and _IDENTIFIER.fullmatch(str(value))
        and str(value).casefold() not in _EMPTY
    ):
        return str(value)


def _events(receipt):
    """The coordinator verifies the configured history source."""
    job = receipt.get("intent", receipt).get("action")
    out = receipt.get("out", "")
    if (
        receipt.get("code") != 0
        or not isinstance(job, dict)
        or job.get("action") not in ("lookup", "call")
        or not isinstance(out, str)
        or len(out) >= LIMIT
    ):
        return
    for row in _lines(out, job):
        operations = {_identifier(row[k]) for k in _OP.intersection(row)}
        attempts = {_identifier(row[k]) for k in _ATTEMPT.intersection(row)}
        if len(operations) == len(attempts) == 1 and None not in operations | attempts:
            yield (operations.pop(), attempts.pop()), row


def identity(receipt, anchor):
    """Link a verified ticket identifier to one operation and attempt on the same row."""
    if (
        not isinstance(anchor, str)
        or not _identifier(anchor)
        or len(anchor) < 3
        or not re.search(r"\d", anchor)
    ):
        return None
    matches = set()
    try:
        for pair, row in _events(receipt):
            if anchor in pair or any(
                _ANCHOR_KEY.fullmatch(key) and _identifier(value) == anchor
                for key, value in row.items()
            ):
                matches.add(pair)
    except (ValueError, RecursionError):
        return None
    return matches.pop() if len(matches) == 1 else None


def observe(receipt, operation, attempt, field):
    """Never infer a negative from silence."""
    if not operation or not attempt or not _field(field):
        return None
    found = None
    try:
        for pair, row in _events(receipt):
            if pair != (str(operation), str(attempt)):
                continue
            value = row.get(field)
            if isinstance(value, str):
                if not _text(value, 320) or value.casefold() in _EMPTY:
                    continue
            elif (
                type(value) not in (bool, int, float)
                or (type(value) is float and not math.isfinite(value))
                or (type(value) is int and value.bit_length() > 256)
            ):
                continue
            if found is not None and (type(found) is not type(value) or found != value):
                return None
            found = value
    except (ValueError, RecursionError):
        return None
    return found


def match(probe, receipt, operation, attempt):
    """Return every matching ID, including ties. Empty means no supported forecast."""
    intent = receipt.get("intent", receipt)
    if intent.get("source") != probe.get("source") or intent.get("action") != _job(probe):
        return []
    expected = probe.get("expected")
    field = _forecast(expected)
    value = observe(receipt, operation, attempt, field)
    if value is None:
        return []
    marker = field + "=" + (value if isinstance(value, str) else dump(value))
    return [name for name, prediction in expected.items() if prediction == marker]
