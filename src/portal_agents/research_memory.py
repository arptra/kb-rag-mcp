"""Remember which published sources yielded evidence during completed investigations."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any

from langchain.agents.middleware import AgentMiddleware, ToolCallRequest, wrap_tool_call
from langchain_core.messages import ToolMessage
from langgraph.store.sqlite import AsyncSqliteStore
from langgraph.types import Command

_LOG = logging.getLogger(__name__)
_RECENT_LIMIT = 256
_HINT_LIMIT = 8
_WORDS = re.compile(r"[^\W_]{2,}", re.UNICODE)
_OBSERVED_TOOLS = {"read_document", "search_index", "call_environment_tool"}

CAPABILITY_INSTRUCTIONS = (
    "Use portal_context to describe this agent's actual capabilities, even if an earlier "
    "reply described different capabilities. "
    "When private_chat_history is true, the portal saves the conversation in this chat. "
    "When shared_research_memory is true, the portal remembers which reads yielded data "
    "or came back empty and reuses that experience on similar questions. "
    "Related routes are historical hints, not factual answers. Prefer a relevant route "
    "that yielded data, verify current evidence, and try other sources if needed. "
    "An old empty result is a reason to try other sources first, not to rule out an index. "
    "Published tools describe what the full agent can do. Only choose from the tools "
    "advertised for the current model request. "
    "Report the results of executed actions only."
)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _terms(question: str) -> set[str]:
    # Keep searchable fingerprints of the words, without copying private chat text.
    return {_digest(word)[:24] for word in _WORDS.findall(question[:4000].casefold())[:48]}


def _topic(terms: Sequence[str]) -> str:
    return _digest(" ".join(terms))


class ResearchMemory:
    def __init__(self, store: AsyncSqliteStore) -> None:
        self.store = store

    @staticmethod
    def _namespace(scope: str) -> tuple[str, str]:
        return "portal-research-v1", _digest(scope)

    async def recall(self, scope: str, question: str) -> list[dict[str, str]]:
        terms = _terms(question)
        if len(terms) < 2:
            return []
        namespace = self._namespace(scope)
        rows = await self.store.asearch((*namespace, _topic(sorted(terms))), limit=_HINT_LIMIT)
        if not rows:
            rows = await self.store.asearch(namespace, limit=_RECENT_LIMIT)
        matches = []
        for row in rows:
            previous = set(row.value["terms"])
            overlap = len(previous & terms)
            score = 2 * overlap / (len(previous) + len(terms))
            if overlap >= 2 and score >= 0.7:
                matches.append((score, row.value["routes"]))
        matches.sort(key=lambda item: item[0], reverse=True)
        routes: list[dict[str, str]] = []
        for _, observed in matches:
            for route in observed:
                if route not in routes:
                    routes.append(route)
        verified = {route.get("index_id") for route in routes if route["result"] == "data"}
        routes = [route for route in routes if
                  route["result"] == "data" or route.get("index_id") not in verified]
        routes.sort(key=lambda route: route["result"] != "data")
        return routes[:_HINT_LIMIT]

    async def remember(
        self, scope: str, question: str, observations: Sequence[dict[str, str]],
    ) -> bool:
        terms = sorted(_terms(question))
        if len(terms) < 2 or not observations:
            return False
        routes = sorted(observations, key=lambda route: route["result"] != "data")[:_HINT_LIMIT]
        value = {"terms": terms, "routes": routes}
        # Repeated identical outcomes refresh the same entry. Different routes coexist.
        key = _digest(json.dumps(value, sort_keys=True))
        await self.store.aput((*self._namespace(scope), _topic(terms)), key, value)
        return True


@asynccontextmanager
async def research_memory(path: Path) -> AsyncIterator[ResearchMemory | None]:
    async with AsyncExitStack() as stack:
        memory = None
        try:
            path.touch(mode=0o600, exist_ok=True)
            store = await stack.enter_async_context(AsyncSqliteStore.from_conn_string(
                str(path), ttl={"default_ttl": 30 * 24 * 60, "refresh_on_read": False,
                                "omit_expired": True, "sweep_interval_minutes": 60},
            ))
            await store.setup()
            await store.start_ttl_sweeper()
            stack.push_async_callback(store.stop_ttl_sweeper)
            memory = ResearchMemory(store)
        except (OSError, sqlite3.Error):
            _LOG.warning("Shared agent research memory could not be opened")
        yield memory


def _route(name: str, args: dict[str, Any], reply: ToolMessage) -> dict[str, str] | None:
    try:
        value = json.loads(reply.text)
    except (ValueError, RecursionError):
        return None
    if not value or (isinstance(value, dict) and "error" in value):
        return None
    if name == "call_environment_tool":
        return {"tool": name, "server_id": args["server_id"], "tool_name": args["tool_name"],
                "result": "data"}
    if isinstance(value, dict) and isinstance(index_id := value.get("index_id"), str):
        content = value.get("content")
        if name == "read_document" and isinstance(content, str) and content.strip():
            return {"tool": "search_index", "index_id": index_id, "result": "data"}
        if name == "search_index" and value.get("results") == []:
            return {"tool": name, "index_id": index_id, "result": "empty"}
    return None


def observe_research(observed: list[dict[str, str]]) -> AgentMiddleware[Any, Any, Any]:
    @wrap_tool_call
    async def record(
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        reply = await handler(request)
        name = request.tool_call["name"]
        if (name in _OBSERVED_TOOLS and isinstance(reply, ToolMessage)
                and reply.status == "success"):
            route = _route(name, request.tool_call["args"], reply)
            if route is not None and route not in observed:
                observed.append(route)
        return reply

    return record
