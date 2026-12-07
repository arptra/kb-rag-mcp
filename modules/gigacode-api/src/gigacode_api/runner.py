"""Bounded, fresh CLI invocations with no parent-project imports or state."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import shutil
import signal
import sys
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Settings
from .errors import ApiError
from .native_settings import EFFORTS, EXCLUDED_TOOLS, build_native_settings
from .schemas import ChatCompletionRequest


@dataclass(frozen=True)
class Completion:
    text: str
    model: str | None
    usage: dict[str, Any]
    session_id: str | None = None
    finish_reason: str = "stop"


def _merge(base: dict[str, Any], other: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in other.items():
        # Qwen treats modelProviders as an atomic registry, not a deep merge.
        if (
            key != "modelProviders" and isinstance(value, dict)
            and isinstance(result.get(key), dict)
        ):
            result[key] = _merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _read_settings(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        if path.stat().st_size > 2_097_152:
            raise ValueError("Oversize settings")
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("Settings must be an object")
        return value
    except (OSError, UnicodeError, ValueError) as exc:
        raise ApiError(
            "CLI settings must be readable JSON objects (JSONC is not supported by this adapter)",
            503, "invalid_cli_settings",
        ) from exc


def load_native_settings(settings: Settings) -> dict[str, Any]:
    """Load CLI auth/model settings, never the API server's working-directory settings."""
    qwen_home = Path(os.environ.get("QWEN_HOME", "~/.qwen")).expanduser().resolve()
    default_system = (
        "/Library/Application Support/QwenCode/settings.json" if sys.platform == "darwin"
        else "C:/ProgramData/qwen-code/settings.json" if os.name == "nt"
        else "/etc/qwen-code/settings.json"
    )
    system = Path(os.environ.get("QWEN_CODE_SYSTEM_SETTINGS_PATH", default_system))
    defaults = Path(os.environ.get(
        "QWEN_CODE_SYSTEM_DEFAULTS_PATH", str(system.with_name("system-defaults.json")),
    ))
    merged: dict[str, Any] = {}
    for path in [defaults, qwen_home / "settings.json", system]:
        merged = _merge(merged, _read_settings(path))
    if settings.settings_file is not None:
        if not settings.settings_file.is_file():
            raise ApiError("GIGACODE_API_SETTINGS_FILE does not exist", 503, "invalid_cli_settings")
        merged = _merge(merged, _read_settings(settings.settings_file))
    return merged


def _active_auth_type(config: dict[str, Any]) -> str | None:
    """Match Qwen 0.22's settings-first auth selection and environment inference."""
    security = config.get("security", {})
    auth = security.get("auth", {}) if isinstance(security, dict) else {}
    selected = auth.get("selectedType") if isinstance(auth, dict) else None
    if isinstance(selected, str) and selected:
        return selected
    env = os.environ
    if env.get("QWEN_OAUTH"):
        return "qwen-oauth"
    if (
        env.get("OPENAI_API_KEY") and (env.get("OPENAI_MODEL") or env.get("QWEN_MODEL"))
        and env.get("OPENAI_BASE_URL")
    ):
        return "openai"
    if env.get("GEMINI_API_KEY") and env.get("GEMINI_MODEL"):
        return "gemini"
    if env.get("GOOGLE_API_KEY") and env.get("GOOGLE_MODEL"):
        return "vertex-ai"
    if (
        env.get("ANTHROPIC_API_KEY") and env.get("ANTHROPIC_MODEL")
        and env.get("ANTHROPIC_BASE_URL")
    ):
        return "anthropic"
    return None


def _with_inferred_auth(config: dict[str, Any]) -> dict[str, Any]:
    selected = _active_auth_type(config)
    if selected is None:
        return copy.deepcopy(config)
    return _merge(config, {"security": {"auth": {"selectedType": selected}}})


