"""Usage sensor events preserve counters, errors and retention polling."""

import asyncio
from unittest.mock import Mock

import pytest

from homeassistant.helpers.json import json_bytes
from custom_components.extended_openai_conversation_responses.sensor import (
    LastResponseUsageSensor,
    UsageMonthSensor,
    UsageSensor,
    UsageTodaySensor,
)
from custom_components.extended_openai_conversation_responses.usage import UsageManager
from tests.test_sensor_coverage import _subentry
from tests.test_usage import FailingStorage, FakeStorage


def test_lifetime_sensor_preserves_counters_when_breakdown_exceeds_recorder_budget():
    manager = UsageManager(FakeStorage())
    manager.totals.conversation_count = 2
    manager.totals.total_tokens = 73
    manager.totals.details = {"provider_counter": 5}
    entity = UsageSensor(_subentry(), manager)

    assert entity.extra_state_attributes == manager.as_dict()
    manager.totals.details = {f"counter_{index}_🔸": 1 for index in range(1000)}
    attributes = entity.extra_state_attributes

    assert len(json_bytes(attributes)) <= 15 * 1024
    assert attributes == {**manager.as_dict(), "details": {}}
    assert entity.native_value == 73
    assert len(manager.totals.details) == 1000


@pytest.mark.parametrize(
    "sensor_type,poll",
    [
        (UsageSensor, False),
        (UsageTodaySensor, False),
        (UsageMonthSensor, False),
        (LastResponseUsageSensor, True),
    ],
)
def test_polling_policy_respects_dynamic_last_response_expiry(sensor_type, poll):
    assert sensor_type(_subentry(), Mock()).should_poll is poll


@pytest.mark.parametrize("failed_save", [False, True])
async def test_compatibility_counter_notifies_even_when_save_raises(failed_save):
    manager = UsageManager(FailingStorage() if failed_save else FakeStorage())
    await manager.async_initialize()
    observed = []
    remove = manager.async_add_listener(lambda: observed.append(manager.as_dict()))
    if failed_save:
        with pytest.raises(OSError, match="disk full"):
            await manager.async_record_conversation()
    else:
        await manager.async_record_conversation()
        assert manager._storage.data["conversation_count"] == 1
    assert manager.totals.conversation_count == 1
    assert len(observed) == 1
    assert observed[0]["conversation_count"] == 1
    remove()
    await manager.async_prepare_for_deletion()


async def test_compatibility_counter_preserves_cancellation_and_notifies():
    class CancelledStorage(FakeStorage):
        async def async_save(self, _data):
            raise asyncio.CancelledError

    manager = UsageManager(CancelledStorage())
    await manager.async_initialize()
    listener = Mock()
    manager.async_add_listener(listener)
    with pytest.raises(asyncio.CancelledError):
        await manager.async_record_conversation()
    listener.assert_called_once_with()
    assert manager.totals.conversation_count == 1
