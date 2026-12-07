"""Per-request Qwen settings, without changing the user's CLI configuration.

The contract follows Qwen Code 0.22's ``/effort`` semantics. Provider adapters
may map or clamp a tier; it is not a guaranteed number of reasoning tokens.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from .errors import ApiError

EFFORTS = ("low", "medium", "high", "xhigh", "max")

# Qwen's exclude-tools does NOT treat '*' as a wildcard for native tools.
# Keep the actual names, plus the old read-many name used by GigaCode forks.
# The runner also sets max-tool-calls=0 when advertised by the installed CLI.
EXCLUDED_TOOLS = (
    "edit", "write_file", "read_file", "zoom_image", "grep_search", "glob",
    "run_shell_command", "todo_write", "save_memory", "agent", "skill",
    "exit_plan_mode", "enter_plan_mode", "web_fetch", "web_search", "image_gen",
    "list_directory", "lsp", "ask_user_question", "cron_create", "cron_list",
    "cron_delete", "loop_wakeup", "create_sub_session", "list_agents", "task_stop",
    "task_create", "task_update", "task_list", "team_create", "team_delete",
    "team_plan_approval", "send_message", "structured_output", "monitor",
    "notebook_edit", "tool_search", "read_mcp_resource", "enter_worktree",
    "exit_worktree", "workflow", "artifact", "record_artifact", "get_goal",
    "update_goal", "display_image", "read_many_files", "shell", "write",
    "write_todos", "task", "tool_call",
)

_REASONING_FIELDS = frozenset({
    "reasoning", "reasoning_effort", "thinking", "thinking_budget", "enable_thinking",
    "thinkingConfig", "thinking_config", "output_config", "chat_template_kwargs",
})
_CANONICAL_REASONING_PROTOCOLS = frozenset({"anthropic", "gemini", "vertex-ai"})


def _unsupported(message: str) -> ApiError:
    return ApiError(
        message, code="unsupported_reasoning_configuration", param="reasoning_effort",
    )


def _mapping(parent: dict[str, Any], key: str) -> dict[str, Any]:
    value = parent.setdefault(key, {})
    if not isinstance(value, dict):
        raise _unsupported(f"Native CLI {key} must be a JSON object to override reasoning effort")
    return value


def _patch_generation(config: dict[str, Any], effort: str, protocol: str | None) -> None:
    extra = config.get("extra_body")
    if extra is not None:
        if not isinstance(extra, dict):
            raise _unsupported("Native generationConfig.extra_body must be a JSON object")
        if _REASONING_FIELDS.intersection(extra):
            raise _unsupported(
                "Native generationConfig.extra_body overrides reasoning. Remove its thinking/"
                "reasoning fields before supplying reasoning_effort through the API."
            )

    sampling = config.get("samplingParams")
    if sampling is not None:
        if not isinstance(sampling, dict):
            raise _unsupported("Native generationConfig.samplingParams must be a JSON object")
        if not sampling:
            # Even {} is truthy in JavaScript and suppresses OpenAI reasoning injection.
            config.pop("samplingParams")
        elif protocol not in _CANONICAL_REASONING_PROTOCOLS:
            raise _unsupported(
                "Native OpenAI-compatible samplingParams can suppress or override /effort. "
                "Remove samplingParams from the active model configuration before supplying "
                "reasoning_effort, or omit reasoning_effort to retain the native settings."
            )
        elif _REASONING_FIELDS.intersection(sampling):
            raise _unsupported(
                "Native samplingParams contains provider-specific thinking/reasoning fields. "
                "Remove those fields before supplying reasoning_effort through the API."
            )

    reasoning = config.get("reasoning")
    if reasoning is not None and reasoning is not False and not isinstance(reasoning, dict):
        raise _unsupported("Native generationConfig.reasoning must be an object or false")
    # An explicit API effort deliberately re-enables previously disabled reasoning.
    config["reasoning"] = {**(reasoning if isinstance(reasoning, dict) else {}), "effort": effort}


def build_native_settings(
    base: dict[str, Any], effort: str | None, *, model: str | None = None,
) -> dict[str, Any]:
    """Return an independent settings snapshot with the requested effort applied.

    ``base`` is the caller's merged native settings (including auth/providers).
    The caller stores the result in a temporary system-settings override. Native
    provider-specific wire overrides fail explicitly instead of pretending that
    a requested effort took effect. Unrelated provider entries remain untouched.
    """
    settings = deepcopy(base)
    if effort is None:
        return settings
    if effort not in EFFORTS:
        raise ApiError(
            f"reasoning_effort must be one of: {', '.join(EFFORTS)}",
            code="invalid_reasoning_effort", param="reasoning_effort",
        )

    model_settings = _mapping(settings, "model")
    security = settings.get("security", {})
    auth = security.get("auth", {}) if isinstance(security, dict) else {}
    protocol = auth.get("selectedType") if isinstance(auth, dict) else None
    model_settings["reasoningEffort"] = effort
    _patch_generation(_mapping(model_settings, "generationConfig"), effort, protocol)

    selected = model or model_settings.get("name")
    if isinstance(selected, str):
        # Qwen persists runtime-only model selections with this internal prefix.
        while selected.startswith("$runtime|"):
            stripped = "|".join(selected.split("|")[2:])
            if not stripped:
                break
            selected = stripped
    providers = settings.get("modelProviders", {})
    if not isinstance(providers, dict):
        raise _unsupported("Native modelProviders must be a JSON object")
    protocols = settings.get("providerProtocol", {})
    if not isinstance(protocols, dict):
        raise _unsupported("Native providerProtocol must be a JSON object")
    for provider_id, entries in providers.items():
        provider_protocol = protocols.get(provider_id, provider_id)
        if protocol is not None and provider_protocol != protocol:
            continue
        if not isinstance(entries, list):
            raise _unsupported("Native modelProviders entries must use the current array format")
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("id") != selected:
                continue
            _patch_generation(_mapping(entry, "generationConfig"), effort, provider_protocol)
    return settings
