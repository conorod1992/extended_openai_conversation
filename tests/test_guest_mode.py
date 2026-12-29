"""Focused tests for backend-enforced Guest Mode."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import NoReturn
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import guest_mode
from custom_components.extended_openai_conversation_responses.agent_config import (
    AgentConfigError,
    agent_config_defaults,
    validate_function_tools,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_ARCHIVE_ENABLED,
    CONF_GUEST_ALLOWED_GROUP_IDS,
    CONF_GUEST_CONTROL_EXCLUDED_AREAS,
    CONF_GUEST_CONTROL_EXCLUDED_DOMAINS,
    CONF_GUEST_CONTROL_EXCLUDED_ENTITIES,
    CONF_GUEST_CONTROL_EXCLUDED_LABELS,
    CONF_GUEST_CONTROLLABLE_DOMAINS,
    CONF_GUEST_EXCLUDED_AREAS,
    CONF_GUEST_EXCLUDED_DOMAINS,
    CONF_GUEST_EXCLUDED_ENTITIES,
    CONF_GUEST_EXCLUDED_LABELS,
    CONF_GUEST_FUNCTION_POLICY,
    CONF_GUEST_KNOWLEDGE_ENABLED,
    CONF_GUEST_MODE_ENABLED,
    CONF_GUEST_POLICY_VERSION,
    CONF_GUEST_READABLE_DOMAINS,
    CONF_GUEST_SEPARATE_CONTROL_RESTRICTIONS,
    CONF_GUEST_SHARED_MEMORY_POLICY,
    CONF_GUEST_SHARED_MEMORY_READ,
    CONF_GUEST_SHARED_MEMORY_WRITE,
    CONF_KNOWLEDGE_ENABLED,
    CONF_MEMORY_MODE,
    CONF_PROMPT,
    CONF_SHARED_MEMORY_MODE,
    CONF_TEMPORARY_MEMORY,
    GUEST_POLICY_VERSION,
    MEMORY_MODE_AUTOMATIC,
    SERVICE_GUEST_MODE_DISABLE,
    SERVICE_GUEST_MODE_UPDATE,
    SHARED_MEMORY_AUTOMATIC,
    TEMPORARY_MEMORY_BALANCED,
)
from custom_components.extended_openai_conversation_responses.conversation import (
    _ACTIVE_GUEST_POLICY,
    ExtendedOpenAIAgentEntity,
)
from custom_components.extended_openai_conversation_responses.guest_mode import (
    GUEST_MODE_PROMPT,
    GuestCapabilityPolicy,
    GuestModeManager,
    resolve_guest_policy,
)
from custom_components.extended_openai_conversation_responses.persistence_hardening import (
    StorageRepairRequired,
)
from custom_components.extended_openai_conversation_responses.prompt import (
    render_effective_prompt,
)
from custom_components.extended_openai_conversation_responses.request import (
    assemble_integration_function_tools,
)
from custom_components.extended_openai_conversation_responses.services import (
    async_setup_services,
)
from homeassistant.helpers import device_registry as dr, entity_registry as er


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=UTC)


def _manager(hass) -> GuestModeManager:
    manager = GuestModeManager(hass, "entry", "agent")
    manager._store = SimpleNamespace(async_save=AsyncMock(), async_load=AsyncMock())
    manager._initialized = True
    return manager


@pytest.mark.parametrize("timestamp", ["invalid", "2026-10-25T02:00:00"])
def test_internal_guest_timestamp_without_a_clock_requires_an_offset(timestamp):
    with pytest.raises(ValueError, match="active_from is invalid"):
        guest_mode._parse_timestamp(None, timestamp, "active_from")


@pytest.mark.parametrize(
    ("wall", "error"),
    [
        ("2026-03-29T01:15:00", "does not exist"),
        ("2026-10-25T01:15:00", "occurs twice"),
    ],
)
def test_guest_schedule_demands_unambiguous_authored_local_time(hass, wall, error):
    hass.config.time_zone = "Europe/Dublin"
    with pytest.raises(ValueError, match=error):
        guest_mode._parse_timestamp(hass, wall, "active_from", authored=True)


def test_guest_schedule_reports_unavailable_timezone_and_out_of_range_time(
    hass, monkeypatch
):
    hass.config.time_zone = "Unknown/Zone"
    with pytest.raises(ValueError, match="timezone is unavailable"):
        guest_mode._parse_timestamp(
            hass, "2026-10-25T05:30", "active_from", authored=True
        )

    from custom_components.extended_openai_conversation_responses import local_time

    def out_of_range(*_):
        raise OverflowError("clock boundary")

    hass.config.time_zone = "UTC"
    monkeypatch.setattr(local_time, "wall_time_instants", out_of_range)
    with pytest.raises(ValueError, match="outside the supported range"):
        guest_mode._parse_timestamp(
            hass, "0001-01-01T00:00", "active_from", authored=True
        )


async def test_guest_continuity_identity_vanishes_when_schedule_becomes_unavailable(
    hass, monkeypatch,
):
    manager = _manager(hass)
    now = _time("2026-08-21T12:00:00")
    monkeypatch.setattr(guest_mode.dt_util, "utcnow", lambda: now)
    assert manager.continuity_activation is None
    await manager.async_update_trusted(
        active_from="2026-08-21T11:00:00+00:00",
        active_until="2026-08-21T13:00:00+00:00",
        now=now,
    )
    assert manager.continuity_activation is not None
    manager._persistence_unavailable = True
    assert manager.continuity_activation is None


async def test_trusted_interval_states_and_disable(hass) -> None:
    manager = _manager(hass)
    now = _time("2026-08-21T12:00:00")
    scheduled = await manager.async_update_trusted(
        active_from="2026-08-22T12:00:00+00:00",
        active_until="2026-08-23T12:00:00+00:00",
        now=now,
    )
    assert scheduled["state"] == "scheduled"
    assert manager.status(_time("2026-08-22T18:00:00"))["state"] == "active"
    assert manager.status(_time("2026-08-24T12:00:00"))["state"] == "inactive"

    await manager.async_update_trusted(indefinite=True, now=now)
    assert manager.status(now)["state"] == "active_indefinitely"
    assert (await manager.async_disable_trusted())["state"] == "inactive"


@pytest.mark.parametrize("start", [None, "2026-08-22T12:00:00+00:00"])
@pytest.mark.parametrize("end,indefinite", [(None, False), (None, True), ("2026-08-24T12:00:00+00:00", False), ("2026-08-24T12:00:00+00:00", True)])
async def test_trusted_update_replaces_interval_with_documented_omission_semantics(hass, start, end, indefinite):
    manager = _manager(hass)
    now = _time("2026-08-21T12:00:00")
    await manager.async_update_trusted(active_until="2026-08-23T12:00:00+00:00", now=now)
    result = await manager.async_update_trusted(active_from=start, active_until=end, indefinite=indefinite, now=now)
    assert result["active_from"] == (start or now.isoformat())
    assert result["active_until"] == (None if indefinite else end)
    assert result["indefinite"] is (indefinite or end is None)


async def test_llm_restriction_is_monotonic(hass) -> None:
    manager = _manager(hass)
    now = _time("2026-08-21T12:00:00")
    await manager.async_update_trusted(
        active_from="2026-08-22T12:00:00+00:00",
        active_until="2026-08-23T12:00:00+00:00",
        now=now,
    )

    await manager.async_restrict(
        active_from="2026-08-22T18:00:00+00:00",
        active_until="2026-08-23T06:00:00+00:00",
        now=now,
    )
    assert manager.schedule.active_from == "2026-08-22T12:00:00+00:00"
    assert manager.schedule.active_until == "2026-08-23T12:00:00+00:00"

    await manager.async_restrict(
        active_from="2026-08-22T06:00:00+00:00",
        active_until="2026-08-24T12:00:00+00:00",
        now=now,
    )
    assert manager.schedule.active_from == "2026-08-22T06:00:00+00:00"
    assert manager.schedule.active_until == "2026-08-24T12:00:00+00:00"

    await manager.async_restrict(make_indefinite=True, now=now)
    assert manager.schedule.active_until is None
    await manager.async_restrict(active_until="2026-08-25T12:00:00+00:00", now=now)
    assert manager.schedule.active_until is None


async def test_llm_extension_without_start_preserves_scheduled_window(hass) -> None:
    manager = _manager(hass)
    now = _time("2026-08-21T15:00:00")
    await manager.async_update_trusted(
        active_from="2026-08-21T18:00:00+00:00",
        active_until="2026-08-21T23:00:00+00:00",
        now=now,
    )

    extended = await manager.async_restrict(
        active_until="2026-08-21T23:30:00+00:00", now=now
    )
    assert extended["state"] == "scheduled"
    assert extended["active_from"] == "2026-08-21T18:00:00+00:00"
    assert extended["active_until"] == "2026-08-21T23:30:00+00:00"
    assert not extended["currently_active"]

    # Explicit earlier starts remain a permitted widening operation.
    earlier = await manager.async_restrict(
        active_from="2026-08-21T14:30:00+00:00",
        active_until="2026-08-22T00:00:00+00:00",
        now=now,
    )
    assert earlier["currently_active"]
    assert earlier["active_from"] == "2026-08-21T14:30:00+00:00"
    assert earlier["active_until"] == "2026-08-22T00:00:00+00:00"


async def test_llm_omitted_start_uses_now_when_no_live_schedule(hass) -> None:
    manager = _manager(hass)
    now = _time("2026-08-21T15:00:00")
    enabled = await manager.async_restrict(
        active_until="2026-08-21T23:00:00+00:00", now=now
    )
    assert enabled["currently_active"]
    assert enabled["active_from"] == "2026-08-21T15:00:00+00:00"


def test_resolved_policy_intersects_read_and_control(hass, monkeypatch) -> None:
    manager = _manager(hass)
    manager._schedule = SimpleNamespace(
        active_from="2026-01-01T00:00:00+00:00",
        active_until=None,
        source="test",
        updated_at=None,
    )
    hass.states.async_all.return_value = [
        SimpleNamespace(entity_id="light.guest"),
        SimpleNamespace(entity_id="lock.private"),
    ]
    monkeypatch.setattr(
        guest_mode,
        "get_exposed_entities",
        lambda _hass: [{"entity_id": "light.guest"}],
    )
    monkeypatch.setattr(
        er,
        "async_get",
        lambda _hass: SimpleNamespace(async_get=lambda _entity_id: None),
    )
    monkeypatch.setattr(
        dr,
        "async_get",
        lambda _hass: SimpleNamespace(async_get=lambda _device_id: None),
    )
    options = {
        CONF_GUEST_READABLE_DOMAINS: ["light", "lock"],
        CONF_GUEST_CONTROLLABLE_DOMAINS: ["light", "lock"],
        CONF_GUEST_SHARED_MEMORY_READ: True,
        CONF_GUEST_SHARED_MEMORY_WRITE: False,
        CONF_GUEST_KNOWLEDGE_ENABLED: True,
    }
    tools = [
        {
            "guest_allowed": True,
            "spec": {"name": "safe"},
            "function": {"type": "native", "name": "get_history"},
        },
        {
            "spec": {"name": "owner_only"},
            "function": {"type": "native", "name": "get_history"},
        },
    ]
    policy = resolve_guest_policy(hass, options, manager, tools)

    assert policy.readable_entity_ids == frozenset({"light.guest"})
    assert policy.controllable_entity_ids == frozenset({"light.guest"})
    assert policy.configured_tool_names == frozenset({"safe"})

    assert policy.personal_memory_read is False
    assert policy.shared_memory_read is True
    assert policy.shared_memory_write is False
    assert policy.archive_retention is False
    assert policy.temporary_memory is False
    assert policy.knowledge_access is True
    assert policy.web_search is False


def test_disabling_controls_does_not_weaken_active_guest_policy(
    hass, monkeypatch
) -> None:
    manager = _manager(hass)
    monkeypatch.setattr(manager, "is_active", lambda: True)
    hass.states.async_all.return_value = []
    monkeypatch.setattr(
        er,
        "async_get",
        lambda _hass: SimpleNamespace(async_get=lambda _entity_id: None),
    )
    monkeypatch.setattr(
        dr,
        "async_get",
        lambda _hass: SimpleNamespace(async_get=lambda _device_id: None),
    )

    policy = resolve_guest_policy(
        hass,
        {CONF_GUEST_MODE_ENABLED: False},
        manager,
    )

    assert policy.guest_active is True
    assert policy.archive_retention is False
    assert policy.personal_memory_read is False


def test_guest_integration_tools_are_filtered() -> None:
    options = agent_config_defaults()
    options.update(
        {
            CONF_GUEST_MODE_ENABLED: True,
            CONF_MEMORY_MODE: MEMORY_MODE_AUTOMATIC,
            CONF_SHARED_MEMORY_MODE: SHARED_MEMORY_AUTOMATIC,
            CONF_TEMPORARY_MEMORY: TEMPORARY_MEMORY_BALANCED,
            CONF_ARCHIVE_ENABLED: True,
            CONF_KNOWLEDGE_ENABLED: True,
            CONF_PROMPT: "You are helpful.",
        }
    )
    policy = GuestCapabilityPolicy(
        True,
        shared_memory_read=True,
        shared_memory_write=False,
        archive_access=False,
        archive_retention=False,
        knowledge_access=False,
        temporary_memory=False,
        skills=False,
        web_search=False,
    )
    tools = assemble_integration_function_tools(
        options,
        set(),
        memory_scope_available=True,
        temporary_scope_available=True,
        knowledge_available=True,
        guest_policy=policy,
    )
    names = {tool["spec"]["name"] for tool in tools}
    assert names == {"memory_search", "memory_list", "guest_mode_restrict"}


def test_guest_prompt_omits_private_capability_sections(hass) -> None:
    options = agent_config_defaults()
    options.update(
        {
            CONF_MEMORY_MODE: MEMORY_MODE_AUTOMATIC,
            CONF_TEMPORARY_MEMORY: TEMPORARY_MEMORY_BALANCED,
            CONF_ARCHIVE_ENABLED: True,
            CONF_KNOWLEDGE_ENABLED: True,
            CONF_PROMPT: "You are helpful.",
        }
    )
    user_input = SimpleNamespace(text="hello")
    policy = GuestCapabilityPolicy(
        True,
        shared_memory_read=False,
        shared_memory_write=False,
        archive_access=False,
        archive_retention=False,
        knowledge_access=False,
        temporary_memory=False,
        skills=False,
        web_search=False,
    )
    rendered = render_effective_prompt(
        hass,
        options,
        exposed_entities=[],
        current_device_id=None,
        user_input=user_input,
        skills=[],
        knowledge_available=True,
        guest_policy=policy,
    )
    keys = {section.key for section in rendered.sections}
    assert GUEST_MODE_PROMPT.strip() in rendered.text
    assert "persistent_memory_instructions" not in keys
    assert "temporary_memory_instructions" not in keys
    assert "archive_instructions" not in keys
    assert "knowledge_instructions" not in keys


def test_execution_argument_guard_blocks_hidden_and_broad_targets() -> None:
    policy = GuestCapabilityPolicy(
        True,
        readable_entity_ids=frozenset({"light.guest"}),
        controllable_entity_ids=frozenset({"light.guest"}),
    )
    allowed = ExtendedOpenAIAgentEntity._guest_arguments_allowed
    assert allowed({"entity_id": "light.guest"}, policy, control=True)
    assert not allowed({"entity_id": "lock.private"}, policy, control=True)
    assert not allowed({"area_id": "whole_house"}, policy, control=True)
    assert not allowed(
        {"statistic_ids": ["sensor.private_energy"]}, policy, control=False
    )
    assert not allowed(
        {"list": [{"service_data": {"entity_id": "light.guest, lock.private"}}]},
        policy,
        control=True,
    )
    assert ExtendedOpenAIAgentEntity._is_guest_unscopable_tool(
        {"function": {"type": "native", "name": "get_energy"}}
    )


@pytest.mark.parametrize(
    ("selector_key", "selector_value", "selection_attribute"),
    [
        ("area_id", "kitchen", "area_ids"),
        ("device_id", "kitchen-device", "device_ids"),
        ("label_id", "kitchen-label", "label_ids"),
    ],
)
def test_runtime_broad_target_denies_if_any_ha_resolved_entity_is_forbidden(
    hass, monkeypatch, selector_key, selector_value, selection_attribute
) -> None:
    entity = object.__new__(ExtendedOpenAIAgentEntity)
    entity.hass = hass

    def resolve(_hass, selection):
        assert getattr(selection, selection_attribute) == {selector_value}
        return SimpleNamespace(
            referenced=set(),
            indirectly_referenced={"light.kitchen_ceiling", "light.kitchen_cabinet"},
        )

    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.guest_mode.target_helpers.async_extract_referenced_entity_ids",
        resolve,
    )
    policy = GuestCapabilityPolicy(
        True,
        readable_entity_ids=frozenset({"light.kitchen_ceiling"}),
        controllable_entity_ids=frozenset({"light.kitchen_ceiling"}),
    )
    assert not entity._guest_arguments_allowed_runtime(
        {selector_key: selector_value}, policy, control=True
    )


@pytest.mark.parametrize(
    ("selector_key", "selector_value"),
    [
        ("area_id", "kitchen"),
        ("device_id", "kitchen-device"),
        ("label_id", "kitchen-label"),
    ],
)
def test_runtime_broad_target_allows_only_when_every_resolved_entity_is_allowed(
    hass, monkeypatch, selector_key, selector_value
) -> None:
    entity = object.__new__(ExtendedOpenAIAgentEntity)
    entity.hass = hass
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.guest_mode.target_helpers.async_extract_referenced_entity_ids",
        lambda _hass, _selection: SimpleNamespace(
            referenced=set(),
            indirectly_referenced={"light.one", "light.two"},
        ),
    )
    policy = GuestCapabilityPolicy(
        True,
        readable_entity_ids=frozenset({"light.one", "light.two"}),
        controllable_entity_ids=frozenset({"light.one", "light.two"}),
    )
    assert entity._guest_arguments_allowed_runtime(
        {selector_key: selector_value}, policy, control=True
    )


def test_runtime_direct_entity_and_inactive_guest_behavior(hass, monkeypatch) -> None:
    entity = object.__new__(ExtendedOpenAIAgentEntity)
    entity.hass = hass
    policy = GuestCapabilityPolicy(
        True,
        readable_entity_ids=frozenset({"light.guest"}),
        controllable_entity_ids=frozenset({"light.guest"}),
    )
    assert entity._guest_arguments_allowed_runtime(
        {"entity_id": "light.guest"}, policy, control=True
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.guest_mode.target_helpers.async_extract_referenced_entity_ids",
        lambda *_args: pytest.fail("inactive Guest Mode must not resolve targets"),
    )
    assert entity._guest_arguments_allowed_runtime(
        {"area_id": "whole-house"},
        GuestCapabilityPolicy.unrestricted(),
        control=True,
    )


def test_runtime_broad_target_denies_when_ha_resolves_no_entities(
    hass, monkeypatch
) -> None:
    entity = object.__new__(ExtendedOpenAIAgentEntity)
    entity.hass = hass
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.guest_mode.target_helpers.async_extract_referenced_entity_ids",
        lambda _hass, _selection: SimpleNamespace(
            referenced=set(), indirectly_referenced=set()
        ),
    )
    assert not entity._guest_arguments_allowed_runtime(
        {"label_id": "missing-label"},
        GuestCapabilityPolicy(True),
        control=True,
    )


def test_mid_request_activation_is_pinned_until_turn_ends(monkeypatch) -> None:
    entity = object.__new__(ExtendedOpenAIAgentEntity)
    active = GuestCapabilityPolicy(
        True,
        readable_entity_ids=frozenset(),
        controllable_entity_ids=frozenset(),
    )
    entity._guest_mode = SimpleNamespace(is_active=lambda: True)
    live = iter([active, GuestCapabilityPolicy.unrestricted()])
    monkeypatch.setattr(entity, "_resolve_live_guest_policy", lambda: next(live))
    token = _ACTIVE_GUEST_POLICY.set(GuestCapabilityPolicy.unrestricted())
    try:
        assert entity._effective_guest_policy().guest_active is True
        assert entity._effective_guest_policy().guest_active is True
    finally:
        _ACTIVE_GUEST_POLICY.reset(token)


def test_group_and_tool_guest_flags_are_both_required() -> None:
    tools = [
        {"guest_allowed": True, "spec": {"name": "grouped"}},
        {"guest_allowed": True, "spec": {"name": "ungrouped"}},
    ]
    owner_only_group = {
        "id": "private",
        "name": "Private",
        "description": "Private",
        "loading_mode": "always",
        "functions": ["grouped"],
    }
    policy = GuestCapabilityPolicy(
        True,
        configured_tool_names=frozenset({"grouped", "ungrouped"}),
        legacy_function_flags=True,
    )
    filtered, groups = ExtendedOpenAIAgentEntity._filter_guest_tools_and_groups(
        tools, [owner_only_group], policy
    )
    assert {tool["spec"]["name"] for tool in filtered} == {"ungrouped"}
    assert groups == []

    owner_only_group["guest_allowed"] = True
    filtered, groups = ExtendedOpenAIAgentEntity._filter_guest_tools_and_groups(
        tools, [owner_only_group], policy
    )
    assert {tool["spec"]["name"] for tool in filtered} == {
        "grouped",
        "ungrouped",
    }
    assert groups[0]["functions"] == ["grouped"]


def test_parent_labels_only_narrow_guest_access(hass, monkeypatch) -> None:
    manager = _manager(hass)
    monkeypatch.setattr(manager, "is_active", lambda: True)
    devices = {
        "parent": SimpleNamespace(labels={"private"}),
        "child": SimpleNamespace(parent_device_id="parent"),
        "routed": SimpleNamespace(via_device_id="parent"),
    }
    entities = {
        f"light.{key}": SimpleNamespace(device_id=key) for key in ("child", "routed")
    }
    monkeypatch.setattr(er, "async_get", lambda _: SimpleNamespace(async_get=entities.get))
    monkeypatch.setattr(dr, "async_get", lambda _: SimpleNamespace(async_get=devices.get))
    monkeypatch.setattr(dr, "async_get_effective_area_id", lambda *_: None, raising=False)

    def policy(options):
        return resolve_guest_policy(
            hass, options, manager,
            exposed_entities=[{"entity_id": key} for key in entities],
        )

    current = {CONF_GUEST_POLICY_VERSION: GUEST_POLICY_VERSION}
    denied = policy({**current, CONF_GUEST_EXCLUDED_LABELS: ["private"]})
    assert denied.readable_entity_ids == denied.controllable_entity_ids == {"light.routed"}
    restricted = policy({
        **current,
        CONF_GUEST_SEPARATE_CONTROL_RESTRICTIONS: True,
        CONF_GUEST_CONTROL_EXCLUDED_LABELS: ["private"],
    })
    assert restricted.readable_entity_ids == set(entities)
    assert restricted.controllable_entity_ids == {"light.routed"}
    legacy = policy({
        guest_mode.CONF_GUEST_READABLE_LABELS: ["private"],
        guest_mode.CONF_GUEST_CONTROLLABLE_LABELS: ["private"],
    })
    assert not legacy.readable_entity_ids and not legacy.controllable_entity_ids


def test_v2_exclusions_union_and_control_is_subset(hass, monkeypatch) -> None:
    manager = _manager(hass)
    monkeypatch.setattr(manager, "is_active", lambda: True)
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.guest_mode.get_exposed_entities",
        lambda _hass: [
            {"entity_id": "light.kitchen"},
            {"entity_id": "light.hall"},
            {"entity_id": "lock.front"},
        ],
    )
    monkeypatch.setattr(
        er, "async_get", lambda _hass: SimpleNamespace(async_get=lambda _id: None)
    )
    monkeypatch.setattr(
        dr, "async_get", lambda _hass: SimpleNamespace(async_get=lambda _id: None)
    )
    policy = resolve_guest_policy(
        hass,
        {
            CONF_GUEST_POLICY_VERSION: GUEST_POLICY_VERSION,
            CONF_GUEST_EXCLUDED_DOMAINS: ["lock"],
            CONF_GUEST_SEPARATE_CONTROL_RESTRICTIONS: True,
            CONF_GUEST_CONTROL_EXCLUDED_DOMAINS: ["light"],
            CONF_GUEST_FUNCTION_POLICY: "off",
            CONF_GUEST_SHARED_MEMORY_POLICY: "off",
        },
        manager,
    )
    assert policy.readable_entity_ids == frozenset({"light.kitchen", "light.hall"})
    assert policy.controllable_entity_ids == frozenset()
    assert policy.controllable_entity_ids <= policy.readable_entity_ids


def test_v2_function_on_still_denies_unsafe_native(hass, monkeypatch) -> None:
    manager = _manager(hass)
    monkeypatch.setattr(manager, "is_active", lambda: True)
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.guest_mode.get_exposed_entities",
        lambda _hass: [],
    )
    tools = [
        {
            "spec": {"name": "safe"},
            "function": {"type": "native", "name": "execute_service"},
        },
        {
            "spec": {"name": "energy"},
            "function": {"type": "native", "name": "get_energy"},
        },
        {
            "spec": {"name": "unsafe_composite"},
            "function": {
                "type": "composite",
                "sequence": [{"type": "native", "name": "add_automation"}],
            },
        },
        {
            "spec": {"name": "dynamic_script"},
            "function": {
                "type": "script",
                "sequence": [
                    {
                        "service": "{{ service_name }}",
                        "target": {"entity_id": "lock.front"},
                    }
                ],
            },
        },
    ]
    policy = resolve_guest_policy(
        hass,
        {
            CONF_GUEST_POLICY_VERSION: GUEST_POLICY_VERSION,
            CONF_GUEST_FUNCTION_POLICY: "on",
        },
        manager,
        tools,
    )
    assert policy.configured_tool_names == frozenset({"safe"})

    custom = resolve_guest_policy(
        hass,
        {
            CONF_GUEST_POLICY_VERSION: GUEST_POLICY_VERSION,
            CONF_GUEST_FUNCTION_POLICY: "custom",
            CONF_GUEST_ALLOWED_GROUP_IDS: ["safe_group"],
            "function_groups": [
                {
                    "id": "safe_group",
                    "name": "Safe group",
                    "description": "Guest functions",
                    "loading_mode": "always",
                    "functions": ["safe", "energy"],
                }
            ],
        },
        manager,
        tools,
    )
    assert custom.configured_tool_names == frozenset({"safe"})


def test_new_guest_defaults_enable_controls_with_private_capabilities() -> None:
    defaults = agent_config_defaults()
    assert defaults[CONF_GUEST_MODE_ENABLED] is True
    assert defaults[CONF_GUEST_POLICY_VERSION] == GUEST_POLICY_VERSION
    assert defaults[CONF_GUEST_FUNCTION_POLICY] == "off"
    assert defaults[CONF_GUEST_SHARED_MEMORY_POLICY] == "off"
    assert defaults[CONF_GUEST_SEPARATE_CONTROL_RESTRICTIONS] is False
    assert all(
        defaults[key] == []
        for key in (
            CONF_GUEST_EXCLUDED_LABELS,
            CONF_GUEST_EXCLUDED_AREAS,
            CONF_GUEST_EXCLUDED_DOMAINS,
            CONF_GUEST_EXCLUDED_ENTITIES,
            CONF_GUEST_CONTROL_EXCLUDED_LABELS,
            CONF_GUEST_CONTROL_EXCLUDED_AREAS,
            CONF_GUEST_CONTROL_EXCLUDED_DOMAINS,
            CONF_GUEST_CONTROL_EXCLUDED_ENTITIES,
        )
    )


async def test_custom_knowledge_filters_catalog_and_direct_ids() -> None:
    entity = object.__new__(ExtendedOpenAIAgentEntity)
    policy = GuestCapabilityPolicy(
        True,
        knowledge_access=True,
        knowledge_source_ids=frozenset({"allowed"}),
    )
    entity._effective_guest_policy = lambda: policy
    entity.subentry = SimpleNamespace(data={CONF_KNOWLEDGE_ENABLED: True})
    entity._knowledge = SimpleNamespace(
        source_count=2,
        has_enabled_sources=lambda allowed: "allowed" in allowed,
        resolve_source_filter=lambda source_ids: (None, list(source_ids or [])),
        async_search=AsyncMock(return_value=[{"private": True}]),
        async_catalog=AsyncMock(return_value={"sources": []}),
        async_get_section=AsyncMock(return_value={"content": "private"}),
    )

    await entity._async_execute_knowledge_tool("list", {})
    entity._knowledge.async_catalog.assert_awaited_once_with(
        None, 20, 0, frozenset({"allowed"})
    )
    with pytest.raises(RuntimeError, match="unavailable in Guest Mode"):
        await entity._async_execute_knowledge_tool("get", {"source_id": "forbidden"})
    entity._knowledge.async_get_section.assert_not_awaited()
    searched = await entity._async_execute_knowledge_tool("search", {"query": "secret"})
    assert searched["results"] == []
    entity._knowledge.async_search.assert_not_awaited()


def test_guest_allowed_metadata_defaults_false_and_validates() -> None:
    tool = {
        "spec": {
            "name": "safe",
            "description": "Safe",
            "parameters": {"type": "object", "properties": {}},
        },
        "function": {"type": "native", "name": "get_energy"},
    }
    assert validate_function_tools([tool])[0].get("guest_allowed", False) is False
    tool["guest_allowed"] = "yes"
    with pytest.raises(AgentConfigError, match="guest_allowed"):
        validate_function_tools([tool])


def test_guest_schedule_backup_validation() -> None:
    schedule = GuestModeManager.validate_backup_data(
        {
            "schedule": {
                "active_from": "2026-08-22T12:00:00+00:00",
                "active_until": None,
                "source": "home_assistant",
                "updated_at": "2026-08-21T12:00:00+00:00",
            }
        }
    )
    assert schedule is not None
    assert schedule.active_until is None
    with pytest.raises(ValueError, match="Guest Mode"):
        GuestModeManager.validate_backup_data({"schedule": {"active_from": "bad"}})


@pytest.mark.parametrize(
    "timestamp", ["0001-01-01T00:00:00-01:00", "9999-12-31T23:59:59+01:00"]
)
def test_guest_backup_retains_representable_offset_timestamp(timestamp) -> None:
    schedule = GuestModeManager.validate_backup_data(
        {
            "schedule": {
                "active_from": timestamp,
                "active_until": None,
                "source": "home_assistant",
                "updated_at": None,
            }
        }
    )
    assert schedule is not None
    assert schedule.active_from == timestamp


@pytest.mark.parametrize(
    "timestamp", ["0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"]
)
@pytest.mark.parametrize("update", ["async_update_trusted", "async_restrict"])
async def test_guest_update_rejects_utc_overflow_before_persistence(
    hass, timestamp, update
) -> None:
    manager = _manager(hass)
    now = _time("2026-08-21T12:00:00")
    await manager.async_update_trusted(indefinite=True, now=now)
    before = await manager.async_backup_data()
    manager._store.async_save.reset_mock()
    with pytest.raises(ValueError, match=r"active_until.*UTC timestamp range"):
        await getattr(manager, update)(active_until=timestamp, now=now)
    manager._store.async_save.assert_not_awaited()
    assert await manager.async_backup_data() == before


async def test_guest_stored_utc_overflow_requires_storage_repair(hass) -> None:
    manager = _manager(hass)
    manager._initialized = False
    manager._store.async_load.return_value = {
        "schedule": {
            "active_from": "9999-12-31T23:59:59-01:00",
            "active_until": None,
            "source": "home_assistant",
            "updated_at": None,
        }
    }
    with pytest.raises(StorageRepairRequired, match="Guest Mode"):
        await manager.async_initialize()
    manager._store.async_save.assert_not_awaited()


async def test_trusted_services_update_and_disable_target_agent(
    hass, monkeypatch
) -> None:
    subentry = SimpleNamespace(
        subentry_id="agent-1", subentry_type="conversation", data={}
    )
    entry = SimpleNamespace(
        entry_id="entry-1",
        domain="extended_openai_conversation_responses",
        subentries={"agent-1": subentry},
    )
    hass.config_entries.async_get_entry.return_value = entry
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.services.er.async_get",
        lambda _hass: SimpleNamespace(async_get=lambda _entity_id: None),
    )
    manager = SimpleNamespace(
        async_update_trusted=AsyncMock(return_value={"state": "scheduled"}),
        async_disable_trusted=AsyncMock(return_value={"state": "inactive"}),
    )
    get_manager = AsyncMock(return_value=manager)
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.services.async_get_guest_mode",
        get_manager,
    )
    hass.auth.async_get_user.return_value = SimpleNamespace(is_admin=True, is_active=True)
    await async_setup_services(hass, {})
    handlers = {
        call.args[1]: call.args[2]
        for call in hass.services.async_register.call_args_list
        if call.args[0] == "extended_openai_conversation_responses"
    }
    context = SimpleNamespace(user_id="admin")
    updated = await handlers[SERVICE_GUEST_MODE_UPDATE](
        SimpleNamespace(
            context=context,
            data={
                "config_entry": "entry-1",
                "agent_id": "agent-1",
                "active_from": "2026-08-23T12:00:00+00:00",
                "indefinite": False,
            },
        )
    )
    disabled = await handlers[SERVICE_GUEST_MODE_DISABLE](
        SimpleNamespace(
            context=context,
            data={"config_entry": "entry-1", "agent_id": "agent-1"},
        )
    )
    assert updated["state"] == "scheduled"
    assert disabled["state"] == "inactive"
    get_manager.assert_awaited_with(hass, "entry-1", "agent-1")


def _unexpected_resolver(*_args: object, **_kwargs: object) -> NoReturn:
    """Fail when a Guest policy branch that should be unreachable is selected."""
    raise AssertionError("unexpected Guest policy resolver")


def test_unrestricted_policy_allows_entities_and_configured_tools() -> None:
    """The normal non-guest policy leaves these capability sets unrestricted."""
    policy = guest_mode.GuestCapabilityPolicy.unrestricted()

    assert policy.guest_active is False
    assert policy.allows_entity_read("light.kitchen") is True
    assert policy.allows_entity_control("light.kitchen") is True
    assert policy.allows_configured_tool("weather_lookup") is True


def test_restricted_policy_enforces_entity_membership_independently() -> None:
    """Readable and controllable entity sets are independent guest boundaries."""
    policy = guest_mode.GuestCapabilityPolicy(
        guest_active=True,
        readable_entity_ids=frozenset({"sensor.temperature", "light.kitchen"}),
        controllable_entity_ids=frozenset({"light.kitchen"}),
    )

    assert policy.allows_entity_read("sensor.temperature") is True
    assert policy.allows_entity_read("light.kitchen") is True
    assert policy.allows_entity_read("lock.front_door") is False

    assert policy.allows_entity_control("light.kitchen") is True
    assert policy.allows_entity_control("sensor.temperature") is False
    assert policy.allows_entity_control("lock.front_door") is False


def test_empty_capability_sets_fail_closed() -> None:
    """An explicit empty guest capability set denies every candidate."""
    policy = guest_mode.GuestCapabilityPolicy(
        guest_active=True,
        readable_entity_ids=frozenset(),
        controllable_entity_ids=frozenset(),
        configured_tool_names=frozenset(),
    )

    assert policy.allows_entity_read("light.kitchen") is False
    assert policy.allows_entity_control("light.kitchen") is False
    assert policy.allows_configured_tool("weather_lookup") is False


def test_configured_tool_policy_uses_exact_membership() -> None:
    """Configured tools are allowed only when present in the resolved guest set."""
    policy = guest_mode.GuestCapabilityPolicy(
        guest_active=True,
        configured_tool_names=frozenset({"weather_lookup", "calendar_read"}),
    )

    assert policy.allows_configured_tool("weather_lookup") is True
    assert policy.allows_configured_tool("calendar_read") is True
    assert policy.allows_configured_tool("calendar_write") is False


def test_resolve_guest_policy_is_unrestricted_without_active_manager(
    monkeypatch,
) -> None:
    """Missing or inactive Guest Mode managers must bypass guest restrictions."""
    monkeypatch.setattr(guest_mode, "_resolve_exclusion_policy", _unexpected_resolver)
    monkeypatch.setattr(guest_mode, "_resolve_legacy_policy", _unexpected_resolver)

    assert (
        guest_mode.resolve_guest_policy(SimpleNamespace(), {}, None).guest_active
        is False
    )
    inactive = SimpleNamespace(is_active=lambda: False)
    assert (
        guest_mode.resolve_guest_policy(SimpleNamespace(), {}, inactive).guest_active
        is False
    )


def test_resolve_guest_policy_routes_current_policy_to_exclusion_resolver(
    monkeypatch,
) -> None:
    """An active current-version Guest policy uses the v2 exclusion resolver."""
    manager = SimpleNamespace(is_active=lambda: True)
    expected = guest_mode.GuestCapabilityPolicy(True, readable_entity_ids=frozenset())
    called: list[tuple[object, object, object]] = []

    def _resolve(hass, options, configured_tools):
        called.append((hass, options, configured_tools))
        return expected

    monkeypatch.setattr(guest_mode, "_resolve_exclusion_policy", _resolve)
    monkeypatch.setattr(guest_mode, "_resolve_legacy_policy", _unexpected_resolver)
    hass = SimpleNamespace()
    options = {guest_mode.CONF_GUEST_POLICY_VERSION: guest_mode.GUEST_POLICY_VERSION}
    configured_tools = ({"spec": {"name": "weather_lookup"}},)

    result = guest_mode.resolve_guest_policy(hass, options, manager, configured_tools)

    assert result is expected
    assert called == [(hass, options, configured_tools)]


@pytest.mark.parametrize("visible", [[], [{"entity_id": "light.allowed"}]])
def test_guest_policy_cannot_widen_request_exposure(hass, monkeypatch, visible):
    """A limited request must never fall back to the wider Assist catalogue."""
    monkeypatch.setattr(
        guest_mode,
        "get_exposed_entities",
        lambda hass: [*visible, {"entity_id": "light.hidden"}],
    )
    options = {guest_mode.CONF_GUEST_POLICY_VERSION: guest_mode.GUEST_POLICY_VERSION}
    result = guest_mode.resolve_guest_policy(
        hass,
        options,
        SimpleNamespace(is_active=lambda: True),
        exposed_entities=visible,
    )
    expected = frozenset(item["entity_id"] for item in visible)
    assert result.guest_active
    assert result.readable_entity_ids == result.controllable_entity_ids == expected


def test_resolve_guest_policy_routes_legacy_policy_to_legacy_resolver(
    monkeypatch,
) -> None:
    """An active policy without the current version stays on the legacy resolver."""
    manager = SimpleNamespace(is_active=lambda: True)
    expected = guest_mode.GuestCapabilityPolicy(True, readable_entity_ids=frozenset())
    called: list[tuple[object, object, object]] = []

    def _resolve(hass, options, configured_tools):
        called.append((hass, options, configured_tools))
        return expected

    monkeypatch.setattr(guest_mode, "_resolve_legacy_policy", _resolve)
    monkeypatch.setattr(guest_mode, "_resolve_exclusion_policy", _unexpected_resolver)
    hass = SimpleNamespace()
    options: dict[str, object] = {}
    configured_tools = ({"spec": {"name": "weather_lookup"}},)

    result = guest_mode.resolve_guest_policy(hass, options, manager, configured_tools)

    assert result is expected
    assert called == [(hass, options, configured_tools)]


def test_request_policy_intersection_never_restores_authority():
    from custom_components.extended_openai_conversation_responses.guest_mode import (
        GuestCapabilityPolicy,
    )

    admitted = GuestCapabilityPolicy(
        True,
        readable_entity_ids=frozenset({"light.allowed", "light.later"}),
        controllable_entity_ids=frozenset({"light.allowed", "light.later"}),
        configured_tool_names=frozenset({"safe"}),
        private_capabilities=False,
    )
    tightened = admitted.restricted_by(
        GuestCapabilityPolicy(
            True,
            controllable_entity_ids=frozenset({"light.allowed"}),
            configured_tool_names=frozenset(),
        )
    )
    disabled = tightened.restricted_by(GuestCapabilityPolicy.unrestricted())
    assert disabled == tightened
    assert not disabled.allows_entity_control("light.later")
    assert not disabled.allows_configured_tool("safe")
    assert not disabled.private_capabilities


@pytest.mark.parametrize("start", [None, "2026-08-22T12:00:00+00:00", "2026-08-20T12:00:00+00:00"])
@pytest.mark.parametrize("end", [None, "2026-08-23T12:00:00+00:00"])
async def test_explicit_start_now_is_monotonic_and_persisted(hass, start, end):
    manager = _manager(hass)
    now = _time("2026-08-21T12:00:00")
    if start:
        await manager.async_update_trusted(active_from=start, active_until=end, now=now)
    status = await manager.async_restrict(start_now=True, active_until=end, now=now)
    assert status["currently_active"]
    assert status["active_from"] == (min(start, now.isoformat()) if start else now.isoformat())
    assert status["active_until"] == end
    saved = manager._store.async_save.call_args.args[0]
    assert saved["schedule"]["active_from"] == status["active_from"]
    assert (await manager.async_backup_data())["schedule"]["active_until"] == end


@pytest.mark.parametrize("value", [None, 0, 1, "true", "false", [], {}])
async def test_start_now_rejects_invalid_types_without_mutation(hass, value):
    manager = _manager(hass)
    with pytest.raises(ValueError, match="start_now"):
        await manager.async_restrict(start_now=value)
    manager._store.async_save.assert_not_called()


async def test_start_now_conflict_and_expired_schedule(hass):
    manager = _manager(hass)
    now = _time("2026-08-21T12:00:00")
    with pytest.raises(ValueError, match="start_now"):
        await manager.async_restrict(start_now=True, active_from=now.isoformat(), now=now)
    await manager.async_update_trusted(active_from="2026-08-19T12:00:00+00:00", active_until="2026-08-20T12:00:00+00:00", now=now)
    status = await manager.async_restrict(start_now=True, now=now)
    assert status["active_from"] == now.isoformat()
    assert status["state"] == "active_indefinitely"


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"start_now": "true"}, "start_now must be a boolean"),
        ({"make_indefinite": 1}, "make_indefinite must be a boolean"),
        ({"active_from": None}, "active_from must be a string"),
        ({"active_until": 0}, "active_until must be a string"),
        ({"disable": True}, "Unknown Guest Mode activation arguments"),
    ],
)
async def test_guest_tool_dispatch_rejects_malformed_arguments(arguments, message):
    from custom_components.extended_openai_conversation_responses.function_tool_recovery import (
        CorrectableToolFailure,
        ToolRecoveryState,
    )
    from custom_components.extended_openai_conversation_responses.tool_exchange import (
        _async_validate_recoverable_call,
    )
    from homeassistant.helpers import llm

    entity = object.__new__(ExtendedOpenAIAgentEntity)
    entity.subentry = SimpleNamespace(data={CONF_GUEST_MODE_ENABLED: True})
    entity._guest_mode = SimpleNamespace(async_restrict=AsyncMock(return_value={"state": "active"}))
    with pytest.raises(ValueError, match=message):
        await entity._async_execute_guest_mode_tool(arguments)
    entity._guest_mode.async_restrict.assert_not_awaited()

    tool = guest_mode.guest_mode_restrict_tool()
    parsed = await _async_validate_recoverable_call(
        entity,
        tool,
        llm.ToolInput(id="call", tool_name=tool["spec"]["name"], tool_args=arguments),
        ToolRecoveryState(enabled=True),
        timing_specs={},
        timing_zone=None,
    )
    assert isinstance(parsed, CorrectableToolFailure)
    assert message in parsed.message
    assert await entity._async_execute_guest_mode_tool({}) == {"state": "active"}
    entity._guest_mode.async_restrict.assert_awaited_once_with()


async def test_expired_or_date_only_model_activation_leaves_durable_interval_unchanged(hass):
    manager = _manager(hass)
    now = _time("2026-08-21T12:00:00")
    start = now - timedelta(hours=2)
    end = now - timedelta(hours=1)

    trusted = await manager.async_update_trusted(
        active_from=start.isoformat(), active_until=end.isoformat(), now=now
    )
    assert trusted["state"] == "inactive"
    assert GuestModeManager.validate_backup_data(await manager.async_backup_data()) == manager.schedule
    manager._store.async_save.reset_mock()
    with pytest.raises(ValueError, match="in the future"):
        await manager.async_restrict(
            active_from=start.isoformat(), active_until=end.isoformat(), now=now
        )
    with pytest.raises(ValueError, match="time of day"):
        await manager.async_restrict(active_from="2026-08-21", now=now)
    manager._store.async_save.assert_not_awaited()
    assert manager.status(now) == trusted


@pytest.mark.parametrize("initial_start", [-2, 2])
@pytest.mark.parametrize("initial_end", [4, None])
@pytest.mark.parametrize(
    "change",
    [
        {},
        {"start_now": True},
        {"active_from": "2026-08-21T11:00:00+00:00", "active_until": "2026-08-21T13:00:00+00:00"},
        {"active_from": "2026-08-21T15:00:00+00:00", "active_until": "2026-08-21T18:00:00+00:00"},
        {"make_indefinite": True},
    ],
)
async def test_every_accepted_model_change_contains_the_previous_interval(
    hass, initial_start, initial_end, change
):
    manager = _manager(hass)
    now = _time("2026-08-21T12:00:00")
    before = await manager.async_update_trusted(
        active_from=(now + timedelta(hours=initial_start)).isoformat(),
        active_until=(now + timedelta(hours=initial_end)).isoformat() if initial_end else None,
        now=now,
    )
    after = await manager.async_restrict(now=now, **change)
    assert datetime.fromisoformat(after["active_from"]) <= datetime.fromisoformat(before["active_from"])
    if before["active_until"] is None:
        assert after["active_until"] is None
    elif after["active_until"] is not None:
        assert datetime.fromisoformat(after["active_until"]) >= datetime.fromisoformat(before["active_until"])


def test_malformed_guest_group_membership_is_quarantined(hass):
    from tests.test_function_groups import _tool

    tool = _tool("get_history")
    tool["function"]["name"] = "get_history"
    manager = SimpleNamespace(is_active=lambda: True)
    options = {
        "guest_policy_version": 2,
        "guest_function_policy": "custom",
        "guest_allowed_function_names": ["get_history"],
        "guest_allowed_group_ids": ["unsafe"],
        "function_groups": [{"id": ["unsafe"], "functions": None}],
    }
    assert resolve_guest_policy(hass, options, manager, [tool]).configured_tool_names == frozenset()


def test_guest_rename_preserves_both_individual_restrictions(hass):
    from custom_components.extended_openai_conversation_responses.guest_mode import (
        async_setup_guest_entity_renames,
    )
    from homeassistant.core import Event
    from homeassistant.helpers import entity_registry

    subentry = SimpleNamespace(data={
        CONF_GUEST_EXCLUDED_ENTITIES: ["light.old"],
        CONF_GUEST_CONTROL_EXCLUDED_ENTITIES: ["light.other", "light.old"],
    })
    entry = SimpleNamespace(subentries={"assistant": subentry})
    hass.config_entries.async_entries.return_value = [entry]
    async_setup_guest_entity_renames(hass)
    handler = next(
        call.args[1] for call in hass.bus.async_listen.call_args_list
        if call.args[0] == entity_registry.EVENT_ENTITY_REGISTRY_UPDATED
    )
    handler(Event(entity_registry.EVENT_ENTITY_REGISTRY_UPDATED, {
        "action": "update", "entity_id": "light.new",
        "changes": {"entity_id": "light.old"},
    }))
    saved = hass.config_entries.async_update_subentry.call_args.kwargs["data"]
    assert saved[CONF_GUEST_EXCLUDED_ENTITIES] == ["light.new"]
    assert saved[CONF_GUEST_CONTROL_EXCLUDED_ENTITIES] == ["light.other", "light.new"]


def test_guest_shared_memory_switch_applies_even_to_personal_scope():
    from custom_components.extended_openai_conversation_responses.capabilities import (
        resolve_effective_capabilities,
    )
    from custom_components.extended_openai_conversation_responses.const import (
        CONF_SHARED_MEMORY_MODE,
        SHARED_MEMORY_DISABLED,
    )

    policy = GuestCapabilityPolicy(True, shared_memory_read=True, shared_memory_write=True)
    options = {"memory_mode": "manual", CONF_SHARED_MEMORY_MODE: SHARED_MEMORY_DISABLED}
    assert not resolve_effective_capabilities(
        options, memory_scope_available=True, guest_policy=policy
    ).persistent_memory


@pytest.mark.parametrize("field", ["active_from", "active_until", "updated_at"])
def test_invalid_stored_guest_schedule_identifies_timestamp(hass, field):
    schedule = {"active_from": "2026-10-25T02:00:00+00:00", field: "tomorrow"}
    with pytest.raises(ValueError, match=field):
        _manager(hass)._decode_stored_schedule({"schedule": schedule})
