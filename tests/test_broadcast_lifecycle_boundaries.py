"""Check Broadcast delivery ownership when HA operations are interrupted."""

import asyncio
from collections import deque
from datetime import UTC, datetime, timedelta
from inspect import CORO_CLOSED, getcoroutinestate
from unittest.mock import Mock

import pytest

from custom_components.extended_openai_conversation_responses import intercom


async def test_worker_admission_cancellation_settles_queued_broadcast(hass):
    manager = intercom.IntercomManager(hass)
    manager._enabled = True
    entity_id = "assist_satellite.kitchen"
    instant = datetime.now(UTC)
    item = intercom.BroadcastMessage(
        id="delivery",
        message="Dinner is ready",
        created_at=instant.isoformat(),
        expires_at=instant + timedelta(seconds=30),
        deadline=intercom.time.monotonic() + 30,
        source="test",
        origin_entity_id=None,
        origin_device_id=None,
        targets=[entity_id],
        deliveries={entity_id: intercom.Delivery(entity_id, "queued_idle")},
    )
    manager._queues[entity_id] = deque([item])
    manager._active[item.id] = item
    hass.async_create_task.side_effect = asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        manager._schedule_drain(entity_id)

    work = hass.async_create_task.call_args.args[0]
    assert getcoroutinestate(work) == CORO_CLOSED
    assert entity_id not in manager._workers
    assert entity_id not in manager._queues
    assert item.deliveries[entity_id].status == "failed"
    assert item.deliveries[entity_id].detail == "worker_unavailable"
    assert manager.history()[0]["id"] == item.id
    hass.services.async_call.assert_not_awaited()


async def test_shutdown_detaches_every_orphan_expiry_despite_timer_failure(hass):
    manager = intercom.IntercomManager(hass)
    failed = Mock(side_effect=OSError("already detached"))
    pending = Mock()
    manager._expiry_by_message.update(first=failed, second=pending)

    await manager.async_shutdown()

    assert manager._expiry_by_message == {}
    failed.assert_called_once_with()
    pending.assert_called_once_with()


def test_reserved_broadcast_alias_takes_precedence_and_warns_once(hass, caplog):
    manager = intercom.IntercomManager(hass)
    catalog = {
        key: [] for key in ("satellites", "devices", "areas", "floors", "labels")
    }
    catalog["labels"].append({"name": "Downstairs", "aliases": ["Everyone"]})

    for name in ("Everyone", " everyone "):
        assert manager.resolve_named_target(name, catalog=catalog) == {
            "whole_home": True,
            "name": name.strip(),
        }
    assert caplog.text.count("conflicts with a reserved whole-home phrase") == 1