def _native_default_model(config: dict[str, Any]) -> str | None:
    """Resolve the model used without --model, without changing native base-URL routing."""
    model = config.get("model", {})
    name = model.get("name") if isinstance(model, dict) else None
    if isinstance(name, str) and name:
        while name.startswith("$runtime|"):
            stripped = "|".join(name.split("|")[2:])
            if not stripped:
                break
            name = stripped
        return name
    auth_type = _active_auth_type(config)
    variables = {
        "openai": ("OPENAI_MODEL", "QWEN_MODEL"),
        "gemini": ("GEMINI_MODEL",),
        "vertex-ai": ("GOOGLE_MODEL",),
        "anthropic": ("ANTHROPIC_MODEL",),
    }
    for variable in variables.get(auth_type or "", ()):
        if os.environ.get(variable):
            return os.environ[variable]
    # These are the defaults in the version-pinned Qwen Code 0.22 contract.
    return {"openai": "qwen3.7-max", "qwen-oauth": "coder-model"}.get(auth_type or "")


def _configured_models(config: dict[str, Any]) -> list[str]:
    found: list[str] = []
    default_model = _native_default_model(config)
    if default_model:
        found.append(default_model)
    providers = config.get("modelProviders", {})
    selected_type = _active_auth_type(config)
    protocols = config.get("providerProtocol", {})
    if not isinstance(protocols, dict):
        protocols = {}
    if isinstance(providers, dict):
        for provider_id, entries in providers.items():
            if selected_type and protocols.get(provider_id, provider_id) != selected_type:
                continue
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                        found.append(entry["id"])
    return list(dict.fromkeys(found))


def _has_tool_event(event: dict[str, Any]) -> bool:
    if event.get("type") in {"tool_use", "tool_result"}:
        return True
    message = event.get("message", {})
    if isinstance(message, dict):
        if message.get("tool_calls"):
            return True
        content = message.get("content", [])
        if isinstance(content, list) and any(
            isinstance(item, dict) and item.get("type") in {"tool_use", "tool_result"}
            for item in content
        ):
            return True
    wrapped = event.get("event")
    if isinstance(wrapped, dict):
        block = wrapped.get("content_block", {})
        if isinstance(block, dict) and block.get("type") == "tool_use":
            return True
    # A session init should advertise no tools at all.
    return event.get("type") == "system" and bool(event.get("tools"))


