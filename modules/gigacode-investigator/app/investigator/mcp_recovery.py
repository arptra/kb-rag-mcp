"""Normalize known corporate-KB limits and journal one corrected read through Coordinator."""

from __future__ import annotations

import json
import re
import time

from . import stand

_DOCUMENTS = {"kb_get_document", "kb_get_chunk"}
_GRAPH = {"kb_system_graph", "kb_feature_context"}
TOOLS = _DOCUMENTS | _GRAPH
_SEARCH = {"kb_search", "kb_search_index", "kb_search_versions"}
NORMALIZE = TOOLS | _SEARCH
PREFIX = "Уточнение параметров MCP · "
_LIMIT = re.compile(r"max_tokens must be between 1 and ([1-9]\d{0,3})", re.I)
_UNKNOWN = re.compile(r"Unknown service: ([\w.-]{1,160})", re.I)


def validation(tool, text):
    """Recognize a complete server error only. A document mentioning an error is data."""
    if tool not in TOOLS or not isinstance(text, str) or not 0 < len(text) <= 800:
        return ""
    text = text.strip()
    if text.startswith(("{", '"')):
        try:
            parsed = json.loads(text)
        except (ValueError, RecursionError):
            return ""
        if isinstance(parsed, dict) and set(parsed) <= {"error", "message", "detail", "isError"}:
            parsed = parsed.get("error") or parsed.get("message") or parsed.get("detail")
            if isinstance(parsed, dict):
                parsed = parsed.get("message")
        if not isinstance(parsed, str):
            return ""
        text = parsed.strip()
    text = text.removeprefix("Ошибка инструмента MCP: ").strip()
    text = text.removeprefix(f"Error calling tool '{tool}': ").strip()
    text = text.removeprefix("ValueError: ").removeprefix("KeyError: ").strip("'\"")
    pattern = _LIMIT if tool in _DOCUMENTS else _UNKNOWN
    return text if pattern.fullmatch(text) else ""


def _limits(field, low, high):
    """Known fallback bounds apply when FastMCP does not advertise application limits."""
    if not isinstance(field, dict):
        return low, high
    variants = [field]
    if isinstance(field.get("anyOf"), list):
        variants.extend(
            f for f in field["anyOf"] if isinstance(f, dict) and f.get("type") == "integer"
        )
    for item in variants:
        if type(item.get("minimum")) is int:
            low = max(low, item["minimum"])
        if type(item.get("maximum")) is int:
            high = min(high, item["maximum"])
    if low > high:
        raise ValueError("Несовместимые границы числового параметра MCP")
    return low, high


def _clamp(args, key, low, high):
    value = args[key]
    if isinstance(value, str) and re.fullmatch(r"-?\d{1,10}", value.strip()):
        value = int(value)
    if type(value) is not int:
        raise ValueError(f"{key} должен быть целым числом")
    args[key] = max(low, min(value, high))


def acl_blocked(tool, args, prior):
    """An ACL failure does not warrant changing provider or index to retry that target."""
    for event in prior:
        old = event.get("action", {})
        if old.get("tool") != tool or old.get("action") != "call":
            continue
        error = event.get("error") or (event.get("out") if event.get("code") else "")
        if not error or not re.search(
            r"\b(401|403|forbidden|denied|unauthorized)\b", str(error), re.I
        ):
            continue
        original = old.get("arguments", {})
        keys = (
            ("document_id", "page_id", "chunk_id") if tool in _DOCUMENTS else ("feature", "query")
        )
        if any(args.get(k) and original.get(k) == args[k] for k in keys):
            return True
    return False


