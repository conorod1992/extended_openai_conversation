"""Service validation must preserve concurrent agent and rule changes."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    request,
    request_rules as rr,
    services,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_API_MODE,
    DOMAIN,
)
from homeassistant.const import CONF_API_KEY
from homeassistant.exceptions import HomeAssistantError
from tests.test_service_handlers import _call, _handlers


@pytest.mark.parametrize(
    "change,message",
    [
        ("data", "Agent configuration changed"),
        ("removed", "Agent configuration changed"),
        ("rules", "Request Rules changed"),
    ],
)
async def test_provider_change_rejects_concurrent_child_edits(
    hass, monkeypatch, change, message
):
    child = SimpleNamespace(
        subentry_id="agent", subentry_type="conversation", title="Agent", data={}
    )
    entry = SimpleNamespace(
        domain=DOMAIN,
        entry_id="entry",
        data={CONF_API_KEY: "old"},
        subentries={"agent": child},
    )
    hass.config_entries.async_get_entry.return_value = entry
    monkeypatch.setattr(
        services, "get_authenticated_client", AsyncMock(return_value=object())
    )
    monkeypatch.setattr(rr, "validate_routed_request_options", Mock())
    revision = ["before"]
    rules = SimpleNamespace(
        revision=lambda: revision[0],
        snapshot=lambda: {"revision": revision[0], "rules": [{"enabled": True}]},
    )
    monkeypatch.setattr(rr, "async_get_request_rules", AsyncMock(return_value=rules))

    def validate(*_args, ha_snapshot, reserve_ha_tools):
        assert ha_snapshot is None
        assert reserve_ha_tools is False
        if change == "data":
            child.data = {"prompt": "changed elsewhere"}
        elif change == "removed":
            entry.subentries.clear()
        else:
            revision[0] = "after"

    monkeypatch.setattr(rr, "validate_rule_model_request", validate)
    handler = (await _handlers(hass))["change_config"]
    with pytest.raises(HomeAssistantError, match=message):
        await handler(_call({"config_entry": "entry", CONF_API_KEY: "new"}))
    hass.config_entries.async_update_entry.assert_not_called()
    assert entry.data[CONF_API_KEY] == "old"


async def test_provider_change_validates_only_enabled_rules_and_llm_subentries(
    hass, monkeypatch
):
    children = {
        kind: SimpleNamespace(
            subentry_id=kind, subentry_type=kind, title=kind, data={"kind": kind}
        )
        for kind in ["conversation", "ai_task_data", "other"]
    }
    from homeassistant.config_entries import ConfigEntryState

    entry = SimpleNamespace(
        state=ConfigEntryState.LOADED,
        disabled_by=None,
        domain=DOMAIN,
        entry_id="entry",
        data={CONF_API_KEY: "old"},
        subentries=children,
    )
    hass.config_entries.async_get_entry.return_value = entry
    monkeypatch.setattr(
        services, "get_authenticated_client", AsyncMock(return_value=object())
    )
    routed, snapshot, validate = Mock(), Mock(), Mock()
    monkeypatch.setattr(rr, "validate_routed_request_options", routed)
    monkeypatch.setattr(request, "build_provider_request_snapshot", snapshot)
    monkeypatch.setattr(rr, "validate_rule_model_request", validate)
    enabled = {"id": "enabled", "enabled": True}
    monkeypatch.setattr(
        rr,
        "async_get_request_rules",
        AsyncMock(
            return_value=SimpleNamespace(
                revision=lambda: "same",
                snapshot=lambda: {
                    "revision": "same",
                    "rules": [enabled, {"id": "disabled", "enabled": False}]
                },
            )
        ),
    )
    await (await _handlers(hass))["change_config"](
        _call({"config_entry": "entry", CONF_API_KEY: "new"})
    )
    validate.assert_called_once_with(
        enabled,
        children["conversation"].data,
        {CONF_API_KEY: "new"},
        ha_snapshot=None,
        reserve_ha_tools=False,
    )
    routed.assert_called_once()
    snapshot.assert_called_once_with(
        children["ai_task_data"].data, {CONF_API_KEY: "new"}, tools_required=False
    )
    assert hass.config_entries.async_update_entry.call_args.kwargs["data"] == {
        CONF_API_KEY: "new"
    }


async def test_query_image_requires_token_limit_before_reading_files(hass, monkeypatch):
    monkeypatch.setattr(services, "get_api_mode", lambda *_: "responses")
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.request.normalize_output_token_limit",
        lambda *_: None,
    )
    handler = (await _handlers(hass))["query_image"]
    with pytest.raises(HomeAssistantError, match="Output token limit is required"):
        await handler(
            _call({"model": "model", CONF_API_MODE: "responses", "max_tokens": None})
        )
    hass.async_add_executor_job.assert_not_awaited()
    hass.config_entries.async_get_entry.assert_not_called()


@pytest.mark.parametrize("value", [False, 0, "", None, {"result": {"level": 62}}])
async def test_function_service_wraps_the_complete_native_value(hass, monkeypatch, value):
    execute = AsyncMock(return_value=value)
    monkeypatch.setattr(services, "async_call_active_function", execute)
    handler = (await _handlers(hass))["call_function"]

    result = await handler(_call({"function": "read", "arguments": {"room": "kitchen"}}))

    execute.assert_awaited_once_with("read", {"room": "kitchen"})
    assert result == {"result": value}
    assert result["result"] is value


async def test_unavailable_rules_block_endpoint_change_but_permit_key_repair(
    hass, monkeypatch
):
    """Don't treat unreadable routes as an empty list when changing providers."""
    from homeassistant.config_entries import ConfigEntryState
    from tests.test_request_rules_management import MemoryStore

    child = SimpleNamespace(subentry_type="conversation", title="Agent", data={})
    entry = SimpleNamespace(
        domain=DOMAIN,
        entry_id="entry",
        data={CONF_API_KEY: "existing"},
        subentries={"agent": child},
        disabled_by=None,
        state=ConfigEntryState.LOADED,
    )
    hass.config_entries.async_get_entry.return_value = entry
    rules = rr.RequestRules(MemoryStore({"wording_groups": "invalid"}))
    await rules.async_initialize()
    assert not rules.routing_available
    monkeypatch.setattr(rr, "async_get_request_rules", AsyncMock(return_value=rules))
    monkeypatch.setattr(services, "get_authenticated_client", AsyncMock())
    handler = (await _handlers(hass))["change_config"]
    message = {"config_entry": "entry", CONF_API_KEY: "replacement"}
    with pytest.raises(HomeAssistantError, match="Repair Request Rules"):
        await handler(_call({**message, "base_url": "https://example.test/v1"}))
    hass.config_entries.async_update_entry.assert_not_called()
    await handler(_call(message))
    hass.config_entries.async_update_entry.assert_called_once_with(
        entry, data={CONF_API_KEY: "replacement"}
    )


