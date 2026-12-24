"""Read the actual MCP catalogue and dispatch only an advertised, permitted read."""

import asyncio
import json
import os
import re
import sys
import time
import urllib.error
from contextlib import AsyncExitStack
from pathlib import Path

from . import mcp_recovery
from .common import mcp_allowed, mcp_enabled, mcp_profile, profile_root, strings
from .database import SQL_FIELDS, SQL_TOOLS, check_query, database_tool
from .discovery import (
    READ_VERBS,
    WRITE_VERBS,
    pinned_file,
    repositories,
    scm_index,
    visible_tool,
    words,
)
from .mcp_wire import exchange
from .stand import CODEGRAPH


class _RecoveryDenied(ValueError):
    """A failed live permission check, safe to display without any server details."""


async def sdk_exchange(cfg, env, cwd, operation):
    from mcp import ClientSession

    async with AsyncExitStack() as stack:
        if cfg.get("command"):
            from mcp import StdioServerParameters
            from mcp.client.stdio import stdio_client

            transport = stdio_client(
                StdioServerParameters(
                    command=cfg["command"], args=cfg.get("args", []), cwd=cwd, env=env
                )
            )
        elif legacy_sse(cfg):
            from mcp.client.sse import sse_client

            transport = sse_client(cfg["url"], headers=cfg.get("headers", {}))
        else:
            from mcp.client.streamable_http import streamablehttp_client

            transport = streamablehttp_client(
                cfg.get("httpUrl") or cfg["url"], headers=cfg.get("headers", {})
            )
        reader, writer, *_ = await stack.enter_async_context(transport)
        session = await stack.enter_async_context(ClientSession(reader, writer))
        await session.initialize()
        tools = []
        seen = set()
        cursor = None
        while True:
            page = await session.list_tools(cursor=cursor)
            tools.extend(
                t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in page.tools
            )
            cursor = page.nextCursor
            if not cursor:
                break
            if cursor in seen:
                raise ValueError("MCP повторил курсор каталога")
            seen.add(cursor)
        req = operation(tools)
        if req is not None:
            result = await session.call_tool(req["name"], req["arguments"])
            return result.model_dump(mode="json", by_alias=True, exclude_none=True)


def legacy_sse(cfg):
    protocol = str(cfg.get("type") or cfg.get("transport") or "").lower().replace("_", "-")
    if (
        cfg.get("command")
        or cfg.get("httpUrl")
        or protocol in {"http", "streamable-http", "streamablehttp"}
    ):
        return False
    return bool(cfg.get("url"))


def _profile(source):
    file = Path(source["settings"]).resolve()
    server = source["server"]
    cfg = None
    for path in {file, *(Path(p) for p in source.get("mcp_profiles", []))}:
        servers, scopes = mcp_profile(path)
        if not mcp_allowed(server, scopes):
            raise ValueError("MCP отключён правилами mcp.allowed/excluded")
        if path == file:
            cfg = servers.get(server)
    if not mcp_enabled(cfg):
        raise ValueError("MCP отсутствует или выключен в профиле")
    cfg = dict(cfg)
    for key in ("includeTools", "excludeTools"):
        if key in cfg and not strings(cfg[key]):
            raise ValueError("Неверные ограничения " + key)
    return cfg


def _connection(source, cfg=None):
    if cfg is None:
        cfg = _profile(source)
    file = Path(source["settings"]).resolve()
    harness = Path(source.get("harness") or profile_root(file)).expanduser().resolve()
    env = dict(os.environ)
    variables = cfg.get("env") or {}
    if not isinstance(variables, dict):
        raise ValueError("Укажите env в виде объекта MCP")
    pending = set(variables)

    def expand(value, stack=()):
        if not isinstance(value, str) or "\0" in value:
            raise ValueError("Ожидается строка в профиле MCP")

        def replace(match):
            key = match[1] or match[2]
            if key in ("workspaceFolder", "workspaceRoot"):
                return str(harness)
            if key in pending and key not in stack:
                env[key] = expand(variables[key], (*stack, key))
                pending.remove(key)
            if key not in env:
                raise ValueError("Не задана переменная окружения MCP: " + key)
            return env[key]

        return re.sub(r"\$\{(?:env:)?([A-Za-z_]\w*)\}|\$([A-Za-z_]\w*)", replace, value)

    for name in variables:
        if name in pending:
            env[name] = expand(variables[name], (name,))
            pending.remove(name)
    for key in ("command", "url", "httpUrl"):
        if cfg.get(key):
            cfg[key] = expand(cfg[key])
    if not isinstance(cfg.get("args") or [], list) or not isinstance(
        cfg.get("headers") or {}, dict
    ):
        raise ValueError("Проверьте args и headers профиля MCP")
    cfg["args"] = [expand(value) for value in (cfg.get("args") or [])]
    cfg["headers"] = {key: expand(value) for key, value in (cfg.get("headers") or {}).items()}
    cwd = (harness / Path(expand(cfg.get("cwd") or ".")).expanduser()).resolve()
    if cfg.get("command"):
        if not cwd.is_dir():
            raise ValueError("Рабочий каталог MCP отсутствует")
        if "/" in cfg["command"]:
            cfg["command"] = str(cwd / Path(cfg["command"]).expanduser())
    return cfg, env, str(cwd)


