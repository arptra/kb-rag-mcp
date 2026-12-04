"""Verify published connections through the portal and the agent's actual tool loop."""

# ruff: noqa: RUF001 -- Russian chat text.

import asyncio
import json
import stat
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastmcp import FastMCP
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from starlette.exceptions import HTTPException
from starlette.responses import PlainTextResponse
from test_a2a import indexed
from test_portal_agents_engine import Model, call

from corporate_kb.mcp.http_server import create_http_app
from corporate_kb.mcp.servers import McpServerDefinition, McpServerRegistry
from portal_agents import artifacts, connection_setup, connections, http

ADMIN = {"X-KB-Admin-Password": "separate-test-admin-password"}
READER = {"Authorization": "Bearer portal-test-reader-of-sufficient-length"}
ROOT = "/agents/api/connections"


@pytest.fixture
def portal(settings_factory):
    return indexed(
        settings_factory, agents_enabled=True, a2a_enabled=False,
        mcp_http_bearer_token=READER["Authorization"].removeprefix("Bearer "),
        admin_password=ADMIN["X-KB-Admin-Password"], agents_model_base_url="https://model.test/v1",
    )


@asynccontextmanager
async def browser(portal, factory=httpx.AsyncClient):
    app = create_http_app(*portal)
    async with (
        app.router.lifespan_context(app),
        factory(transport=httpx.ASGITransport(app=app), base_url="https://portal.test") as client,
    ):
        yield client


async def setup_turn(client, turns, text):
    turns.append({"text": text, "expected": turns[-1].get("next") if turns else None})
    payload = [{"text": turn["text"], "expected": turn["expected"]} for turn in turns]
    response = await client.post(ROOT + "/setup", headers=ADMIN, json={"turns": payload})
    response.raise_for_status()
    result = response.json()
    turns[-1]["next"] = result["expected"]
    return result


async def test_chat_setup_verifies_ssh_and_keeps_keys_out_of_the_model(
    portal, monkeypatch, caplog,
):
    key = Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    ).decode()
    host = Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH,
    ).decode()
    probe = AsyncMock()
    monkeypatch.setattr(connection_setup, "probe_git", probe)

    def unexpected_model(*args, **kwargs):
        pytest.fail("Credentials must not enter the model path")

    monkeypatch.setattr(http, "create_model", unexpected_model)
    chat_id = str(uuid4())
    turns = []
    async with browser(portal) as client:
        question = {"turns": [{"text": "Подключи git@git.test:team/payments.git"}]}
        foreign = {**ADMIN, "Origin": "https://foreign.test"}
        for headers in (READER, foreign):
            blocked = await client.post(ROOT + "/setup", headers=headers, json=question)
            assert blocked.status_code == 403
        assert (await setup_turn(client, turns, question["turns"][0]["text"]))["expected"] == (
            "secret"
        )
        assert (await setup_turn(client, turns, key))["expected"] == "known_hosts"
        reply = await setup_turn(client, turns, "wrong.test " + host)
        assert reply["expected"] == "details"
        assert (await client.get(ROOT, headers=ADMIN)).json()["sources"] == []
        probe.assert_not_awaited()
        reply = await setup_turn(client, turns, "git.test " + host)
        assert reply["expected"] is None and "payments" in reply["text"]
        probe.assert_awaited_once()
        assert probe.await_args.args[0]["url"] == "ssh://git@git.test/team/payments.git"
        tested_key = serialization.load_ssh_private_key(
            probe.await_args.args[0]["secret"].encode(), password=None,
        )
        provided_key = serialization.load_ssh_private_key(key.encode(), password=None)
        assert tested_key.public_key().public_bytes(
            serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH,
        ) == provided_key.public_key().public_bytes(
            serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH,
        )
        for text in ("/подключения " + key, key):
            rejected = await client.post("/agents/api/chat", headers=ADMIN,
                                         json={"chat": chat_id, "question": text})
            assert rejected.status_code == 422 and key.strip() not in rejected.text
        assert (await client.get(f"/agents/api/chats/{chat_id}", headers=ADMIN)).json() == {
            "messages": [],
        }
        assert "PRIVATE KEY" not in repr(reply) + caplog.text
    async with browser(portal) as client:
        saved = (await client.get(ROOT, headers=ADMIN)).json()["sources"]
        assert [row["id"] for row in saved if row["has_secret"]] == ["payments"]
        assert key.strip() not in repr(saved)


