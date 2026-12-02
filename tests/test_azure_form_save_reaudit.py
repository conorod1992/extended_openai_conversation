"""Selecting an Azure effort must survive the actual AI Task form save."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from custom_components.extended_openai_conversation_responses.config_flow import (
    ExtendedOpenAIAITaskSubentryFlowHandler,
)
from custom_components.extended_openai_conversation_responses.request import (
    build_provider_request_snapshot,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError


@pytest.mark.parametrize("bound", [False, True])
async def test_ai_task_form_saves_the_selected_azure_effort(hass, bound):
    options = {
        "chat_model": "o3-pro",
        "api_mode": "responses",
        "max_tokens": 8192,
        "functions": [],
        **({"azure_model": "o3-pro"} if bound else {}),
    }
    entry = SimpleNamespace(data={"api_provider": "azure"})
    flow = SimpleNamespace(
        hass=hass,
        options=options,
        _temp_data=None,
        _is_new=False,
        _get_entry=lambda: entry,
        _get_reconfigure_subentry=lambda: SimpleNamespace(data=options),
        async_show_form=lambda **kwargs: kwargs,
        add_suggested_values_to_schema=lambda schema, values: schema,
        async_update_and_abort=lambda *args, **kwargs: kwargs,
    )
    saved = await ExtendedOpenAIAITaskSubentryFlowHandler.async_step_advanced(
        flow, {"reasoning_effort": "high"}
    )
    assert saved["data"]["reasoning_effort"] == "high"
    assert build_provider_request_snapshot(
        saved["data"], entry.data, tools_required=False
    ).api_kwargs["reasoning"] == {"effort": "high"}


def _reconfigure_task(options, *, provider="azure"):
    """Exercise actual AI Task handlers with HA's omission-shaped form inputs."""
    entry = SimpleNamespace(
        data={"api_provider": provider},
        state=ConfigEntryState.LOADED,
    )
    flow = SimpleNamespace(
        hass=SimpleNamespace(data={}),
        options=dict(options),
        _temp_data=None,
        _is_new=False,
        _get_entry=lambda: entry,
        _get_reconfigure_subentry=lambda: SimpleNamespace(data=options),
        async_show_form=lambda **kwargs: kwargs,
        add_suggested_values_to_schema=lambda schema, _values: schema,
        async_update_and_abort=lambda *args, **kwargs: kwargs,
    )
    flow.async_step_advanced = lambda: (
        ExtendedOpenAIAITaskSubentryFlowHandler.async_step_advanced(flow)
    )
    return flow, entry


async def test_basic_ai_task_sampling_uses_updated_azure_binding(hass):
    options = {
        "chat_model": "deployment",
        "azure_model": "gpt-4.1",
        "api_mode": "responses",
        "temperature": 0.3,
        "top_p": 0.7,
    }
    flow, _ = _reconfigure_task(options)
    result = await ExtendedOpenAIAITaskSubentryFlowHandler.async_step_init(
        flow, {"azure_model": "gpt-5-mini"}
    )
    saved = result["data"]
    assert saved["chat_model"] == "deployment"
    assert saved["azure_model"] == "gpt-5-mini"
    assert "temperature" not in saved and "top_p" not in saved


@pytest.mark.parametrize("creation", [True, False])
@pytest.mark.parametrize(("invalid", "corrected", "reason"), [
    ({"api_mode": "chat_completions", "web_search": True}, {"web_search": False}, "Web Search requires"),
    ({"max_tokens": 0}, {"max_tokens": 512}, "greater than zero"),
])
async def test_ai_task_basic_errors_are_editable_before_advanced_save(
    creation, invalid, corrected, reason,
):
    original = {"chat_model": "gpt-4.1", "api_mode": "chat_completions"}
    flow, _ = _reconfigure_task(original, provider="openai")
    flow._is_new = creation
    flow.async_create_entry = lambda **kwargs: kwargs
    displayed = {}

    def remember_values(schema, values):
        displayed.update(values)
        return schema

    flow.add_suggested_values_to_schema = remember_values
    handler = ExtendedOpenAIAITaskSubentryFlowHandler
    result = await handler.async_step_init(
        flow, {"chat_model": "gpt-4.1", "advanced_options": True, **invalid}
    )
    if result["step_id"] == "advanced":
        result = await handler.async_step_advanced(flow, {})
    assert result["step_id"] == "init"
    assert result["errors"] == {"base": "invalid_request"}
    assert reason in result["description_placeholders"]["reason"]
    assert all(displayed[key] == value for key, value in invalid.items())
    result = await handler.async_step_init(
        flow, {"chat_model": "gpt-4.1", "advanced_options": True, **invalid, **corrected}
    )
    assert result["step_id"] == "advanced"
    result = await handler.async_step_advanced(flow, {})
    assert all(result["data"][key] == value for key, value in corrected.items())
    assert "temperature" not in result["data"]
    assert "top_p" not in result["data"]


