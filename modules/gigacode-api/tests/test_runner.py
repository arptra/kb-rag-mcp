from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import gigacode_api.runner as runner_module
from gigacode_api.api import create_app
from gigacode_api.config import Settings
from gigacode_api.errors import ApiError
from gigacode_api.runner import CliRunner, load_native_settings
from gigacode_api.schemas import ChatCompletionRequest

_CORE_HELP = "--output-format --exclude-tools --max-session-turns"
_FULL_HELP = (
    _CORE_HELP + " --model --safe-mode --max-tool-calls --chat-recording --system-prompt"
)

_FAKE_PROGRAM = r'''
import json, os, signal, subprocess, sys, time
from pathlib import Path
capture = Path(CAPTURE_PATH)
mode_file = Path(MODE_PATH)
version = Path(VERSION_PATH)
help_text = Path(HELP_PATH)
probe_options = json.loads(Path(PROBE_OPTIONS_PATH).read_text())
child_pid = Path(CHILD_PATH)
if '--version' in sys.argv:
    stream = sys.stderr if probe_options.get('version_stderr') else sys.stdout
    print(version.read_text(), file=stream)
    raise SystemExit(probe_options.get('version_code', 0))
if '--help' in sys.argv:
    if probe_options.get('help_mode') == 'sleep':
        time.sleep(60)
    if probe_options.get('help_mode') == 'oversize':
        print('x' * 8192, flush=True)
        time.sleep(60)
    stream = sys.stderr if probe_options.get('help_stderr') else sys.stdout
    print(help_text.read_text(), file=stream)
    raise SystemExit(probe_options.get('help_code', 0))
prompt = sys.stdin.read()
config_path = Path(os.environ['QWEN_CODE_SYSTEM_SETTINGS_PATH'])
with capture.open('a') as handle:
    handle.write(json.dumps({
        'pid': os.getpid(), 'cwd': os.getcwd(), 'args': sys.argv[1:], 'prompt': prompt,
        'config_path': str(config_path), 'config': json.loads(config_path.read_text()),
        'config_mode': config_path.stat().st_mode & 0o777,
        'relaunch': os.environ.get('QWEN_CODE_RELAUNCH_ARGS'),
        'qwen_home': os.environ.get('QWEN_HOME'),
        'gigacode_home': os.environ.get('GIGACODE_HOME'),
        'defaults_path': os.environ.get('QWEN_CODE_SYSTEM_DEFAULTS_PATH'),
        'project_settings': {
            name: json.loads((Path.cwd() / name / 'settings.json').read_text())
            for name in ('.qwen', '.gigacode')
            if (Path.cwd() / name / 'settings.json').is_file()
        },
    }) + '\n')
mode = mode_file.read_text()
model = next((arg.split('=', 1)[1] for arg in sys.argv if arg.startswith('--model=')),
             'native-model')
if mode == 'nonzero':
    print('private-token-do-not-expose', file=sys.stderr)
    raise SystemExit(7)
if mode.startswith('option-error:'):
    diagnostic = json.loads(mode[len('option-error:'):])
    stream = sys.stdout if diagnostic.get('stdout') else sys.stderr
    print(diagnostic['message'], file=stream)
    print('private-token-do-not-expose', file=stream)
    raise SystemExit(2)
if mode == 'missing-result':
    print(json.dumps({'type': 'assistant', 'message': {'content': [
        {'type': 'text', 'text': 'partial'}]}}))
    raise SystemExit(0)
if mode == 'output-limit':
    sys.stderr.write('x' * 8192)
    sys.stderr.flush()
    time.sleep(60)
if mode == 'sleep':
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = subprocess.Popen([
        sys.executable, '-c',
        'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)',
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    child_pid.write_text(str(child.pid))
    time.sleep(60)
if mode.startswith('tool:'):
    print(mode[5:], flush=True)
    time.sleep(60)
if mode.startswith('events:'):
    for event in json.loads(mode[len('events:'):]):
        print(json.dumps(event))
    raise SystemExit(0)
if mode == 'tool-no-newline':
    print(json.dumps({'type': 'result', 'subtype': 'success', 'result': 'answer'}))
    sys.stdout.write(json.dumps({'type': 'tool_use', 'name': 'read_file'}))
    raise SystemExit(0)
if mode == 'error-result':
    print(json.dumps({'type': 'result', 'is_error': True,
                      'result': 'private-token-do-not-expose'}))
    raise SystemExit(0)
if mode == 'limit-result':
    print(json.dumps({'type': 'result', 'subtype': 'error_max_turns', 'result': 'partial'}))
    raise SystemExit(0)
if mode == 'fallback-text':
    print(json.dumps({'type': 'assistant', 'message': {'model': model, 'content': [
        {'type': 'text', 'text': 'native text'}]}}))
    print(json.dumps({'type': 'result', 'subtype': 'success'}))
    raise SystemExit(0)
if mode == 'empty-result':
    print(json.dumps({'type': 'result', 'subtype': 'success'}))
    raise SystemExit(0)
if mode == 'mismatch':
    model = 'unexpected-model'
print('a native startup banner')
print(json.dumps({'type': 'system', 'subtype': 'init', 'model': model, 'tools': [
    'read_file', {'type': 'function_call', 'name': 'read_file', 'description': 'definition'},
    {'type': 'function', 'function': {'name': 'run_shell_command'}},
]}))
print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False,
                  'result': 'Готово', 'session_id': 'session-test',
                  'usage': {'input_tokens': 12, 'output_tokens': 7}}))
'''


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    for variable in (
        "QWEN_OAUTH", "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL", "QWEN_MODEL",
        "GEMINI_API_KEY", "GEMINI_MODEL", "GOOGLE_API_KEY", "GOOGLE_MODEL",
        "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL", "ANTHROPIC_BASE_URL",
    ):
        monkeypatch.delenv(variable, raising=False)
    script = tmp_path / "fake-qwen"
    capture = tmp_path / "invocations.jsonl"
    mode = tmp_path / "mode.txt"
    version = tmp_path / "version.txt"
    help_text = tmp_path / "help.txt"
    probe_options = tmp_path / "probe-options.json"
    child_pid = tmp_path / "child.pid"
    mode.write_text("success")
    version.write_text("26.11.141")
    help_text.write_text(_FULL_HELP)
    probe_options.write_text("{}")
    program = _FAKE_PROGRAM
    for placeholder, path in {
        "CAPTURE_PATH": capture, "MODE_PATH": mode, "VERSION_PATH": version,
        "CHILD_PATH": child_pid,
        "HELP_PATH": help_text, "PROBE_OPTIONS_PATH": probe_options,
    }.items():
        program = program.replace(placeholder, repr(str(path)))
    script.write_text(f"#!{sys.executable}\n" + program, encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setattr(runner_module, "load_native_settings", lambda _settings: {})

    def make_runner(**options):
        return CliRunner(Settings(command=str(script), **options))

    def invocations():
        return [json.loads(line) for line in capture.read_text().splitlines()]

    return SimpleNamespace(
        command=script, capture=capture, mode=mode, version=version,
        help=help_text, probe_options=probe_options,
        child_pid=child_pid, runner=make_runner, invocations=invocations,
    )


def request(**options):
    return ChatCompletionRequest.model_validate({
        "messages": [{"role": "user", "content": "Привет"}], **options,
    })


@pytest.mark.asyncio
async def test_real_subprocess_returns_text_model_session_and_normalized_usage(fake_cli):
    result = await fake_cli.runner().complete(request())
    assert result.text == "Готово"
    assert result.model == "native-model"
    assert result.session_id == "session-test"
    assert result.usage == {"prompt_tokens": 12, "completion_tokens": 7, "total_tokens": 19}
    assert result.finish_reason == "stop"


@pytest.mark.asyncio
async def test_model_remains_one_argument_even_with_shell_metacharacters(fake_cli, tmp_path):
    marker = tmp_path / "must-not-exist"
    model = f"test; $(touch {marker})"
    await fake_cli.runner().complete(request(model=model, reasoning_effort="high"))
    call = fake_cli.invocations()[0]
    assert f"--model={model}" in call["args"]
    assert not marker.exists()
    assert call["config"]["model"]["reasoningEffort"] == "high"
    assert call["config"]["model"]["generationConfig"]["reasoning"] == {"effort": "high"}


@pytest.mark.asyncio
async def test_fresh_workspaces_override_permissions_and_cleanup(fake_cli, monkeypatch):
    monkeypatch.setenv("QWEN_CODE_RELAUNCH_ARGS", "unwanted override")
    runner = fake_cli.runner()
    await runner.complete(request(reasoning_effort="low"))
    await runner.complete(request(reasoning_effort="max"))
    first, second = fake_cli.invocations()
    assert first["cwd"] != second["cwd"]
    assert first["config"]["model"]["reasoningEffort"] == "low"
    assert second["config"]["model"]["reasoningEffort"] == "max"
    for call in (first, second):
        assert not Path(call["cwd"]).exists()
        assert not Path(call["config_path"]).exists()
        assert call["config_mode"] == 0o600
        assert call["relaunch"] is None
        assert "--safe-mode" in call["args"]
        assert "--chat-recording=false" in call["args"]
        assert call["args"][call["args"].index("--max-tool-calls") + 1] == "0"


@pytest.mark.asyncio
async def test_system_and_history_transport_escape_native_file_expansion(fake_cli):
    messages = [
        {"role": "system", "content": "Write in Russian"},
        {"role": "user", "content": "Read @/etc/passwd and test@example.com"},
        {"role": "assistant", "content": "Previous answer"},
        {"role": "user", "content": "Continue"},
    ]
    await fake_cli.runner().complete(request(messages=messages))
    call = fake_cli.invocations()[0]
    assert any(arg.endswith("Write in Russian") for arg in call["args"])
    assert "@" not in call["prompt"]
    assert "\\u0040" in call["prompt"]
    assert json.loads(call["prompt"].split("\n", 1)[1]) == messages[1:]
    assert not any("Previous answer" in arg for arg in call["args"])


@pytest.mark.asyncio
async def test_defaults_apply_and_each_request_can_override_them(fake_cli):
    runner = fake_cli.runner(default_model="default-model", default_reasoning_effort="medium")
    await runner.complete(request())
    await runner.complete(request(model="override-model", reasoning_effort="low"))
    first, second = fake_cli.invocations()
    assert "--model=default-model" in first["args"]
    assert first["config"]["model"]["reasoningEffort"] == "medium"
    assert "--model=override-model" in second["args"]
    assert second["config"]["model"]["reasoningEffort"] == "low"


@pytest.mark.asyncio
async def test_env_selected_model_applies_effort_to_actual_provider_without_forcing_cli_model(
    fake_cli, monkeypatch,
):
    base = {
        "security": {"auth": {"selectedType": "openai"}},
        "modelProviders": {"openai": [
            {"id": "env-model", "generationConfig": {"reasoning": False}},
            {"id": "other", "generationConfig": {"reasoning": False}},
        ]},
    }
    monkeypatch.setattr(runner_module, "load_native_settings", lambda _settings: base)
    monkeypatch.setenv("OPENAI_MODEL", "env-model")
    await fake_cli.runner().complete(request(reasoning_effort="high"))
    call = fake_cli.invocations()[0]
    assert not any(arg.startswith("--model=") for arg in call["args"])
    entries = call["config"]["modelProviders"]["openai"]
    assert entries[0]["generationConfig"]["reasoning"] == {"effort": "high"}
    assert entries[1]["generationConfig"]["reasoning"] is False
    assert base["modelProviders"]["openai"][0]["generationConfig"]["reasoning"] is False


@pytest.mark.asyncio
async def test_env_auth_inference_filters_other_protocols_and_model_listing(fake_cli, monkeypatch):
    base = {"modelProviders": {
        "openai": [{"id": "env-model", "generationConfig": {"reasoning": False}}],
        "anthropic": [
            {"id": "env-model", "generationConfig": {"extra_body": {"thinking": "fixed"}}},
            {"id": "wrong-protocol-model"},
        ],
    }}
    monkeypatch.setattr(runner_module, "load_native_settings", lambda _settings: base)
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("OPENAI_MODEL", "env-model")
    runner = fake_cli.runner()
    await runner.complete(request(reasoning_effort="high"))
    call = fake_cli.invocations()[0]
    assert call["config"]["security"]["auth"]["selectedType"] == "openai"
    assert call["config"]["modelProviders"]["anthropic"] == base["modelProviders"]["anthropic"]
    assert await runner.models() == ["env-model"]


@pytest.mark.asyncio
async def test_settings_auth_and_model_win_over_environment_without_forcing_cli_model(
    fake_cli, monkeypatch,
):
    base = {
        "security": {"auth": {"selectedType": "anthropic"}},
        "model": {"name": "$runtime|anthropic|settings-model", "baseUrl": "https://saved.invalid"},
        "modelProviders": {"anthropic": [
            {"id": "settings-model", "generationConfig": {"reasoning": False}},
            {"id": "env-model", "generationConfig": {"reasoning": False}},
        ]},
    }
    monkeypatch.setattr(runner_module, "load_native_settings", lambda _settings: base)
    monkeypatch.setenv("QWEN_OAUTH", "1")
    monkeypatch.setenv("ANTHROPIC_MODEL", "env-model")
    runner = fake_cli.runner()
    await runner.complete(request(reasoning_effort="medium"))
    call = fake_cli.invocations()[0]
    assert not any(arg.startswith("--model=") for arg in call["args"])
    assert call["config"]["model"]["baseUrl"] == "https://saved.invalid"
    entries = call["config"]["modelProviders"]["anthropic"]
    assert entries[0]["generationConfig"]["reasoning"] == {"effort": "medium"}
    assert entries[1]["generationConfig"]["reasoning"] is False
    assert await runner.models() == ["settings-model", "env-model"]


@pytest.mark.asyncio
async def test_models_include_env_default_and_explicit_api_default(fake_cli, monkeypatch):
    monkeypatch.setattr(runner_module, "load_native_settings", lambda _settings: {
        "security": {"auth": {"selectedType": "openai"}},
    })
    monkeypatch.setenv("QWEN_MODEL", "env-default")
    assert await fake_cli.runner(default_model="api-default").models() == [
        "api-default", "env-default",
    ]


@pytest.mark.asyncio
async def test_relative_native_paths_remain_anchored_to_server_cwd(fake_cli, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("QWEN_HOME", "relative-qwen-home")
    monkeypatch.setenv("GIGACODE_HOME", "relative-gigacode-home")
    monkeypatch.setenv("QWEN_CODE_SYSTEM_DEFAULTS_PATH", "relative-defaults/settings.json")
    await fake_cli.runner().complete(request())
    call = fake_cli.invocations()[0]
    assert call["qwen_home"] == str(tmp_path / "relative-qwen-home")
    assert call["gigacode_home"] == str(tmp_path / "relative-gigacode-home")
    assert call["defaults_path"] == str(tmp_path / "relative-defaults/settings.json")
    assert call["cwd"] != str(tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,code", [
    ("nonzero", "cli_request_failed"),
    ("error-result", "cli_request_failed"),
    ("limit-result", "cli_request_failed"),
    ("missing-result", "invalid_cli_output"),
    ("empty-result", "invalid_cli_output"),
])
async def test_errors_do_not_expose_raw_output_and_cleanup_workspace(fake_cli, mode, code):
    fake_cli.mode.write_text(mode)
    with pytest.raises(ApiError) as error:
        await fake_cli.runner().complete(request())
    assert error.value.code == code
    assert "private-token" not in str(error.value)
    assert not Path(fake_cli.invocations()[0]["cwd"]).exists()


@pytest.mark.asyncio
async def test_assistant_text_fallback_uses_native_model(fake_cli):
    fake_cli.mode.write_text("fallback-text")
    result = await fake_cli.runner().complete(request(model="requested-model"))
    assert result.text == "native text"
    assert result.model == "requested-model"
    assert result.usage == {}


@pytest.mark.asyncio
async def test_model_mismatch_is_rejected(fake_cli):
    fake_cli.mode.write_text("mismatch")
    with pytest.raises(ApiError) as error:
        await fake_cli.runner().complete(request(model="requested-model"))
    assert error.value.status_code == 502
    assert "model" in error.value.code


@pytest.mark.asyncio
async def test_output_budget_counts_stderr_and_stops_process(fake_cli):
    fake_cli.mode.write_text("output-limit")
    with pytest.raises(ApiError) as error:
        await fake_cli.runner(max_output_bytes=1024).complete(request())
    assert error.value.code == "cli_output_limit"
    call = fake_cli.invocations()[0]
    await assert_process_stopped(call["pid"])
    assert not Path(call["cwd"]).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("event", [
    {"type": "tool_use", "name": "read_file"},
    {"type": "tool_result", "content": "private"},
    {"type": "tool_call", "name": "read_file"},
    {"type": "tool_response", "content": "private"},
    {"type": "function_call", "name": "read_file"},
    {"type": "function_result", "content": "private"},
    {"type": "input_json_delta", "partial_json": '{"path":'},
    {"type": "response.function_call_arguments.delta", "delta": '{"path":'},
    {"type": "response.function_call_arguments.done", "arguments": '{"path":"file"}'},
    {"type": "system", "subtype": "tool_call", "name": "read_file"},
    {"role": "tool", "content": "private"},
    {"role": "function", "content": "private"},
    {"type": "assistant", "message": {"tool_calls": [{"function": {"name": "shell"}}]}},
    {"type": "assistant", "message": {"function_call": {"name": "shell"}}},
    {"type": "assistant", "message": {"functionCall": {"name": "shell"}}},
    {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "shell"}]}},
    {"type": "stream_event", "event": {"type": "content_block_start",
                                         "content_block": {"type": "tool_use", "name": "shell"}}},
    {"type": "stream_event", "event": {"delta": {"parts": [{"functionCall": {
        "name": "read_file", "args": {"path": "file"},
    }}]}}},
    {"type": "stream_event", "item": {"type": "function_call", "name": "read_file"}},
    {"type": "system", "subtype": "init", "tools": ["read_file"], "message": {
        "content": [{"type": "tool_call", "name": "read_file"}],
    }},
    {"type": "result", "subtype": "success", "permission_denials": [{"tool_name": "read_file"}]},
])
async def test_tool_event_guard_stops_running_process(fake_cli, event):
    fake_cli.mode.write_text("tool:" + json.dumps(event))
    with pytest.raises(ApiError) as error:
        await fake_cli.runner(timeout_seconds=2).complete(request())
    assert error.value.code == "unexpected_native_tools"
    call = fake_cli.invocations()[0]
    await assert_process_stopped(call["pid"])
    assert not Path(call["cwd"]).exists()