async def test_chat_setup_requests_gradle_credentials_then_verifies_artifact(portal, monkeypatch):
    token = "synthetic-password-for-gradle"
    original = httpx.AsyncClient
    requests = []

    class Pom(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"<project/>"

    async def remote(request):
        requests.append(request)
        assert request.url.host == "nexus.test"
        if not request.headers.get("Authorization"):
            return httpx.Response(401)
        if request.url.path.endswith("/library/1.2/library-1.2.pom"):
            return httpx.Response(200, stream=Pom())
        return httpx.Response(403)

    def client(**kwargs):
        return original(**kwargs, transport=httpx.MockTransport(remote))

    monkeypatch.setattr(httpx, "AsyncClient", client)
    turns = []
    async with browser(portal, original) as browser_client:
        start = await setup_turn(
            browser_client, turns, "Подключи зависимости Gradle https://nexus.test/repo/",
        )
        assert start["expected"] == "username"
        second = await setup_turn(
            browser_client, turns, f"repoUsername=builder\nrepoPassword={token}",
        )
        assert second["expected"] == "coordinates"
        reply = await setup_turn(browser_client, turns, "Проверь com.acme:library:1.2")
        assert reply["expected"] is None and "POM" in reply["text"]
        saved = await browser_client.get(ROOT, headers=ADMIN)
        assert saved.json()["sources"][0]["has_secret"]
        assert token not in saved.text + json.dumps(reply)
        assert requests[-1].url.path == "/repo/com/acme/library/1.2/library-1.2.pom"


async def test_chat_setup_discovers_mcp_and_only_publishes_verified_tools(portal, monkeypatch):
    token = "synthetic-MCP-token=="
    catalog = AsyncMock(return_value={"read_issue": True, "unknown_operation": False})
    monkeypatch.setattr(connection_setup, "discover_read_tool_catalog", catalog)
    turns = []
    async with browser(portal) as client:
        reply = await setup_turn(
            client, turns, f"Подключи MCP https://jira.test/mcp с токеном {token}",
        )
        assert reply["expected"] is None and token not in reply["text"]
        catalog.assert_awaited_once_with("https://jira.test/mcp", token)
        saved = (await client.get(ROOT, headers=ADMIN)).json()["servers"]
        assert saved[0]["tools"] == ["read_issue"] and saved[0]["has_token"]
        assert token not in repr(saved)
        inventory = (await client.get("/agents/api/resources", headers=READER)).json()
        assert inventory["mcp"][0]["tools"] == ["read_issue"]


async def test_chat_setup_does_not_forward_previous_token_when_endpoint_changes(
    portal, monkeypatch,
):
    catalog = AsyncMock(side_effect=[OSError(), {"read_issue": True}])
    monkeypatch.setattr(connection_setup, "discover_read_tool_catalog", catalog)
    turns = []
    async with browser(portal) as client:
        initial = await setup_turn(
            client, turns, "Подключи MCP https://original.test/mcp токен test-token",
        )
        assert initial["expected"] == "token"
        assert (await client.get(ROOT, headers=ADMIN)).json()["servers"] == []
        updated = await setup_turn(client, turns, "Адрес другой: https://replacement.test/mcp")
        assert updated["expected"] is None
        assert catalog.await_args.args == ("https://replacement.test/mcp", "")


async def test_chat_setup_rechecks_mcp_tools_before_publishing_user_selection(portal, monkeypatch):
    discover = AsyncMock(side_effect=[
        {"find_build": False}, {"search_builds": False}, {"search_builds": False},
    ])
    monkeypatch.setattr(connection_setup, "discover_read_tool_catalog", discover)
    turns = []
    async with browser(portal) as client:
        first = await setup_turn(client, turns, "Подключи MCP https://builds.test/mcp")
        assert first["expected"] == "tools" and "find_build" in first["text"]
        second = await setup_turn(client, turns, "find_build")
        assert second["expected"] == "tools" and "search_builds" in second["text"]
        assert (await client.get(ROOT, headers=ADMIN)).json()["servers"] == []
        final = await setup_turn(client, turns, "search_builds")
        assert final["expected"] is None
        assert (await client.get(ROOT, headers=ADMIN)).json()["servers"][0]["tools"] == [
            "search_builds",
        ]


@pytest.mark.parametrize("compact", [False, True])
async def test_chat_publishes_one_git_profile_then_reads_distinct_repositories(
    portal, monkeypatch, compact,
):
    key = Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    ).decode()
    host = Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH,
    ).decode()
    probe = AsyncMock()
    monkeypatch.setattr(connection_setup, "probe_git", probe)
    monkeypatch.setattr(connections, "_images", AsyncMock(return_value=["gradle:8"]))
    monkeypatch.setattr(connections, "_check_workspace", AsyncMock())
    turns = []
    root = "ssh://deploy@git.test/team/"
    async with browser(portal) as client:
        assert (await setup_turn(client, turns, f"Git для группы репозиториев {root}"))[
            "expected"
        ] == "secret"
        assert (await setup_turn(client, turns, key))["expected"] == "known_hosts"
        assert (await setup_turn(client, turns, "git.test " + host))["expected"] == "repository_url"
        assert (await setup_turn(client, turns, "ssh://git.test/other/one.git"))[
            "expected"
        ] == "repository_url"
        probe.assert_not_awaited()
        assert (await setup_turn(client, turns, root + "one.git"))["expected"] is None
        probe.assert_awaited_once()
        assert (await client.put(ROOT + "/workspace", headers=ADMIN, json={
            "name": "Gradle", "image": "gradle:8",
        })).status_code == 200

    snapshot = AsyncMock(return_value=b"snapshot")
    monkeypatch.setattr(artifacts, "_snapshot", snapshot)
    monkeypatch.setattr(http.OfflineWorkspace, "put_file", AsyncMock(return_value="/tmp/repo.tar"))

    @asynccontextmanager
    async def model(*args, **kwargs):
        def decide(messages, names):
            last = messages[-1]
            if not names:
                frame = json.loads(last.text)
                assert "fetch_git_snapshot" in {tool["name"] for tool in frame["available_tools"]}
                if frame["observations"]:
                    assert frame["observations"][-1]["result"] == "/tmp/repo.tar"
                    return AIMessage(content='{"answer":"Repository loaded."}')
                return AIMessage(content=json.dumps({
                    "tool": "fetch_git_snapshot", "args": {"repository_url": frame["question"]},
                }))
            if isinstance(last, HumanMessage):
                assert "fetch_git_snapshot" in names
                return call("fetch_git_snapshot", repository_url=last.text)
            assert isinstance(last, ToolMessage) and last.text == "/tmp/repo.tar"
            return AIMessage(content="Repository loaded.")

        yield Model(respond=decide, metadata={"portal_chat_reads_first": compact})

    monkeypatch.setattr(http, "create_model", model)
    async with browser(portal) as client:
        info = (await client.get(ROOT, headers=ADMIN)).json()
        assert len(info["sources"]) == 1
        assert info["sources"][0]["scope"] == "prefix" and info["sources"][0]["url"] == root
        assert "PRIVATE KEY" not in repr(info)
        for repo in ("ssh://git.test/team/one.git", "ssh://git.test/team/two.git"):
            result = await client.post("/agents/api/chat", headers=READER, json={
                "chat": str(uuid4()), "question": repo,
            })
            assert json.loads(result.text.splitlines()[-1])["text"] == "Repository loaded."
    used = [call.args[0] for call in snapshot.await_args_list]
    assert [entry["url"] for entry in used] == [root + "one.git", root + "two.git"]
    assert len({entry["secret"] for entry in used}) == 1


