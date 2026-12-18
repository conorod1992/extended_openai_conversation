"""Configuration writes must retain ownership across suspension and cancellation."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    execution_outcomes,
    live_subentry_updates as updates,
    operation_settlement,
    persistence_hardening,
    restore_recovery,
)
from custom_components.extended_openai_conversation_responses.agent_maintenance import (
    get_agent_maintenance_gate,
)
from homeassistant.exceptions import HomeAssistantError


@pytest.fixture
def target(hass):
    entry = SimpleNamespace(entry_id="entry")
    subentry = SimpleNamespace(subentry_id="agent", data={"limit": 1}, title="First")
    gate = get_agent_maintenance_gate(hass, entry.entry_id, subentry.subentry_id)
    return entry, subentry, gate


async def test_verified_write_requires_the_exclusive_owner(hass, target):
    entry, subentry, gate = target
    write = AsyncMock()
    async with gate.shared():
        with pytest.raises(HomeAssistantError, match="exclusive save"):
            await updates.async_verify_subentry_write(hass, entry, subentry, write)
    write.assert_not_awaited()


@pytest.mark.parametrize("change", ["title", "data", "replaced_generation"])
async def test_verified_write_rejects_stale_snapshot_before_submission(
    hass, target, monkeypatch, change
):
    """Core can update the entry between taking the snapshot and starting the task."""
    entry, subentry, gate = target
    write = AsyncMock()
    settle = operation_settlement.async_observe_owned_operation

    async def delayed_start(operation):
        if change == "title":
            subentry.title = "HA rename"
        else:
            subentry.data = {"limit": 2 if change == "data" else 1}
        return await settle(operation)

    monkeypatch.setattr(
        operation_settlement, "async_observe_owned_operation", delayed_start
    )
    async with gate.exclusive():
        with pytest.raises(HomeAssistantError, match="changed before saving"):
            await updates.async_verify_subentry_write(hass, entry, subentry, write)
    write.assert_not_awaited()
    assert subentry.title == ("HA rename" if change == "title" else "First")
    assert subentry.data == {"limit": 2 if change == "data" else 1}


@pytest.mark.parametrize("renamed", [False, True])
async def test_write_rejected_before_publication_does_not_issue_a_rollback(
    hass, target, monkeypatch, renamed
):
    entry, subentry, gate = target
    verify = AsyncMock()
    monkeypatch.setattr(restore_recovery, "async_persist_config_entries", verify)
    rollback = Mock()
    monkeypatch.setattr(updates, "update_configuration_subentry", rollback)

    async def write():
        if renamed:
            subentry.title = "HA rename"
        raise HomeAssistantError("Rejected before publication")

    async with gate.exclusive():
        with pytest.raises(HomeAssistantError, match="Rejected before publication"):
            await updates.async_verify_subentry_write(hass, entry, subentry, write)
    verify.assert_not_awaited()
    rollback.assert_not_called()
    assert subentry.title == ("HA rename" if renamed else "First")


@pytest.mark.parametrize("failed", [False, True])
async def test_interrupted_verified_write_holds_gate_until_outcome(
    hass, target, monkeypatch, failed
):
    """Do not publish a transient shortcut grant to a racing reader."""
    entry, subentry, gate = target
    started, release = asyncio.Event(), asyncio.Event()
    observed = []

    async def verify(*_args):
        observed.append((subentry.title, subentry.data["limit"]))
        if len(observed) == 1:
            started.set()
            await release.wait()
            if failed:
                raise OSError("Unverified write")

    def update(_entry, current, *, title, data):
        current.data = data
        current.title = title

    async def save():
        async def write():
            update(entry, subentry, title="Requested", data={"limit": 2})

        async with gate.exclusive():
            await updates.async_verify_subentry_write(
                hass, entry, subentry, write, requested_title="Requested"
            )

    async def read():
        async with gate.shared():
            return subentry.title, subentry.data["limit"]

    monkeypatch.setattr(restore_recovery, "async_persist_config_entries", verify)
    monkeypatch.setattr(hass.config_entries, "async_update_subentry", update)
    writer = asyncio.create_task(save())
    await asyncio.wait_for(started.wait(), 5)
    reader = asyncio.create_task(read())
    try:
        for _ in range(2):
            writer.cancel()
            await asyncio.sleep(0)
            assert not writer.done()
            assert not reader.done()
        subentry.title = "HA rename"
    finally:
        release.set()
    with pytest.raises(OSError if failed else asyncio.CancelledError):
        await writer
    assert await reader == ("HA rename", 1 if failed else 2)
    assert observed == [("Requested", 2)] + ([("HA rename", 1)] if failed else [])


async def test_preflight_refusal_leaves_an_external_future_with_its_owner(monkeypatch):
    restore, remember, invalidate = Mock(), Mock(), Mock()
    pending = asyncio.get_running_loop().create_future()
    monkeypatch.setattr(
        execution_outcomes,
        "execution_started",
        Mock(side_effect=HomeAssistantError("Refused")),
    )
    try:
        with pytest.raises(HomeAssistantError, match="Refused"):
            await persistence_hardening._async_settle_transactional_save(
                pending, restore, remember, None, invalidate
            )
        restore.assert_called_once_with()
        remember.assert_not_called()
        invalidate.assert_not_called()
        assert not pending.done()
    finally:
        pending.cancel()


async def test_storage_cancellation_rolls_back_before_exposing_a_grant(
    hass, target, monkeypatch
):
    """The store itself can cancel independently of the caller awaiting settlement."""
    entry, subentry, gate = target
    subentry.data = {"shortcut_creation": "off"}
    verify = AsyncMock(side_effect=[asyncio.CancelledError(), None])
    monkeypatch.setattr(restore_recovery, "async_persist_config_entries", verify)

    def update(_entry, current, *, data, **_kwargs):
        current.data = data

    monkeypatch.setattr(hass.config_entries, "async_update_subentry", update)
    async with gate.exclusive():
        with pytest.raises(asyncio.CancelledError):
            async with updates.async_saved_configuration(
                hass,
                entry,
                subentry,
                data={"shortcut_creation": "anyone"},
                updated_fields={"shortcut_creation"},
            ):
                pytest.fail("A failed write cannot produce a receipt")
    async with gate.shared():
        assert subentry.data == {"shortcut_creation": "off"}
    assert verify.await_count == 2