async def test_ai_task_advanced_errors_and_basic_recovery_preserve_draft():
    original = {"chat_model": "gpt-4.1", "api_mode": "chat_completions"}
    flow, _ = _reconfigure_task(original, provider="openai")
    handler = ExtendedOpenAIAITaskSubentryFlowHandler
    flow.async_step_init = lambda **kwargs: handler.async_step_init(flow, **kwargs)
    flow._temp_data = {"advanced_options": True}
    result = await handler.async_step_advanced(flow, {"service_tier": "bogus"})
    assert result["step_id"] == "advanced"
    assert "processing tier" in result["description_placeholders"]["reason"]
    flow._temp_data["max_tokens"] = 0
    result = await handler.async_step_advanced(flow, {"service_tier": "auto", "temperature": 0.4})
    assert result["step_id"] == "init"
    assert "greater than zero" in result["description_placeholders"]["reason"]
    result = await handler.async_step_init(flow, {"max_tokens": 512, "advanced_options": True})
    assert result["step_id"] == "advanced"
    saved = await handler.async_step_advanced(flow, {})
    assert saved["data"]["max_tokens"] == 512
    assert saved["data"]["temperature"] == 0.4
    assert "top_p" not in saved["data"]
    assert flow.options == original


@pytest.mark.parametrize("creation", [True, False])
@pytest.mark.parametrize("api_mode", ["responses", "auto"])
@pytest.mark.parametrize(
    "correction", [{"chat_model": "gpt-4.1"}, {"web_search": False}]
)
async def test_ai_task_unavailable_web_search_is_editable_in_basic(
    creation, api_mode, correction
):
    original = {"chat_model": "gpt-4.1", "api_mode": "auto"}
    flow, _ = _reconfigure_task(original, provider="openai")
    flow._is_new = creation
    flow.async_create_entry = lambda **kwargs: kwargs
    handler = ExtendedOpenAIAITaskSubentryFlowHandler
    flow.async_step_init = lambda **kwargs: handler.async_step_init(flow, **kwargs)
    displayed = {}

    def remember_values(schema, values):
        displayed.update(values)
        return schema

    flow.add_suggested_values_to_schema = remember_values
    draft = {
        "chat_model": "gpt-4.1-nano",
        "api_mode": api_mode,
        "web_search": True,
        "max_tokens": 512,
        "advanced_options": True,
    }
    result = await handler.async_step_init(flow, draft)
    if result["step_id"] == "advanced":
        result = await handler.async_step_advanced(flow, {})
    assert result["step_id"] == "init"
    assert result["errors"] == {"base": "invalid_request"}
    assert all(displayed[key] == value for key, value in draft.items())

    corrected = {**draft, **correction}
    result = await handler.async_step_init(flow, corrected)
    assert result["step_id"] == "advanced"
    saved = await handler.async_step_advanced(flow, {})
    assert all(
        saved["data"][key] == corrected[key]
        for key in ("chat_model", "web_search", "api_mode", "max_tokens")
    )


@pytest.mark.parametrize("api_mode", ["responses", "auto"])
async def test_ai_task_effort_can_enable_web_search_in_advanced(api_mode):
    flow, entry = _reconfigure_task({"chat_model": "gpt-5-mini"}, provider="openai")
    handler = ExtendedOpenAIAITaskSubentryFlowHandler
    result = await handler.async_step_init(
        flow, {"api_mode": api_mode, "web_search": True, "advanced_options": True}
    )
    assert result["step_id"] == "advanced"
    result = await handler.async_step_advanced(flow, {"reasoning_effort": "minimal"})
    assert result["step_id"] == "advanced"
    assert result["errors"] == {"base": "invalid_request"}
    saved = await handler.async_step_advanced(flow, {"reasoning_effort": "low"})
    snapshot = build_provider_request_snapshot(
        saved["data"], entry.data, tools_required=False
    )
    assert snapshot.api_mode == "responses"
    assert snapshot.api_kwargs["reasoning"] == {"effort": "low"}


