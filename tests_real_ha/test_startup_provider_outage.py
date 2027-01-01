"""Verify local runtime startup during a temporary provider outage."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from functools import partial

import httpx
import pytest
from pytest_homeassistant_custom_component.common import MockUser

from custom_components.extended_openai_conversation_responses import helpers
from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    CONF_API_MODE,
    CONF_API_PROVIDER,
    CONF_BASE_URL,
    CONF_CHAT_MODEL,
    CONF_FUNCTION_TOOLS,
    CONF_SKIP_AUTHENTICATION,
    DEFAULT_CONF_FUNCTION_TOOLS,
    DOMAIN,
)
from custom_components.extended_openai_conversation_responses.delayed_tools import (
    DATA_DELAYED_TOOL_MANAGER,
)
from custom_components.extended_openai_conversation_responses.quiet_hours import (
    async_get_quiet_hours,
)
from homeassistant.components import conversation
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import CONF_API_KEY
from homeassistant.core import Context
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry
from tests_real_ha.test_provider_wire_e2e import (
    _TOOL_ARGUMENTS,
    _chat_sse_text,
    _chat_sse_tool_call,
    _prepare_service,
)
from tests_real_ha.test_quiet_hours_scheduling import (
    _install_control_services,
    _install_satellite_entities,
)


@pytest.mark.parametrize(
    "failure", [httpx.ConnectError, httpx.ReadTimeout, 429, 500, 502, 503, 504]
)
async def test_existing_entry_starts_local_runtime_during_probe_outage(
    hass, monkeypatch, failure, caplog
):
    now = datetime(2026, 12, 3, 23, 30, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    monkeypatch.setattr(dt_util, "now", lambda *_args: now)
    await hass.config.async_set_time_zone("UTC")
    _, media, wake = _install_satellite_entities(hass)
    controls = []
    _install_control_services(hass, controls)
    calls = await _prepare_service(hass)
    probes = []
    outage = False
    replies = iter(
        [
            _chat_sse_tool_call(
                arguments={
                    **_TOOL_ARGUMENTS,
                    "timing": {"mode": "delay", "delay_seconds": 1},
                }
            ),
            _chat_sse_text("Scheduled."),
            _chat_sse_text("Provider recovered."),
        ]
    )

    def send(request):
        if request.url.path.endswith("/models"):
            probes.append(outage)
            if not outage:
                return httpx.Response(200, json={"object": "list", "data": []})
        if outage:
            if isinstance(failure, int):
                return httpx.Response(failure, json={"error": {"message": "outage"}})
            raise failure("temporary outage", request=request)
        assert request.url.path.endswith("/chat/completions")
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=next(replies),
        )

    tool = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    tool["action_timing"] = True
    entry = _make_entry(
        include_ai_task=False,
        base_url="https://outage-provider.test/v1",
        data={CONF_SKIP_AUTHENTICATION: False},
        conversation_options={
            CONF_API_MODE: API_MODE_CHAT_COMPLETIONS,
            CONF_CHAT_MODEL: "gpt-5.6",
            CONF_FUNCTION_TOOLS: [tool],
        },
    )
    user = MockUser(is_owner=True).add_to_hass(hass)

    async def say(text):
        return await conversation.async_converse(
            hass=hass,
            text=text,
            conversation_id=None,
            context=Context(user_id=user.id),
            language="en",
            agent_id=entry.entry_id,
        )

    monkeypatch.setattr(
        helpers, "AsyncOpenAI", partial(helpers.AsyncOpenAI, max_retries=0)
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        monkeypatch.setattr(helpers, "get_async_client", lambda _hass: client)
        await _setup_entry(hass, entry)
        quiet = await async_get_quiet_hours(hass)
        await quiet.async_update_config(
            {
                "enabled": True,
                "start": "22:00",
                "end": "07:00",
                "max_volume": 0.2,
                "wake_sound": "off",
            }
        )
        await hass.async_block_till_done()
        assert hass.states.get(media).attributes["volume_level"] == pytest.approx(0.2)
        assert hass.states.get(wake).state == "off"
        assert controls
        controls.clear()

        assert (await say("Schedule the light to turn off")).response.error_code is None
        scheduler = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
        [job] = scheduler._records.values()
        assert job.as_dict()["expires_at"] is not None
        assert not calls

        outage = True
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert entry.state is ConfigEntryState.LOADED
        assert probes == [False, True]
        notices = [
            r.getMessage()
            for r in caplog.records
            if r.levelname == "WARNING"
            and "Setup continued without verifying" in r.getMessage()
        ]
        assert len(notices) == 1
        assert "outage-provider.test" not in notices[0]
        agent = conversation.async_get_agent(hass, entry.entry_id)
        assert agent is not None
        assert hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER] is scheduler
        assert scheduler.available
        assert hass.states.get(media).attributes["volume_level"] == pytest.approx(0.2)
        assert hass.states.get(wake).state == "off"
        assert not controls

        now += timedelta(seconds=2)
        await asyncio.wait_for(
            asyncio.shield(scheduler._tasks[job.call_id]), timeout=10
        )
        assert not scheduler._records
        assert len(calls) == 1
        assert (await say("Try while offline")).response.error_code is not None
        previous_key = entry.data[CONF_API_KEY]
        with pytest.raises(
            HomeAssistantError, match="Provider configuration validation failed"
        ):
            await hass.services.async_call(
                DOMAIN,
                "change_config",
                {"config_entry": entry.entry_id, CONF_API_KEY: "replacement-key"},
                blocking=True,
                context=Context(user_id=user.id),
            )
        assert entry.data[CONF_API_KEY] == previous_key
        outage = False
        recovered = await say("Try after recovery")
        assert conversation.async_get_agent(hass, entry.entry_id) is agent
        assert probes == [False, True, True]
        assert (
            recovered.response.as_dict()["speech"]["plain"]["speech"]
            == "Provider recovered."
        )
        assert len(calls) == 1


@pytest.mark.parametrize("status", [500, 502, 504])
async def test_initial_setup_still_requires_a_successful_probe(
    hass, monkeypatch, status
):
    probes = []

    def send(request):
        probes.append(request.url.path)
        return httpx.Response(status, json={"error": {"message": "outage"}})

    monkeypatch.setattr(
        helpers, "AsyncOpenAI", partial(helpers.AsyncOpenAI, max_retries=0)
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        monkeypatch.setattr(helpers, "get_async_client", lambda _hass: client)
        flow = hass.config_entries.flow
        first = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        await flow.async_configure(first["flow_id"], {CONF_API_PROVIDER: "openai"})
        await flow.async_configure(
            first["flow_id"],
            {CONF_API_KEY: "new-key", "advanced_provider_settings": True},
        )
        result = await flow.async_configure(
            first["flow_id"], {CONF_BASE_URL: "https://outage-provider.test/v1"}
        )
        assert result["step_id"] == "compatible_credentials"
        assert not probes and "new-key" not in repr(result)
        result = await flow.async_configure(
            first["flow_id"], {CONF_API_KEY: "gateway-key"}
        )
    assert probes == ["/v1/models"]
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "provider_unavailable"}
    assert not hass.config_entries.async_entries(DOMAIN)


@pytest.mark.parametrize("status", [401, 403, 404])
async def test_existing_entry_keeps_auth_and_endpoint_failures_strict(
    hass, monkeypatch, status
):
    outage = False

    def send(request):
        assert request.url.path == "/v1/models"
        if outage:
            return httpx.Response(status, json={"error": {"message": "rejected"}})
        return httpx.Response(200, json={"object": "list", "data": []})

    entry = _make_entry(
        include_ai_task=False,
        base_url="https://outage-provider.test/v1",
        data={CONF_SKIP_AUTHENTICATION: False},
    )
    monkeypatch.setattr(
        helpers, "AsyncOpenAI", partial(helpers.AsyncOpenAI, max_retries=0)
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        monkeypatch.setattr(helpers, "get_async_client", lambda _hass: client)
        await _setup_entry(hass, entry)
        outage = True
        assert not await hass.config_entries.async_reload(entry.entry_id)
        assert entry.state is not ConfigEntryState.LOADED
        assert conversation.async_get_agent(hass, entry.entry_id) is None