def test_promoting_exact_repository_keeps_its_default_and_existing_credentials(monkeypatch):
    seen = []
    monkeypatch.setattr(connections, "validate_artifact_source", seen.append)
    old = {"kind": "git", "url": "ssh://deploy@git.test/team/old.git", "username": "",
           "secret": "saved-test-key", "known_hosts": "saved-test-host"}
    draft = connections.Source(kind="git", url="ssh://deploy@git.test/team/", scope="prefix")
    shared = connections.source_config(draft, old)
    assert shared["default_repository"] == old["url"]
    assert shared["secret"] == old["secret"] and shared["known_hosts"] == old["known_hosts"]
    assert artifacts.repository_for(shared)["url"] == old["url"]
    assert artifacts.repository_for(shared, "ssh://git.test/team/new.git")["url"] == (
        "ssh://deploy@git.test/team/new.git"
    )
    other_host = draft.model_copy(update={"url": "ssh://deploy@other.test/team/"})
    unrelated = connections.source_config(other_host, old)
    assert not unrelated["secret"] and "default_repository" not in unrelated


async def test_admin_workspace_and_sources_remain_scoped_and_persist_across_restart(
    portal, monkeypatch,
):
    calls = []

    async def docker(*args, timeout):
        calls.append(args)
        return 0, "java:21\njava:21\n<none>:<none>\npython:3.12\n"

    monkeypatch.setattr(connections, "_docker", docker)
    check = AsyncMock()
    monkeypatch.setattr(connections, "_check_workspace", check)
    workspace = {"name": "Java проверка", "image": "java:21"}
    deploy = Ed25519PrivateKey.generate()
    host = Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH,
    ).decode()
    git = {
        "kind": "git", "url": "ssh://git@source.test/org/project",
        "secret": deploy.private_bytes(serialization.Encoding.PEM,
                                       serialization.PrivateFormat.OpenSSH,
                                       serialization.NoEncryption()).decode(),
        "known_hosts": "source.test " + host,
    }
    maven = {"kind": "maven", "url": "https://artifacts.test/maven", "username": "reader",
             "secret": "test-repository-password"}
    async with browser(portal) as client:
        for headers in ({}, READER, {"X-Forwarded-User": "admin"}):
            assert (await client.get(ROOT, headers=headers)).status_code == 403
            assert (await client.get(ROOT + "/images", headers=headers)).status_code == 403
            assert (await client.put(ROOT + "/workspace", headers=headers,
                                     json=workspace)).status_code == 403
        assert calls == []
        assert (await client.get(ROOT + "/images", headers=ADMIN)).json() == {
            "images": ["java:21", "python:3.12"],
        }
        assert calls == [("image", "ls", "--format", "{{.Repository}}:{{.Tag}}")]
        path = ROOT + "/workspace"
        foreign = {**ADMIN, "Origin": "https://foreign.test"}
        assert (await client.put(path, headers=foreign, json=workspace)).status_code == 403
        assert (await client.put(path, headers=ADMIN, json={
            **workspace, "image": "not-installed:latest",
        })).status_code == 422
        assert (await client.put(path, headers=ADMIN, json=workspace)).status_code == 200
        check.assert_awaited_once_with("java:21")
        check.side_effect = HTTPException(422, "test image missing shell")
        assert (await client.put(path, headers=ADMIN, json={
            "name": "bad", "image": "python:3.12",
        })).status_code == 422
        for invalid in ({"secret": "broken private key"}, {"known_hosts": "source.test invalid"},
                        {"known_hosts": "other.test " + host}, {"url": "ssh://git@source.test/a;b"}):
            rejected = await client.put(ROOT + "/sources/app", headers=ADMIN,
                                        json={**git, **invalid})
            assert rejected.status_code == 422
            assert "PRIVATE KEY" not in rejected.text
        for key, data in [("app", git), ("dependencies", maven)]:
            path = ROOT + "/sources/" + key
            assert (await client.put(path, headers=ADMIN, json=data)).status_code == 200
            edit = {k: v for k, v in data.items() if k not in {"secret", "known_hosts"}}
            assert (await client.put(path, headers=ADMIN, json=edit)).status_code == 200
            changed = {**edit, "url": data["url"].replace(".test", ".new.test")}
            assert (await client.put(path, headers=ADMIN, json=changed)).status_code == 422
    async with browser(portal) as client:
        saved = await client.get(ROOT, headers=ADMIN)
        assert saved.json()["workspace"] == workspace
        assert {s["id"] for s in saved.json()["sources"] if s["has_secret"]} == {
            "app", "dependencies",
        }
        private = [git["secret"], git["known_hosts"], maven["secret"]]
        assert all(v not in saved.text for v in private)
        database = portal[1].agents_state_dir / "connections.sqlite3"
        assert stat.S_IMODE(database.stat().st_mode) == 0o600

        def choose(messages, names):
            if isinstance(messages[-1], HumanMessage):
                exposed = {"fetch_git_snapshot", "fetch_maven_artifact", "run_in_workspace",
                           "run_gradle"}
                assert exposed <= set(names)
                return call("list_artifact_sources")
            assert isinstance(messages[-1], ToolMessage)
            assert sorted(json.loads(messages[-1].text), key=lambda row: row["id"]) == [
                {"id": "app", "kind": "git"}, {"id": "dependencies", "kind": "maven"},
            ]
            return AIMessage(content="Two sources available.")

        @asynccontextmanager
        async def model(*args, **kwargs):
            yield Model(respond=choose)

        monkeypatch.setattr(http, "create_model", model)
        response = await client.post("/agents/api/chat", headers=READER, json={
            "chat": str(uuid4()), "question": "What artifacts can I inspect?",
        })
        assert json.loads(response.text.splitlines()[-1])["text"] == "Two sources available."
        for key in ("app", "dependencies"):
            result = await client.request("DELETE", ROOT + "/sources/" + key, headers=ADMIN,
                                          json={})
            assert result.status_code == 200
        assert (await client.get(ROOT, headers=ADMIN)).json()["sources"] == []