def prepare(source, job, catalog, prior=()):
    """Canonicalize before hashing, checking the stand, and dispatching the exact action."""
    tool = job.get("tool")
    if job.get("action") != "call" or tool not in NORMALIZE:
        return job
    spec = catalog.get(source, {}).get("tools", {}).get(tool)
    if not spec or spec.get("database"):
        return job
    schema = spec.get("schema", {})
    props = schema.get("properties", {})
    args = dict(job["arguments"])
    prior = tuple(prior)
    if acl_blocked(tool, args, prior):
        raise ValueError("Доступ к этому запросу MCP запрещён, автоматический повтор исключён")
    if tool in _SEARCH:
        if "top_k" in args and "top_k" in props:
            _clamp(args, "top_k", *_limits(props["top_k"], 1, 20))
    elif tool in _DOCUMENTS:
        # An omitted max_tokens selects this index's own configured server default.
        if "max_tokens" in args:
            if (
                "max_tokens" not in props or args["max_tokens"] is None
            ) and "max_tokens" not in schema.get("required", []):
                args.pop("max_tokens")
            else:
                low, high = _limits(props.get("max_tokens"), 1, 800)
                for event in prior:
                    old = event.get("action", {})
                    if (
                        event.get("source") != source
                        or old.get("tool") != tool
                        or old.get("arguments", {}).get("index_id", "default")
                        != args.get("index_id", "default")
                    ):
                        continue
                    message = validation(tool, event.get("error") or event.get("out"))
                    if match := _LIMIT.fullmatch(message):
                        high = min(high, int(match[1]))
                if high < low:
                    raise ValueError("Лимит документа вне границ схемы MCP")
                _clamp(args, "max_tokens", low, high)
    else:
        for key, low, high in (("max_hops", 0, 4), ("top_k_per_service", 1, 5)):
            if key in args and key in props:
                _clamp(args, key, *_limits(props[key], low, high))
        start = args.get("start_service")
        if isinstance(start, str):
            for event in prior:
                old = event.get("action", {})
                if event.get("source") != source or old.get("tool") != tool:
                    continue
                message = validation(tool, event.get("error") or event.get("out"))
                unknown = _UNKNOWN.fullmatch(message)
                if unknown and unknown[1].casefold() == start.strip().casefold():
                    raise ValueError(
                        "Граф не распознал этот start_service. Выберите id из candidate_services."
                    )
    return dict(job, arguments=args)


def approved(source, tool, spec):
    if tool not in TOOLS or not isinstance(spec, dict):
        return False
    ann = spec.get("annotations")
    return (
        source.get("auto_reads", True) is True
        and isinstance(ann, dict)
        and ann.get("readOnlyHint") is True
        and ann.get("idempotentHint", True) is True
        and not ann.get("destructiveHint")
        and not spec.get("database")
        and stand.tool_allowed(source, tool, spec)
    )


async def recover(co, q, results, receipts=None):
    """No new authority: keep the provider and feature/document and re-enter normal checks."""
    fixes = []
    for r in results:
        intent = r.get("intent") or {}
        action = intent.get("action", {})
        name, tool = intent.get("source"), action.get("tool")
        if (
            not r.get("code")
            or action.get("action") != "call"
            or tool not in TOOLS
            or (intent.get("artifact") or "").startswith(PREFIX)
        ):
            continue
        message = validation(tool, r.get("error"))
        if not message:
            continue
        source = co.sources.get(name, {})
        spec = co.catalog.get(name, {}).get("tools", {}).get(tool) or {}
        if not approved(source, tool, spec):
            continue
        args = dict(action.get("arguments", {}))
        if match := _LIMIT.fullmatch(message):
            limit = int(match[1])
            if type(args.get("max_tokens")) is not int or args["max_tokens"] <= limit:
                continue
            reason = f"max_tokens: {args['max_tokens']} → {limit} (предел сервера)"
            args["max_tokens"] = limit
        elif tool == "kb_system_graph" and (match := _UNKNOWN.fullmatch(message)):
            if (
                not isinstance(args.get("start_service"), str)
                or args["start_service"].strip().casefold() != match[1].casefold()
                or not isinstance(args.get("feature"), str)
                or not args["feature"].strip()
            ):
                continue
            # The documented root-discovery path returns matches or candidate_services.
            # Never guess a spelling, select an ambiguous service or read a different index.
            reason = (
                f"start_service: {args.pop('start_service')} → без идентификатора, поиск по функции"
            )
        else:
            continue
        job = dict(action="call", tool=tool, arguments=args)
        if (
            not stand.permitted(source, job, spec)
            or not co.permitted(name, job)
            or time.time() >= co.c.deadline
        ):
            continue
        fixes.append(dict(job, source=name, artifact=f"{PREFIX}{r['id']} · {reason}"))
    if not fixes:
        return False
    return await co.checks(
        q, {"checks": fixes}, batch=len(fixes), receipts=receipts, exploratory=True
    )
