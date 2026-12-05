"""Check Usage keeps independent lifetime counts when detail storage is damaged."""

from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest

from custom_components.extended_openai_conversation_responses import usage
from custom_components.extended_openai_conversation_responses.mutation_outcomes import (
    mutation_failure,
)
from tests.test_usage_accounting_recovery import FakeStorage


@pytest.mark.parametrize("damaged", [[], {"obsolete": "unexpected shape"}])
async def test_usage_clear_checks_corrupt_authoritative_readback(monkeypatch, damaged):
    legacy, daily, detail = FakeStorage(), FakeStorage(), FakeStorage()
    manager = usage.UsageManager(legacy, daily, detail)
    await manager.async_initialize()
    await manager.async_record_request(
        successful=True, usage=usage.RequestUsage(total_tokens=7)
    )

    async def lose_ack(_candidate):
        detail.data = deepcopy(damaged)
        raise OSError("details write could not be acknowledged")

    monkeypatch.setattr(detail, "async_save", lose_ack)
    with pytest.raises(OSError, match="could not be acknowledged") as error:
        await manager.async_clear_details(confirm=True)

    outcome = mutation_failure(error.value)
    assert outcome.outcome == "uncertain" and outcome.recovery_pending
    assert "Usage details need storage repair" in manager.dashboard_storage_warning
    assert manager.totals.total_tokens == daily.data["totals"]["total_tokens"] == 7
    assert not manager.requests
    assert detail.data == damaged


async def test_native_usage_emergency_load_rejects_delayed_snapshot(hass):
    store = usage._UsageStore(hass, 1, "usage.snapshot.emergency")
    await store.async_save({"total_tokens": 7})
    path = Path(store.path)
    original = path.read_bytes()
    store.set_load_empty()
    snapshot = Mock(return_value={"total_tokens": 20})

    store.async_delay_save(snapshot, 0)
    assert not store.checkpoint_pending
    assert await store.async_load() is None
    snapshot.assert_not_called()
    assert path.read_bytes() == original
