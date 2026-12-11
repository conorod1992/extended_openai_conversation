"""Direct shortcut admission and ordinary invocation with real Home Assistant."""

import asyncio

import pytest
import voluptuous as vol

from custom_components.extended_openai_conversation_responses.guest_mode import (
    GUEST_MODE_UNAVAILABLE,
    GuestModeDenied,
)
from custom_components.extended_openai_conversation_responses.simple_request_rules import (
    async_create_simple_request_rule,
)
from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound
from homeassistant.helpers import config_validation as cv
from tests.ha_store_test_helpers import prepared_disk_write_boundary
from tests_real_ha.test_cross_feature_acceptance import _agent, _speech
from tests_real_ha.test_provider_wire_e2e import _install_wire
from tests_real_ha.test_user_permission_acceptance import _say_as_user

_LIGHT = "light.living_room"
_TV = "media_player.tv"
_PHRASE = "Movie night"
_ACTIONS = [
    {"action": "light.turn_on", "entity_id": _LIGHT, "data": {"brightness_pct": 25}},
    {"action": "media_player.turn_on", "entity_id": _TV},
]


@pytest.fixture
def real_store_io():
    """Use the native Store and real disk I/O for write outcome tests."""


@pytest.fixture
async def shortcut(hass, monkeypatch):
    admin = await hass.auth.async_create_user(
        "Shortcut admin", group_ids=["system-admin"]
    )
    agent = await _agent(
        hass,
        guest_excluded_entities=[_TV],
    )
    wire = _install_wire(monkeypatch, agent, [])
    device_calls = []

    async def turn_on(call):
        device_calls.append((dict(call.data), call.context.user_id))

    for domain, entity_id in (("light", _LIGHT), ("media_player", _TV)):
        hass.states.async_set(entity_id, "off")
        async_expose_entity(hass, "conversation", entity_id, True)
        params = {vol.Required("entity_id"): cv.entity_ids}
        if domain == "light":
            params[vol.Optional("brightness_pct")] = vol.All(int, vol.Range(max=90))
        hass.services.async_register(domain, "turn_on", turn_on, vol.Schema(params))
    hass.states.async_set("light.unexposed", "off")
    async_expose_entity(hass, "conversation", "light.unexposed", False)

    async def create(**overrides):
        options = {
            "context": Context(user_id=admin.id),
            "phrase": _PHRASE,
            "actions": _ACTIONS,
        }
        return await async_create_simple_request_rule(
            hass,
            agent.entry.entry_id,
            agent.subentry.subentry_id,
            **(options | overrides),
        )

    return agent, admin, wire, device_calls, create


async def test_create_and_invoke_locally(hass, shortcut):
    agent, admin, wire, calls, create = shortcut
    result = await create()
    assert result["status"] == "saved"
    assert result["description"] == (
        "'Movie night' will turn on light.living_room at 25% brightness, "
        "then turn on media_player.tv."
    )
    assert calls == wire.requests == []
    match = agent._request_rules.match("  MOVIE Night! ")
    assert match.rule["id"] == result["rule_id"]
    assert match.rule["action_type"] == "local_action"
    assert not match.rule["action"]["continue_to_ai"]
    assert agent._request_rules.match("start movie night") is None

    assert _speech(await _say_as_user(hass, agent, admin, "movie night")) == "Done"
    assert calls == [
        ({"entity_id": [_LIGHT], "brightness_pct": 25}, admin.id),
        ({"entity_id": [_TV]}, admin.id),
    ]
    assert wire.requests == []


async def test_pattern_punctuation_is_literal(shortcut):
    agent, _, _, _, create = shortcut
    result = await create(phrase="movie (night|time)")
    assert (
        agent._request_rules.match("movie (night|time)").rule["id"] == result["rule_id"]
    )
    assert agent._request_rules.match("movie night") is None
    assert agent._request_rules.match("movie time") is None


