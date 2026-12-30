"""Direct OpenAI tier admission, saved choices and actual SDK wire requests."""

from types import SimpleNamespace
from unittest.mock import patch

import httpx
import openai
import pytest

from custom_components.extended_openai_conversation_responses import (
    config_flow,
    management_ui,
)
from custom_components.extended_openai_conversation_responses.agent_config import (
    AgentConfigError,
)
from custom_components.extended_openai_conversation_responses.model_bench import _tiers
from custom_components.extended_openai_conversation_responses.model_capabilities import (
    ModelCapabilityError,
    frontend_capabilities,
)
from custom_components.extended_openai_conversation_responses.model_catalog import (
    BUNDLED_CATALOG,
)
from custom_components.extended_openai_conversation_responses.request import (
    build_provider_request_snapshot,
)
from homeassistant.exceptions import HomeAssistantError
from tests.test_management_ui import _entry_pair, _hass, _message
from tests.test_openai_sdk_catalog_matrix import _reply
from tests.test_openai_sdk_wire import (
    _chat_log,
    _client,
    _close_client,
    _entity,
    _json_body,
    _Wire,
)

ELIGIBLE = {"gpt-6-astra", "gpt-6.1-sol", "gpt-6.2-astra", "gpt-6.2-sol"}
ADVERTISED = [
    m
    for m, caps in BUNDLED_CATALOG.resolved.items()
    if "ultrafast" in caps["service_tiers"]
]


@pytest.mark.parametrize("model", ADVERTISED)
@pytest.mark.parametrize("api", ["responses", "chat_completions", "auto"])
async def test_ultrafast_admission_and_wire(hass, model, api):
    options = dict(
        chat_model=model,
        api_mode=api,
        service_tier="ultrafast",
        reasoning_effort="low",
        max_function_calls_per_conversation=0,
    )
    endpoint = build_provider_request_snapshot(
        {**options, "service_tier": "fast"}, {}
    ).api_mode
    allowed = model in ELIGIBLE and endpoint == "responses"
    projected = frontend_capabilities(model)["openai_service_tiers"][endpoint]
    assert ("ultrafast" in projected) == allowed
    assert ("ultrafast" in _tiers(model)) == (model in ELIGIBLE)
    wire = _Wire([_reply(True)])
    client = _client(wire)
    entity = _entity(hass, client, api)
    entity.entry.data = {"api_provider": "openai"}
    entity.subentry.data = dict(options)
    try:
        if allowed:
            management_ui._validated_model_request(options, {})
            await entity._async_handle_chat_log(_chat_log(hass), [], [])
            (request,) = wire.requests
            assert request.url.path == "/v1/responses"
            assert _json_body(request)["service_tier"] == "ultrafast"
        else:
            with pytest.raises(AgentConfigError, match=r"(?i)tier"):
                management_ui._validated_model_request(options, {})
            with pytest.raises(HomeAssistantError, match=r"(?i)tier"):
                await entity._async_handle_chat_log(_chat_log(hass), [], [])
            assert wire.requests == []
        assert entity.subentry.data["service_tier"] == "ultrafast"
    finally:
        await _close_client(client)


@pytest.mark.parametrize("api", ["responses", "chat_completions"])
def test_gateway_retains_advertised_tiers(api):
    options = dict(
        chat_model="gpt-5.6",
        api_mode=api,
        service_tier="ultrafast",
        reasoning_effort="none",
    )
    snapshot = build_provider_request_snapshot(
        options, {"base_url": "https://gateway.example/v1"}
    )
    assert snapshot.api_kwargs["service_tier"] == "ultrafast"


async def test_refused_paid_tier_is_not_retried_as_another_tier(hass):
    wire = _Wire(
        [
            lambda request: httpx.Response(
                400, json={"error": {"message": "Tier unavailable"}}, request=request
            )
        ]
    )
    client = _client(wire)
    entity = _entity(hass, client, "responses")
    entity.entry.data = {"api_provider": "openai"}
    entity.subentry.data = dict(
        chat_model="gpt-6-astra", api_mode="responses", service_tier="ultrafast"
    )
    try:
        with pytest.raises(openai.BadRequestError):
            await entity._async_handle_chat_log(_chat_log(hass), [], [])
        (request,) = wire.requests
        assert _json_body(request)["service_tier"] == "ultrafast"
    finally:
        await _close_client(client)


async def test_management_switch_does_not_replace_saved_tier(hass):
    entry, agent = _entry_pair()
    agent.data.update(
        chat_model="gpt-6-astra",
        api_mode="responses",
        service_tier="ultrafast",
        reasoning_effort="low",
        max_function_calls_per_conversation=0,
    )
    backend = _hass(entry)
    backend.async_add_executor_job = hass.async_add_executor_job
    revision = management_ui._agent_config_revision(agent.data, agent.title)
    for change in ({"chat_model": "gpt-5.6"}, {"api_mode": "chat_completions"}):
        result = await management_ui.async_management_command(
            backend,
            "admin",
            True,
            _message("configuration", "save", config=change, revision=revision),
        )
        assert not result["valid"] and "tier" in str(result["errors"]).lower(), result
    backend.config_entries.async_update_subentry.assert_not_called()
    assert agent.data["service_tier"] == "ultrafast"
    agent.data.update(chat_model="gpt-5.6")
    result = await management_ui.async_management_command(
        backend, "admin", True, _message("configuration", "get")
    )
    assert result["config"]["service_tier"] == "ultrafast"
    assert result["direct_openai"] is True
    assert (
        "ultrafast"
        not in result["model_capabilities"]["openai_service_tiers"]["responses"]
    )


@pytest.mark.parametrize(
    "model,api,supported",
    [
        ("gpt-5.6", "responses", False),
        ("gpt-6-astra", "auto", True),
        ("gpt-6-astra", "chat_completions", False),
    ],
)
async def test_ai_task_advanced_preserves_unsupported_saved_tier(model, api, supported):
    suggestions = {}
    handler = SimpleNamespace(
        options=dict(chat_model=model, api_mode=api, service_tier="ultrafast"),
        _temp_data=None,
        _is_new=False,
        _get_entry=lambda: SimpleNamespace(data={}),
        add_suggested_values_to_schema=lambda schema, values: suggestions.update(values) or schema,
        async_show_form=lambda **values: values,
    )
    advanced = config_flow.ExtendedOpenAIAITaskSubentryFlowHandler.async_step_advanced

    async def labels():
        form = await advanced(handler)
        (field,) = [k for k in form["data_schema"].schema if str(k) == "service_tier"]
        assert suggestions["service_tier"] == "ultrafast"
        return [v["label"] for v in form["data_schema"].schema[field].config["options"]]

    assert ("Ultrafast" in await labels()) == supported
    if api == "auto":
        with patch.object(
            config_flow, "select_api_path", side_effect=ModelCapabilityError
        ):
            assert "Ultrafast (unsupported)" in await labels()
