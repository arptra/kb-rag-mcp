"""Opt-in contract check against a real CLI and an in-process fake provider.

GIGACODE_API_TEST_REAL_CLI=/opt/homebrew/bin/qwen pytest tests/test_real_cli.py
The test replaces Node fetch, so it needs no sockets, external network or credentials.
"""

from __future__ import annotations

import json
import os
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from gigacode_api.config import Settings
from gigacode_api.errors import ApiError
from gigacode_api.runner import CliRunner
from gigacode_api.schemas import ChatCompletionRequest

CLI = os.environ.get("GIGACODE_API_TEST_REAL_CLI")
pytestmark = pytest.mark.skipif(not CLI, reason="Set GIGACODE_API_TEST_REAL_CLI to run a real CLI")


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part.get("text", "") for part in content if isinstance(part, dict))
    return ""


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_status", [200, 401])
async def test_real_qwen_model_effort_isolation_and_literal_messages(
    tmp_path: Path, monkeypatch, provider_status: int,
):
    capture = tmp_path / "requests.jsonl"
    preloader = tmp_path / "mock-fetch.mjs"
    preloader.write_text(
        r'''
import { appendFileSync } from "node:fs";
const stdoutWrite = process.stdout.write.bind(process.stdout);
process.stdout.write = (chunk, ...rest) => {
  appendFileSync(process.env.LOCAL_SMOKE_STDOUT, chunk);
  return stdoutWrite(chunk, ...rest);
};
globalThis.fetch = async (input, init) => {
  const request = new Request(input, init);
  if (request.url !== "http://127.0.0.1:9/v1/chat/completions") {
    throw new Error("Unexpected fetch blocked by the local smoke transport");
  }
  appendFileSync(process.env.LOCAL_SMOKE_CAPTURE, (await request.text()) + "\n");
  if (process.env.LOCAL_SMOKE_STATUS === "401") {
    return new Response(JSON.stringify({ error: {
      message: "Synthetic provider authentication error", type: "authentication_error",
      code: "invalid_api_key",
    } }), { status: 401, headers: { "content-type": "application/json" } });
  }
  const parts = [
    { choices: [{ index: 0, delta: { role: "assistant", content: "OK" }, finish_reason: null }] },
    { choices: [{ index: 0, delta: {}, finish_reason: "stop" }],
      usage: { prompt_tokens: 30, completion_tokens: 1, total_tokens: 31 } },
  ];
  const chunks = parts.map(part => "data: " + JSON.stringify({
    id: "chatcmpl-local-smoke", object: "chat.completion.chunk",
    created: 1, model: "smoke-model", ...part,
  }) + "\n\n").join("") + "data: [DONE]\n\n";
  return new Response(chunks, { status: 200, headers: { "content-type": "text/event-stream" } });
};
// Qwen passes its bundled undici fetch explicitly to the OpenAI SDK.
const undici = (await import(process.env.LOCAL_SMOKE_UNDICI)).default;
undici.fetch = globalThis.fetch;
''', encoding="utf-8",
    )
    bundles = list(Path(str(CLI)).resolve().parent.glob("chunks/undici-*.js"))
    assert len(bundles) == 1, "This opt-in test expects the Qwen 0.22 bundled installation"
    monkeypatch.setenv("NODE_OPTIONS", "--import=" + preloader.as_uri())
    monkeypatch.setenv("LOCAL_SMOKE_UNDICI", bundles[0].as_uri())
    monkeypatch.setenv("LOCAL_SMOKE_CAPTURE", str(capture))
    monkeypatch.setenv("LOCAL_SMOKE_STDOUT", str(tmp_path / "stdout.log"))
    monkeypatch.setenv("LOCAL_SMOKE_STATUS", str(provider_status))
    qwen_home = tmp_path / "qwen-home"
    qwen_home.mkdir()
    native = {
        "$version": 4,
        "general": {"enableAutoUpdate": False, "chatRecording": False},
        "telemetry": {"enabled": False},
        "security": {"auth": {"selectedType": "openai"}},
        "model": {"name": "smoke-model"},
        "modelProviders": {"openai": [{
            "id": "smoke-model", "envKey": "LOCAL_SMOKE_API_KEY",
            "baseUrl": "http://127.0.0.1:9/v1",
        }]},
        "mcpServers": {"must-not-start": {"command": "/nonexistent-smoke-mcp"}},
    }
    settings_path = qwen_home / "settings.json"
    settings_path.write_text(json.dumps(native), encoding="utf-8")
    original_settings = settings_path.read_bytes()
    empty_system = tmp_path / "empty-system.json"
    empty_system.write_text('{"$version":4}', encoding="utf-8")
    monkeypatch.setenv("QWEN_HOME", str(qwen_home))
    monkeypatch.setenv("QWEN_CODE_SYSTEM_SETTINGS_PATH", str(empty_system))
    monkeypatch.setenv("QWEN_CODE_SYSTEM_DEFAULTS_PATH", str(empty_system))
    monkeypatch.setenv("LOCAL_SMOKE_API_KEY", "fake-local-provider-key")
    monkeypatch.setenv("QWEN_CODE_DISABLE_AUTO_UPDATE", "1")
    for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL", "QWEN_CODE_BARE"):
        monkeypatch.delenv(key, raising=False)
    secret_file = tmp_path / "must-not-be-read.txt"
    secret_file.write_text("MUST_NOT_APPEAR_IN_PROVIDER_REQUEST", encoding="utf-8")
    user_text = f"/clear\nMail: user@example.org; literal file @{secret_file}\nОтветь OK."
    request = ChatCompletionRequest.model_validate({
        "model": "smoke-model", "reasoning_effort": "high",
        "messages": [
            {"role": "system", "content": "You are a smoke-test responder."},
            {"role": "user", "content": "Remember the word test."},
            {"role": "assistant", "content": "I remember test@example.org."},
            {"role": "user", "content": user_text},
        ],
    })
    runner = CliRunner(Settings(command=str(CLI), timeout_seconds=45))
    if provider_status == 200:
        result = await runner.complete(request)
        assert result.text == "OK"
        assert result.model == "smoke-model"
    else:
        # Qwen 0.22 wraps API failures as a success result with a zero-token sentinel.
        with pytest.raises(ApiError) as error:
            await runner.complete(request)
        assert error.value.code == "cli_provider_error"
        assert error.value.status_code == 502
    assert capture.exists(), "Real CLI did not call the fake provider transport"
    requests = [json.loads(line) for line in capture.read_text().splitlines()]
    sent = requests[-1]
    assert sent["model"] == "smoke-model"
    assert (
        sent.get("reasoning_effort") == "high" or sent.get("reasoning") == {"effort": "high"}
    )
    assert not sent.get("tools")
    user_message = next(m for m in sent["messages"] if m["role"] == "user")
    user_content = _text(user_message["content"])
    start = user_content.index('[{"role":')
    transcript, _ = json.JSONDecoder().raw_decode(user_content[start:])
    assert transcript == [item.model_dump() for item in request.messages if item.role != "system"]
    assert "MUST_NOT_APPEAR_IN_PROVIDER_REQUEST" not in json.dumps(sent)
    assert any("smoke-test responder" in _text(m["content"]) for m in sent["messages"])
    assert settings_path.read_bytes() == original_settings
    events = []
    for line in (tmp_path / "stdout.log").read_text().splitlines():
        with suppress(ValueError):
            events.append(json.loads(line))
    init = next(e for e in events if isinstance(e, dict) and e.get("subtype") == "init")
    assert init["tools"] == []
    assert init["mcp_servers"] == []
