"""Read one immutable attachment at a time. Never infer a ticket identity from a file."""

import csv
import hashlib
import io
import json
import os
import re
import stat
from collections import defaultdict
from pathlib import Path
from time import monotonic

from . import experiments, itinerary, resolver
from .common import LIMIT, clean, dump

_OVERVIEW = "@fields"
_CONTAINERS = (
    "records",
    "rows",
    "events",
    "results",
    "items",
    "values",
    "data",
    "record",
    "result",
)
_SKIP = {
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
    "prompt",
}
_PRIVATE = re.compile(
    r"password|passwd|secret|token|apikey|authorization|cookie|credential|privatekey|"
    r"cardnumber|accountnumber|^(?:pan|cvv|pin|phone|email|address|fullname|payload|message|text)$"
)
# Only identifiers known to the itinerary are eligible for a lookup. Attempt
# numbers repeat across operations and are never standalone search keys.
_ORDER = (
    "operation",
    "paymentid",
    "orderid",
    "traceid",
    "transactionid",
    "requestid",
    "correlationid",
    "contractid",
    "contractnumber",
    "loannumber",
    "loanid",
)
_FOLLOW = (
    "operation",
    "paymentid",
    "orderid",
    "transactionid",
    "requestid",
    "traceid",
    "contractid",
)


def _rows(value, level=0):
    if level > 8:
        raise ValueError
    if isinstance(value, list):
        for row in value:
            yield from _rows(row, level + 1)
    elif isinstance(value, dict):
        if value.get("isError") or any(itinerary.field(k) in _SKIP for k in value):
            return
        if not any(itinerary.field(k) in itinerary._KEYS for k in value):
            for name in _CONTAINERS:
                if isinstance(value.get(name), (list, dict)):
                    yield from _rows(value[name], level + 1)
                    return
        yield value


def _parse(text, ext):
    if ext == ".json":
        yield from _rows(json.loads(text, object_pairs_hook=resolver._distinct))
    elif ext == ".csv":
        header = text.partition("\n")[0]
        delimiter = max((",", ";", "\t"), key=header.count)
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
        names = [key.strip() for key in next(reader, [])]
        if not names or not all(names) or len(set(names)) != len(names):
            raise ValueError
        for fields in reader:
            if not fields:
                continue
            if len(fields) != len(names):
                raise ValueError
            yield from _rows(dict(zip(names, fields)))
    elif ext in {".jsonl", ".txt", ".log", ".md"}:
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            if ext == ".jsonl" or line.startswith("{"):
                yield from _rows(json.loads(line, object_pairs_hook=resolver._distinct))
            else:
                yield from _rows(resolver._plain(line))
    else:
        raise ValueError


_ACCOUNTS = {
    "account": "accountRef",
    "accountid": "accountRef",
    "accountnumber": "accountRef",
    "debitaccount": "debitAccountRef",
    "creditaccount": "creditAccountRef",
}


def _normalize(raw):
    """Preserve scalar facts on this row only. Never flatten nested payloads."""
    row = {}
    identifiers = {}
    for name, value in raw.items():
        key = itinerary.field(name)
        if key in _ACCOUNTS:
            if type(value) in (str, int) and str(value).strip():
                alias = _ACCOUNTS[key]
                token = "acct-" + hashlib.sha256(str(value).strip().encode()).hexdigest()
                if alias in row and row[alias] != token:
                    raise ValueError
                row[alias] = token
            continue
        if not re.fullmatch(resolver._FIELD, name) or not key or _PRIVATE.search(key):
            continue
        if type(value) not in (str, int, float, bool) or len(str(value)) > 200:
            continue
        if key in itinerary._KEYS | {"sha", "service", "servicename"} and not re.fullmatch(
            r"[A-Za-z][A-Za-z0-9]*(?:[_-][A-Za-z][A-Za-z0-9]*)*", name
        ):
            continue
        if key in itinerary._KEYS:
            token = resolver._identifier(value)
            if token is None:
                continue
            if key in identifiers and identifiers[key] != token:
                raise ValueError
            identifiers[key] = token
            if key in {"operation", "attempt"} and name not in resolver._OP | resolver._ATTEMPT:
                name = key
        elif key in {"sha", "service", "servicename"}:
            name = "sha" if key == "sha" else "service"
            if name in row and row[name] != value:
                raise ValueError
        if name in row and row[name] != value:
            raise ValueError
        row[name] = clean(value) if isinstance(value, str) else value
    return row, identifiers


def _criteria(query):
    if query == _OVERVIEW:
        return {}
    parts = query.split()
    if not parts:
        raise ValueError
    if "=" not in query and len(parts) <= 2:
        # Legacy active probes use "operation attempt" as their lookup argument.
        parts = [key + "=" + value for key, value in zip(("operation", "attempt"), parts)]
    criteria = {}
    for part in parts:
        name, _, value = part.partition("=")
        key = itinerary.field(name)
        if key not in itinerary._KEYS or key in criteria or not resolver._identifier(value):
            raise ValueError
        criteria[key] = value
    if not criteria.keys() - {"attempt", "retryid"}:
        raise ValueError
    return criteria


def snapshot_bytes(source):
    """Use exactly the same checked snapshot for ID filtering and for evidence."""
    from .sources import MAX_FILE

    path = Path(source["path"])
    if path.parent.is_symlink() or not stat.S_ISREG(path.lstat().st_mode):
        raise OSError
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE:
            raise OSError
        data = stream.read(MAX_FILE + 1)
    if len(data) > MAX_FILE or hashlib.sha256(data).hexdigest() != source.get("version"):
        raise ValueError("Изменился SHA-256 приложенной выгрузки")
    return data