async def test_ai_task_unavailable_web_search_keeps_the_advanced_draft_on_return():
    flow, _ = _reconfigure_task({"chat_model": "gpt-4.1-nano"}, provider="openai")
    handler = ExtendedOpenAIAITaskSubentryFlowHandler
    flow.async_step_init = lambda **kwargs: handler.async_step_init(flow, **kwargs)
    flow._temp_data = {"advanced_options": True, "web_search": True, "api_mode": "auto"}

    result = await handler.async_step_advanced(flow, {"shorten_tool_call_id": True})
    assert result["step_id"] == "init"
    assert result["errors"] == {"base": "invalid_request"}
    result = await handler.async_step_init(
        flow, {"web_search": False, "advanced_options": True}
    )
    assert result["step_id"] == "advanced"
    saved = await handler.async_step_advanced(flow, {})
    assert saved["data"]["web_search"] is False
    assert saved["data"]["shorten_tool_call_id"] is True


@pytest.mark.parametrize("advanced", [False, True])
async def test_native_ai_task_clears_azure_binding_before_model_resolution(
    hass, advanced
):
    original = {
        "chat_model": "reasoning-deployment",
        "azure_model": "o3-pro",
        "api_mode": "auto",
        "reasoning_effort": "high",
        "max_tokens": 500,
        "legacy_untouched": {"value": "preserve"},
    }
    flow, entry = _reconfigure_task(original)
    first = await ExtendedOpenAIAITaskSubentryFlowHandler.async_step_init(flow)
    assert "clear_azure_model" in {
        str(key) for key in first["data_schema"].schema
    }
    # Home Assistant drops blank strings, but it submits a checked boolean.
    submitted = {
        "chat_model": "gpt-4o",
        "clear_azure_model": True,
        "advanced_options": advanced,
    }
    result = await ExtendedOpenAIAITaskSubentryFlowHandler.async_step_init(
        flow, submitted
    )
    if advanced:
        assert result["step_id"] == "advanced"
        result = await ExtendedOpenAIAITaskSubentryFlowHandler.async_step_advanced(
            flow, {}
        )
    saved = result["data"]
    assert "azure_model" not in saved
    assert not any(key.startswith("clear_") for key in saved)
    assert saved["legacy_untouched"] == original["legacy_untouched"]
    assert flow.options == original
    snapshot = build_provider_request_snapshot(
        saved, entry.data, tools_required=False
    )
    assert snapshot.api_kwargs["model"] == "gpt-4o"
    assert snapshot.api_kwargs["stream"] is True
    assert "reasoning" not in snapshot.api_kwargs


async def test_native_ai_task_explicit_sampling_resets_and_zero_values(hass):
    original = {
        "chat_model": "gpt-4o",
        "api_mode": "auto",
        "temperature": 0.2,
        "top_p": 0.8,
        "max_tokens": 500,
    }
    flow, entry = _reconfigure_task(original)
    await ExtendedOpenAIAITaskSubentryFlowHandler.async_step_init(
        flow, {"advanced_options": True}
    )
    form = await ExtendedOpenAIAITaskSubentryFlowHandler.async_step_advanced(flow)
    keys = {str(key) for key in form["data_schema"].schema}
    assert {"clear_temperature", "clear_top_p"} <= keys
    result = await ExtendedOpenAIAITaskSubentryFlowHandler.async_step_advanced(
        flow, {"clear_temperature": True, "clear_top_p": True}
    )
    saved = result["data"]
    assert "temperature" not in saved and "top_p" not in saved
    assert not any(key.startswith("clear_") for key in saved)
    request = build_provider_request_snapshot(
        saved, entry.data, tools_required=False
    )
    assert "temperature" not in request.api_kwargs
    assert "top_p" not in request.api_kwargs

    # Unchecked reset controls mean preserve; zero is an explicit numeric edit.
    flow, _ = _reconfigure_task(original)
    flow._temp_data = {"advanced_options": True}
    result = await ExtendedOpenAIAITaskSubentryFlowHandler.async_step_advanced(
        flow, {"clear_temperature": False, "clear_top_p": False}
    )
    assert result["data"]["temperature"] == 0.2
    assert result["data"]["top_p"] == 0.8
    result = await ExtendedOpenAIAITaskSubentryFlowHandler.async_step_advanced(
        flow,
        {
            "clear_temperature": False,
            "clear_top_p": False,
            "temperature": 0.0,
            "top_p": 0.0,
        },
    )
    assert result["data"]["temperature"] == 0.0
    assert result["data"]["top_p"] == 0.0


