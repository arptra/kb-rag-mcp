"""Read the actual MCP catalogue and dispatch only an advertised, permitted read."""

import asyncio
import json
import os
import sys
from contextlib import AsyncExitStack
from pathlib import Path

from .database import SQL_FIELDS, SQL_TOOLS, check_query, database_tool
from .discovery import pinned_file, repositories, visible_tool
from .mcp_wire import exchange


async def sdk_exchange(cfg, env, cwd, operation):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.sse import sse_client
    from mcp.client.stdio import stdio_client
    from mcp.client.streamable_http import streamablehttp_client

    async with AsyncExitStack() as stack:
        if cfg.get("command"):
            transport = stdio_client(
                StdioServerParameters(
                    command=cfg["command"], args=cfg.get("args", []), cwd=cwd, env=env
                )
            )
        elif legacy_sse(cfg):
            transport = sse_client(cfg["url"], headers=cfg.get("headers", {}))
        else:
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
    if cfg.get("httpUrl") or cfg.get("type") in {"http", "streamable-http", "streamableHttp"}:
        return False
    return bool(cfg.get("url"))


def run(job):
    source, action = job["source"], job["action"]
    doc = json.loads(Path(source["settings"]).read_text())
    cfg = dict(doc["mcpServers"][source["server"]])
    if cfg.get("disabled"):
        raise ValueError("MCP выключен в профиле")
    env = dict(os.environ)
    env.update({k: os.path.expandvars(v) for k, v in cfg.get("env", {}).items()})
    cfg["headers"] = {k: os.path.expandvars(v) for k, v in cfg.get("headers", {}).items()}
    harness = Path(source.get("harness", Path(source["settings"]).parent))
    cwd = str(harness / os.path.expandvars(cfg.get("cwd") or "."))
    available = {}

    def operation(tools):
        for item in tools:
            name = item["name"]
            # Explicit legacy bindings already grant access to specific tools without annotations.
            explicit = name in {source.get("tool"), source.get("read_tool")}
            schema = item.get("inputSchema", {})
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
            available[name] = {
                "description": item.get("description", "")[:360],
                "schema": schema,
                "database": db,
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
        check_query(source["server"], name, available[name]["schema"], args)
        return {"name": name, "arguments": args}

    try:
        import mcp  # noqa: F401
    except ImportError:
        if legacy_sse(cfg):
            raise ValueError("Для legacy SSE нужен интерпретатор с MCP SDK 1.x")
        result = exchange(cfg, env, cwd, job["timeout"], operation)
    else:
        result = asyncio.run(sdk_exchange(cfg, env, cwd, operation))
    if result is None:
        if action["action"] == "describe":
            return {
                "text": json.dumps(available[action["tool"]], ensure_ascii=False),
                "repositories": {},
            }
        return {"tools": available}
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
    candidates = {}
    for obj in objects:
        candidates.update(repositories(obj, source["server"], action["tool"]))
    text = "\n".join(blocks) or json.dumps(structured, ensure_ascii=False)
    # A service dossier can exceed the text limit. Extract typed edges before truncation.
    from .routing import graph_hits

    return {
        "text": text[:36000],
        "repositories": candidates,
        "graph_hits": graph_hits(objects, action["tool"], query=str(action.get("arguments", {}))),
        "code_ref": pinned_file(source["server"], action["tool"], action["arguments"], objects),
    }


def main():
    try:
        print(json.dumps(run(json.load(sys.stdin)), ensure_ascii=False))
    except Exception as exc:
        sys.exit(
            str(exc)
            if isinstance(exc, ValueError)
            else type(exc).__name__ + ": запрос MCP не завершён"
        )