@pytest.mark.parametrize(
    ("action", "message"),
    [
        ({"entity_id": "Living Room"}, "concrete entity ID"),
        ({"entity_id": ["light.one", "light.two"]}, "concrete entity ID"),
        ({"entity_id": "switch.living_room"}, "concrete entity ID"),
        ({"entity_id": "light.missing"}, "Unable to find entity"),
        ({"entity_id": "light.unexposed"}, "exposed to Assist"),
        ({"area_id": "living_room"}, "accepts only"),
        ({"action": "script.turn_on"}, "Unsupported simple"),
        ({"delay": 5}, "accepts only"),
        ({"data": {"transition": 2}}, "Unsupported arguments"),
        ({"data": {"brightness_pct": "{{ 25 }}"}}, "must be an integer"),
        ({"data": {"brightness_pct": True}}, "must be an integer"),
        ({"data": {"brightness_pct": 101}}, "must be an integer"),
        ({"data": {"brightness_pct": 95}}, "registered schema"),
    ],
)
async def test_rejects_invalid_actions(shortcut, action, message):
    agent, _, wire, calls, create = shortcut
    with pytest.raises(HomeAssistantError, match=message):
        await create(actions=[_ACTIONS[0] | action])
    assert agent._request_rules.match(_PHRASE) is None
    assert calls == wire.requests == []


async def test_rejects_group_and_missing_service(hass, shortcut):
    agent, _, wire, calls, create = shortcut
    hass.states.async_set("light.group", "off", {"entity_id": [_LIGHT]})
    async_expose_entity(hass, "conversation", "light.group", True)
    with pytest.raises(HomeAssistantError, match="groups with dynamic membership"):
        await create(actions=[_ACTIONS[0] | {"entity_id": "light.group"}])
    hass.services.async_remove("media_player", "turn_on")
    with pytest.raises(ServiceNotFound):
        await create()
    assert agent._request_rules.match(_PHRASE) is None
    assert calls == wire.requests == []


async def test_creation_requires_authenticated_admin_and_guest_mode_off(hass, shortcut):
    agent, _, wire, calls, create = shortcut
    user = await hass.auth.async_create_user(
        "Shortcut caller", group_ids=["system-users"]
    )
    for context in (
        None,
        Context(),
        Context(user_id=user.id),
        Context(user_id="unknown"),
    ):
        with pytest.raises(HomeAssistantError, match="administrator"):
            await create(context=context)
    await agent._guest_mode.async_update_trusted(indefinite=True)
    with pytest.raises(GuestModeDenied):
        await create()
    assert agent._request_rules.match(_PHRASE) is None
    assert calls == wire.requests == []


async def test_invoker_does_not_inherit_creator_permissions(
    hass, hass_read_only_user, shortcut
):
    agent, _, wire, calls, create = shortcut
    assert not hass_read_only_user.permissions.check_entity(_LIGHT, POLICY_CONTROL)
    await create()
    result = await _say_as_user(hass, agent, hass_read_only_user, "movie night")
    assert _speech(result, successful=False)
    assert calls == wire.requests == []


async def test_active_guest_policy_still_applies_on_invocation(hass, shortcut):
    agent, admin, wire, calls, create = shortcut
    await create()
    await agent._guest_mode.async_update_trusted(indefinite=True)
    result = await _say_as_user(hass, agent, admin, "movie night")
    assert _speech(result, successful=False) == GUEST_MODE_UNAVAILABLE
    assert calls == wire.requests == []


@pytest.mark.parametrize(
    ("match_type", "phrase"),
    [
        ("equals", "movies night!"),
        ("starts_with", "movie"),
        ("sentence_pattern", "movie [night]"),
    ],
)
async def test_earlier_manual_rule_conflicts(shortcut, match_type, phrase):
    agent, _, wire, calls, create = shortcut
    rules = agent._request_rules
    original = await rules.async_create(
        {
            "name": "Earlier shortcut",
            "phrases": [phrase],
            "match_type": match_type,
            "action_type": "local_action",
            "action": {
                "actions": [
                    {"action": "media_player.turn_on", "target": {"entity_id": _TV}}
                ]
            },
        }
    )
    revision = rules.revision()
    with pytest.raises(HomeAssistantError, match="conflicts.*Earlier shortcut"):
        await create()
    assert rules.match(_PHRASE).rule["id"] == original["id"]
    assert rules.revision() == revision
    assert calls == wire.requests == []