async def test_mcp_discovery_publication_live_calls_revocation_and_token_binding(
    portal, monkeypatch,
):
    remote = FastMCP("deployment metadata")
    token = "test-secret-for-one-MCP"
    observed = []
    calls = []
    entered, release = asyncio.Event(), asyncio.Event()

    @remote.tool(annotations={"readOnlyHint": True})
    async def current_version(wait: bool = False) -> dict[str, str]:
        calls.append(wait)
        if wait:
            entered.set()
            await release.wait()
        return {"release": "r27"}

    @remote.tool(annotations={"destructiveHint": True})
    def deploy() -> str:
        raise AssertionError("Unpublished writes should be unreachable")

    mcp_app = remote.http_app(path="/mcp", json_response=True, stateless_http=True)

    async def protected(scope, receive, send):
        headers = dict(scope["headers"])
        observed.append((headers[b"host"], headers.get(b"authorization")))
        if observed[-1] != (b"release.test", ("Bearer " + token).encode()):
            await PlainTextResponse("unauthorized", status_code=401)(scope, receive, send)
        else:
            await mcp_app(scope, receive, send)

    original_client = httpx.AsyncClient

    def remote_client(**options):
        assert options["follow_redirects"] is False
        return original_client(**options, transport=httpx.ASGITransport(app=protected))

    monkeypatch.setattr(httpx, "AsyncClient", remote_client)

    @asynccontextmanager
    async def model(*args, **kwargs):
        def decide(messages, names):
            last = messages[-1]
            if isinstance(last, HumanMessage):
                assert "call_environment_tool" in names
                return call("call_environment_tool", server_id=server_id,
                            tool_name="current_version", arguments={"wait": last.text == "Wait"})
            assert isinstance(last, ToolMessage) and "r27" in last.text
            return AIMessage(content="Release r27")
        yield Model(respond=decide)

    monkeypatch.setattr(http, "create_model", model)
    original_url = "https://release.test/mcp"
    async with mcp_app.router.lifespan_context(mcp_app), browser(portal, original_client) as client:
        response = await client.post(ROOT + "/servers", headers=ADMIN,
                                     json={"name": "Releases", "url": original_url})
        server_id = response.json()["id"]
        server = ROOT + "/servers/" + server_id
        discover = server + "/discover"
        blocked = await client.post(discover, headers=READER, json={"token": token})
        assert blocked.status_code == 403
        assert observed == []
        assert (await client.post(discover, headers=ADMIN, json={})).status_code == 502
        result = await client.post(discover, headers=ADMIN, json={"token": token})
        assert result.json() == {"tools": ["current_version"]}
        assert (await client.get(ROOT, headers=ADMIN)).json()["servers"][0]["has_token"] is False
        publication = {"tools": ["current_version"], "token": token}
        assert (await client.put(server, headers=ADMIN, json=publication)).status_code == 200
        assert (await client.post(discover, headers=ADMIN, json={})).json() == result.json()
        saved = await client.get(ROOT, headers=ADMIN)
        assert saved.json()["servers"][0]["has_token"] and token not in saved.text
        chat = str(uuid4())
        path = "/agents/api/chat"

        async def question(text):
            response = await client.post(
                path, headers=READER, json={"chat": chat, "question": text},
            )
            response.raise_for_status()
            return [json.loads(line) for line in response.text.splitlines()]

        assert (await question("Lookup"))[-1]["text"] == "Release r27"
        assert calls == [False]
        pending = asyncio.create_task(question("Wait"))
        try:
            async with asyncio.timeout(5):
                await entered.wait()
            assert (await client.put(server, headers=ADMIN, json={"tools": []})).status_code == 200
        finally:
            release.set()
        assert (await pending)[-1]["event"] == "error"
        history = await client.get("/agents/api/chats/" + chat, headers=READER)
        assert history.json()["messages"] == []
        assert (await client.put(server, headers=ADMIN, json={
            "tools": ["current_version"],
        })).status_code == 200
        assert (await client.post(discover, headers=ADMIN, json={})).json() == result.json()

    # A registry can be reconfigured outside this page. An existing server ID at
    # a different URL must not inherit its previous tool grants or credentials.
    registry = McpServerRegistry(portal[1].mcp_servers_path)
    registry.delete(server_id)
    registry.add(McpServerDefinition(id=server_id, name="Replacement", url="https://other.test/mcp"))
    async with browser(portal, original_client) as client:
        changed = (await client.get(ROOT, headers=ADMIN)).json()["servers"][0]
        assert not changed["has_token"] and not changed["tools"]
        assert (await client.post(discover, headers=ADMIN, json={})).status_code == 502
        assert observed[-1] == (b"other.test", None)


