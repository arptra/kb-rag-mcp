from copy import deepcopy

import pytest

from gigacode_api.errors import ApiError
from gigacode_api.native_settings import EFFORTS, build_native_settings


def _settings(protocol="openai", generation=None):
    return {
        "security": {"auth": {"selectedType": protocol}},
        "model": {"name": "selected"},
        "modelProviders": {protocol: [
            {"id": "selected", "envKey": "PRIVATE_API_KEY", "generationConfig": generation or {}},
            {"id": "other", "generationConfig": {"reasoning": False}},
        ]},
    }


@pytest.mark.parametrize("effort", EFFORTS)
def test_effort_overrides_active_provider_and_preserves_input(effort):
    base = _settings(generation={"reasoning": False, "timeout": 30000})
    original = deepcopy(base)
    result = build_native_settings(base, effort)
    assert base == original
    assert result["model"]["reasoningEffort"] == effort
    assert result["model"]["generationConfig"]["reasoning"] == {"effort": effort}
    entries = result["modelProviders"]["openai"]
    assert entries[0]["generationConfig"] == {"reasoning": {"effort": effort}, "timeout": 30000}
    assert entries[0]["envKey"] == "PRIVATE_API_KEY"
    assert entries[1] == original["modelProviders"]["openai"][1]


def test_no_effort_is_an_unmodified_deep_copy():
    base = _settings(generation={"samplingParams": {"temperature": 0.1}})
    result = build_native_settings(base, None)
    assert result == base
    result["modelProviders"]["openai"][0]["id"] = "changed"
    assert base["modelProviders"]["openai"][0]["id"] == "selected"


def test_request_model_selects_the_entry_to_override():
    result = build_native_settings(_settings(), "max", model="other")
    entries = result["modelProviders"]["openai"]
    assert entries[0]["generationConfig"] == {}
    assert entries[1]["generationConfig"]["reasoning"] == {"effort": "max"}


def test_rejects_silent_openai_sampling_override():
    base = _settings(generation={"samplingParams": {"temperature": 0.1}})
    with pytest.raises(ApiError) as error:
        build_native_settings(base, "high")
    assert error.value.code == "unsupported_reasoning_configuration"
    assert "samplingParams" in error.value.message
    assert error.value.param == "reasoning_effort"


def test_empty_sampling_object_cannot_suppress_reasoning():
    result = build_native_settings(_settings(generation={"samplingParams": {}}), "high")
    assert "samplingParams" not in result["modelProviders"]["openai"][0]["generationConfig"]


@pytest.mark.parametrize("field", ["reasoning_effort", "thinking_budget", "chat_template_kwargs"])
def test_rejects_extra_body_that_would_shadow_effort(field):
    with pytest.raises(ApiError, match="extra_body overrides reasoning"):
        build_native_settings(_settings(generation={"extra_body": {field: "secret-value"}}), "high")


def test_supported_non_openai_protocol_preserves_sampling():
    base = _settings("anthropic", {"samplingParams": {"temperature": 0.3}})
    result = build_native_settings(base, "high")
    generation = result["modelProviders"]["anthropic"][0]["generationConfig"]
    assert generation == {"samplingParams": {"temperature": 0.3}, "reasoning": {"effort": "high"}}


def test_top_level_configuration_is_checked_too():
    base = _settings()
    base["model"]["generationConfig"] = {"samplingParams": {"reasoning_effort": "low"}}
    with pytest.raises(ApiError):
        build_native_settings(base, "high")


def test_custom_provider_protocol_is_respected():
    base = _settings("anthropic", {"reasoning": False})
    base["modelProviders"]["corporate"] = base["modelProviders"].pop("anthropic")
    base["providerProtocol"] = {"corporate": "anthropic"}
    result = build_native_settings(base, "medium")
    assert result["modelProviders"]["corporate"][0]["generationConfig"]["reasoning"] == {
        "effort": "medium",
    }


def test_runtime_snapshot_name_resolves_to_real_model():
    base = _settings()
    base["model"]["name"] = "$runtime|openai|selected"
    result = build_native_settings(base, "high")
    generation = result["modelProviders"]["openai"][0]["generationConfig"]
    assert generation["reasoning"] == {"effort": "high"}


def test_bad_effort_is_rejected_without_printing_settings():
    with pytest.raises(ApiError) as error:
        build_native_settings(_settings(), "ultra")
    assert error.value.code == "invalid_reasoning_effort"
    assert "PRIVATE_API_KEY" not in str(error.value)


def test_unselected_conflicting_provider_does_not_block_request():
    base = _settings()
    base["modelProviders"]["openai"][1]["generationConfig"] = {
        "samplingParams": {"temperature": 0.2},
    }
    result = build_native_settings(base, "high")
    assert result["modelProviders"]["openai"][1] == base["modelProviders"]["openai"][1]