async def test_concurrent_create_sees_preceding_commit(monkeypatch, shortcut):
    agent, _, wire, calls, create = shortcut
    rules = agent._request_rules
    save = rules._store.async_save
    create_rule = rules.async_create
    entered, release = asyncio.Event(), asyncio.Event()
    both_prepared = asyncio.Event()
    waiting_writer = asyncio.Event()

    async def save_when_released(data):
        entered.set()
        await release.wait()
        await save(data)

    async def observe_create(rule, **kwargs):
        if kwargs["unclaimed_phrase"] == _PHRASE:
            await both_prepared.wait()
        else:
            both_prepared.set()
            await entered.wait()
            waiting_writer.set()
        return await create_rule(rule, **kwargs)

    monkeypatch.setattr(rules._store, "async_save", save_when_released)
    monkeypatch.setattr(rules, "async_create", observe_create)
    first = asyncio.create_task(create())
    second = asyncio.create_task(create(phrase="movie night!"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert rules.match(_PHRASE) is None
        await asyncio.wait_for(waiting_writer.wait(), 5)
        assert not second.done()
    finally:
        release.set()
    saved = await first
    with pytest.raises(HomeAssistantError, match="Trigger conflicts"):
        await second
    assert [rule["id"] for rule in rules.snapshot()["rules"]] == [saved["rule_id"]]
    assert calls == wire.requests == []


async def test_configuration_rechecked_before_save(hass, monkeypatch, shortcut):
    agent, _, wire, calls, create = shortcut
    rules = agent._request_rules
    compile_rules = rules._async_sort_and_compile

    async def unregister_before_compiling(check_configuration):
        hass.services.async_remove("media_player", "turn_on")
        return await compile_rules(check_configuration)

    monkeypatch.setattr(rules, "_async_sort_and_compile", unregister_before_compiling)
    with pytest.raises(HomeAssistantError, match="changed after preparation"):
        await create()
    assert rules.match(_PHRASE) is None
    assert rules.snapshot()["rules"] == []
    assert calls == wire.requests == []


@pytest.mark.parametrize(
    ("write_reached_disk", "readback_fails", "status"),
    [
        (False, False, "not_saved"),
        (True, False, "saved"),
        (True, True, "outcome_unknown"),
    ],
)
async def test_create_reports_reconciled_disk_outcome(
    real_store_io, monkeypatch, shortcut, write_reached_disk, readback_fails, status
):
    agent, _, wire, calls, create = shortcut
    rules = agent._request_rules
    initial = rules.snapshot()
    owner, name = prepared_disk_write_boundary(rules._store)
    write = getattr(owner, name)
    attempted_writes = []

    def fail_after_attempt(*args):
        attempted_writes.append(True)
        if write_reached_disk:
            write(*args)
        raise OSError("Request Rule write acknowledgement failed")

    async def unreadable():
        raise OSError("Request Rule readback failed")

    with monkeypatch.context() as patch:
        patch.setattr(owner, name, fail_after_attempt)
        if readback_fails:
            patch.setattr(rules._store, "async_load", unreadable)
        result = await create()

    assert attempted_writes == [True]
    assert result["status"] == status
    if status == "saved":
        rule = rules.match(_PHRASE).rule
        assert result["rule_id"] == rule["id"]
        with pytest.raises(HomeAssistantError, match="Trigger conflicts"):
            await create()
    else:
        assert "rule_id" not in result
        assert rules.match(_PHRASE) is None
        if status == "not_saved":
            assert rules.snapshot() == initial
        else:
            assert not rules.routing_available
            await rules.async_initialize()
            assert rules.match(_PHRASE) is not None
    assert calls == wire.requests == []
