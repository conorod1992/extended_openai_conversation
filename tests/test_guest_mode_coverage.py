"""Residual branch coverage for Guest Mode persistence and policy helpers."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import guest_mode


def _manager(hass, *, loaded=None) -> guest_mode.GuestModeManager:
    manager = guest_mode.GuestModeManager(hass, "entry", "agent")
    manager._store = SimpleNamespace(
        async_load=AsyncMock(return_value=loaded),
        async_save=AsyncMock(),
    )
    return manager


def _utc(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=UTC)


async def test_restrict_and_trusted_update_reject_reverse_intervals(hass) -> None:
    manager = _manager(hass)
    manager._initialized = True
    now = _utc("2026-09-13T09:00:00")

    with pytest.raises(ValueError, match="later than active_from"):
        await manager.async_restrict(
            active_from="2026-09-13T12:00:00+00:00",
            active_until="2026-09-13T11:00:00+00:00",
            now=now,
        )

    with pytest.raises(ValueError, match="later than active_from"):
        await manager.async_update_trusted(
            active_from="2026-09-13T12:00:00+00:00",
            active_until="2026-09-13T12:00:00+00:00",
            now=now,
        )


@pytest.mark.parametrize(
    "value,message",
    [
        ({}, "backup is invalid"),
        ({"schedule": []}, "schedule backup is invalid"),
        (
            {
                "schedule": {
                    "active_from": 123,
                    "active_until": None,
                    "source": "test",
                    "updated_at": "2026-09-13T09:00:00+00:00",
                }
            },
            "active_from is invalid",
        ),
        (
            {
                "schedule": {
                    "active_from": "bad",
                    "active_until": None,
                    "source": "test",
                    "updated_at": "2026-09-13T09:00:00+00:00",
                }
            },
            "active_from is invalid",
        ),
        (
            {
                "schedule": {
                    "active_from": "2026-09-13T10:00:00+00:00",
                    "active_until": None,
                    "source": "",
                    "updated_at": "2026-09-13T09:00:00+00:00",
                }
            },
            "source is invalid",
        ),
    ],
)
def test_backup_validation_rejects_malformed_payloads(value, message) -> None:
    with pytest.raises(ValueError, match=message):
        guest_mode.GuestModeManager.validate_backup_data(value)


def test_backup_validation_accepts_none_and_optional_end() -> None:
    assert guest_mode.GuestModeManager.validate_backup_data({"schedule": None}) is None
    schedule = guest_mode.GuestModeManager.validate_backup_data(
        {
            "schedule": {
                "active_from": "2026-09-13T10:00:00+00:00",
                "active_until": None,
                "source": "test",
                "updated_at": "2026-09-13T09:00:00+00:00",
            }
        }
    )
    assert schedule is not None
    assert schedule.active_until is None


async def test_listener_can_be_removed_and_schedule_expiry_is_not_live(hass) -> None:
    manager = _manager(hass)
    manager._initialized = True
    calls: list[str] = []
    remove = manager.async_add_listener(lambda: calls.append("changed"))
    manager._notify()
    remove()
    manager._notify()
    assert calls == ["changed"]

    manager._schedule = guest_mode.GuestModeSchedule(
        active_from="2026-09-13T08:00:00+00:00",
        active_until="2026-09-13T09:00:00+00:00",
        source="test",
        updated_at="2026-09-13T08:00:00+00:00",
    )
    assert manager._live_or_future_schedule(_utc("2026-09-13T10:00:00")) is None


async def test_shared_manager_is_reused_and_loaded_lookup_matches(hass, monkeypatch) -> None:
    init = AsyncMock()
    monkeypatch.setattr(guest_mode.GuestModeManager, "async_initialize", init)

    assert guest_mode.get_loaded_guest_mode(hass, "entry", "agent") is None
    first = await guest_mode.async_get_guest_mode(hass, "entry", "agent")
    second = await guest_mode.async_get_guest_mode(hass, "entry", "agent")

    assert first is second
    assert guest_mode.get_loaded_guest_mode(hass, "entry", "agent") is first
    assert init.await_count == 2


def test_custom_function_policy_quarantines_malformed_selected_group(
    hass, monkeypatch
) -> None:
    monkeypatch.setattr(
        guest_mode, "get_exposed_entities", lambda _hass: [{"entity_id": "light.guest"}]
    )
    monkeypatch.setattr(
        guest_mode,
        "resolve_guest_selector_entity_ids",
        lambda *_args, **_kwargs: set(),
    )
    monkeypatch.setattr(
        guest_mode, "classify_tool", lambda _tool: guest_mode.FunctionSecurity.CONTROL
    )
    manager = SimpleNamespace(is_active=lambda: True)
    tools = [
        {"spec": {"name": "direct"}},
        {"spec": {"name": "from_group"}},
    ]
    options = {
        guest_mode.CONF_GUEST_POLICY_VERSION: guest_mode.GUEST_POLICY_VERSION,
        guest_mode.CONF_GUEST_FUNCTION_POLICY: "custom",
        guest_mode.CONF_GUEST_ALLOWED_FUNCTION_NAMES: ["direct", "missing"],
        guest_mode.CONF_GUEST_ALLOWED_GROUP_IDS: ["safe"],
        "function_groups": [
            {"id": "safe", "functions": ["from_group", 123]},
            {"id": "other", "functions": ["ignored"]},
        ],
    }

    policy = guest_mode.resolve_guest_policy(hass, options, manager, tools)
    assert policy.configured_tool_names == frozenset({"direct"})


@pytest.mark.parametrize(
    "damaged",
    [
        {"guest_policy_version": 2.0},
        {"guest_policy_version": 3},
        {"guest_policy_version": None},
        {"guest_excluded_entities": "lock.front"},
        {"guest_excluded_entities": ["Lock.front"]},
        {"guest_excluded_domains": ["lock", None]},
        {"guest_excluded_areas": [" "]},
        {"guest_control_excluded_labels": [" away"]},
        {"guest_separate_control_restrictions": "true"},
    ],
)
def test_damaged_exclusion_policies_cannot_grant_access(hass, damaged):
    policy = guest_mode.resolve_guest_policy(
        hass,
        {
            "guest_policy_version": 2,
            "guest_knowledge_policy": "on",
            "guest_shared_memory_policy": "read_write",
            "guest_web_search": True,
            **damaged,
        },
        SimpleNamespace(is_active=lambda: True),
        exposed_entities=[{"entity_id": "lock.front"}],
    )
    assert policy.guest_active
    assert not policy.allows_entity_read("lock.front")
    assert not policy.allows_entity_control("lock.front")
    assert not policy.allows_configured_tool("history")
    assert not policy.knowledge_access
    assert not policy.shared_memory_read
    assert not policy.shared_memory_write
    assert not policy.web_search


@pytest.mark.parametrize("version", [None, 2])
def test_invalid_capability_values_do_not_enable_optional_access(hass, version):
    config = {
        "guest_shared_memory_read": "false",
        "guest_shared_memory_write": 1,
        "guest_knowledge_enabled": "true",
        "guest_web_search": "false",
        "guest_shared_memory_policy": "ON",
        "guest_knowledge_policy": True,
        "guest_function_policy": ["on"],
    }
    if version is not None:
        config["guest_policy_version"] = version
    policy = guest_mode.resolve_guest_policy(
        hass, config, SimpleNamespace(is_active=lambda: True), exposed_entities=[]
    )
    assert not policy.shared_memory_read
    assert not policy.shared_memory_write
    assert not policy.knowledge_access
    assert not policy.web_search
    assert policy.configured_tool_names == frozenset()


def test_legacy_editor_snapshot_translates_without_broadening(hass, monkeypatch) -> None:
    monkeypatch.setattr(
        guest_mode,
        "get_exposed_entities",
        lambda _hass: [
            {"entity_id": "light.one"},
            {"entity_id": "switch.two"},
            {"bad": "ignored"},
        ],
    )
    monkeypatch.setattr(
        guest_mode,
        "_resolve_legacy_entity_ids",
        lambda _hass, _options, *, control, entity_ids=None: (
            {"light.one"} if control else {"light.one", "switch.two"}
        ),
    )
    monkeypatch.setattr(
        guest_mode,
        "_resolve_legacy_policy",
        lambda *_args: guest_mode.GuestCapabilityPolicy(
            True, configured_tool_names=frozenset({"safe_tool"})
        ),
    )

    snapshot = guest_mode.guest_policy_editor_snapshot(
        hass,
        {
            guest_mode.CONF_GUEST_SHARED_MEMORY_READ: False,
            guest_mode.CONF_GUEST_SHARED_MEMORY_WRITE: True,
            guest_mode.CONF_GUEST_KNOWLEDGE_ENABLED: True,
        },
        (),
    )

    assert snapshot[guest_mode.CONF_GUEST_EXCLUDED_ENTITIES] == []
    assert snapshot[guest_mode.CONF_GUEST_CONTROL_EXCLUDED_ENTITIES] == ["switch.two"]
    assert snapshot[guest_mode.CONF_GUEST_FUNCTION_POLICY] == "custom"
    assert snapshot[guest_mode.CONF_GUEST_ALLOWED_FUNCTION_NAMES] == ["safe_tool"]
    assert snapshot[guest_mode.CONF_GUEST_SHARED_MEMORY_POLICY] == "off"


async def test_legacy_editor_preserves_restrictions_on_exposed_entities_without_state(
    tmp_path, monkeypatch
):
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers import (
        area_registry as ar,
        device_registry as dr,
        entity_registry as er,
    )
    from tests.ha_store_test_helpers import initialize_config_entries

    hass = HomeAssistant(str(tmp_path))
    try:
        await initialize_config_entries(hass)
        await ar.async_load(hass, load_empty=True)
        dr.async_setup(hass)
        await dr.async_load(hass, load_empty=True)
        await er.async_load(hass, load_empty=True)
        registry = er.async_get(hass)
        hidden = registry.async_get_or_create("light", "test", "hidden").entity_id
        read_only = registry.async_get_or_create("light", "test", "reader").entity_id
        new = registry.async_get_or_create("light", "test", "new").entity_id
        monkeypatch.setattr(
            guest_mode,
            "async_should_expose",
            lambda _hass, _domain, entity_id: entity_id != new,
        )
        assert hass.states.get(hidden) is None and hass.states.get(read_only) is None
        snapshot = guest_mode.guest_policy_editor_snapshot(
            hass,
            {guest_mode.CONF_GUEST_READABLE_ENTITIES: [read_only]},
            (),
            exposed_entities=[],
        )
        assert snapshot[guest_mode.CONF_GUEST_EXCLUDED_ENTITIES] == [hidden]
        assert snapshot[guest_mode.CONF_GUEST_CONTROL_EXCLUDED_ENTITIES] == [read_only]
    finally:
        await hass.async_stop(force=True)


def test_string_set_and_timestamp_guards(hass, monkeypatch) -> None:
    assert guest_mode._string_set("light.one") == set()
    assert guest_mode._string_set(["light.one", "", 3, "light.two"]) == {
        "light.one",
        "light.two",
    }

    hass.config.time_zone = "UTC"

    with pytest.raises(ValueError, match="ISO 8601"):
        guest_mode._parse_timestamp(hass, "not-a-date", "active_from")

    parsed = guest_mode._parse_timestamp(hass, "2026-09-13T10:00:00", "active_from")
    assert parsed.tzinfo is not None

    monkeypatch.setattr(guest_mode.dt_util, "get_time_zone", lambda _zone: None)
    with pytest.raises(ValueError, match="timezone is unavailable"):
        guest_mode._parse_timestamp(hass, "2026-09-13T10:00:00", "active_from")

    with pytest.raises(ValueError, match="must include timezone"):
        guest_mode._as_utc(datetime(2026, 9, 13, 10, 0, 0))
