"""One optional read of a configured CodeGraph index. Its revision is unverified."""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import PurePosixPath

from . import boundary, code_walk, routing, stand
from .common import clean

_TERM = re.compile(r"[A-Za-z][A-Za-z_]{1,75}(?:\.[A-Za-z][A-Za-z_]{0,75})*")
_PRIVATE = re.compile(
    r"(?i)secret|passwd|password|api_?key|bearer|credential|token|(?:id|uuid|rrn)$"
)


def _keys(co, q, query):
    """Rebuild a short symbol bag. Never forward the user's text or a project root."""
    if not isinstance(query, str):
        return []
    scope = getattr(co, "scope", None)
    if getattr(co, "production", False) and not scope:
        return []
    query = clean(query)
    named = set(code_walk.entries(q))
    blocked = {str(q.get(key, "")).casefold() for key in ("operation", "attempt", "id")}
    for _, marker, value in boundary._VALUE.findall(query):
        if marker:
            blocked.add(value.strip(".").casefold())
    words = []
    for token in query.split():
        token = token.strip(",;").removesuffix("()")
        if routing.code_path(token.partition(":")[0]):
            token = PurePosixPath(token.partition(":")[0]).stem
        if not _TERM.fullmatch(token) or len(token) > 120 or _PRIVATE.search(token):
            continue
        if any(part.casefold() in blocked for part in [token, *token.split(".")]):
            continue
        if scope and scope.contains(token):
            continue
        if (
            token in named
            or boundary._TOPIC.fullmatch(token)
            or boundary._SYMBOL.fullmatch(token)
            or re.fullmatch(r"[a-z]+[A-Z][A-Za-z]+", token)
            or re.fullmatch(r"(?:[A-Za-z_]+\.)*[A-Z][A-Za-z_]*\.[a-z][A-Za-z_]+", token)
        ):
            words.append(token)
    if not words:
        # The domain dictionary supplies fixed English terms even for Russian complaints.
        for pattern, values in routing._DOMAIN:
            if re.search(r"\b(?:" + pattern + ")", query, re.I):
                words.extend(
                    v
                    for v in values.split()
                    if v.casefold() not in blocked and not (scope and scope.contains(v))
                )
    return list(dict.fromkeys(words))


def _prior(case):
    """The journal spans all questions, including an earlier coordinator process."""
    attempted = {}
    for row in case.rows():
        if row["kind"] != "call":
            continue
        intent = json.loads(row["intent"])
        tool = intent["action"].get("tool")
        if tool not in stand.CODEGRAPH:
            continue
        key = (
            intent["source"],
            tool,
            json.dumps(intent["action"].get("arguments"), sort_keys=True),
        )
        receipt = case.receipt(row)
        attempted[key] = (
            _summary(intent["source"], tool, receipt)
            if receipt and receipt.get("code") == 0
            else {}
        )
    return attempted


def _summary(source, tool, receipt):
    return dict(source=source, tool=tool, receipt=receipt["id"], kind="navigation")


async def explore(co, q, query):
    """Prefer explore on the server's default indexed project. Do not launch an indexer."""
    if not any(
        t in stand.CODEGRAPH for entry in co.catalog.values() for t in entry.get("tools", {})
    ):
        return {}
    if not hasattr(co, "_codegraph_lock"):
        co._codegraph_lock = asyncio.Lock()
    async with co._codegraph_lock:
        attempted = _prior(co.c)
        words = _keys(co, q, query)
        if not words:
            return {}
        for tool in stand.CODEGRAPH:
            for source, entry in sorted(co.catalog.items()):
                if time.time() >= co.c.deadline:
                    return {}
                src = co.sources.get(source, {})
                spec = entry.get("tools", {}).get(tool)
                if (
                    not spec
                    or not src.get("server")
                    or src.get("auto_reads", True) is not True
                    or (src.get("tool") and tool not in (src["tool"], src.get("read_tool")))
                    or not stand.tool_allowed(src, tool, spec)
                ):
                    continue
                field = spec["schema"]["required"][0]
                value = words[0]
                if tool in {"codegraph_explore", "codegraph_context"}:
                    for word in words[1:]:
                        if len(value) + len(word) >= 240:
                            break
                        value += " " + word
                elif tool == "codegraph_callers":
                    value = value.rsplit(".", 1)[-1]
                job = dict(action="call", tool=tool, arguments={field: value})
                if not stand.permitted(src, job, spec) or not co.permitted(source, job):
                    continue
                key = (source, tool, json.dumps(job["arguments"], sort_keys=True))
                if key in attempted:
                    if attempted[key]:
                        return attempted[key]
                    continue
                receipts = []
                await co.checks(
                    q,
                    {
                        "checks": [
                            dict(
                                job,
                                source=source,
                                artifact="CodeGraph · ориентир для чтения исходников, ревизия не подтверждена",
                            )
                        ]
                    },
                    exploratory=True,
                    receipts=receipts,
                )
                for receipt in receipts:
                    if receipt and receipt.get("code") == 0 and receipt.get("id"):
                        return _summary(source, tool, receipt)
                # One dispatch per pass. No immediate retry or fallback flood.
                return {}
        return {}