def _transient(exc):
    group = getattr(exc, "exceptions", ())
    if group:
        return all(_transient(child) for child in group)
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(exc, urllib.error.HTTPError):
        status = exc.code
    if status is not None:
        return status in {408, 429, 502, 503, 504}
    if type(exc).__name__ == "McpError":
        error = getattr(exc, "error", None)
        return (
            getattr(error, "code", None) == -32000
            and str(getattr(error, "message", "")).casefold() == "connection closed"
        )
    if isinstance(exc, urllib.error.URLError):
        return _transient(exc.reason)
    return isinstance(exc, (TimeoutError, ConnectionError, EOFError)) or type(exc).__name__ in {
        "EndOfStream",
        "BrokenResourceError",
        "ReadTimeout",
        "ConnectTimeout",
        "ConnectError",
        "RemoteProtocolError",
    }


def _valid_schema(schema):
    if not isinstance(schema, dict) or not strings(schema.get("required", [])):
        return False
    props = schema.get("properties", {})
    return isinstance(props, dict) and all(
        isinstance(value, dict)
        and (isinstance(value.get("type", "string"), str) or strings(value.get("type")))
        for value in props.values()
    )


def _safe_replay(name, item, db, args):
    """Treat loss of the reply as a potential successful invocation."""
    ann = item.get("annotations") or {}
    tokens = words(name)
    if (
        ann.get("readOnlyHint") is not True
        or ann.get("idempotentHint", True) is not True
        or ann.get("destructiveHint")
        or not tokens & READ_VERBS
        or tokens
        & (
            WRITE_VERBS
            | {"post", "put", "send", "publish", "save", "sql", "insert", "drop", "patch", "set"}
        )
        or db
        or name.lower() in SQL_TOOLS
    ):
        return False
    for key, value in args.items():
        field = item.get("inputSchema", {}).get("properties", {}).get(key, {})
        typ = field.get("type")
        types = {
            "string": (str,),
            "boolean": (bool,),
            "integer": (int,),
            "number": (float, int),
            "array": (list,),
            "object": (dict,),
            "null": (type(None),),
        }
        if typ is not None and (not isinstance(typ, str) or type(value) not in types.get(typ, ())):
            return False

    def sql(value):
        if isinstance(value, dict):
            return any(key.lower() in SQL_FIELDS - {"query"} or sql(v) for key, v in value.items())
        if isinstance(value, list):
            return any(sql(v) for v in value)
        return isinstance(value, str) and re.search(
            r"(?i)\b(select|insert|delete|update|alter|drop|with|truncate)\s", value
        )

    return not sql(args)


def _request(job, cfg, env, cwd, operation, state):
    try:
        import mcp  # noqa: F401
    except ImportError:
        if legacy_sse(cfg):
            raise ValueError("Для legacy SSE нужен интерпретатор с MCP SDK 1.x")
        sdk = False
    else:
        sdk = True
    deadline = time.monotonic() + job["timeout"]
    for attempt in range(2):
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        try:
            if sdk:
                return asyncio.run(asyncio.wait_for(sdk_exchange(cfg, env, cwd, operation), left))
            return exchange(cfg, env, cwd, left, operation)
        except Exception as exc:
            if (
                attempt
                or job["action"]["action"] not in {"discover", "call"}
                or (job["action"]["action"] == "call" and not job["source"].get("auto_reads", True))
                or (state["sent"] and not state["safe"])
                or not _transient(exc)
            ):
                raise
            if deadline - time.monotonic() <= 0.1:
                raise
            time.sleep(0.1)
            # Do not silently reconnect to a different endpoint or with stale permissions.
            if _connection(job["source"]) != (cfg, env, cwd):
                raise ValueError("Профиль MCP изменился перед повторным подключением") from None


