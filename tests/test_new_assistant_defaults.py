"""Creation defaults cannot migrate legacy or explicit model selections."""

import asyncio
from datetime import date
from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses import (
    _async_migrate_saved_assistant,
)
from custom_components.extended_openai_conversation_responses.agent_config import (
    agent_config_defaults,
    normalize_agent_config,
)
from custom_components.extended_openai_conversation_responses.config_flow import (
    DEFAULT_OPTIONS,
)
from custom_components.extended_openai_conversation_responses.const import (
    DEFAULT_AI_TASK_OPTIONS,
    DEFAULT_CHAT_MODEL,
)
from custom_components.extended_openai_conversation_responses.model_lifecycle import (
    lifecycle_snapshot,
)
from custom_components.extended_openai_conversation_responses.request import (
    build_provider_request_snapshot,
    inherited_openai_model_notice,
    select_inherited_openai_replacement,
)
from homeassistant.exceptions import HomeAssistantError


@pytest.mark.parametrize("options", [DEFAULT_OPTIONS, DEFAULT_AI_TASK_OPTIONS])
@pytest.mark.parametrize("mode", ["auto", "responses", "chat_completions"])
def test_fresh_assistant_defaults_support_tools_on_each_configured_api(options, mode):
    snapshot = build_provider_request_snapshot(
        {**options, "api_mode": mode}, {}, tools_required=True
    )
    assert options["chat_model"] == DEFAULT_CHAT_MODEL
    assert snapshot.api_kwargs["model"] == DEFAULT_CHAT_MODEL
    token_key = (
        "max_output_tokens"
        if snapshot.api_mode == "responses"
        else "max_completion_tokens"
    )
    assert snapshot.api_kwargs[token_key] == 500
    assert snapshot.api_kwargs["stream"] is True
    assert snapshot.api_kwargs.get("store", False) is False
    assert snapshot.structured_outputs is True


@pytest.mark.parametrize(
    "mode,effort", [("responses", "low"), ("chat_completions", "none")]
)
def test_explicit_luna_profile_supports_tools_without_rewriting_selection(mode, effort):
    options = {"chat_model": "gpt-6-luna", "api_mode": mode, "reasoning_effort": effort}
    before = dict(options)
    snapshot = build_provider_request_snapshot(options, {}, tools_required=True)
    assert snapshot.api_mode == mode and snapshot.api_kwargs["model"] == "gpt-6-luna"
    assert options == before


def test_explicit_incompatible_luna_profile_is_not_silently_rewritten():
    options = {
        "chat_model": "gpt-6-luna",
        "api_mode": "chat_completions",
        "reasoning_effort": "low",
    }
    before = dict(options)
    with pytest.raises(
        HomeAssistantError, match="does not support function/tool calling"
    ):
        build_provider_request_snapshot(options, {}, tools_required=True)
    assert options == before


def test_missing_model_preserves_legacy_interpretation_and_explicit_values(hass):
    assert DEFAULT_CHAT_MODEL == "gpt-5-mini"
    assert agent_config_defaults()["chat_model"] == DEFAULT_CHAT_MODEL
    assert normalize_agent_config({})["chat_model"] == DEFAULT_CHAT_MODEL
    assert (
        build_provider_request_snapshot({}, {}).api_kwargs["model"]
        == DEFAULT_CHAT_MODEL
    )
    assert DEFAULT_AI_TASK_OPTIONS["chat_model"] == DEFAULT_CHAT_MODEL
    assert "reasoning_effort" not in DEFAULT_AI_TASK_OPTIONS
    for model in ["gpt-5-mini", "custom-model"]:
        options = {"chat_model": model, "max_tokens": 1200, "service_tier": "default"}
        assert normalize_agent_config(options)["chat_model"] == model
        snapshot = build_provider_request_snapshot(
            options, {"base_url": "https://example.test/v1"}
        )
        assert snapshot.api_kwargs["model"] == model
        assert (
            next(
                snapshot.api_kwargs[key]
                for key in ("max_output_tokens", "max_completion_tokens")
                if key in snapshot.api_kwargs
            )
            == 1200
        )
    snapshot = build_provider_request_snapshot(
        {"chat_model": "deployment", "azure_model": "gpt-5-mini", "max_tokens": 700},
        {"api_provider": "azure"},
    )
    assert snapshot.api_kwargs["model"] == "deployment"
    assert (
        snapshot.api_kwargs.get(
            "max_output_tokens", snapshot.api_kwargs.get("max_completion_tokens")
        )
        == 700
    )


