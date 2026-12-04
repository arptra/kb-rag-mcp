# ruff: noqa: RUF001 -- Russian chat text.
import json
import sqlite3
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from test_a2a import indexed
from test_portal_agents_engine import Model, call

from corporate_kb.catalog import RagCatalog
from corporate_kb.mcp.tools import KnowledgeTools
from corporate_kb.usage import UsageTracker
from portal_agents import http


async def test_research_memory_reuses_live_routes_after_restart_without_sharing_chats(
    settings_factory, monkeypatch,
):
    service, settings = indexed(
        settings_factory, agents_enabled=True, agents_model_base_url="https://model.test/v1",
    )
    usage = UsageTracker()
    catalog = RagCatalog(settings, service, KnowledgeTools(service, usage=usage), usage)
    empty = catalog.create_index(name="Empty archive").id
    directory = catalog.index_directory
    monkeypatch.setattr(catalog, "index_directory",
                        lambda: sorted(directory(), key=lambda row: row["id"] != empty))
    question = "Где указан суточный лимит платежей? private-conversation"
    followup = "Что я спрашивал в этом чате?"
    recap = "Вы спрашивали о суточном лимите."
    repeat = "Где указан суточный лимит платежей?"

    def decide(messages, names):
        latest = messages[-1]
        if names:
            if isinstance(latest, HumanMessage):
                assert latest.text == question
                assert any('"shared_research_memory": true' in m.text for m in messages[:-1])
                return call("search_index", query="daily limit", index_id=empty)
            assert isinstance(latest, ToolMessage)
            row = json.loads(latest.text)
            if latest.name == "search_index":
                if row["index_id"] == empty:
                    assert row["results"] == []
                    return call("search_index", query="daily limit", index_id="default")
                return call("read_document", document_id=row["results"][0]["document_id"],
                            index_id="default")
            return AIMessage(content="Test source says 500.")

        frame = json.loads(latest.text)
        context = frame["portal_context"]
        assert context["private_chat_history"] and context["shared_research_memory"]
        assert "search_index" in context["published_tools"]
        assert "task" in context["deep_agents_tools"]
        if frame["question"] == followup:
            assert context["has_previous_turns"]
            assert question in {turn["text"] for turn in frame["recent_conversation"]}
            return AIMessage(content=json.dumps({"chat_answer": recap}))
        assert frame["question"] == repeat and "recent_conversation" not in frame
        assert context["related_routes"] == [
            {"tool": "search_index", "index_id": "default", "result": "data"},
            {"tool": "search_index", "index_id": empty, "result": "empty"},
        ]
        if not frame["observations"]:
            decision = {"tool": "list_indexes", "args": {}}
        else:
            observation = frame["observations"][-1]
            row = json.loads(observation["result"])
            if observation["tool"] == "list_indexes":
                assert [entry["id"] for entry in row] == ["default", empty]
                decision = {"tool": "search_index", "args": {
                    "query": "daily limit", "index_id": row[0]["id"],
                }}
            elif observation["tool"] == "search_index":
                decision = {"tool": "read_document", "args": {
                    "index_id": "default", "document_id": row["results"][0]["document_id"],
                }}
            else:
                assert observation["tool"] == "read_document" and "500" in row["content"]
                decision = {"answer": "По актуальному документу лимит 500."}
        return AIMessage(content=json.dumps(decision, ensure_ascii=False))

    compact = False

    @asynccontextmanager
    async def model(*args, **kwargs):
        yield Model(respond=decide, metadata={"portal_chat_reads_first": compact})

    async def identity(request):
        return request.headers.get("test-user")

    async def denied(request):
        return False

    @asynccontextmanager
    async def browser():
        app = http.create_app(settings, catalog, identity=identity, manager_authorized=denied)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="https://portal.test")
            as client,
        ):
            yield client

    async def send(client, user, chat, text):
        response = await client.post("/api/chat", headers={"test-user": user},
                                     json={"chat": chat, "question": text})
        response.raise_for_status()
        return [json.loads(line) for line in response.text.splitlines()]

    monkeypatch.setattr(http, "create_model", model)
    chat_id = str(uuid4())
    async with browser() as client:
        events = await send(client, "alice", chat_id, question)
        assert events[-1]["event"] == "answer"
        assert any(e["event"] == "memory" for e in events)

    memory_db = settings.agents_state_dir / "research-memory.sqlite3"
    with sqlite3.connect(memory_db) as db:
        (saved,), = db.execute("SELECT value FROM store").fetchall()
    saved = saved.decode("utf-8")
    assert "private-conversation" not in saved and "Test source says 500." not in saved
    assert "limits.md" not in saved and "alice" not in saved

    compact = True
    async with browser() as client:
        assert (await send(client, "alice", chat_id, followup))[-1]["text"] == recap
        events = await send(client, "bob", chat_id, repeat)
        assert events[-1]["event"] == "answer"
        assert events[-1]["text"] == "По актуальному документу лимит 500."
        assert events[1]["event"] == "memory"
        assert [e["text"] for e in events if e["event"] == "tool_start"] == [
            "list_indexes", "search_index", "read_document",
        ]
        saved = (await client.get("/api/chats/" + chat_id, headers={"test-user": "bob"})).json()
        assert [m["text"] for m in saved["messages"]] == [repeat, events[-1]["text"]]


@pytest.mark.parametrize("compact", [False, True])
async def test_agent_has_an_authorized_source_for_its_memory_status(
    settings_factory, monkeypatch, compact,
):
    from test_portal_agents_connections import READER, browser

    portal = indexed(
        settings_factory, agents_enabled=True, agents_model_base_url="https://model.test/v1",
        mcp_http_bearer_token=READER["Authorization"].removeprefix("Bearer "),
    )

    def decide(messages, names):
        if not compact:
            assert any('"private_chat_history": true' in m.text for m in messages[:-1])
            if isinstance(messages[-1], HumanMessage):
                return call("list_connections", kind="agent")
            status = json.loads(messages[-1].text)
        else:
            frame = json.loads(messages[-1].text)
            assert frame["portal_context"]["shared_research_memory"]
            if not frame["observations"]:
                return AIMessage(content='{"tool":"list_connections","args":{"kind":"agent"}}')
            status = json.loads(frame["observations"][-1]["result"])
        assert status["private_chat_history"] and status["shared_research_memory"]
        assert not status["has_previous_turns"]
        answer = "У чата есть история и общая память поиска."
        return AIMessage(content=json.dumps({"answer": answer}) if compact else answer)

    @asynccontextmanager
    async def model(*args, **kwargs):
        yield Model(respond=decide, metadata={"portal_chat_reads_first": compact})

    monkeypatch.setattr(http, "create_model", model)
    async with browser(portal) as client:
        response = await client.post("/agents/api/chat", headers=READER, json={
            "chat": str(uuid4()), "question": "У тебя есть память и как она работает?",
        })
    response.raise_for_status()
    assert json.loads(response.text.splitlines()[-1])["text"] == (
        "У чата есть история и общая память поиска."
    )