def test_change_config_binds_reuse_to_effective_origin(monkeypatch):
    from custom_components.extended_openai_conversation_responses.connection_review import review_change
    monkeypatch.setenv("OPENAI_BASE_URL", "https://internal.example/key?token=hidden")
    original = {"api_key": "private", "organization": "old"}
    candidate = {**original, "base_url": "https://INTERNAL.example:443/other"}
    review_change(original, candidate, None)
    assert candidate["organization"] == "old"
    for url in ("http://internal.example", "https://internal.example:444", "https://elsewhere.test/v1?token=hidden", "https://user:private@elsewhere.test"):
        for consent in (None, "https://wrong.test"):
            with pytest.raises(HomeAssistantError) as err:
                review_change(original, {**original, "base_url":url}, consent)
            assert all(x not in str(err.value) for x in ("private","hidden"))
    candidate["base_url"] = "https://elsewhere.test/v1"
    review_change(original, candidate, "https://elsewhere.test")
    assert candidate == {"api_key":"private", "base_url":"https://elsewhere.test/v1", "connection_headers_only": True}
    candidate = {**original,"base_url":"", "api_key":"other"}
    review_change({"base_url":"https://old.test","api_key":"private"}, candidate, None)
    assert candidate["base_url"] == "https://internal.example/key?token=hidden"


async def test_change_config_refuses_implicit_reuse_before_probe_or_save(hass, monkeypatch):
    from homeassistant.config_entries import ConfigEntryState
    entry = SimpleNamespace(
        entry_id="entry", subentries={}, domain=DOMAIN, disabled_by=None,
        state=ConfigEntryState.LOADED,
        data={"base_url": "https://old.test/v1", "api_key": "existing", "organization": "old"},
    )
    hass.config_entries.async_get_entry.return_value = entry
    probe = AsyncMock()
    monkeypatch.setattr(services,"get_authenticated_client",probe)
    handler = (await _handlers(hass))["change_config"]
    message = {"config_entry":"entry", "base_url":"https://new.test:8443/path?token=hidden", "skip_authentication":True}
    for fields in ({}, {"api_key":"existing"}, {"reuse_saved_key_for":"https://new.test"}):
        with pytest.raises(HomeAssistantError, match="https://new.test:8443") as err:
            await handler(_call(services.CHANGE_CONFIG_SCHEMA({**message, **fields})))
        assert "hidden" not in str(err.value)
        assert "existing" not in str(err.value)
    probe.assert_not_awaited()
    hass.config_entries.async_update_entry.assert_not_called()
    await handler(_call(services.CHANGE_CONFIG_SCHEMA({**message, "reuse_saved_key_for":"https://new.test:8443"})))
    assert probe.await_args.kwargs["connection_headers_only"] is True
    assert probe.await_args.kwargs["api_key"] == "existing"
    saved = hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert "reuse_saved_key_for" not in saved and "organization" not in saved
