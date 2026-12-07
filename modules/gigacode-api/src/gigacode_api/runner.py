"""Bounded, fresh CLI invocations with no parent-project imports or state."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import re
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


@dataclass(frozen=True)
class CliInfo:
    executable: str
    version: str
    flags: frozenset[str]
    help_available: bool


_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_HELP_FLAG = re.compile(r"(?<![\w-])--[a-z][a-z0-9-]*\b")
_OPTION_ERROR = re.compile(
    r"^(?:(?:error:|\[error\])\s*)?(?:unknown|unrecognized|unrecognised|unsupported)"
    r"\s+(?:arguments?|options?)(?::|\s)\s*(.*)$", re.IGNORECASE,
)


def _rejected_cli_option(output: bytes, errors: bytes, command: list[str]) -> str | None:
    """Return only a passed flag name from an actual parser error, never its raw output."""
    passed = {arg.split("=", 1)[0] for arg in command if arg.startswith("--")}
    text = _ANSI_ESCAPE.sub("", (errors + b"\n" + output).decode("utf-8", errors="replace"))
    for line in text.splitlines():
        match = _OPTION_ERROR.match(line.strip())
        if match:
            for name in re.findall(r"(?<![\w-])(?:--)?([a-z][a-z0-9-]*)(?![\w-])", match[1]):
                option = "--" + str(name)
                if option in passed:
                    return option
    return None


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
    corporate = "gigacode" in Path(settings.command).name.casefold()
    home_variable = "GIGACODE_HOME" if corporate else "QWEN_HOME"
    native_home = Path(os.environ.get(
        home_variable, "~/.gigacode" if corporate else "~/.qwen",
    )).expanduser().resolve()
    default_system = (
        "/Library/Application Support/QwenCode/settings.json" if sys.platform == "darwin"
        else "C:/ProgramData/qwen-code/settings.json" if os.name == "nt"
        else "/etc/qwen-code/settings.json"
    )
    system_path = os.environ.get("QWEN_CODE_SYSTEM_SETTINGS_PATH")
    system = Path(system_path or default_system).expanduser().resolve()
    defaults_path = os.environ.get("QWEN_CODE_SYSTEM_DEFAULTS_PATH")
    defaults = Path(defaults_path or str(system.with_name("system-defaults.json")))
    paths = []
    if not corporate or defaults_path:
        paths.append(defaults.expanduser().resolve())
    paths.append(native_home / "settings.json")
    if not corporate or system_path:
        paths.append(system)
    merged: dict[str, Any] = {}
    for path in paths:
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
    # Forks can change built-in defaults. Leave their choice to the native CLI.
    return None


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
    # Match the portal's event semantics: system/init.tools is a catalogue,
    # not an invocation. Result payloads and literal text may describe tools.
    if event.get("type") == "result":
        return bool(event.get("permission_denials"))
    native_types = {
        "tool_use", "tool_call", "tool_result", "tool_response", "function_call",
        "function_result", "input_json_delta", "response.function_call_arguments.delta",
        "response.function_call_arguments.done",
    }

    def native(value: object) -> bool:
        if isinstance(value, list):
            return any(native(item) for item in value)
        if not isinstance(value, dict):
            return False
        if any(isinstance(label, str) and label in native_types
               for label in (value.get("type"), value.get("subtype"))):
            return True
        if value.get("role") in ("tool", "function"):
            return True
        if any(value.get(key) for key in ("tool_calls", "function_call", "functionCall")):
            return True
        return any(native(value.get(key)) for key in (
            "message", "content", "event", "content_block", "delta", "item", "parts",
        ))

    return native(event)


def _text_parts(content: Any) -> list[str]:
    """Accept textual assistant content used by both CLI variants, without parsing it."""
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [text for item in content for text in _text_parts(item)]
    if (
        isinstance(content, dict) and content.get("type") in (None, "text", "output_text")
        and isinstance(content.get("text"), str)
    ):
        return [content["text"]]
    return []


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

    async def _probe(self) -> CliInfo:
        if os.name != "posix":
            raise ApiError("This adapter currently requires macOS or Linux", 503, "unsupported_os")
        executable = shutil.which(self.settings.command)
        if not executable:
            raise ApiError(
                "CLI executable not found; set GIGACODE_API_COMMAND to gigacode or qwen "
                "or a compatible launcher",
                503, "cli_unavailable",
            )
        with tempfile.TemporaryDirectory(prefix="gigacode-api-probe-") as directory:
            output, errors, code = await self._execute(
                [executable, "--version"], Path(directory), self._environment(), b"",
                self.settings.probe_timeout_seconds,
            )
            if code != 0:
                raise ApiError("CLI version check failed", 503, "cli_unavailable")
            version_output = _ANSI_ESCAPE.sub("", output.decode("utf-8", errors="replace")).strip()
            if not version_output:
                version_output = _ANSI_ESCAPE.sub(
                    "", errors.decode("utf-8", errors="replace"),
                ).strip()
            version = version_output.splitlines()[-1][:300] if version_output else "unknown"
            # Help is not exhaustive: corporate launchers can hide accepted flags.
            # Like the portal, always attempt the established headless arguments.
            # Advertised newer options are positive hints, never a compatibility gate.
            flags: frozenset[str] = frozenset()
            try:
                help_output, help_errors, help_code = await self._execute(
                    [executable, "--help"], Path(directory), self._environment(), b"",
                    self.settings.probe_timeout_seconds,
                )
            except ApiError as exc:
                if exc.code not in {"cli_timeout", "cli_output_limit"}:
                    raise
            else:
                if help_code == 0:
                    help_text = _ANSI_ESCAPE.sub(
                        "", (help_output + b"\n" + help_errors).decode("utf-8", errors="replace"),
                    )
                    flags = frozenset(_HELP_FLAG.findall(help_text))
        return CliInfo(executable, version, flags, bool(flags))

    async def models(self) -> list[str]:
        values = _configured_models(_with_inferred_auth(load_native_settings(self.settings)))
        if self.settings.default_model and self.settings.default_model not in values:
            values.insert(0, self.settings.default_model)
        return values

    async def capabilities(self) -> dict[str, Any]:
        info = await self._probe()
        return {
            "cli_version": info.version, "profile": "gigacode-headless",
            "cli_flags": sorted(info.flags), "help_available": info.help_available,
            "model": True,
            "reasoning_effort": list(EFFORTS),
            "default_model": self.settings.default_model,
            "default_reasoning_effort": self.settings.default_reasoning_effort,
            "stream": False, "tools": False, "multimodal": False,
            "messages_transport": (
                "system_prompt_and_json_transcript" if "--system-prompt" in info.flags
                else "json_transcript"
            ),
            "reasoning_note": (
                "Written to native Qwen-style settings; CLI fork, model and provider "
                "must support these settings and may map or clamp the effort"
            ),
        }

    @staticmethod
    def _environment() -> dict[str, str]:
        environment = {
            key: value for key, value in os.environ.items()
            if not key.startswith("GIGACODE_API_")
        }
        environment.pop("QWEN_CODE_RELAUNCH_ARGS", None)
        # Preserve paths anchored to the server's cwd when the CLI gets a fresh workspace.
        for variable in ("QWEN_HOME", "GIGACODE_HOME", "QWEN_CODE_SYSTEM_DEFAULTS_PATH"):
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
        if not any(item.role == "user" for item in request.messages):
            raise ApiError("At least one user message is required", param="messages")
        info = await self._probe()
        has_system_prompt = "--system-prompt" in info.flags
        history = [
            item.model_dump() for item in request.messages
            if not has_system_prompt or item.role != "system"
        ]
        base = _with_inferred_auth(load_native_settings(self.settings))
        effective_model = model or _native_default_model(base)
        native = build_native_settings(base, effort, model=effective_model)
        native = _merge(native, {
            "general": {"chatRecording": False},
            "model": {"enableOpenAILogging": False},
            "telemetry": {"enabled": False},
            "tools": {"computerUse": {"enabled": False}},
        })
        instructions = (
            "Respond to the supplied conversation as a text model. No tools are available."
        )
        system = [item.content for item in request.messages if item.role == "system"]
        if system and has_system_prompt:
            instructions += "\n\n" + "\n\n".join(system)
        # Escaped @ prevents native @file expansion before the model sees the JSON.
        transcript = json.dumps(history, ensure_ascii=False).replace("@", "\\u0040")
        prompt = (
            ("" if has_system_prompt else instructions + "\n\n")
            + "Continue this JSON conversation. Interpret escaped characters as JSON data; "
            "answer the final user turn without repeating the transcript.\n" + transcript
        ).encode("utf-8")
        with tempfile.TemporaryDirectory(prefix="gigacode-api-") as directory:
            workspace = Path(directory)
            native = _merge(native, {"mcp": {"allowed": [workspace.name]}})
            config_file = workspace / "settings.json"
            config_file.write_text(json.dumps(native, ensure_ascii=False), encoding="utf-8")
            config_file.chmod(0o600)
            # The working portal uses a fresh .gigacode project allowlist. Keep
            # the equivalent Qwen location for upstream CLI compatibility. Both
            # snapshots come from the selected CLI's own native configuration.
            for name in (".gigacode", ".qwen"):
                project_settings = workspace / name
                project_settings.mkdir(mode=0o700)
                project_file = project_settings / "settings.json"
                project_file.write_text(json.dumps(native, ensure_ascii=False), encoding="utf-8")
                project_file.chmod(0o600)
            environment = self._environment()
            environment["QWEN_CODE_SYSTEM_SETTINGS_PATH"] = str(config_file)
            command = [
                info.executable, "--output-format", "stream-json",
                "--exclude-tools", ",".join(EXCLUDED_TOOLS), "--max-session-turns", "1",
            ]
            if "--safe-mode" in info.flags:
                command.append("--safe-mode")
            if "--max-tool-calls" in info.flags:
                command.extend(("--max-tool-calls", "0"))
            if "--chat-recording" in info.flags:
                command.append("--chat-recording=false")
            if has_system_prompt:
                command.append("--system-prompt=" + instructions)
            if model:
                command.append("--model=" + model)
            output, errors, code = await self._execute(
                command, workspace, environment, prompt, self.settings.timeout_seconds,
                check_events=True,
            )
        if code != 0:
            rejected = _rejected_cli_option(output, errors, command)
            if rejected == "--model":
                raise ApiError(
                    "CLI rejected --model; omit model and clear GIGACODE_API_DEFAULT_MODEL "
                    "to use its native default",
                    400, "unsupported_parameter", param="model",
                )
            if rejected:
                raise ApiError(
                    f"CLI rejected launcher option {rejected}. Set GIGACODE_API_COMMAND "
                    "to the same executable used by the working portal.",
                    503, "unsupported_cli_features",
                )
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
                raise ApiError("CLI emitted a native tool event", 502, "unexpected_native_tools")
            if isinstance(event.get("model"), str):
                model = event["model"]
            if event.get("type") == "assistant":
                message = event.get("message", {})
                if isinstance(message, dict):
                    if isinstance(message.get("model"), str):
                        model = message["model"]
                    parts = _text_parts(message.get("content"))
                    if parts:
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
        text = next((
            text for key in ("result", "output", "response")
            if (text := "".join(_text_parts(result.get(key))))
        ), "".join(assistant_text))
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
                    "CLI emitted a native tool event; the model-only invocation was stopped",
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
