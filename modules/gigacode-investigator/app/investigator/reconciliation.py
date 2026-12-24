"""Compare matched Excel cells without inferring that two accounting stages are equal."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from decimal import Decimal

from . import itinerary, workbook


def compare(q, receipts, sources):
    # Require both identifiers in the complaint, independently of the planner's guess.
    anchors = itinerary.anchors({"quote": q["quote"]})
    keys = ("operation", "attempt")
    if not all(anchors.get(k) for k in keys):
        return []
    groups = defaultdict(dict)
    for ref, name, text in receipts:
        if name not in sources:
            continue
        for line in text.splitlines():
            try:
                raw = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(raw, dict):
                continue
            row = {itinerary.field(k): str(v).strip() for k, v in raw.items()}
            if any(row.get(k) != anchors[k] for k in keys):
                continue
            amount = row.get("amount", "").replace(" ", "").replace("\u00a0", "").replace(",", ".")
            debt = workbook._DEBT.get(row.get("debttype", "").casefold())
            sheet, number = row.get("workbooksheet", ""), row.get("workbookrow", "")
            if not (
                debt
                and re.fullmatch(r"[+-]?\d{1,10}(?:\.\d{1,4})?", amount)
                and sheet.isdecimal()
                and number.isdecimal()
            ):
                continue
            currency = row.get("currency", "").upper()
            if currency and not re.fullmatch("[A-Z]{3}|[0-9]{3}", currency):
                continue
            # Do not pair different days, legs or accounts, or sum repeated rows.
            extra = tuple(
                (k, row.get(k, ""))
                for k in sorted(
                    (itinerary._KEYS - set(keys))
                    | {
                        "date",
                        "operationdate",
                        "paymentdate",
                        "postingdate",
                        "repaymentdate",
                        "timestamp",
                    }
                )
            )
            groups[debt, currency, extra].setdefault((name, sheet, number), (amount, ref))

    result = []
    for (debt, currency, _), cells in groups.items():
        if len({k[0] for k in cells}) != len(cells) or len(cells) < 2:
            continue
        amounts = {Decimal(amount) for amount, _ in cells.values()}
        parts = [
            f"{name}, лист {sheet}, строка {number} · {amount} {currency}".rstrip() + f" ({ref})"
            for (name, sheet, number), (amount, ref) in sorted(cells.items())
        ]
        observation = "Значения совпадают." if len(amounts) == 1 else "Значения различаются."
        result.append(
            f"Одна операция и попытка, {debt}. "
            + ". ".join(parts)
            + ". "
            + observation
            + " Сопоставимость этапов расчёта требует проверки."
        )
    return result


def observations(co, q, history):
    sources = {b["source"] for b in co.c.get("workbook_summaries", [])}
    if len(sources) < 2:
        return []
    ids = {
        e["id"]: e["source"]
        for e in history
        if e["source"] in sources and e["action"]["action"] == "lookup"
    }
    receipts = (
        (r["id"], ids[r["id"]], co.c.receipt(r)["out"])
        for r in co.c.rows(q["id"])
        if r["id"] in ids
    )
    return compare(q, receipts, sources)
