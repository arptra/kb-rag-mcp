"""Offline differential probe for a narrowly declared pair of amount assignments."""

import json
import re
from decimal import Decimal

from .common import digest


def _distinct(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("duplicate keys")
    return row


def _amount(value):
    if not isinstance(value, str) or not re.fullmatch(r"-?\d{1,14}\.\d{2}", value):
        raise ValueError("expected a decimal string in major currency units")
    return Decimal(value)


def _plan(source, sha, spec, mechanisms):
    """Only compare the two configured locations. No expressions are evaluated as code."""
    if not isinstance(spec, dict) or not all(
        isinstance(spec.get(k), str) and re.fullmatch(r"[A-Za-z_]\w{0,62}", spec[k])
        for k in ("base", "increment", "output")
    ):
        return
    base, increment, output = (spec[k].casefold() for k in ("base", "increment", "output"))
    if len({base, increment, output}) < 3:
        return
    conditions = {}
    for kind in ("pass", "assign"):
        at = spec.get(kind)
        if not isinstance(at, dict):
            return
        options = [
            m
            for m in mechanisms
            if m["source"] == source
            and m["sha"] == sha
            and m["kind"] == kind
            and m["path"] == at.get("path")
            and m["line"] == at.get("line")
            and m["field"].casefold() == output
        ]
        if len(options) != 1:
            return
        hit = options[0]
        expr = base if kind == "pass" else base + r"\s*\+\s*" + increment
        if not re.fullmatch(expr, hit["target"].strip().casefold()):
            return
        conditions[kind] = hit
    # Money units are decimal strings. No value is taken from the complaint or its attachments.
    inputs = {
        "normal": {base: "81.20", increment: "0.00"},
        "boundary": {base: "81.20", increment: "0.01"},
    }
    predictions = {
        m["id"]: [
            str(_amount(v[base]) + (_amount(v[increment]) if k == "assign" else 0))
            for v in inputs.values()
        ]
        for k, m in conditions.items()
    }
    return {
        "source": source,
        "sha": sha,
        "input": inputs,
        "predictions": predictions,
        "code": [m["receipt"] for m in conditions.values()],
        "check": spec["check"],
    }


def _measure(plan, result):
    if not result or result.get("code") or result.get("version") != plan["sha"]:
        return
    intent = result.get("intent", {})
    action = intent.get("action", {})
    if (
        intent.get("source") != plan["source"]
        or action.get("check") != plan["check"]
        or action.get("input") != plan["input"]
        or intent.get("artifact") != plan["artifact"]
    ):
        return
    try:
        out = json.loads(result["out"], object_pairs_hook=_distinct)
        if set(out) != {"normal", "boundary"}:
            return
        outputs = []
        for name in ("normal", "boundary"):
            values = plan["input"][name]
            row = out[name]
            if row["before"] != values:
                return
            outputs.append(str(_amount(row["after"])))
        if outputs in plan["predictions"].values():
            return outputs
    except (KeyError, TypeError, ValueError, RecursionError):
        return


async def run(co, q, mechanisms):
    if not mechanisms or not co.active or not q.get("plsql_only") or q.get("code_gap"):
        return False
    progress = False
    for name, entry in list(co.catalog.items()):
        src = co.sources[name]
        spec = src.get("amount_probe")
        if (
            src["kind"] != "git"
            or not isinstance(spec, dict)
            or spec.get("check") not in entry.get("checks", [])
            or spec.get("check") not in src.get("checks", {})
            or not entry.get("version")
        ):
            continue
        plan = _plan(name, entry["version"], spec, mechanisms)
        if not plan:
            q["amount_gap"] = (
                "Для пробы нужны обе прочитанные строки с передачей суммы и прибавлением компонента."
            )
            continue
        key = digest(plan)
        saved = q.setdefault("amount_tests", {})
        if key in saved and saved[key].get("receipt"):
            continue
        plan["artifact"] = "replay:amount-" + key
        saved[key] = plan
        co.c.save(q)
        receipts = []
        progress |= await co.checks(
            q,
            {
                "checks": [
                    dict(
                        action="test",
                        source=name,
                        check=plan["check"],
                        input=plan["input"],
                        artifact=plan["artifact"],
                    )
                ]
            },
            receipts=receipts,
            exploratory=True,
        )
        if receipts:
            result = receipts[0]
            if "intent" not in result:
                row = next(r for r in co.c.rows(q["id"]) if r["id"] == result["id"])
                result = dict(result, intent=json.loads(row["intent"]))
            plan["receipt"] = result["id"]
            plan["observed"] = _measure(plan, result)
            if not plan["observed"]:
                q["amount_gap"] = (
                    "Результат пробы суммы не подтвердил контроль, входы, точность или версию."
                )
            co.c.save(q)
    return progress