async def test_native_ai_task_failed_clear_is_reversible(hass):
    original = {
        "chat_model": "reasoning-deployment",
        "azure_model": "o3-pro",
        "api_mode": "auto",
        "max_tokens": 500,
    }
    flow, _ = _reconfigure_task(original)
    presented = []
    flow.add_suggested_values_to_schema = (
        lambda schema, values: presented.append(dict(values)) or schema
    )
    with patch(
        "custom_components.extended_openai_conversation_responses.request."
        "build_provider_request_snapshot",
        side_effect=HomeAssistantError("simulated invalid request"),
    ):
        failed = await ExtendedOpenAIAITaskSubentryFlowHandler.async_step_init(
            flow, {"chat_model": "gpt-4o", "clear_azure_model": True}
        )
    assert failed["errors"]["base"] == "invalid_request"
    assert flow.options == original
    assert presented[-1]["azure_model"] == "o3-pro"
    assert presented[-1]["clear_azure_model"] is True

    # A subsequent unchecked control must recover the original saved binding.
    accepted = await ExtendedOpenAIAITaskSubentryFlowHandler.async_step_init(
        flow, {"chat_model": "gpt-4o", "clear_azure_model": False}
    )
    assert accepted["data"]["azure_model"] == "o3-pro"


async def test_native_ai_task_sampling_reset_retry_keeps_visible_previous_value(hass):
    original = {
        "chat_model": "gpt-4o",
        "api_mode": "auto",
        "temperature": 0.2,
        "top_p": 0.8,
        "max_tokens": 500,
    }
    flow, _ = _reconfigure_task(original)
    flow._temp_data = {"advanced_options": True}
    presented = []
    flow.add_suggested_values_to_schema = (
        lambda schema, values: presented.append(dict(values)) or schema
    )
    with patch(
        "custom_components.extended_openai_conversation_responses.request."
        "build_provider_request_snapshot",
        side_effect=HomeAssistantError("simulated invalid request"),
    ):
        failed = await ExtendedOpenAIAITaskSubentryFlowHandler.async_step_advanced(
            flow, {"clear_temperature": True}
        )
    assert failed["errors"]["base"] == "invalid_request"
    assert flow.options == original
    assert presented[-1]["temperature"] == 0.2
    assert presented[-1]["clear_temperature"] is True

    accepted = await ExtendedOpenAIAITaskSubentryFlowHandler.async_step_advanced(
        flow, {"clear_temperature": False}
    )
    assert accepted["data"]["temperature"] == 0.2
    assert accepted["data"]["top_p"] == 0.8
    assert not any(key.startswith("clear_") for key in accepted["data"])



async def test_native_ai_task_unset_sampling_fields_remain_blank_on_reopen(hass):
    """Mirror HA's initial-data and submit contract, not omitted test inputs."""
    original = {
        "chat_model": "gpt-4o",
        "api_mode": "auto",
        "max_tokens": 500,
        "advanced_options": True,
    }
    flow, entry = _reconfigure_task(original, provider="openai")
    flow._temp_data = {"advanced_options": True}
    form = await ExtendedOpenAIAITaskSubentryFlowHandler.async_step_advanced(flow)
    schema = form["data_schema"].schema
    initial = {
        str(marker): marker.description["suggested_value"]
        for marker in schema
        if str(marker) in {"temperature", "top_p"}
    }
    assert initial == {"temperature": "", "top_p": ""}
    for marker, selector in schema.items():
        if str(marker) in initial:
            assert selector.config["mode"] == "box"

    # HA's form submission omits empty-string values, including untouched
    # numeric controls. No sampling parameter should appear after a save.
    submitted = {key: value for key, value in initial.items() if value != ""}
    saved = await ExtendedOpenAIAITaskSubentryFlowHandler.async_step_advanced(
        flow, submitted
    )
    assert saved["data"] == original
    snapshot = build_provider_request_snapshot(
        saved["data"], entry.data, tools_required=False
    )
    assert "temperature" not in snapshot.api_kwargs
    assert "top_p" not in snapshot.api_kwargs

    # A deliberate value equal to a former default is still an explicit edit.
    flow, _ = _reconfigure_task(original, provider="openai")
    flow._temp_data = {"advanced_options": True}
    edited = await ExtendedOpenAIAITaskSubentryFlowHandler.async_step_advanced(
        flow, {"temperature": 0.5, "top_p": 1.0}
    )
    assert edited["data"]["temperature"] == 0.5
    assert edited["data"]["top_p"] == 1.0


async def test_native_ai_task_saved_sampling_values_still_use_number_sliders(hass):
    original = {
        "chat_model": "gpt-4o",
        "api_mode": "auto",
        "max_tokens": 500,
        "temperature": 0.0,
        "top_p": 0.8,
    }
    flow, _ = _reconfigure_task(original, provider="openai")
    flow._temp_data = {"advanced_options": True}
    form = await ExtendedOpenAIAITaskSubentryFlowHandler.async_step_advanced(flow)
    for marker, selector in form["data_schema"].schema.items():
        if str(marker) in {"temperature", "top_p"}:
            assert selector.config["mode"] == "slider"