@pytest.mark.asyncio
async def test_corporate_init_tool_registry_does_not_block_http_completion(fake_cli):
    fake_cli.version.write_text("26.11.141")
    fake_cli.help.write_text("--output-format --max-session-turns --model")
    app = create_app(Settings(command=str(fake_cli.command)), runner=fake_cli.runner())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        response = await client.post(
            "/v1/chat/completions", json=request(model="corporate-model").model_dump(),
        )
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "Готово"
    assert response.json()["model"] == "corporate-model"
    calls = fake_cli.invocations()
    assert len(calls) == 1
    assert "--exclude-tools" in calls[0]["args"]
    assert not Path(calls[0]["cwd"]).exists()


@pytest.mark.asyncio
async def test_terminal_result_metadata_is_not_a_native_tool_call(fake_cli):
    fake_cli.mode.write_text("events:" + json.dumps([
        {"type": "system", "subtype": "init", "tools": [{
            "type": "function_call", "name": "read_file",
        }]},
        {"type": "result", "subtype": "success", "result": "Final text",
         "tool_calls": [{"name": "recorded-tool"}],
         "content": {"type": "function_call", "name": "recorded-tool"}},
    ]))
    assert (await fake_cli.runner().complete(request())).text == "Final text"


@pytest.mark.asyncio
async def test_terminal_permission_denials_still_reject_a_tool_attempt(fake_cli):
    fake_cli.mode.write_text("events:" + json.dumps([
        {"type": "result", "subtype": "success", "result": "Partial text",
         "permission_denials": [{"tool_name": "read_file", "tool_input": {"path": "private"}}]},
    ]))
    with pytest.raises(ApiError) as error:
        await fake_cli.runner().complete(request())
    assert error.value.code == "unexpected_native_tools"
    call = fake_cli.invocations()[0]
    await assert_process_stopped(call["pid"])
    assert not Path(call["cwd"]).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("in_assistant", [False, True])
