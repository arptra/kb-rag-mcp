"""Local provenance and accounting comparisons. No posting recommendation is inferred."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

from . import itinerary, local_history, resolver, workbook

_CREDIT = {"loanid", "loannumber", "contractid", "contractnumber", "agreementid", "agreementnumber"}
_DATES = {
    "date",
    "operationdate",
    "paymentdate",
    "postingdate",
    "repaymentdate",
    "timestamp",
    "valuedate",
    "businessdate",
}
_DIMS = (
    _DATES
    | _CREDIT
    | {
        "stage",
        "phase",
        "calculationstage",
        "leg",
        "legid",
        "side",
        "direction",
        "account",
        "accountid",
        "accountnumber",
        "accountref",
        "debitaccount",
        "creditaccount",
        "debitaccountref",
        "creditaccountref",
        "unit",
        "units",
        "amountunit",
        "headerunit",
        "scale",
        "currency",
        "postingtype",
        "debitcredit",
        "credit",
        "debit",
        "eventtype",
        "eventkind",
        "operationtype",
        "kind",
        "type",
        "recordtype",
        "category",
    }
)
_STATES = {"status", "state", "postingstatus", "result", "final", "isfinal"}
_REV_FIELDS = ("reversalof", "reversalofpostingid", "reversedpostingid", "reverses", "stornoof")
_NOTIFY = re.compile(r"notif|alert|message|sms|уведом|сообщен|оповещ", re.I)
_REVERSED = re.compile(r"revers|storno|cancel|void|refund|сторн|отмен|возвр", re.I)
_FINAL = {
    "POSTED",
    "BOOKED",
    "SETTLED",
    "FINAL",
    "COMMITTED",
    "ПРОВЕДЕНА",
    "ПРОВЕДЕНО",
    "ИСПОЛНЕНО",
    "ЗАВЕРШЕНА",
}


def _kind(row):
    desc = " ".join(
        row.get(k, "")
        for k in (
            "eventtype",
            "eventkind",
            "type",
            "kind",
            "recordtype",
            "operationtype",
            "postingtype",
            "stage",
            "phase",
        )
    )
    states = [row[k].upper().replace("Ё", "Е") for k in _STATES if row.get(k)]
    empty = {"", "нет", "false", "0", "no", "none", "null", "-"}
    target = next((row[k] for k in _REV_FIELDS if row.get(k, "").casefold() not in empty), "")
    if (
        target
        or _REVERSED.search(desc + " " + " ".join(states))
        or any(
            row.get(k, "").casefold() not in empty
            for k in ("reversed", "isreversed", "storno", "reversal", "reversalid")
        )
    ):
        target = target or row.get("originalpostingid") or row.get("postingid", "")
        return "reversal", target if itinerary.identifier(target) else ""
    if _NOTIFY.search(desc):
        return "notification", ""
    if (
        row.get("postingid")
        and set(states) & _FINAL
        and not any(
            x in {"PENDING", "FAILED", "DECLINED", "REJECTED", "FALSE", "0"} for x in states
        )
    ):
        return "posting", row["postingid"]
    return "other", ""


def _dimension(row, keys):
    return tuple((k, v) for k, v in sorted(row.items()) if k in keys and v)


def _cell(raw):
    row = {}
    for k, v in raw.items():
        key = itinerary.field(k)
        if not key or not isinstance(v, (str, float, int)):
            continue
        value = str(v).strip()
        if key in row and row[key] != value:
            return {}
        if key in itinerary._KEYS and isinstance(v, bool):
            return {}
        if key in itinerary._KEYS and value and not itinerary.identifier(value):
            return {}
        row[key] = value
    return row


def _amounts(rows, sources):
    """Compare cells only in an identical coordinate system. Do not aggregate."""
    groups = defaultdict(dict)
    for ref, name, pos, row in rows:
        if name not in sources or _kind(row)[0] in {"notification", "reversal"}:
            continue
        value = workbook.amount_text(row.get("amount", ""))
        debt = workbook._DEBT.get(row.get("debttype", "").casefold())
        sheet, n = row.get("workbooksheet", ""), row.get("workbookrow", "")
        currency = row.get("currency", "").upper()
        if not (value and debt and sheet.isdecimal() and n.isdecimal()) or (
            currency and not re.fullmatch("[A-Z]{3}|[0-9]{3}", currency)
        ):
            continue
        dims = _dimension(row, _DIMS | _STATES | itinerary._KEYS)
        group = groups[debt, currency, dims]
        if (name, sheet, n) in group:
            return []
        group[name, sheet, n] = (value, ref)
    output = []
    for (debt, currency, _), cells in groups.items():
        if len(cells) < 2 or len({key[0] for key in cells}) != len(cells):
            continue
        amounts = {Decimal(value) for value, _ in cells.values()}
        parts = [
            f"{name}, лист {sheet}, строка {n} · {value} {currency}".rstrip() + f" ({ref})"
            for (name, sheet, n), (value, ref) in sorted(cells.items())
        ]
        result = "Значения совпадают." if len(amounts) == 1 else "Значения различаются."
        output.append(
            f"Одна операция и попытка, {debt}. "
            + ". ".join(parts)
            + ". "
            + result
            + " Сопоставимость этапов расчёта требует проверки."
        )
    return output


def _postings(rows):
    posted = defaultdict(set)
    reversed_ids = set()
    notifications = reversals = 0
    for _, _, _, row in rows:
        typ, ident = _kind(row)
        if typ == "notification":
            notifications += 1
        if typ == "reversal":
            reversals += 1
            if ident:
                reversed_ids.add(ident)
        if typ == "posting":
            value = workbook.amount_text(row.get("amount", ""))
            coordinate = (
                _dimension(row, _DIMS),
                row.get("debttype", ""),
                Decimal(value) if value else None,
            )
            posted[ident].add(coordinate)
    current = set(posted) - reversed_ids
    dimensions = {d for pid in current for d in posted[pid]}
    kind = "records"
    if reversals:
        kind = "reversal"
    elif any(len(d) > 1 for d in posted.values()):
        kind = "conflict"
    elif len(current) > 1:
        kind = (
            "multiple_final_postings"
            if len(dimensions) == 1 and next(iter(dimensions))[2] is not None
            else "different_postings"
        )
    elif len(current) == 1:
        kind = "single_posting"
    elif notifications:
        kind = "notifications"
    return dict(
        kind=kind,
        posting_ids=sorted(current),
        reversed_ids=sorted(reversed_ids),
        notifications=notifications,
        reversals=reversals,
    )


def match(q, records, workbooks, *, complete=True):
    """Group verified local rows by explicit co-occurrences, never by a total or date."""
    anchors = itinerary.anchors({"quote": q.get("quote", "")})
    keys = set(anchors) - {"attempt", "retryid"}
    bins = defaultdict(dict)
    required = keys - itinerary._BROAD or keys
    # A direct payment/operation link can be followed into records which carry
    # only the operation ID. A loan alone never authorizes this second step.
    prepared = [(ref, name, pos, _cell(raw)) for ref, name, pos, raw in records]
    linked = {
        row["operation"]
        for _, _, _, row in prepared
        if "operation" not in keys
        and required - itinerary._BROAD
        and row.get("operation")
        and required <= row.keys()
        and all(row[k] == str(v) for k, v in anchors.items() if k in row)
    }

    if keys:
        for ref, name, pos, row in prepared:
            if not row.get("operation") or not (
                required <= row.keys() or row["operation"] in linked
            ):
                continue
            if any(row[k] != str(v) for k, v in anchors.items() if k in row):
                continue
            if "operation" in keys and row["operation"] != anchors["operation"]:
                continue
            if "attempt" in anchors and not row.get("attempt"):
                continue
            group = row["operation"], row.get("attempt", ""), _dimension(row, _CREDIT)
            bins[group].setdefault((name, pos), (ref, name, pos, row))
    branches = []
    for (operation, attempt, _), items in sorted(bins.items()):
        rows = list(items.values())
        posting = _postings(rows)
        comparisons = _amounts(rows, workbooks) if attempt and not posting["reversals"] else []
        branches.append(
            dict(
                operation=operation,
                attempt=attempt,
                status="open",
                refs=sorted({r[0] for r in rows}),
                rows=len(rows),
                comparisons=comparisons,
                **posting,
            )
        )
    state = "missing"
    if branches:
        if not complete:
            state = "blocked"
        elif len(branches) > 1:
            state = "ambiguous"
        elif (
            not branches[0]["attempt"]
            or (not anchors.get("attempt") and branches[0]["rows"] < 2)
            or keys <= itinerary._BROAD
        ):
            state = "candidate"
        else:
            state = "unambiguous"
    return dict(state=state, branches=branches)


def compare(q, receipts, sources):
    """Compatibility for unverified fragments. Inferring a key needs the real journal."""
    anchors = itinerary.anchors({"quote": q["quote"]})
    if not anchors.get("operation") or not anchors.get("attempt"):
        return []
    rows = []
    for ref, name, text in receipts:
        if name not in sources:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            try:
                raw = json.loads(line, object_pairs_hook=resolver._distinct)
            except (ValueError, RecursionError):
                return []
            if isinstance(raw, dict):
                rows.append((ref, name, i, raw))
    info = match(q, rows, sources)
    return info["branches"][0]["comparisons"] if info["state"] == "unambiguous" else []


def _verified(co, q, history):
    names = {
        name
        for name, s in co.sources.items()
        if s.get("attachment") is True and s["kind"] == "history_files"
    }
    ids = {
        e["id"]: e["source"]
        for e in history
        if e["source"] in names and e["action"]["action"] == "lookup"
    }
    records = []
    versions = {}
    coverage = defaultdict(set)
    reads = defaultdict(list)
    anchors = itinerary.anchors({"quote": q.get("quote", "")})
    requested = {k for k in anchors if k not in {"attempt", "retryid"}}
    requested = requested - itinerary._BROAD or requested
    if "operation" in requested:
        requested = {"operation"}
    valid = True
    for entry in co.c.rows(q["id"]):
        if entry["kind"] != "lookup" or entry["q"] != q["id"]:
            continue
        intent = json.loads(entry["intent"])
        name = intent["source"]
        query = intent["action"]["query"]
        if name not in names:
            continue
        try:
            result = co.c.receipt(entry)
        except (OSError, ValueError):
            valid = False
            continue
        source = co.sources[name]
        ref = entry["id"]
        if (
            not isinstance(result, dict)
            or result.get("id") != ref
            or result.get("code") != 0
            or result.get("version") != source.get("version")
        ):
            valid = False
            continue
        # Reconstruct using only the pinned snapshot, including on resumed old journals.
        path = Path(source["path"])
        if path.parent != co.c.path / "attachments" or not source.get("version"):
            valid = False
            continue
        try:
            stat = path.lstat()
        except OSError:
            valid = False
            continue
        key = (name, source.get("version"), query, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns)
        if not hasattr(co, "_local_receipts"):
            co._local_receipts = {}
        if key not in co._local_receipts:
            co._local_receipts[key] = local_history.lookup(source, query, co.cfg.get("timeout", 10))
        checked = co._local_receipts[key]
        if checked["code"] or any(
            checked.get(k) != result.get(k)
            for k in ("out", "record_numbers", "version", "workbook_cells")
        ):
            valid = False
            continue
        versions[name] = source["version"]
        reads[name].append(ref)
        if query == "@fields":
            continue
        criteria = local_history._criteria(query)
        filters = {k for k, v in criteria.items() if anchors.get(k) != v}
        if not filters:
            for k in criteria.keys() & requested:
                coverage[k].add(name)
        if ids.get(ref) != name:
            continue
        if not checked["out"]:
            continue
        for pos, line in zip(checked["record_numbers"], checked["out"].split("\n"), strict=True):
            records.append((ref, name, pos, json.loads(line)))
    complete = valid and bool(requested) and all(coverage[k] == names for k in requested)
    return records, versions, complete, dict(reads)


def observations(co, q, history):
    books = {b["source"] for b in co.c.get("workbook_summaries", [])}
    records, versions, complete, reads = _verified(co, q, history)
    info = match(q, records, books, complete=complete)
    info["versions"] = versions
    info["reads"] = reads
    q["local_match"] = info
    return info["branches"][0]["comparisons"] if info["state"] == "unambiguous" else []


_LABELS = {
    "notifications": "только уведомления",
    "single_posting": "одна финальная проводка",
    "multiple_final_postings": "несколько финальных проводок, требуется проверка назначения",
    "different_postings": "проводки с разными или неполными признаками",
    "records": "записи операции",
    "conflict": "расхождение по одному ID проводки",
    "reversal": "обнаружены записи сторно",
}


def report(q):
    info = q.get("local_match") or {}
    if not info.get("branches") and not info.get("reads"):
        return []
    lines = ["", "**Локальные сопоставления**", ""]
    for name, refs in info.get("reads", {}).items():
        lines.append(f"- {name} · подтверждено чтение снимка · " + ", ".join(refs) + ".")
    if not info.get("branches"):
        lines.append(
            "Подходящие записи не установлены. Чтение заголовков не подтверждает операцию."
        )
    elif info["state"] == "ambiguous":
        lines.append("Несколько возможных связей. Проверять каждую отдельно, попытка не выбрана.")
    elif info["state"] in ("blocked", "candidate"):
        lines.append("Недостаточно подтверждений для однозначной связи с попыткой.")
    for i, b in enumerate(info["branches"], 1):
        lines.append(
            f"- Ветка {i} · операция {b['operation']}, попытка {b['attempt'] or 'не указана'}. "
            f"Строк {b['rows']}, уведомлений {b['notifications']}, сторно {b['reversals']}. "
            f"{_LABELS[b['kind']]}. Квитанции " + ", ".join(b["refs"]) + "."
        )
        if info["state"] == "ambiguous":
            lines.extend("  - " + s for s in b["comparisons"])
    return [*lines, ""]
