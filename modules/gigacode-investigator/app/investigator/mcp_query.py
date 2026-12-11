"""One fixed read tool, using the MCP SDK already installed in the selected interpreter."""

import asyncio
import json
import os
import sys
from contextlib import AsyncExitStack
from pathlib import Path


async def query(job):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.client.streamable_http import streamablehttp_client

    s = job["source"]
    cfg = json.loads(Path(s["settings"]).read_text())["mcpServers"][s["server"]]
    if cfg.get("disabled"):
        raise ValueError("MCP-сервер выключен в настройках")
    async with AsyncExitStack() as stack:
        if cfg.get("command"):
            environ = os.environ.copy()
            environ.update({k: os.path.expandvars(v) for k, v in cfg.get("env", {}).items()})
            transport = stdio_client(
                StdioServerParameters(
                    command=cfg["command"],
                    args=cfg.get("args", []),
                    cwd=cfg.get("cwd"),
                    env=environ,
                )
            )
        else:
            url = cfg.get("httpUrl") or cfg["url"]
            headers = {k: os.path.expandvars(v) for k, v in cfg.get("headers", {}).items()}
            transport = streamablehttp_client(url, headers=headers)
        reader, writer, *_ = await stack.enter_async_context(transport)
        session = await stack.enter_async_context(ClientSession(reader, writer))
        await session.initialize()
        listing = await session.list_tools()
        available = {t.name for t in listing.tools}
        while s["tool"] not in available and listing.nextCursor:
            listing = await session.list_tools(cursor=listing.nextCursor)
            available.update(t.name for t in listing.tools)
        if s["tool"] not in available:
            raise ValueError("Настроенный инструмент отсутствует в tools/list")
        if job["probe"]:
            return "tools/list: " + s["tool"]
        args = dict(s.get("arguments", {}))
        args[s.get("query_field", "query")] = job["query"]
        response = await session.call_tool(s["tool"], args)
        if response.isError:
            raise ValueError("MCP вернул isError")
        return "\n".join(b.text for b in response.content if b.type == "text") or json.dumps(
            response.structuredContent, ensure_ascii=False
        )


if __name__ == "__main__":
    try:
        print(asyncio.run(query(json.load(sys.stdin))))
    except ImportError:
        sys.exit("В выбранном Python отсутствует совместимый пакет mcp")
    except Exception as exc:
        # Remote exceptions can contain authentication headers.
        sys.exit(
            str(exc)
            if isinstance(exc, ValueError)
            else type(exc).__name__ + ": не удалось выполнить запрос MCP"
        )