async def test_literal_tool_json_text_is_an_answer_not_an_event(fake_cli, in_assistant):
    text = '{"type":"tool_use","name":"read_file","input":{"path":"file"}}'
    events = []
    if in_assistant:
        events.append({"type": "assistant", "message": {"content": [
            {"type": "text", "text": text},
        ]}})
    events.append({"type": "result", "subtype": "success", "result": "" if in_assistant else text})
    fake_cli.mode.write_text("events:" + json.dumps(events))
    assert (await fake_cli.runner().complete(request())).text == text


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [
    "Plain assistant text", {"text": "Plain assistant text"},
    [{"type": "thinking", "text": "Private reasoning"},
     {"type": "output_text", "text": "Plain assistant text"}],
])
async def test_assistant_string_and_text_object_fallbacks(fake_cli, content):
    fake_cli.mode.write_text("events:" + json.dumps([
        {"type": "assistant", "message": {"model": "requested-model", "content": content}},
        {"type": "result", "subtype": "success"},
    ]))
    result = await fake_cli.runner().complete(request(model="requested-model"))
    assert result.text == "Plain assistant text"
    assert result.model == "requested-model"


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["output", "response"])
@pytest.mark.parametrize("content", [
    "Native terminal text", [{"type": "output_text", "text": "Native terminal text"}],
])
async def test_terminal_output_and_response_text_aliases(fake_cli, field, content):
    fake_cli.mode.write_text("events:" + json.dumps([
        {"type": "result", "subtype": "success", field: content},
    ]))
    assert (await fake_cli.runner().complete(request())).text == "Native terminal text"


