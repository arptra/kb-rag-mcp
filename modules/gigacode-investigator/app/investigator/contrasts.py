"""Find small sets of preconditions that distinguish unlike outcomes within one operation."""

import re
from collections import defaultdict
from itertools import combinations

from .common import digest, dump
from .resolver import _identifier

_EXCLUDE = re.compile(
    r"(^id$|id$|ref$|name$|^sha$|^source$|^service$|^attempt$|^operation$|time$|at$|^sequence$|"
    r"^status$|^state$|^outcome$|^result$|^message$|error|reason|code$|token|key$|secret|account|"
    r"client|customer|password|personal|phone|^ack$|^description$|^details$|^comment$|email|address)",
    re.I,
)


def scope(event):
    """IDs share a namespace only within an operation and the same handler."""
    operation = _identifier(event.get("operation"))
    if operation is None:
        return None
    service = _identifier(event.get("service"))
    if service is not None:
        return operation, "service", service
    source = _identifier(event.get("source"))
    if source is not None:
        return operation, "source", source


def _unique(rows):
    # A sequence of distinct observations on one attempt is not a single outcome.
    # Compare canonical JSON to avoid Python equating True with 1.
    seen = set()
    for row in rows:
        seen.add(dump({k: v for k, v in row.items() if k not in ("ref", "attempt", "operation")}))
    return len(seen) == 1


def candidates(events, cover):
    # A contrast uses the same measurement source as well as the same handler.
    # Other tools may attach the same field name to a different phase.
    groups = defaultdict(lambda: defaultdict(list))
    for event in events:
        key = scope(event)
        attempt = _identifier(event.get("attempt"))
        if key is None or attempt is None:
            continue
        event = dict(event)
        for field in ("status", "state"):
            if isinstance(event.get(field), str):
                event[field] = event[field].strip().casefold()
        if event.get("status") and event.get("state") and event["status"] != event["state"]:
            continue
        for label in ("status", "state", "outcome", "result"):
            if event.get(label) not in (None, "", "null", "unknown", "неизвестно"):
                groups[key, event.get("source"), label][attempt].append(event)
                break
    for group, by_attempt in groups.items():
        label = group[-1]
        records = [rows[0] for rows in by_attempt.values() if _unique(rows)]
        if len(records) < 2 or len(records) > 48 or len({type(r[label]) for r in records}) > 1:
            continue
        shared = set.intersection(*(set(r) for r in records))
        fields = sorted(
            key
            for key in shared
            if not _EXCLUDE.search(key)
            and all(type(r[key]) is type(records[0][key]) for r in records)
        )[:64]
        pairs = [(a, b) for a, b in combinations(records, 2) if dump(a[label]) != dump(b[label])]
        if not pairs:
            continue
        # Discernibility matrix. An explanatory set must separate every unlike pair.
        options = [(k, {i for i, (a, b) in enumerate(pairs) if a[k] != b[k]}, 1) for k in fields]
        result = cover(set(range(len(pairs))), options, budget=128, limit=4)
        if result["uncovered"]:
            continue
        for row in result["sets"]:
            keys = row["causes"]
            names = ", ".join(keys)
            yield dict(
                id="contrast_" + digest([group, keys])[:12],
                description=f"Различия в {names} совпадают с различием в {label} между попытками",
                check=f"Проверить, читается ли {names} до смены {label}. Повторить с изменением только этих полей",
                fields=keys,
                covers=[],
                refs=sorted({r["ref"] for r in records}),
                cost=3,
                different_pairs=len(pairs),
                kind="association",
            )