def run(job):
    source, action = job["source"], job["action"]
    profile = _profile(source)
    cached = source.get("_catalog_tool")
    if (
        action["action"] == "describe"
        and isinstance(cached, dict)
        and _valid_schema(cached.get("schema"))
    ):
        name = action["tool"]
        if name in profile.get("excludeTools", []) or (
            "includeTools" in profile and name not in profile["includeTools"]
        ):
            raise ValueError("Инструмент исключён из профиля MCP")
        return {"text": json.dumps(cached, ensure_ascii=False), "repositories": {}}
    cfg, env, cwd = _connection(source, profile)
    available = {}
    state = {"sent": False}

    def operation(tools):
        available.clear()
        selected = None
        for item in tools:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("name"), str)
                or not item["name"]
            ):
                continue
            name = item["name"]
            schema = item.get("inputSchema", {})
            annotations = item.get("annotations")
            if not _valid_schema(schema) or (
                annotations is not None
                and (
                    not isinstance(annotations, dict)
                    or any(
                        key in annotations and type(annotations[key]) is not bool
                        for key in ("readOnlyHint", "destructiveHint", "idempotentHint")
                    )
                )
            ):
                continue
            # Explicit legacy bindings already grant access to specific tools without annotations.
            explicit = name in {source.get("tool"), source.get("read_tool")}
            db = database_tool(source["server"], name, schema)
            explicit_sql = (
                db
                and name.lower() in SQL_TOOLS
                and any(k.lower() in SQL_FIELDS for k in schema.get("required", []))
            )
            if not visible_tool(item, cfg):
                ann = item.get("annotations") or {}
                if (
                    not (explicit or explicit_sql)
                    or ann.get("destructiveHint")
                    or ann.get("readOnlyHint") is False
                    or name in cfg.get("excludeTools", [])
                    or ("includeTools" in cfg and name not in cfg["includeTools"])
                ):
                    continue
            if name == action.get("tool"):
                selected = item
            available[name] = {
                "description": str(item.get("description") or "")[:360],
                "schema": schema,
                "outputSchema": item.get("outputSchema")
                if isinstance(item.get("outputSchema"), dict)
                else {},
                "database": db,
            }
            if name in CODEGRAPH or name in mcp_recovery.TOOLS:
                available[name]["annotations"] = {
                    key: value
                    for key, value in (annotations or {}).items()
                    if key in {"readOnlyHint", "destructiveHint", "idempotentHint"}
                }
        if action["action"] == "discover":
            return None
        name = action["tool"]
        if name not in available:
            raise ValueError("Инструмент отсутствует в доступном каталоге: " + name)
        if action["action"] in {"probe", "describe"}:
            return None
        args = action["arguments"]
        required = available[name]["schema"].get("required", [])
        if not isinstance(args, dict) or any(k not in args for k in required):
            raise ValueError("Аргументы расходятся со схемой " + name)
        if source.get("_recovery_read") and not mcp_recovery.approved(
            source, name, available[name]
        ):
            raise _RecoveryDenied("В актуальном каталоге нет подтверждения безопасного чтения MCP")
        if name in mcp_recovery.NORMALIZE:
            # Direct reads from legacy profiles may bypass Coordinator.normalize.
            normalized = mcp_recovery.prepare("", action, {"": {"tools": available}})["arguments"]
            if source.get("_recovery_read") and normalized != args:
                raise _RecoveryDenied("При повторном чтении изменилась схема MCP")
            args = normalized
        if source.get("_production") or name in CODEGRAPH:
            from .stand import permitted

            live = dict(available[name], annotations=selected.get("annotations") or {})
            if not permitted(source, {"action": "call", "tool": name, "arguments": args}, live):
                raise ValueError("Инструмент или актуальная схема вне режима данных")
        check_query(source["server"], name, available[name]["schema"], args)
        safe = _safe_replay(name, selected, available[name]["database"], args)
        if state["sent"] and (not safe or state["schema"] != available[name]["schema"]):
            raise ValueError("Условия повторного чтения MCP изменились")
        state.update(sent=True, safe=safe, schema=available[name]["schema"])
        return {"name": name, "arguments": args}

    try:
        result = _request(job, cfg, env, cwd, operation, state)
    except Exception as exc:
        # The SDK wraps failures in nested AnyIO task groups. Only unwrap a
        # unique cause, never reinterpret concurrent auth and protocol failures.
        cause = exc
        while len(getattr(cause, "exceptions", ())) == 1:
            cause = cause.exceptions[0]
        if isinstance(cause, _RecoveryDenied):
            raise cause from None
        error = getattr(cause, "error", None)
        if (
            state["sent"]
            and getattr(error, "code", None) == -32602
            and (
                message := mcp_recovery.validation(
                    action.get("tool"), getattr(error, "message", None)
                )
            )
        ):
            raise ValueError("Ошибка инструмента MCP: " + message) from None
        raise
    if result is None:
        if action["action"] == "describe":
            return {
                "text": json.dumps(available[action["tool"]], ensure_ascii=False),
                "repositories": {},
            }
        return {"tools": available}
    if action.get("tool") in mcp_recovery.TOOLS:
        # Some proxies return a successful transport frame for a rejected call.
        # Never treat a validation message as business evidence.
        payload = result.get("structuredContent")
        blocks = result.get("content", [])
        if payload is not None:
            text = json.dumps(payload, ensure_ascii=False)
        elif len(blocks) == 1 and blocks[0].get("type") == "text":
            text = blocks[0].get("text", "")
        else:
            text = ""
        if message := mcp_recovery.validation(action["tool"], text):
            raise ValueError("Ошибка инструмента MCP: " + message)
    if result.get("isError"):
        details = " ".join(
            str(b.get("text", ""))[:300]
            for b in result.get("content", [])
            if b.get("type") == "text"
        )
        raise ValueError("Ошибка инструмента MCP: " + details[:400])
    blocks = [b["text"] for b in result.get("content", []) if b.get("type") == "text"]
    structured = result.get("structuredContent")
    objects = [] if structured is None else [structured]
    for b in blocks:
        try:
            objects.append(json.loads(b))
        except ValueError:
            pass
    if action.get("report"):
        from .brief import documents

        return {"text": json.dumps(documents(objects), ensure_ascii=False), "repositories": {}}
    if action["tool"] in CODEGRAPH:
        # Unpinned index responses are navigation hints only. Never interpret
        # their payload as an SCM authority, attested SHA or deployed code.
        text = "\n".join(blocks) or json.dumps(structured, ensure_ascii=False)
        return {"text": text[:36000], "repositories": {}}
    candidates = {}
    for obj in objects:
        candidates.update(repositories(obj, source["server"], action["tool"]))
    text = "\n".join(blocks) or json.dumps(structured, ensure_ascii=False)
    # A service dossier can exceed the text limit. Extract typed edges before truncation.
    from .kb_route import references
    from .routing import graph_hits
    from .scm_read import hits

    # Rank locally before a large service dossier is clipped. Do not send the
    # extra complaint context as part of the server request.
    query = source.get("_graph_query") or str(action.get("arguments", {}))
    return {
        "text": text[:36000],
        "repositories": candidates,
        "scm_index": scm_index(objects, source["server"], action["tool"]),
        "scm_files": hits(objects, action["tool"]),
        "kb_refs": references(action["tool"], objects),
        "graph_hits": graph_hits(objects, action["tool"], query=query, server=source["server"]),
        "code_ref": pinned_file(
            source["server"], action["tool"], action["arguments"], objects, text
        ),
    }


def main():
    try:
        print(json.dumps(run(json.load(sys.stdin)), ensure_ascii=False))
    except Exception as exc:
        if isinstance(exc, ValueError) and str(exc).startswith("Ошибка инструмента MCP: "):
            # FastMCP and its SDK share stderr with the worker. Their logs can fill
            # the error buffer before the actual tool diagnostic reaches the parent.
            print(json.dumps({"tool_error": str(exc)[:800]}, ensure_ascii=False))
            return
        sys.exit(
            str(exc)
            if isinstance(exc, ValueError)
            else type(exc).__name__ + ": запрос MCP не завершён"
        )
