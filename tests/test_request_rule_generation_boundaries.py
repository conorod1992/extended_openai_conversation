"""Verify Request Rules fail closed across storage, condition and selector changes."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    request_rules as rules,
)
from custom_components.extended_openai_conversation_responses.const import DOMAIN
from custom_components.extended_openai_conversation_responses.guest_mode import (
    GuestCapabilityPolicy,
)
from custom_components.extended_openai_conversation_responses.persistence_hardening import (
    StorageRepairRequired,
)
from homeassistant.exceptions import HomeAssistantError
from tests.test_request_rules import MemoryStore, local_rule


async def test_storage_with_missing_rule_group_keeps_evidence_and_blocks_writes():
    action = local_rule("Grouped", phrases=["check the hall"])
    action["group_id"] = "missing-group"
    saved = {"rules": [action]}
    storage = MemoryStore(saved)
    manager = rules.RequestRules(storage)
    await manager.async_initialize()
    assert manager._repair_required
    before = manager.snapshot()
    manager._rules[0]["name"] = "Unconfirmed change"
    with pytest.raises(StorageRepairRequired, match="Request Rules"):
        await manager._async_save_locked()
    assert manager.snapshot() == before
    assert storage.data == saved and storage.saves == 0


async def test_unavailable_sibling_rule_generation_cannot_be_used_for_restore(
    hass, monkeypatch
):
    damaged = MemoryStore({"rules": "corrupt"})
    factory = Mock(return_value=damaged)
    monkeypatch.setattr(rules, "_request_rule_store", factory)
    with pytest.raises(HomeAssistantError, match=rules.REQUEST_RULES_UNAVAILABLE):
        await rules.async_read_committed_request_rules(hass, "provider", "sibling")
    factory.assert_called_once_with(hass, "provider", "sibling", read_only=True)
    assert damaged.saves == 0


async def test_duration_setup_failure_does_not_prevent_later_checker(hass, caplog):
    manager = rules.RequestRules(MemoryStore())
    manager._hass = hass
    options = [
        {
            "condition": "state",
            "entity_id": "input_boolean.ready",
            "state": "on",
            "options": {"for": 5},
        }
    ]
    manager._committed_condition_configs = lambda: {"first": options, "second": options}
    checker = SimpleNamespace(config=options)
    build = AsyncMock(side_effect=[OSError("private condition detail"), checker])
    manager._async_create_condition_checker = build
    await manager._async_sync_condition_checkers()
    assert build.await_count == 2
    assert manager._condition_checkers == {"second": checker}
    assert "Request Rule condition setup failed" in caplog.text


async def test_condition_generation_change_stops_installing_later_trackers(hass):
    manager = rules.RequestRules(MemoryStore())
    manager._hass = hass
    options = [{"condition": "state", "options": {"for": 5}}]
    manager._committed_condition_configs = lambda: {"first": options, "second": options}

    async def build(_hass, config):
        manager._condition_epoch += 1
        return SimpleNamespace(config=config)

    manager._async_create_condition_checker = AsyncMock(side_effect=build)
    await manager._async_sync_condition_checkers()
    manager._async_create_condition_checker.assert_awaited_once_with(hass, options)
    assert "second" not in manager._condition_checkers


@pytest.mark.parametrize("version", [True, "1", None])
def test_persisted_function_response_version_requires_integer(version):
    rule = {**local_rule(), rules.FUNCTION_RESPONSE_VERSION_FIELD: version}
    with pytest.raises(
        ValueError, match="Function response version must be an integer"
    ):
        rules.validate_rule(rule)


@pytest.mark.parametrize(
    ("text", "validate", "message"),
    [
        ("{room}", True, "requires a capture available before execution"),
        ("{{ request.slots.room }}", False, "Captured selector room is unavailable"),
    ],
)
def test_concrete_selectors_cannot_reference_absent_captures(text, validate, message):
    with pytest.raises(ValueError, match=message):
        rules._prepare_concrete_captures(
            text, {}, validation=validate, concrete=True, key="entity_id"
        )


def test_service_capture_remains_potential_function_dependency():
    assert rules._could_call_function({"action": f"{DOMAIN}.{{operation}}"})
    assert not rules._could_call_function({"action": "light.{operation}"})


async def test_failed_template_render_cannot_authorize_guest_reads(hass):
    policy = GuestCapabilityPolicy(guest_active=True)
    assert not rules._guest_template_reads_allowed(hass, "{{ 1 / 0 }}", policy, {})