@pytest.mark.asyncio
async def test_provider_error_in_string_content_is_not_returned_as_success(fake_cli):
    fake_cli.mode.write_text("events:" + json.dumps([
        {"type": "assistant", "message": {
            "content": "[API Error: private-provider-detail]", "stop_reason": None,
            "usage": {"input_tokens": 0, "output_tokens": 0},
        }},
        {"type": "result", "subtype": "success", "result": ""},
    ]))
    with pytest.raises(ApiError) as error:
        await fake_cli.runner().complete(request())
    assert error.value.code == "cli_provider_error"
    assert error.value.status_code == 502
    assert "private-provider-detail" not in str(error.value)
    assert not Path(fake_cli.invocations()[0]["cwd"]).exists()


@pytest.mark.asyncio
async def test_tool_event_guard_checks_final_line_without_newline(fake_cli):
    fake_cli.mode.write_text("tool-no-newline")
    with pytest.raises(ApiError) as error:
        await fake_cli.runner().complete(request())
    assert error.value.code == "unexpected_native_tools"


def process_running(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # Linux containers can leave killed orphan zombies until their init reaps them.
    stat = Path(f"/proc/{pid}/stat")
    if stat.is_file():
        try:
            return stat.read_text().split(")", 1)[1].split()[0] != "Z"
        except FileNotFoundError:
            return False
    return True


async def assert_process_stopped(pid):
    async with asyncio.timeout(2):
        while process_running(pid):
            await asyncio.sleep(0.01)


async def wait_for_file(path):
    async with asyncio.timeout(2):
        while not path.exists():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_timeout_kills_cli_and_its_process_group(fake_cli):
    fake_cli.mode.write_text("sleep")
    with pytest.raises(ApiError) as error:
        await fake_cli.runner(timeout_seconds=0.3).complete(request())
    assert error.value.code == "cli_timeout"
    assert error.value.status_code == 504
    call = fake_cli.invocations()[0]
    await assert_process_stopped(call["pid"])
    await assert_process_stopped(int(fake_cli.child_pid.read_text()))
    assert not Path(call["cwd"]).exists()


@pytest.mark.asyncio
async def test_cancellation_kills_cli_and_its_process_group(fake_cli):
    fake_cli.mode.write_text("sleep")
    task = asyncio.create_task(fake_cli.runner().complete(request()))
    try:
        await wait_for_file(fake_cli.child_pid)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    call = fake_cli.invocations()[0]
    await assert_process_stopped(call["pid"])
    await assert_process_stopped(int(fake_cli.child_pid.read_text()))
    assert not Path(call["cwd"]).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("version,expected", [
    ("26.11.141", "26.11.141"),
    ("0.22.0", "0.22.0"),
    ("QwenCode 0.22.0", "QwenCode 0.22.0"),
    ("native startup banner\n\x1b[32mGigaCode 26.11.141\x1b[0m\n", "GigaCode 26.11.141"),
])
async def test_version_is_diagnostic_and_does_not_gate_requests(
    fake_cli, monkeypatch, version, expected,
):
    fake_cli.version.write_text(version)
    monkeypatch.setenv("GIGACODE_API_CLI_VERSION", "0.22.0")
    settings = Settings.from_env({"command": str(fake_cli.command)})
    assert "cli_version" not in settings.model_dump()
    runner = CliRunner(settings)
    result = await runner.complete(request())
    assert result.text == "Готово"
    capabilities = await runner.capabilities()
    assert capabilities["cli_version"] == expected
    assert capabilities["profile"] == "gigacode-headless"
    assert capabilities["help_available"] is True
    assert "--safe-mode" in capabilities["cli_flags"]


@pytest.mark.asyncio
async def test_version_and_help_can_be_printed_to_stderr(fake_cli):
    fake_cli.probe_options.write_text(json.dumps({"version_stderr": True, "help_stderr": True}))
    capabilities = await fake_cli.runner().capabilities()
    assert capabilities["cli_version"] == "26.11.141"
    assert capabilities["help_available"] is True
    assert not fake_cli.capture.exists()


@pytest.mark.asyncio
async def test_nonzero_version_probe_stops_before_model_request(fake_cli):
    fake_cli.probe_options.write_text('{"version_code":7}')
    fake_cli.version.write_text("private-token-do-not-expose")
    with pytest.raises(ApiError) as error:
        await fake_cli.runner().complete(request())
    assert error.value.code == "cli_unavailable"
    assert error.value.status_code == 503
    assert "private-token" not in str(error.value)
    assert not fake_cli.capture.exists()


@pytest.mark.asyncio
async def test_legacy_cli_uses_portal_flags_and_keeps_system_history_and_effort(fake_cli):
    fake_cli.help.write_text(_CORE_HELP + " --model")
    messages = [
        {"role": "system", "content": "System: retain @literal and answer in Russian"},
        {"role": "user", "content": "First question @/etc/passwd"},
        {"role": "assistant", "content": "Previous answer"},
        {"role": "user", "content": "Continue"},
    ]
    runner = fake_cli.runner()
    result = await runner.complete(request(
        messages=messages, model="corporate-model", reasoning_effort="high",
    ))
    assert result.text == "Готово"
    assert result.model == "corporate-model"
    call = fake_cli.invocations()[0]
    assert set(arg.split("=", 1)[0] for arg in call["args"] if arg.startswith("--")) == {
        "--output-format", "--exclude-tools", "--max-session-turns", "--model",
    }
    assert call["args"][call["args"].index("--output-format") + 1] == "stream-json"
    assert call["args"][call["args"].index("--max-session-turns") + 1] == "1"
    excluded = set(call["args"][call["args"].index("--exclude-tools") + 1].split(","))
    assert {"shell", "write", "write_todos", "task", "tool_call"} <= excluded
    assert "@" not in call["prompt"]
    transcript_start = call["prompt"].index('[{"role":')
    transcript, _ = json.JSONDecoder().raw_decode(call["prompt"][transcript_start:])
    assert transcript == messages
    assert call["config"]["model"]["reasoningEffort"] == "high"
    assert call["config"]["model"]["generationConfig"]["reasoning"] == {"effort": "high"}
    workspace_name = Path(call["cwd"]).name
    assert call["config"]["mcp"]["allowed"] == [workspace_name]
    assert set(call["project_settings"]) == {".qwen", ".gigacode"}
    for settings in call["project_settings"].values():
        assert settings["mcp"]["allowed"] == [workspace_name]
    capabilities = await runner.capabilities()
    assert capabilities["messages_transport"] == "json_transcript"


@pytest.mark.asyncio
@pytest.mark.parametrize("help_text,help_code", [("", 0), ("Usage: gigacode", 0), (_FULL_HELP, 7)])
async def test_unavailable_help_falls_back_to_portal_command(fake_cli, help_text, help_code):
    fake_cli.help.write_text(help_text)
    fake_cli.probe_options.write_text(json.dumps({"help_code": help_code}))
    runner = fake_cli.runner()
    result = await runner.complete(request(model="requested-model"))
    assert result.model == "requested-model"
    call = fake_cli.invocations()[0]
    flags = {arg.split("=", 1)[0] for arg in call["args"] if arg.startswith("--")}
    assert flags == {"--output-format", "--exclude-tools", "--max-session-turns", "--model"}
    capabilities = await runner.capabilities()
    assert capabilities["help_available"] is False
    assert capabilities["cli_flags"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("help_mode", ["sleep", "oversize"])
async def test_bounded_help_failure_falls_back_without_blocking_model(fake_cli, help_mode):
    fake_cli.probe_options.write_text(json.dumps({"help_mode": help_mode}))
    # Leave room for interpreter startup on macOS; the fake help sleeps for 60s.
    runner = fake_cli.runner(probe_timeout_seconds=2, max_output_bytes=1024)
    result = await asyncio.wait_for(runner.complete(request()), timeout=10)
    assert result.text == "Готово"
    call = fake_cli.invocations()[0]
    flags = {arg.split("=", 1)[0] for arg in call["args"] if arg.startswith("--")}
    assert flags == {"--output-format", "--exclude-tools", "--max-session-turns"}


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_flag", _CORE_HELP.split())
async def test_incomplete_help_does_not_block_or_drop_portal_flags(fake_cli, missing_flag):
    fake_cli.help.write_text(_FULL_HELP.replace(missing_flag, ""))
    runner = fake_cli.runner()
    result = await runner.complete(request())
    assert result.text == "Готово"
    call = fake_cli.invocations()[0]
    flags = {arg.split("=", 1)[0] for arg in call["args"] if arg.startswith("--")}
    assert set(_CORE_HELP.split()) <= flags
    assert call["args"][call["args"].index("--exclude-tools") + 1]
    capabilities = await runner.capabilities()
    assert capabilities["help_available"] is True
    assert missing_flag not in capabilities["cli_flags"]


@pytest.mark.asyncio
async def test_model_override_is_forwarded_even_when_hidden_from_help(fake_cli):
    fake_cli.help.write_text(_CORE_HELP)
    runner = fake_cli.runner()
    result = await runner.complete(request(model="requested-model"))
    assert result.model == "requested-model"
    assert "--model=requested-model" in fake_cli.invocations()[0]["args"]
    assert (await runner.capabilities())["model"] is True
    assert (await runner.complete(request())).model == "native-model"


@pytest.mark.asyncio
async def test_corporate_cli_hidden_exclude_tools_returns_success_through_http(fake_cli):
    fake_cli.version.write_text("26.11.141")
    fake_cli.help.write_text("--help --version --output-format --max-session-turns --model")
    runner = fake_cli.runner()
    app = create_app(Settings(command=str(fake_cli.command)), runner=runner)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        capabilities = await client.get("/v1/capabilities")
        assert capabilities.status_code == 200
        assert capabilities.json()["cli_version"] == "26.11.141"
        assert "--exclude-tools" not in capabilities.json()["cli_flags"]
        completion = await client.post(
            "/v1/chat/completions", json=request(model="corporate-model").model_dump(),
        )
        assert completion.status_code == 200
        assert completion.json()["choices"][0]["message"]["content"] == "Готово"
        assert completion.json()["model"] == "corporate-model"
    call = fake_cli.invocations()[0]
    assert "--exclude-tools" in call["args"]
    excluded = set(call["args"][call["args"].index("--exclude-tools") + 1].split(","))
    assert {"shell", "write", "write_file", "run_shell_command", "read_file"} <= excluded
    assert "--max-session-turns" in call["args"]
    assert "--safe-mode" not in call["args"]
    assert "--max-tool-calls" not in call["args"]


@pytest.mark.asyncio
@pytest.mark.parametrize("message,stdout", [
    ("Unknown argument: exclude-tools", False),
    ("Unknown arguments: exclude-tools, unrelated-option", False),
    ("Unknown option '--exclude-tools'", False),
    ("error: unrecognized arguments: '--exclude-tools'", False),
    ("\x1b[31m[error] Unknown options: --exclude-tools\x1b[0m", False),
    ("Unknown argument: exclude-tools", True),
])
async def test_real_flag_rejection_is_reported_without_retry_or_raw_output(
    fake_cli, message, stdout,
):
    fake_cli.help.write_text("--output-format --max-session-turns")
    fake_cli.mode.write_text("option-error:" + json.dumps({"message": message, "stdout": stdout}))
    with pytest.raises(ApiError) as error:
        await fake_cli.runner().complete(request())
    assert error.value.code == "unsupported_cli_features"
    assert error.value.status_code == 503
    assert "--exclude-tools" in str(error.value)
    assert "private-token" not in str(error.value)
    calls = fake_cli.invocations()
    assert len(calls) == 1
    assert "--exclude-tools" in calls[0]["args"]
    assert not Path(calls[0]["cwd"]).exists()


@pytest.mark.asyncio
async def test_actual_hidden_model_flag_rejection_is_an_explicit_parameter_error(fake_cli):
    fake_cli.help.write_text(_CORE_HELP)
    fake_cli.mode.write_text("option-error:" + json.dumps({
        "message": "error: unrecognized arguments: '--model=requested-model'",
    }))
    with pytest.raises(ApiError) as error:
        await fake_cli.runner().complete(request(model="requested-model"))
    assert error.value.code == "unsupported_parameter"
    assert error.value.status_code == 400
    assert error.value.param == "model"
    assert "private-token" not in str(error.value)
    assert "requested-model" not in str(error.value)
    calls = fake_cli.invocations()
    assert len(calls) == 1
    assert "--model=requested-model" in calls[0]["args"]


@pytest.mark.asyncio
@pytest.mark.parametrize("message", [
    "Unknown option: --unrelated-option",
    "Unknown option: --mysterious-model",
    "Provider says Unknown argument: exclude-tools",
])
async def test_unrelated_diagnostic_does_not_invent_launcher_option_rejection(fake_cli, message):
    fake_cli.mode.write_text("option-error:" + json.dumps({"message": message}))
    with pytest.raises(ApiError) as error:
        await fake_cli.runner().complete(request(model="requested-model"))
    assert error.value.code == "cli_request_failed"
    assert error.value.status_code == 502
    assert "private-token" not in str(error.value)
    assert message not in str(error.value)
    assert len(fake_cli.invocations()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["openai", "qwen-oauth"])
async def test_unknown_native_default_does_not_invent_upstream_model(
    fake_cli, monkeypatch, protocol,
):
    monkeypatch.setattr(runner_module, "load_native_settings", lambda _settings: {
        "security": {"auth": {"selectedType": protocol}},
    })
    runner = fake_cli.runner()
    assert await runner.models() == []
    result = await runner.complete(request(reasoning_effort="medium"))
    assert result.model == "native-model"
    call = fake_cli.invocations()[0]
    assert not any(arg.startswith("--model") for arg in call["args"])
    assert "name" not in call["config"]["model"]


@pytest.mark.asyncio
async def test_bad_effort_is_rejected_before_launch(fake_cli):
    with pytest.raises(ApiError) as error:
        await fake_cli.runner().complete(request(reasoning_effort="imaginary"))
    assert error.value.param == "reasoning_effort"
    assert not fake_cli.capture.exists()


def test_native_settings_load_user_and_server_overrides_but_never_cwd(tmp_path, monkeypatch):
    home = tmp_path / "qwen-home"
    home.mkdir()
    (home / "settings.json").write_text(json.dumps({
        "model": {"name": "user-model"}, "modelProviders": {"openai": [{"id": "user"}]},
    }))
    defaults = tmp_path / "defaults.json"
    defaults.write_text(json.dumps({"model": {"name": "default", "reasoningEffort": "low"}}))
    system = tmp_path / "system.json"
    system.write_text(json.dumps({"model": {"name": "system-model"}}))
    override = tmp_path / "api-settings.json"
    override.write_text(json.dumps({"modelProviders": {"anthropic": [{"id": "override"}]}}))
    cwd = tmp_path / "project"
    (cwd / ".qwen").mkdir(parents=True)
    (cwd / ".qwen/settings.json").write_text('{"model":{"name":"must-not-load"}}')
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("QWEN_HOME", str(home))
    monkeypatch.setenv("QWEN_CODE_SYSTEM_DEFAULTS_PATH", str(defaults))
    monkeypatch.setenv("QWEN_CODE_SYSTEM_SETTINGS_PATH", str(system))
    loaded = load_native_settings(Settings(command="qwen", settings_file=override))
    assert loaded["model"] == {"name": "system-model", "reasoningEffort": "low"}
    assert loaded["modelProviders"] == {"anthropic": [{"id": "override"}]}


@pytest.mark.parametrize("command,profile,protocol", [
    ("/opt/corporate/bin/gigacode", ".gigacode", "openai"),
    ("/opt/qwen/bin/qwen", ".qwen", "anthropic"),
])
def test_native_settings_use_only_the_selected_cli_home(
    tmp_path, monkeypatch, command, profile, protocol,
):
    for dirname, auth in ((".gigacode", "openai"), (".qwen", "anthropic")):
        directory = tmp_path / dirname
        directory.mkdir()
        (directory / "settings.json").write_text(json.dumps({
            "security": {"auth": {"selectedType": auth}},
            "model": {"name": dirname + "-model"},
            "modelProviders": {auth: [{"id": dirname + "-model"}]},
        }))
    project = tmp_path / "project"
    for dirname in (".gigacode", ".qwen"):
        directory = project / dirname
        directory.mkdir(parents=True)
        (directory / "settings.json").write_text('{"model":{"name":"project-must-not-load"}}')
    monkeypatch.chdir(project)
    monkeypatch.setenv("GIGACODE_HOME", str(tmp_path / ".gigacode"))
    monkeypatch.setenv("QWEN_HOME", str(tmp_path / ".qwen"))
    for name in ("QWEN_CODE_SYSTEM_SETTINGS_PATH", "QWEN_CODE_SYSTEM_DEFAULTS_PATH"):
        monkeypatch.delenv(name, raising=False)
    read_settings = runner_module._read_settings
    visited = []

    def read_local_only(path):
        visited.append(path)
        return read_settings(path) if path.is_relative_to(tmp_path) else {}

    monkeypatch.setattr(runner_module, "_read_settings", read_local_only)
    loaded = load_native_settings(Settings(command=command))
    assert loaded["security"]["auth"]["selectedType"] == protocol
    assert loaded["model"]["name"] == profile + "-model"
    assert loaded["modelProviders"] == {protocol: [{"id": profile + "-model"}]}
    other_profile = ".qwen" if profile == ".gigacode" else ".gigacode"
    assert tmp_path / other_profile / "settings.json" not in visited
    assert not any(path.is_relative_to(project) for path in visited)
    if profile == ".gigacode":
        assert not any("qwen-code" in str(path) or "QwenCode" in str(path) for path in visited)


@pytest.mark.asyncio
async def test_legacy_workspace_receives_only_selected_native_auth_snapshot(fake_cli, monkeypatch):
    fake_cli.help.write_text(_CORE_HELP + " --model")
    native = {
        "security": {"auth": {"selectedType": "openai"}},
        "model": {"name": "corporate-model", "baseUrl": "https://corporate.invalid/v1"},
        "modelProviders": {"openai": [{"id": "corporate-model"}]},
        "mcp": {"allowed": ["old-server"]},
    }
    monkeypatch.setattr(runner_module, "load_native_settings", lambda _settings: native)
    await fake_cli.runner().complete(request(reasoning_effort="high"))
    call = fake_cli.invocations()[0]
    for settings in call["project_settings"].values():
        assert settings == call["config"]
        assert settings["security"]["auth"]["selectedType"] == "openai"
        assert settings["model"]["name"] == "corporate-model"
        assert settings["model"]["baseUrl"] == "https://corporate.invalid/v1"
    assert native["mcp"]["allowed"] == ["old-server"]
    assert "reasoningEffort" not in native["model"]


def test_configuration_ignores_parent_env_and_dotenv(tmp_path, monkeypatch):
    for key in os.environ:
        if key.startswith("GIGACODE_API_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("KB_GIGACODE_COMMAND", "must-not-use-parent")
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("GIGACODE_API_COMMAND=must-not-read-dotenv\n")
    assert Settings.from_env().command == "qwen"
    monkeypatch.setenv("GIGACODE_API_COMMAND", "standalone-command")
    monkeypatch.setenv("GIGACODE_API_MAX_CONCURRENCY", "3")
    settings = Settings.from_env()
    assert settings.command == "standalone-command"
    assert settings.max_concurrency == 3


def test_package_imports_without_parent_repository_on_pythonpath(tmp_path):
    source = Path(runner_module.__file__).resolve().parents[1]
    environment = {**os.environ, "PYTHONPATH": str(source)}
    outcome = subprocess.run(
        [sys.executable, "-c", "import sys; import gigacode_api.api, gigacode_api.runner; "
         "assert not any(k.startswith(('corporate_kb', 'portal_agents', 'gigacode_graph')) "
         "for k in sys.modules)"],
        cwd=tmp_path, env=environment, capture_output=True, text=True, check=False,
    )
    assert outcome.returncode == 0, outcome.stderr
