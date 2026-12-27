"""Persist physical Broadcast origin without inheriting live request context."""

from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    delayed_tools as delayed,
)
from custom_components.extended_openai_conversation_responses.execution_arguments import execution_identity
from custom_components.extended_openai_conversation_responses.functions import native
from custom_components.extended_openai_conversation_responses.ha_permissions import bind_active_ha_context
from custom_components.extended_openai_conversation_responses.request_origin import (
    bind_request_satellite,
    get_request_satellite,
)
from homeassistant.core import Context, CoreState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from tests.test_request_rules import MemoryStore


def test_native_broadcast_replay_identity_treats_null_selectors_as_omitted():
    config = {"type": "native", "name": "send_broadcast"}
    omitted = {"message": "Dinner", "whole_home": True}
    assert execution_identity(config, {**omitted, "destination": None}) == execution_identity(config, omitted)
    named = {"message": "Dinner", "destination": "Kitchen"}
    assert execution_identity(config, {**named, "whole_home": None}) == execution_identity(config, named)


@pytest.mark.parametrize("arguments", [
    {"message": 42, "whole_home": True},
    {"message": "Dinner", "whole_home": "false"},
    {"message": "Dinner", "destination": []},
    {"message": "Dinner", "destination": None, "whole_home": None},
    {"message": "Dinner", "destination": "Kitchen", "whole_home": True},
    {"message": "...", "destination": "Kitchen"},
])
async def test_delayed_broadcast_rejects_invalid_input_before_persistence(hass, arguments):
    manager = delayed.DelayedToolManager(hass)
    manager._setup_complete = True
    manager._store = SimpleNamespace(async_save=AsyncMock())
    with pytest.raises(HomeAssistantError):
        await manager.async_schedule(
            SimpleNamespace(), "broadcast", arguments, None,
            function_tool={"function": {"type": "native", "name": "send_broadcast"}},
            execution_delay={"seconds": 5},
        )
    manager._store.async_save.assert_not_awaited()
    assert not manager._records


@pytest.mark.parametrize("legacy", [False, True])
async def test_delayed_broadcast_origin_survives_queue_reload(
    hass, monkeypatch, legacy
):
    tool = {
        "spec": {"name": "broadcast"},
        "function": {"type": "native", "name": "send_broadcast"},
    }
    subentry = SimpleNamespace(
        subentry_type="conversation", subentry_id="agent", data={}
    )
    entry = SimpleNamespace(
        entry_id="entry", disabled_by=None, subentries={"agent": subentry}
    )
    hass.config_entries.async_get_entry.return_value = entry
    hass.state = CoreState.not_running
    store = MemoryStore()
    original = delayed.DelayedToolManager(hass)
    original._store = store
    original._setup_complete = True
    with bind_request_satellite(hass, "assist_satellite.kitchen"):
        record = await original.async_schedule(
            SimpleNamespace(entry=entry, subentry=subentry),
            "broadcast",
            {"whole_home": True, "message": "Dinner", **({} if legacy else {"destination": None})},
            SimpleNamespace(context=Context(), device_id=None),
            function_tool=tool,
            execution_delay={"seconds": 5},
        )
    raw = store.data["calls"][0]
    raw["due_at"] = (dt_util.utcnow() - timedelta(seconds=1)).isoformat()
    if legacy:
        raw.pop("satellite_id", None)
    else:
        assert raw.get("satellite_id") == "assist_satellite.kitchen"
        assert raw["arguments"]["destination"] is None
    manager = delayed.DelayedToolManager(hass)
    manager._store = store
    await manager.async_setup()
    monkeypatch.setattr(
        delayed, "configured_function_tools_from_data", lambda _: [tool]
    )
    monkeypatch.setattr(
        delayed, "latest_function_tool_for_execution", lambda _agent, current: current
    )
    from custom_components.extended_openai_conversation_responses.intercom import (
        IntercomManager,
    )

    intercom = IntercomManager(hass)
    intercom._enabled = True

    def resolve(**kw):
        candidates = kw.get("entity_ids") or [
            "assist_satellite.hall",
            "assist_satellite.kitchen",
        ]
        return [entity for entity in candidates if entity != kw.get("origin_entity_id")]

    monkeypatch.setattr(intercom, "resolve_targets", resolve)
    monkeypatch.setattr(intercom, "_schedule_drain", lambda _: None)
    monkeypatch.setattr(native, "async_get_intercom", AsyncMock(return_value=intercom))

    async def execute(_tool, call, context, exposed):
        await native.NativeFunction().send_broadcast(
            hass, {}, call.tool_args, context, exposed
        )

    monkeypatch.setattr(
        manager,
        "_resolve_agent",
        lambda *_: SimpleNamespace(_execute_function_tool=execute),
    )
    # An unrelated request must not supply the resumed job's origin.
    with bind_request_satellite(hass, "assist_satellite.unrelated"):
        assert not await manager._async_execute_due(record.call_id)
        assert get_request_satellite() == "assist_satellite.unrelated"
    sent = intercom.history()[0]
    assert sent["origin_entity_id"] == (None if legacy else "assist_satellite.kitchen")
    assert sent["targets"] == (
        ["assist_satellite.hall", "assist_satellite.kitchen"]
        if legacy
        else ["assist_satellite.hall"]
    )
    assert not manager._records


def test_invalid_persisted_satellite_is_rejected():
    from tests.test_delayed_tools import _record

    raw = deepcopy(_record().as_dict())
    raw["satellite_id"] = {"untrusted": "shape"}
    with pytest.raises(ValueError, match="satellite_id"):
        delayed.DelayedToolCall.from_dict(raw)


async def test_delayed_broadcast_persists_effective_authority(hass):
    hass.auth.async_get_user.return_value = SimpleNamespace(is_active=True)
    manager = delayed.DelayedToolManager(hass)
    manager._setup_complete = True
    manager._store = MemoryStore()
    entity = SimpleNamespace(
        entry=SimpleNamespace(entry_id="entry"),
        subentry=SimpleNamespace(subentry_id="agent"),
    )
    with bind_active_ha_context(Context(user_id="actual")):
        record = await manager.async_schedule(
            entity, "broadcast", {"message": "Dinner", "destination": "Later alias", "whole_home": None},
            SimpleNamespace(context=Context(user_id="different")),
            function_tool={"function": {"type": "native", "name": "send_broadcast"}},
            execution_delay={"seconds": 5},
        )
    assert record.user_id == manager._store.data["calls"][0]["user_id"] == "actual"
    hass.auth.async_get_user.assert_awaited_once_with("actual")
    assert record.arguments["whole_home"] is None