def lookup(source, query, timeout):
    """The worker reads the pinned copy only. Never return an incomplete match set."""
    from .sources import response

    path = Path(source["path"])
    deadline = monotonic() + timeout
    command = ["lookup", path.name, query]
    try:
        data = snapshot_bytes(source)
    except OSError:
        return response(
            code=65, err="Вложение недоступно или превышает ограничение размера", command=command
        )
    except ValueError as exc:
        return response(code=65, err=str(exc), command=command)
    version = source["version"]
    fields = set()
    lines = []
    positions = []
    total = size = 0
    try:
        criteria = _criteria(query)
        for index, raw in enumerate(_parse(data.decode("utf-8-sig"), path.suffix.lower()), 1):
            if monotonic() >= deadline:
                return response(code=124, err="Исчерпан бюджет чтения выгрузки", command=command)
            row, ids = _normalize(raw)
            if not row:
                continue
            total += 1
            if not criteria:
                fields.update(row)
                continue
            if any(ids.get(k) != v for k, v in criteria.items()):
                continue
            line = json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            size += len(line) + 1
            if size >= LIMIT or len(lines) >= itinerary._MAX_RECORDS:
                return response(
                    code=65,
                    err="Слишком много совпадений, уточните ключ операции или попытки",
                    command=command,
                )
            positions.append(index)
            lines.append(line)
    except (ValueError, csv.Error, RecursionError):
        return response(
            code=65, err="Проверьте формат выгрузки и однозначность полей поиска", command=command
        )
    out = (
        "\n".join(lines)
        if criteria
        else dump({"schema": {"columns": sorted(fields)[:80], "records": total}})
    )
    result = dict(response(out, version=version, command=command), record_numbers=positions)
    if source.get("sheet_columns"):
        cells = []
        for line in lines:
            row = json.loads(line)
            sheet, n = row["workbookSheet"], row["workbookRow"]
            cols = source["sheet_columns"].get(str(sheet), {})
            cells.append(
                dict(
                    sheet=sheet,
                    row=n,
                    columns={k: f"{col}{n}" for k, col in cols.items() if k in row},
                )
            )
        result["workbook_cells"] = cells
    return result


def _anchor(q):
    """Prefer the ticket. An operator hint can start navigation but cannot set q.operation."""
    seeds = itinerary.anchors(q)
    if not seeds and q.get("code_hints"):
        seeds = itinerary.anchors({"quote": q["code_hints"]})
    return seeds


def _queries(co, q):
    anchors = _anchor(q)
    if not anchors.keys() - {"attempt", "retryid"}:
        if not q.get("operation"):
            yield _OVERVIEW
        return
    scopes, _, _, truncated, binding = itinerary.facts(co, q)
    if truncated or binding.get("ambiguous"):
        return
    by_field = defaultdict(set)
    for scope in scopes:
        for key in _FOLLOW:
            if key in scope:
                by_field[key].add(str(scope[key]))
    candidates = dict(anchors)
    for key, values in by_field.items():
        if key not in candidates and len(values) == 1:
            candidates[key] = next(iter(values))
    if q.get("operation") and str(q["operation"]) != str(candidates.get("operation", "")):
        return
    keys = set(candidates) - {"attempt", "retryid"}
    if keys - itinerary._BROAD:
        keys -= itinerary._BROAD
    for key in (*_ORDER, *sorted(keys - set(_ORDER))):
        if key not in keys:
            continue
        value = key + "=" + str(candidates[key])
        if key == "operation" and "attempt" in anchors:
            value += " attempt=" + str(anchors["attempt"])
        if len(value) <= 240:
            yield value
        if key == "operation":
            return


async def collect(co, q):
    """Read attachments through coordinator quotas and receipts. No remote tools."""
    paths = co.c.path / "attachments"
    sources = [
        name
        for name, src in co.sources.items()
        if src.get("attachment") is True
        and src.get("kind") == "history_files"
        and src.get("role") == "history"
        and src.get("auto_reads") is not False
        and name in co.catalog
        and Path(src["path"]).parent == paths
        and not paths.is_symlink()
    ]
    if not sources or co.cfg.get("data_mode", "production") != "production":
        return False
    owned = [row for row in co.evidence(q) if row["owner"] == q["id"]]
    remaining = co.cfg["checks_per_question"] - len(owned)
    if remaining <= 0:
        return False
    used = {
        (row["source"], row["action"].get("query"))
        for row in owned
        if row["action"]["action"] == "lookup"
    }
    for query in _queries(co, q):
        jobs = [
            dict(
                source=name,
                action="lookup",
                query=query,
                artifact="Структура вложения без значений"
                if query == _OVERVIEW
                else "Точное совпадение идентификатора в приложенной выгрузке",
            )
            for name in sources
            if (name, query) not in used
        ]
        if not jobs:
            continue
        # Check all attached exports for competing bindings on this same key
        # before narrowing the next round to an operation from an early file.
        if len(jobs) > remaining:
            q["notes"].append("Бюджета проверок не хватает на все приложенные выгрузки.")
        receipts = []
        progress = await co.checks(
            q,
            {"checks": jobs},
            exploratory=True,
            receipts=receipts,
            batch=min(remaining, len(jobs)),
        )
        co.pin(q, {"pin": [r["id"] for r in receipts if experiments.meaningful(r)]})
        return progress
    return False
