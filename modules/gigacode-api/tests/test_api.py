from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace

import httpx
import pytest

from gigacode_api.api import create_app
from gigacode_api.config import Settings
from gigacode_api.errors import ApiError


class FakeRunner:
    def __init__(self) -> None:
        self.calls = []
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.block = False
        self.error = None

    async def capabilities(self):
        return {"model": True, "reasoning_effort": ["low", "high"]}

    async def models(self):
        return ["qwen-test", "giga-test"]

    async def complete(self, request):
        self.calls.append(request)
        self.started.set()
        if self.block:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled.set()
                raise
        if self.error:
            raise self.error
        return SimpleNamespace(
            text="Ответ модели", model=request.model or "qwen-test",
            usage={"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13},
            session_id="internal-session", finish_reason="stop",
        )


def make_app(*, runner=None, **options):
    settings = SimpleNamespace(
        **{
            "max_request_bytes": 1024 * 1024,
            "max_concurrency": 1,
            "queue_timeout_seconds": 1,
            **options,
        },
    )
    runner = runner or FakeRunner()
    return create_app(settings, runner), runner


def client_for(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    )


def prompt(**options):
    return {"messages": [{"role": "user", "content": "Привет"}], **options}


@pytest.mark.asyncio
async def test_complete_preserves_native_parameters_and_returns_openai_shape():
    app, runner = make_app()
    async with client_for(app) as client:
        response = await client.post("/v1/chat/completions", json=prompt(
            model="custom-model", reasoning_effort="high", stream=False,
        ))
    assert response.status_code == 200
    result = response.json()
    assert result["object"] == "chat.completion"
    assert result["id"].startswith("chatcmpl-")
    assert result["model"] == "custom-model"
    assert result["choices"] == [{
        "index": 0,
        "message": {"role": "assistant", "content": "Ответ модели"},
        "finish_reason": "stop",
    }]
    assert result["usage"]["total_tokens"] == 13
    actual = runner.calls[0]
    assert actual.model == "custom-model"
    assert actual.reasoning_effort == "high"
    assert "internal-session" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_key", [None, "legacy-api-key"])
@pytest.mark.parametrize("authorization", [None, "Bearer unrelated-token"])
async def test_all_endpoints_are_public_even_with_legacy_api_key(
    monkeypatch, legacy_key, authorization,
):
    for key in os.environ:
        if key.startswith("GIGACODE_API_"):
            monkeypatch.delenv(key)
    if legacy_key is not None:
        monkeypatch.setenv("GIGACODE_API_API_KEY", legacy_key)
    settings = Settings.from_env()
    assert "api_key" not in Settings.model_fields
    assert "api_key" not in settings.model_dump()
    runner = FakeRunner()
    app = create_app(settings, runner)
    headers = {} if authorization is None else {"Authorization": authorization}
    async with client_for(app) as client:
        health = await client.get("/health", headers=headers)
        models = await client.get("/v1/models", headers=headers)
        capabilities = await client.get("/v1/capabilities", headers=headers)
        completion = await client.post(
            "/v1/chat/completions", json=prompt(), headers=headers,
        )
        missing = await client.get("/v1/unknown", headers=headers)
    for response in (health, models, capabilities, completion):
        assert response.status_code == 200
        assert "www-authenticate" not in response.headers
    assert health.json() == {"status": "ok"}
    assert missing.status_code == 404
    assert "www-authenticate" not in missing.headers
    assert len(runner.calls) == 1
    assert models.json()["data"][0]["id"] == "qwen-test"
    assert capabilities.json()["reasoning_effort"] == ["low", "high"]


@pytest.mark.asyncio
@pytest.mark.parametrize("body,param", [
    (prompt(stream=True), "stream"),
    (prompt(temperature=3), "temperature"),
    (prompt(temperature="0.5"), "temperature"),
    (prompt(max_tokens=0), "max_tokens"),
    (prompt(max_tokens=True), "max_tokens"),
    (prompt(enable_thinking="true"), "enable_thinking"),
    (prompt(thinking_budget=-1), "thinking_budget"),
    (prompt(model=" "), "model"),
    (prompt(reasoning_effort=""), "reasoning_effort"),
    (prompt(tools=[]), "tools"),
    (prompt(cwd="/etc"), "cwd"),
    (prompt(messages=[]), "messages"),
    (prompt(messages=[{"role": "tool", "content": "data"}]), "messages.0.role"),
    (prompt(messages=[{"role": "user", "content": [{"image_url": "x"}]}]),
     "messages.0.content"),
])
async def test_invalid_or_unsupported_requests_never_launch_cli(body, param):
    app, runner = make_app()
    async with client_for(app) as client:
        response = await client.post("/v1/chat/completions", json=body)
    assert response.status_code == 400
    assert response.json()["error"]["param"] == param
    assert not runner.calls


@pytest.mark.asyncio
async def test_bad_json_and_content_type_have_structured_errors():
    app, runner = make_app()
    async with client_for(app) as client:
        malformed = await client.post(
            "/v1/chat/completions", content=b"{broken",
            headers={"Content-Type": "application/json"},
        )
        wrong_type = await client.post("/v1/chat/completions", content="plain text")
    assert malformed.status_code == 400
    assert malformed.json()["error"]["code"] == "invalid_json"
    assert wrong_type.status_code == 415
    assert not runner.calls


@pytest.mark.asyncio
async def test_unknown_routes_and_wrong_methods_have_structured_errors():
    app, _ = make_app()
    async with client_for(app) as client:
        missing = await client.get("/v1/unknown")
        wrong_method = await client.get("/v1/chat/completions")
    assert missing.status_code == 404
    assert wrong_method.status_code == 405
    assert missing.json()["error"]["code"] == "http_error"
    assert wrong_method.json()["error"]["code"] == "http_error"


@pytest.mark.asyncio
async def test_chunked_request_size_is_bounded_even_without_content_length():
    app, runner = make_app(max_request_bytes=32)

    async def chunks():
        yield b'{"messages":'
        yield b" " * 33

    async with client_for(app) as client:
        response = await client.post(
            "/v1/chat/completions", content=chunks(), headers={"Content-Type": "application/json"},
        )
    assert response.status_code == 413
    assert not runner.calls


@pytest.mark.asyncio
async def test_provider_error_is_preserved_and_unexpected_failure_does_not_expose_details():
    app, runner = make_app()
    async with client_for(app) as client:
        runner.error = ApiError(
            "Unsupported effort", status_code=400,
            code="unsupported_parameter", param="reasoning_effort",
        )
        response = await client.post("/v1/chat/completions", json=prompt(reasoning_effort="high"))
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "unsupported_parameter"
        runner.error = RuntimeError("credential=do-not-expose")
        response = await client.post("/v1/chat/completions", json=prompt())
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert "do-not-expose" not in response.text


@pytest.mark.asyncio
async def test_queue_timeout_and_outer_cancellation_release_capacity():
    app, runner = make_app(queue_timeout_seconds=0.02)
    runner.block = True
    async with client_for(app) as client:
        first = asyncio.create_task(client.post("/v1/chat/completions", json=prompt()))
        try:
            await asyncio.wait_for(runner.started.wait(), timeout=1)
            second = await client.post("/v1/chat/completions", json=prompt())
            assert second.status_code == 429
            assert second.json()["error"]["code"] == "queue_timeout"
            assert len(runner.calls) == 1
        finally:
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
        assert runner.cancelled.is_set()
        runner.block = False
        assert (await client.post("/v1/chat/completions", json=prompt())).status_code == 200


def asgi_request(app):
    received = asyncio.Queue()
    received.put_nowait({"type": "http.request", "body": json.dumps(prompt()).encode()})
    sent = []
    scope = {
        "type": "http", "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": "/v1/chat/completions", "raw_path": b"/v1/chat/completions",
        "root_path": "", "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 1234), "server": ("test", 80),
    }

    async def send(message):
        sent.append(message)

    task = asyncio.create_task(app(scope, received.get, send))
    return task, received, sent


@pytest.mark.asyncio
async def test_network_disconnect_cancels_running_cli_before_request_finishes():
    app, runner = make_app()
    runner.block = True
    task, received, sent = asgi_request(app)
    await asyncio.wait_for(runner.started.wait(), timeout=1)
    received.put_nowait({"type": "http.disconnect"})
    await asyncio.wait_for(task, timeout=1)
    assert runner.cancelled.is_set()
    assert sent[0]["status"] == 499
    runner.block = False
    async with client_for(app) as client:
        assert (await client.post("/v1/chat/completions", json=prompt())).status_code == 200


@pytest.mark.asyncio
async def test_disconnect_while_queued_does_not_start_another_cli():
    app, runner = make_app()
    runner.block = True
    active, active_receive, _ = asgi_request(app)
    await asyncio.wait_for(runner.started.wait(), timeout=1)
    queued, queued_receive, sent = asgi_request(app)
    queued_receive.put_nowait({"type": "http.disconnect"})
    await asyncio.wait_for(queued, timeout=1)
    assert sent[0]["status"] == 499
    assert len(runner.calls) == 1
    active_receive.put_nowait({"type": "http.disconnect"})
    await asyncio.wait_for(active, timeout=1)