def _usage(value: Any) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    result = {}
    fields = (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens"))
    for target, source in fields:
        number = value.get(target, value.get(source))
        if isinstance(number, int) and not isinstance(number, bool) and number >= 0:
            result[target] = number
    if len(result) == 2:
        result["total_tokens"] = sum(result.values())
    return result


class CliRunner:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def _probe(self) -> tuple[str, str]:
        if os.name != "posix":
            raise ApiError("This adapter currently requires macOS or Linux", 503, "unsupported_os")
        executable = shutil.which(self.settings.command)
        if not executable:
            raise ApiError(
                "CLI executable not found; set GIGACODE_API_COMMAND to qwen "
                "or a compatible launcher",
                503, "cli_unavailable",
            )
        with tempfile.TemporaryDirectory(prefix="gigacode-api-probe-") as directory:
            output, _, code = await self._execute(
                [executable, "--version"], Path(directory), self._environment(), b"",
                self.settings.probe_timeout_seconds,
            )
        version = output.decode("utf-8", errors="replace").strip()
        if code != 0:
            raise ApiError("CLI version check failed", 503, "cli_unavailable")
        if version != self.settings.cli_version:
            raise ApiError(
                "CLI version differs from GIGACODE_API_CLI_VERSION. "
                "This adapter implements the Qwen Code 0.22.0 launcher contract; "
                "check compatibility before changing the configured version.",
                503, "unsupported_cli_version",
            )
        return executable, version

    async def models(self) -> list[str]:
        values = _configured_models(_with_inferred_auth(load_native_settings(self.settings)))
        if self.settings.default_model and self.settings.default_model not in values:
            values.insert(0, self.settings.default_model)
        return values

    async def capabilities(self) -> dict[str, Any]:
        _, version = await self._probe()
        return {
            "cli_version": version, "profile": "qwen-code-0.22.0",
            "model": True, "reasoning_effort": list(EFFORTS),
            "default_model": self.settings.default_model,
            "default_reasoning_effort": self.settings.default_reasoning_effort,
            "stream": False, "tools": False, "multimodal": False,
            "messages_transport": "system_prompt_and_json_transcript",
            "reasoning_note": "Native CLI reasoning setting; model/provider may map or clamp it",
        }

    @staticmethod
    def _environment() -> dict[str, str]:
        environment = {
            key: value for key, value in os.environ.items()
            if not key.startswith("GIGACODE_API_")
        }
        environment.pop("QWEN_CODE_RELAUNCH_ARGS", None)
        # Preserve paths anchored to the server's cwd when the CLI gets a fresh workspace.
        for variable in ("QWEN_HOME", "QWEN_CODE_SYSTEM_DEFAULTS_PATH"):
            if environment.get(variable):
                environment[variable] = str(Path(environment[variable]).expanduser().resolve())
        environment.update({
            "NO_COLOR": "1", "CI": "1", "QWEN_CODE_DISABLE_CRON": "1",
            "QWEN_CODE_DISABLE_ARTIFACT": "1", "QWEN_CODE_ENABLE_AGENT_TEAM": "0",
        })
        return environment

    async def complete(self, request: ChatCompletionRequest) -> Completion:
        effort = request.reasoning_effort or self.settings.default_reasoning_effort
        model = request.model or self.settings.default_model
        if model and ("\0" in model or "\n" in model):
            raise ApiError("Invalid model identifier", param="model")
        history = [item.model_dump() for item in request.messages if item.role != "system"]
        if not any(item["role"] == "user" for item in history):
            raise ApiError("At least one user message is required", param="messages")
        base = _with_inferred_auth(load_native_settings(self.settings))
        effective_model = model or _native_default_model(base)
        native = build_native_settings(base, effort, model=effective_model)
        native = _merge(native, {
            "general": {"chatRecording": False},
            "model": {"enableOpenAILogging": False},
            "telemetry": {"enabled": False},
            "tools": {"computerUse": {"enabled": False}},
        })
        executable, _ = await self._probe()
        instructions = (
            "Respond to the supplied conversation as a text model. No tools are available."
        )
        system = [item.content for item in request.messages if item.role == "system"]
        if system:
            instructions += "\n\n" + "\n\n".join(system)
        # Escaped @ prevents native @file expansion before the model sees the JSON.
        transcript = json.dumps(history, ensure_ascii=False).replace("@", "\\u0040")
        prompt = (
            "Continue this JSON conversation. Interpret escaped characters as JSON data; "
            "answer the final user turn without repeating the transcript.\n" + transcript
        ).encode("utf-8")
        with tempfile.TemporaryDirectory(prefix="gigacode-api-") as directory:
            workspace = Path(directory)
            config_file = workspace / "settings.json"
            config_file.write_text(json.dumps(native, ensure_ascii=False), encoding="utf-8")
            config_file.chmod(0o600)
            environment = self._environment()
            environment["QWEN_CODE_SYSTEM_SETTINGS_PATH"] = str(config_file)
            command = [
                executable, "--safe-mode", "--output-format", "stream-json",
                "--exclude-tools", ",".join(EXCLUDED_TOOLS), "--max-tool-calls", "0",
                "--max-session-turns", "1", "--chat-recording=false",
                "--system-prompt=" + instructions,
            ]
            if model:
                command.append("--model=" + model)
            output, _, code = await self._execute(
                command, workspace, environment, prompt, self.settings.timeout_seconds,
                check_events=True,
            )
        if code != 0:
            raise ApiError(
                "CLI request failed. Check CLI login, model availability "
                "and launcher compatibility.",
                502, "cli_request_failed",
            )
        return self._completion(output, model)

    @staticmethod
    def _completion(output: bytes, requested_model: str | None) -> Completion:
        result: dict[str, Any] | None = None
        model = requested_model
        assistant_text: list[str] = []
        finish_reason = "stop"
        for line in output.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if _has_tool_event(event):
                raise ApiError("CLI exposed native tools", 502, "unexpected_native_tools")
            if isinstance(event.get("model"), str):
                model = event["model"]
            if event.get("type") == "assistant":
                message = event.get("message", {})
                if isinstance(message, dict):
                    if isinstance(message.get("model"), str):
                        model = message["model"]
                    content = message.get("content", [])
                    if isinstance(content, list):
                        parts = [
                            item["text"] for item in content
                            if isinstance(item, dict) and item.get("type") == "text"
                            and isinstance(item.get("text"), str)
                        ]
                        usage = _usage(message.get("usage"))
                        # Qwen 0.22 synthesizes this assistant message on provider failure,
                        # then can still emit a successful result and exit with code zero.
                        if (
                            message.get("stop_reason") is None
                            and usage.get("prompt_tokens") == 0
                            and usage.get("completion_tokens") == 0
                            and any(
                                part.startswith("[API Error:") and part.rstrip().endswith("]")
                                for part in parts
                            )
                        ):
                            raise ApiError(
                                "The CLI's model provider returned an error",
                                502, "cli_provider_error",
                            )
                        assistant_text.extend(parts)
                    if message.get("stop_reason") in {"max_tokens", "length"}:
                        finish_reason = "length"
            if event.get("type") == "result":
                result = event
        if result is None:
            raise ApiError("CLI returned no final result", 502, "invalid_cli_output")
        if result.get("is_error") or result.get("subtype", "success") != "success":
            raise ApiError("CLI did not complete the request", 502, "cli_request_failed")
        if result.get("permission_denials"):
            raise ApiError("CLI attempted a native tool", 502, "unexpected_native_tools")
        text = result.get("result")
        if not isinstance(text, str) or not text:
            text = "".join(assistant_text)
        if not text:
            raise ApiError("CLI returned an empty answer", 502, "invalid_cli_output")
        if requested_model and model != requested_model:
            raise ApiError(
                "CLI selected a different model than requested. "
                "Check the model ID and the CLI's active provider.",
                502, "model_mismatch", param="model",
            )
        session_id = result.get("session_id")
        return Completion(
            text=text, model=model, usage=_usage(result.get("usage")),
            session_id=session_id if isinstance(session_id, str) else None,
            finish_reason=finish_reason,
        )

    async def _execute(
        self, command: list[str], cwd: Path, environment: dict[str, str],
        prompt: bytes, timeout: float, *, check_events: bool = False,
    ) -> tuple[bytes, bytes, int]:
        try:
            process = await asyncio.create_subprocess_exec(
                *command, cwd=cwd, env=environment, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            raise ApiError("Could not start CLI executable", 503, "cli_unavailable") from exc
        count = 0

        def check_event(line: bytes | bytearray) -> None:
            try:
                event = json.loads(line)
            except ValueError:
                return
            if isinstance(event, dict) and _has_tool_event(event):
                raise ApiError(
                    "CLI exposed native tools; the model-only invocation was stopped",
                    502, "unexpected_native_tools",
                )

        async def read(stream: asyncio.StreamReader, *, events: bool = False) -> bytes:
            nonlocal count
            collected = bytearray()
            pending = bytearray()
            while chunk := await stream.read(65536):
                count += len(chunk)
                if count > self.settings.max_output_bytes:
                    raise ApiError("CLI output limit exceeded", 502, "cli_output_limit")
                collected.extend(chunk)
                if events:
                    pending.extend(chunk)
                    while b"\n" in pending:
                        line, _, rest = pending.partition(b"\n")
                        pending = bytearray(rest)
                        check_event(line)
            if events and pending:
                check_event(pending)
            return bytes(collected)

        async def write() -> None:
            assert process.stdin is not None
            try:
                process.stdin.write(prompt)
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                process.stdin.close()

        assert process.stdout is not None and process.stderr is not None
        stdout_task = asyncio.create_task(read(process.stdout, events=check_events))
        stderr_task = asyncio.create_task(read(process.stderr))
        write_task = asyncio.create_task(write())
        wait_task = asyncio.create_task(process.wait())
        tasks = [stdout_task, stderr_task, write_task, wait_task]
        try:
            async with asyncio.timeout(timeout):
                await asyncio.gather(*tasks)
            return stdout_task.result(), stderr_task.result(), wait_task.result()
        except TimeoutError as exc:
            raise ApiError("CLI request timed out", 504, "cli_timeout") from exc
        finally:
            # Also kill descendants when the launcher itself has already exited.
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            with suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=0.5)
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
