from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import gigacode_api.runner as runner_module
from gigacode_api.config import Settings
from gigacode_api.errors import ApiError
from gigacode_api.runner import CliRunner, load_native_settings
from gigacode_api.schemas import ChatCompletionRequest

_FAKE_PROGRAM = r'''
import json, os, signal, subprocess, sys, time
from pathlib import Path
capture = Path(CAPTURE_PATH)
mode_file = Path(MODE_PATH)
version = Path(VERSION_PATH)
child_pid = Path(CHILD_PATH)
if '--version' in sys.argv:
    print(version.read_text())
    raise SystemExit(0)
prompt = sys.stdin.read()
config_path = Path(os.environ['QWEN_CODE_SYSTEM_SETTINGS_PATH'])
with capture.open('a') as handle:
    handle.write(json.dumps({
        'pid': os.getpid(), 'cwd': os.getcwd(), 'args': sys.argv[1:], 'prompt': prompt,
        'config_path': str(config_path), 'config': json.loads(config_path.read_text()),
        'config_mode': config_path.stat().st_mode & 0o777,
        'relaunch': os.environ.get('QWEN_CODE_RELAUNCH_ARGS'),
        'qwen_home': os.environ.get('QWEN_HOME'),
        'defaults_path': os.environ.get('QWEN_CODE_SYSTEM_DEFAULTS_PATH'),
    }) + '\n')
mode = mode_file.read_text()
model = next((arg.split('=', 1)[1] for arg in sys.argv if arg.startswith('--model=')),
             'native-model')
if mode == 'nonzero':
    print('private-token-do-not-expose', file=sys.stderr)
    raise SystemExit(7)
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
print(json.dumps({'type': 'system', 'subtype': 'init', 'tools': [], 'model': model}))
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
    child_pid = tmp_path / "child.pid"
    mode.write_text("success")
    version.write_text("fake 1")
    program = _FAKE_PROGRAM
    for placeholder, path in {
        "CAPTURE_PATH": capture, "MODE_PATH": mode, "VERSION_PATH": version,
        "CHILD_PATH": child_pid,
    }.items():
        program = program.replace(placeholder, repr(str(path)))
    script.write_text(f"#!{sys.executable}\n" + program, encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setattr(runner_module, "load_native_settings", lambda _settings: {})

    def make_runner(**options):
        return CliRunner(Settings(command=str(script), cli_version="fake 1", **options))

    def invocations():
        return [json.loads(line) for line in capture.read_text().splitlines()]

    return SimpleNamespace(
        command=script, capture=capture, mode=mode, version=version,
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
    monkeypatch.setenv("QWEN_CODE_SYSTEM_DEFAULTS_PATH", "relative-defaults/settings.json")
    await fake_cli.runner().complete(request())
    call = fake_cli.invocations()[0]
    assert call["qwen_home"] == str(tmp_path / "relative-qwen-home")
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
    {"type": "system", "subtype": "init", "tools": ["read_file"]},
    {"type": "assistant", "message": {"tool_calls": [{"function": {"name": "shell"}}]}},
    {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "shell"}]}},
    {"type": "stream_event", "event": {"type": "content_block_start",
                                         "content_block": {"type": "tool_use", "name": "shell"}}},
])
async def test_tool_event_guard_stops_running_process(fake_cli, event):
    fake_cli.mode.write_text("tool:" + json.dumps(event))
    with pytest.raises(ApiError) as error:
        await fake_cli.runner(timeout_seconds=2).complete(request())
    assert error.value.code == "unexpected_native_tools"
    await assert_process_stopped(fake_cli.invocations()[0]["pid"])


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
async def test_exact_version_is_checked_before_model_launch(fake_cli):
    fake_cli.version.write_text("fake 2")
    with pytest.raises(ApiError) as error:
        await fake_cli.runner().complete(request())
    assert error.value.code == "unsupported_cli_version"
    assert not fake_cli.capture.exists()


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
    loaded = load_native_settings(Settings(settings_file=override))
    assert loaded["model"] == {"name": "system-model", "reasoningEffort": "low"}
    assert loaded["modelProviders"] == {"anthropic": [{"id": "override"}]}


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