@pytest.mark.parametrize("kind", ["conversation", "ai_task_data"])
@pytest.mark.parametrize(
    ("provider_data", "options", "replacement"),
    [
        ({}, {}, "gpt-6.1-terra"),
        (
            {},
            {"api_mode": "auto", "reasoning_effort": "low", "web_search": True},
            "gpt-6.1-terra",
        ),
        (
            {},
            {
                "api_mode": "chat_completions",
                "reasoning_effort": "medium",
                "max_tokens": 777,
            },
            "gpt-5.2",
        ),
        ({}, {"api_mode": "chat_completions", "reasoning_effort": "minimal"}, None),
        ({}, {"api_mode": "chat_completions", "web_search": True}, None),
        ({}, {"service_tier": "ultrafast"}, None),
        ({}, {"max_tokens": 128_001}, None),
        ({}, {"chat_model": "gpt-5-mini"}, None),
        (
            {},
            {
                "chat_model": "gpt-6-luna",
                "api_mode": "chat_completions",
                "reasoning_effort": "none",
            },
            None,
        ),
        ({"api_provider": "azure"}, {"chat_model": "my-deployment"}, None),
        ({"base_url": "https://compatible.test/v1"}, {}, None),
    ],
)
async def test_migration_only_replaces_an_omitted_direct_model(
    hass, monkeypatch, kind, provider_data, options, replacement
):
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    from custom_components.extended_openai_conversation_responses import (
        model_lifecycle,
        request_rules,
    )
    from homeassistant.helpers import config_validation as cv

    # Match the running Core path. Home Assistant installs its own template
    # context in the executor while validating the proposed replacement.
    monkeypatch.setattr(
        model_lifecycle, "async_get_hass_or_none", cv.async_get_hass_or_none
    )
    hass.async_add_executor_job.side_effect = asyncio.to_thread

    async def read_rules(_hass, _entry_id, _subentry_id):
        return []

    monkeypatch.setattr(request_rules, "async_read_committed_request_rules", read_rules)
    subentry = SimpleNamespace(data=options.copy(), subentry_type=kind, subentry_id="agent")
    entry = SimpleNamespace(data=provider_data, subentries={"agent": subentry}, entry_id="provider")
    hass.config_entries.async_entries.return_value = [entry]

    assert await _async_migrate_saved_assistant(hass, entry, subentry, legacy=False)
    hass.async_add_executor_job.assert_awaited()

    if replacement is None:
        expected = options
        hass.config_entries.async_update_subentry.assert_not_called()
    else:
        assert inherited_openai_model_notice(options, provider_data, kind) is None
        expected = {**options, "chat_model": replacement}
        hass.config_entries.async_update_subentry.assert_called_once_with(
            entry, subentry, data=expected
        )
    assert subentry.data == options
    notice = inherited_openai_model_notice(expected, provider_data, kind)
    if "chat_model" not in expected and not provider_data:
        assert notice is not None
        assert "Select a current model" in notice
    else:
        assert notice is None


@pytest.mark.usefixtures("hass")
def test_omitted_model_with_chat_and_no_conversation_tools_can_keep_terra():
    options = {
        "api_mode": "chat_completions",
        "max_function_calls_per_conversation": 0,
    }
    assert (
        select_inherited_openai_replacement(options, {}, "conversation")
        == "gpt-6.1-terra"
    )
    assert select_inherited_openai_replacement(options, {}, "ai_task_data") == "gpt-5.2"


@pytest.mark.parametrize(
    "change", [{"structured_outputs": False}, {"status": "deprecated"}]
)
def test_inherited_ai_task_upgrade_requires_structure_and_current_model(
    monkeypatch, change
):
    from custom_components.extended_openai_conversation_responses import request

    original = request.request_model_capabilities

    def capabilities(*args, **kwargs):
        return {**original(*args, **kwargs), **change}

    monkeypatch.setattr(request, "request_model_capabilities", capabilities)
    assert select_inherited_openai_replacement({}, {}, "ai_task_data") is None


@pytest.mark.parametrize(
    "model",
    [
        "gpt-5",
        "gpt-5-mini",
        "gpt-5-nano",
        "gpt-5-pro",
        "o3",
        "o3-pro",
        "o3-pro-2025-06-10",
    ],
)
def test_december_lifecycle_inherited_by_recognized_snapshots(model):
    before = lifecycle_snapshot(model, today=date(2026, 12, 10))
    after = lifecycle_snapshot(model, today=date(2026, 12, 11))
    assert before["status"] == "deprecated"
    assert before["deprecated_at"] == "2026-06-11"
    assert before["shutdown_at"] == "2026-12-11"
    assert not before["shutdown_reached"]
    assert after["shutdown_reached"]


def test_turbo_shutdown_is_recorded():
    snapshot = lifecycle_snapshot("gpt-4-turbo", today=date(2026, 11, 12))
    assert snapshot["shutdown_at"] == "2026-10-23"
    assert snapshot["shutdown_reached"]


@pytest.mark.parametrize(
    ("mode", "field"),
    [("responses", "max_output_tokens"), ("chat_completions", "max_completion_tokens")],
)
@pytest.mark.parametrize("blank", [None, ""])
def test_explicit_blank_output_limit_is_distinct_from_an_omitted_setting(
    mode, field, blank
):
    options = {"chat_model": "gpt-5-mini", "api_mode": mode}
    inherited = build_provider_request_snapshot(options, {})
    assert inherited.api_kwargs[field] == 500
    options["max_tokens"] = blank
    explicit = build_provider_request_snapshot(options, {})
    limit_keys = {"max_tokens", "max_completion_tokens", "max_output_tokens"}
    assert limit_keys.isdisjoint(explicit.api_kwargs)
    assert options["max_tokens"] == blank
