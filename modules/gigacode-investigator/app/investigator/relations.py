"""Look for checkable relations inside an operation. None of these signals proves causation."""

import decimal
import re
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from itertools import combinations

from .resolver import _identifier


def _number(value):
    if type(value) not in (str, int, float) or not re.fullmatch(
        r"[+-]?\d{1,20}(?:\.\d{1,12})?", str(value)
    ):
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _earlier(a, b):
    return bool(a and b and a[0] == b[0] and a[1] < b[1])


def rounding_witness(row):
    """Compare two arithmetic orders only if the stored aggregate can be reproduced."""
    scale = row.get("scale")
    count = row.get("daycount", row.get("quantity"))
    mode = str(row.get("roundingmode", "")).upper().removeprefix("ROUND_")
    if (
        type(scale) is not int
        or not 0 <= scale <= 12
        or type(count) is not int
        or not 1 < count <= 1_000_000
    ):
        return None
    if mode not in {"HALF_UP", "HALF_DOWN", "HALF_EVEN", "UP", "DOWN", "CEILING", "FLOOR"}:
        return None
    raw = _number(row.get("rawdaily", row.get("unitamount")))
    total = _number(row.get("aggregatebeforeround"))
    booked = _number(row.get("bookedamount"))
    if raw is None or total is None or booked is None:
        return None
    with decimal.localcontext() as ctx:
        ctx.prec = 52
        ctx.rounding = getattr(decimal, "ROUND_" + mode)
        step = Decimal(1).scaleb(-scale)
        per_unit = raw.quantize(step) * count
        at_end = total.quantize(step)
        if raw * count != total or per_unit == at_end or booked not in {per_unit, at_end}:
            return None
        return dict(
            per_unit=str(per_unit),
            at_end=str(at_end),
            booked=str(booked),
            difference=str(per_unit - at_end),
            scale=scale,
            mode=mode,
            ref=row["ref"],
        )


def _direct(row, signals):
    ref = row["ref"]
    for expected, aliases in (
        ("expectedhandler", ("handler", "actualhandler")),
        ("expectedroute", ("route", "actualroute")),
    ):
        target = _identifier(row.get(expected))
        actual = {_identifier(row.get(name)) for name in aliases} - {None}
        if target and len(actual) == 1 and target not in actual:
            signals["misrouted"].add(ref)
    if rounding_witness(row):
        signals["roundingdiff"].add(ref)
    for field in ("errorcode", "resultcode", "reasoncode", "exception", "errorclass", "reason"):
        code = re.sub(r"[^a-z0-9]", "", str(row.get(field, "")).lower())
        if code in {
            "etimedout",
            "timeout",
            "timedout",
            "deadlineexceeded",
            "gatewaytimeout",
            "readtimeout",
            "requesttimeout",
            "sockettimeoutexception",
        }:
            signals["timeout"].add(ref)
        if code in {"void", "voided", "reversal", "reversed", "refund", "refunded", "compensated"}:
            signals["reversed"].add(ref)
    start, end = (_number(row.get(k)) for k in ("startms", "endms"))
    duration = _number(row.get("durationms"))
    if duration is None and start is not None and end is not None:
        duration = end - start
    budget = _number(row.get("timeoutms", row.get("waitms")))
    if budget is not None and budget > 0 and duration is not None and duration >= budget:
        signals["timeout"].add(ref)
    for received in ("acceptedat", "receivedat", "postedat", "createdat"):
        for business in ("businessday", "businessdate", "operatingdate"):
            try:
                instant = datetime.fromisoformat(str(row.get(received, "")))
                day = datetime.fromisoformat(str(row.get(business, "")))
            except ValueError:
                continue
            if instant.date() != day.date():
                signals["periodshift"].add(ref)
    exact, actual = (_number(row.get(k)) for k in ("calculated", "charged"))
    if exact is not None and actual is not None and 0 < abs(exact - actual) < Decimal("0.01"):
        signals["roundingdiff"].add(ref)


def _shared(a, b, fields):
    return any(
        _identifier(a.get(k)) is not None and _identifier(a.get(k)) == _identifier(b.get(k))
        for k in fields
    )


def _compare(a, b, signal, moment):
    """Two rows from the same operation and attempt, possibly from different services."""
    if _shared(a, b, ("loanid", "entityid", "aggregateid", "accountid", "documentid")):
        for field in ("revision", "version", "aggregateversion"):
            current, shown = (_number(row.get(field)) for row in (a, b))
            if current is None or shown is None or current <= shown:
                continue
            commit = moment(a.get("recordedat", a.get("committedat")))
            read = moment(b.get("servedat", b.get("readat")))
            if _earlier(commit, read):
                signal("stale")
    if _shared(a, b, ("reference", "referenceid", "requestid", "correlationid", "traceid")):
        if a.get("action") and a.get("product") and (b.get("destination") or b.get("handler")):
            # There is a dispatch boundary to inspect. This is not a mismatch assertion.
            signal("dispatch")
    for start, end in (
        ("orderedat", "bookedat"),
        ("createdat", "processedat"),
        ("receivedat", "appliedat"),
        ("requestedat", "executedat"),
    ):
        first, last = moment(a.get(start)), moment(a.get(end))
        if not _earlier(first, last):
            continue
        for key in ("activefrom", "validfrom", "effectivefrom", "validto"):
            bound = moment(b.get(key))
            if _earlier(first, bound) and (bound == last or _earlier(bound, last)):
                signal("crossing")


def collect(events, signals, moment):
    attempts = defaultdict(list)
    for row in events:
        _direct(row, signals)
        operation, attempt = (_identifier(row.get(k)) for k in ("operation", "attempt"))
        if operation is not None and attempt is not None:
            attempts[operation, attempt].append(row)
    for rows in attempts.values():
        projections = defaultdict(lambda: defaultdict(set))
        for row in rows:
            posting = _identifier(row.get("postingid"))
            if posting is None:
                continue
            for key in ("itemid", "projectionid", "feeditemid", "displayid"):
                item = _identifier(row.get(key))
                if item is not None:
                    projections[posting, row.get("service", row.get("source")), key][item].add(
                        row["ref"]
                    )
        for items in projections.values():
            if len(items) > 1:
                signals["single_post"].update(ref for refs in items.values() for ref in refs)
        # Keep the quadratic comparison bounded. Large streams still get all
        # row-local and indexed checks as well as the ordered state machine.
        if len(rows) > 64:
            continue
        for a, b in combinations(rows, 2):

            def mark(label, refs=(a["ref"], b["ref"])):
                signals[label].update(refs)

            _compare(a, b, mark, moment)
            _compare(b, a, mark, moment)