async def test_chat_lists_published_connections_without_starting_them(portal, monkeypatch):
    monkeypatch.setattr(connections, "_images", AsyncMock(return_value=["gradle:8"]))
    monkeypatch.setattr(connections, "_check_workspace", AsyncMock())

    def unexpected_activity(*args, **kwargs):
        pytest.fail("Listing connections must read only the local catalog")

    monkeypatch.setattr("portal_agents.workspace._docker", unexpected_activity)
    monkeypatch.setattr("portal_agents.tools._session", unexpected_activity)
    workspace = {"name": "Java 21", "image": "gradle:8"}
    question = "Какие песочницы и MCP тебе доступны?"
    expected = {"workspaces": [], "mcp": []}
    model_calls = []

    def decide(messages, names):
        if isinstance(messages[-1], HumanMessage):
            assert "list_connections" in names
            return call("list_connections")
        assert isinstance(messages[-1], ToolMessage)
        assert json.loads(messages[-1].text) == expected
        return AIMessage(content=json.dumps(expected, ensure_ascii=False))

    @asynccontextmanager
    async def model(*args, **kwargs):
        model_calls.append(True)
        yield Model(respond=decide)

    monkeypatch.setattr(http, "create_model", model)
    async with browser(portal) as client:
        resources = "/agents/api/resources"
        assert (await client.get(resources)).status_code == 401
        assert (await client.post(resources, headers=READER, json={})).status_code == 405

        async def ask():
            before = len(model_calls)
            listing = await client.get(resources, headers=READER)
            assert listing.status_code == 200 and listing.json() == expected
            assert listing.headers["cache-control"] == "no-store"
            assert len(model_calls) == before
            response = await client.post("/agents/api/chat", headers=READER, json={
                "chat": str(uuid4()), "question": question,
            })
            events = [json.loads(line) for line in response.text.splitlines()]
            assert events[-1]["event"] == "answer", events
            assert json.loads(events[-1]["text"]) == expected

        await ask()
        assert (await client.put(ROOT + "/workspace", headers=ADMIN, json=workspace)).is_success
        added = await client.post(ROOT + "/servers", headers=ADMIN, json={
            "name": "Issues", "url": "https://private-mcp.test/jira",
        })
        server = added.json()["id"]
        path = f"{ROOT}/servers/{server}"
        publication = {"tools": ["get_issue"], "token": "test-private-value"}
        assert (await client.put(path, headers=ADMIN, json=publication)).is_success
        expected = {"workspaces": [workspace],
                    "mcp": [{"id": server, "name": "Issues", "tools": ["get_issue"]}]}
        await ask()

        assert (await client.put(path, headers=ADMIN, json={"tools": []})).is_success
        expected["mcp"] = []
        await ask()


@pytest.mark.parametrize("updated", [{"name": "", "image": ""},
                                     {"name": "Renamed", "image": "secret:1"}])
async def test_resources_rechecks_grants_after_read(portal, monkeypatch, updated):
    published = ({"name": "Private connection", "image": "secret:1"}, [], {})
    states = iter((published, published, (updated, [], {})))
    monkeypatch.setattr(connections.Connections, "snapshot", lambda self: next(states))
    async with browser(portal) as client:
        response = await client.get("/agents/api/resources", headers=READER)
        assert response.status_code == 403
        assert "Private connection" not in response.text and "secret:1" not in response.text
