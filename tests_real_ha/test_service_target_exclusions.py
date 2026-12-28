"""Real Home Assistant target exclusions at EOAI's service boundaries."""

import asyncio
from copy import deepcopy
from functools import wraps
import logging
from types import SimpleNamespace

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockUser

from custom_components.extended_openai_conversation_responses.delayed_tools import (
    DelayedToolManager,
    ScheduledActionOwner,
)
from custom_components.extended_openai_conversation_responses.exceptions import (
    EntityNotExposed,
)
from custom_components.extended_openai_conversation_responses.functions.native import (
    NativeFunction,
)
from custom_components.extended_openai_conversation_responses.ha_actions import (
    async_authorize_ha_action,
    resolve_action_entity_ids,
)
from custom_components.extended_openai_conversation_responses.ha_permissions import (
    async_setup_ha_permissions,
)
from custom_components.extended_openai_conversation_responses.ha_service_compat import (
    prepare_service_dispatch,
)
from custom_components.extended_openai_conversation_responses.scheduled_action_summary import (
    describe_native_action,
)
from homeassistant.auth.models import Group
from homeassistant.auth.permissions.const import (
    CAT_ENTITIES,
    POLICY_CONTROL,
    POLICY_READ,
)
from homeassistant.auth.permissions.entities import ENTITY_ENTITY_IDS
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Context, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    area_registry,
    device_registry,
    entity_registry,
    floor_registry,
    label_registry,
    target as target_helpers,
)
from homeassistant.helpers.entity_component import EntityComponent
from homeassistant.setup import async_setup_component

_SUPPORTS_EXCLUSIONS = hasattr(target_helpers, "async_extract_excluded_entity_ids")


@pytest.fixture
async def switch_targets(hass):
    return await _switch_targets(hass)


async def _switch_targets(hass, *, hidden_unavailable=False):
    effects = []

    class ProbeSwitch(SwitchEntity):
        _attr_should_poll = False
        _attr_is_on = False

        def __init__(self, name):
            self._attr_name = self._attr_unique_id = name

        async def async_turn_on(self, **kwargs):
            effects.append((self.entity_id, kwargs))
            self._attr_is_on = True
            self.async_write_ha_state()

        async def async_turn_off(self, **kwargs):
            self._attr_is_on = False
            self.async_write_ha_state()

    component = EntityComponent(logging.getLogger(__name__), "switch", hass)
    switches = [ProbeSwitch("Exclusion visible"), ProbeSwitch("Exclusion hidden")]
    switches[1]._attr_available = not hidden_unavailable
    await component.async_add_entities(switches)
    component.async_register_entity_service("turn_on", {}, "async_turn_on")
    component.async_register_entity_service("turn_off", {}, "async_turn_off")

    visible, hidden = (item.entity_id for item in switches)
    area = area_registry.async_get(hass).async_create("Exclusion test")
    label = label_registry.async_get(hass).async_create("Exclusion hidden")
    registry = entity_registry.async_get(hass)
    registry.async_update_entity(visible, area_id=area.id)
    registry.async_update_entity(hidden, area_id=area.id, labels={label.label_id})
    async_expose_entity(hass, "conversation", visible, True)
    async_expose_entity(hass, "conversation", hidden, False)
    return visible, hidden, area.id, label.label_id, effects


async def test_guest_target_rechecked_after_permission_and_registry_changes(
    hass, monkeypatch,
):
    from copy import deepcopy
    import json

    from tests_real_ha.test_cross_feature_acceptance import _agent
    from tests_real_ha.test_provider_wire_e2e import (
        _chat_sse_text,
        _chat_sse_tool_call,
        _install_wire,
        _speech,
    )

    from custom_components.extended_openai_conversation_responses.const import (
        DEFAULT_CONF_FUNCTION_TOOLS,
    )
    from homeassistant.components import conversation

    agent = await _agent(
        hass, functions=[deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])],
        guest_policy_version=2, guest_function_policy="on",
    )
    visible, hidden, area_id, _, effects = await _switch_targets(hass)
    async_expose_entity(hass, "conversation", hidden, True)
    owner = MockUser(id="guest-target-owner", is_owner=True).add_to_hass(hass)
    limited = MockUser(
        id="guest-target-limited",
        is_owner=False,
        groups=[Group(
            name="Visible switch only",
            policy={CAT_ENTITIES: {ENTITY_ENTITY_IDS: {
                visible: {POLICY_READ: True, POLICY_CONTROL: True}
            }}},
        )],
    ).add_to_hass(hass)
    await async_setup_ha_permissions(hass)
    await agent._guest_mode.async_update_trusted(indefinite=True)

    async def turn(user, token, conversation_id=None, *, borrowed_id=False):
        wire = _install_wire(monkeypatch, agent, [
            _chat_sse_tool_call(
                f"call-{token}", "execute_services",
                {"list": [{"domain": "switch", "service": "turn_on",
                           "service_data": {"area_id": area_id}}]},
            ),
            _chat_sse_text(f"Completed {token}"),
        ])
        result = await conversation.async_converse(
            hass=hass, text=f"Guest target request {token}", agent_id=agent.entity_id,
            conversation_id=conversation_id, context=Context(user_id=user.id), language="en",
        )
        if borrowed_id and result.response.error_code is not None:
            assert result.response.as_dict()["speech"]["plain"]["speech"] == "Unauthorized"
            assert wire.requests == []
            return None, []
        assert _speech(result) == f"Completed {token}"
        return result.conversation_id, wire.requests

    previous, first = await turn(owner, "private-owner-history")
    assert {entity_id for entity_id, _ in effects} == {visible, hidden}, [
        item["content"] for item in first[1]["body"]["messages"] if item["role"] == "tool"
    ]
    assert hidden in json.dumps(first)
    effects.clear()

    current, denied = await turn(limited, "limited", previous, borrowed_id=True)
    if current is None:
        # A newer Core can reject a borrowed ID before calling the integration.
        assert effects == []
        current, denied = await turn(limited, "limited-fresh")
    assert current != previous
    assert effects == []
    assert "private-owner-history" not in json.dumps(denied[0]["body"])
    assert hidden not in json.dumps(denied[0]["body"])
    assert "guest_mode" in json.dumps(denied[1]["body"])

    other_area = area_registry.async_get(hass).async_create("Separate switch area")
    entity_registry.async_get(hass).async_update_entity(hidden, area_id=other_area.id)
    await turn(limited, "permitted", current)
    assert [entity_id for entity_id, _ in effects] == [visible]


async def test_scheduled_summary_only_names_visible_indirect_targets(
    hass, switch_targets
):
    visible, hidden, mixed_area, hidden_label, _ = switch_targets
    floor = floor_registry.async_get(hass).async_create("Ground floor")
    area = area_registry.async_get(hass).async_create("Hall", floor_id=floor.floor_id)
    label = label_registry.async_get(hass).async_create("Evening lights")
    entry = MockConfigEntry(domain="test")
    entry.add_to_hass(hass)
    device = device_registry.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={("test", "summary-device")},
        name="Hall switch",
    )
    registry = entity_registry.async_get(hass)
    registry.async_update_entity(
        visible,
        area_id=area.id,
        device_id=device.id,
        labels={label.label_id, hidden_label},
    )
    # The old area is hidden by exposure. The visible label and floor contain
    # only the visible switch, and the old label includes a hidden switch.
    allowed = MockUser(
        is_owner=False,
        groups=[
            Group(
                name="Read visible switch",
                policy={
                    CAT_ENTITIES: {ENTITY_ENTITY_IDS: {visible: {POLICY_READ: True}}}
                },
            )
        ],
    ).add_to_hass(hass)
    denied = MockUser(is_owner=False, groups=[]).add_to_hass(hass)
    await async_setup_ha_permissions(hass)
    manager = DelayedToolManager(hass)

    def show(targets, user=allowed):
        owner = ScheduledActionOwner("provider", "agent", user_id=user.id)
        return describe_native_action(
            hass,
            "execute_service_single",
            {"domain": "switch", "service": "turn_on", "service_data": targets},
            lambda entities: manager._visible_summary_entities(entities, owner),
        )

    assert show({"area_id": area.id, "device_id": device.id}) == (
        "switch.turn_on (area Hall, device Hall switch)"
    )
    assert show({"floor_id": floor.floor_id, "label_id": label.label_id}) == (
        "switch.turn_on (floor Ground floor, label Evening lights)"
    )
    assert show(
        {"area_id": mixed_area, "label_id": hidden_label, "entity_id": hidden}
    ) == ("switch.turn_on (additional targets omitted)")
    assert (
        show({"area_id": area.id}, denied)
        == "switch.turn_on (additional targets omitted)"
    )


@pytest.mark.parametrize("kind", ["area", "device", "floor", "label"])
async def test_scheduled_summary_distinguishes_partial_exclusions(
    hass, switch_targets, kind
):
    first, second, area_id, private_label_id, _ = switch_targets
    area = area_registry.async_get(hass).async_get_area(area_id)
    floor = floor_registry.async_get(hass).async_create("Test floor")
    area_registry.async_get(hass).async_update(area_id, floor_id=floor.floor_id)
    label = label_registry.async_get(hass).async_create("Test label")
    entry = MockConfigEntry(domain="test")
    entry.add_to_hass(hass)
    device = device_registry.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={("test", "shared-summary-device")},
        name="Test device",
    )
    device_registry.async_get(hass).async_update_device(device.id, area_id=area_id)
    registry = entity_registry.async_get(hass)
    sensor = registry.async_get_or_create("sensor", "test", "summary_nonparticipant")
    hass.states.async_set(sensor.entity_id, "42")
    for entity in (first, second, sensor.entity_id):
        registry.async_update_entity(
            entity,
            device_id=device.id,
            area_id=None,
            labels={label.label_id, private_label_id}
            if entity == second
            else {label.label_id},
        )
        async_expose_entity(hass, "conversation", entity, True)
    selection, name = {
        "area": (area_id, area.name),
        "device": (device.id, device.name),
        "floor": (floor.floor_id, floor.name),
        "label": (label.label_id, label.name),
    }[kind]
    user = MockUser(is_owner=True).add_to_hass(hass)
    limited = MockUser(
        groups=[
            Group(
                name="Read only the included switch and sensor",
                policy={
                    CAT_ENTITIES: {
                        ENTITY_ENTITY_IDS: {
                            item: {POLICY_READ: True}
                            for item in (first, sensor.entity_id)
                        }
                    }
                },
            )
        ]
    ).add_to_hass(hass)
    await async_setup_ha_permissions(hass)
    manager = DelayedToolManager(hass)
    owner = ScheduledActionOwner("provider", "agent", user_id=user.id)

    def show(exclude=None):
        data = {f"{kind}_id": selection}
        if exclude is not None:
            data["exclude"] = exclude
        return describe_native_action(
            hass,
            "execute_service_single",
            {"domain": "switch", "service": "turn_on", "service_data": data},
            lambda entities: manager._visible_summary_entities(entities, owner),
        )

    full = f"switch.turn_on ({kind} {name})"
    assert show() == full
    assert show({"entity_id": [sensor.entity_id]}) == full
    if not _SUPPORTS_EXCLUSIONS:
        assert show({"entity_id": [first]}) == full
        return

    assert show({"entity_id": [first]}) == (
        f"switch.turn_on ({kind} {name}, excluding {first})"
    )
    assert show({"label_id": [private_label_id]}) == (
        f"switch.turn_on ({kind} {name}, excluding {second})"
    )
    excluded_ids = ", ".join(sorted((first, second)))
    assert show({"entity_id": [second, first]}) == (
        f"switch.turn_on (additional targets omitted, excluding {excluded_ids})"
    )
    async_expose_entity(hass, "conversation", second, False)
    assert show({"entity_id": [second]}) == (
        "switch.turn_on (additional targets omitted, with target exclusions)"
    )
    assert show({"entity_id": [second, first]}) == (
        f"switch.turn_on (additional targets omitted, excluding {first} and other targets)"
    )
    owner = ScheduledActionOwner("provider", "agent", administrator=True)
    assert show({"label_id": [private_label_id]}) == (
        f"switch.turn_on ({kind} {name}, with target exclusions)"
    )
    async_expose_entity(hass, "conversation", second, True)
    owner = ScheduledActionOwner("provider", "agent", user_id=limited.id)
    assert show({"label_id": [private_label_id]}) == (
        "switch.turn_on (additional targets omitted, with target exclusions)"
    )


@pytest.mark.skipif(
    not _SUPPORTS_EXCLUSIONS, reason="HA has no target exclusion support"
)
@pytest.mark.parametrize("domain", ["switch", "homeassistant"])
@pytest.mark.parametrize("indirect", [False, True])
async def test_excluded_targets_never_require_scope_or_enter_state_and_receipt(
    hass, switch_targets, domain, indirect
):
    visible, hidden, area_id, label_id, effects = switch_targets
    missing = "switch.exclusion_missing"
    selection = (
        {"area_id": area_id, "entity_id": [missing]}
        if indirect
        else {"entity_id": [visible, hidden, missing]}
    )
    exclusion = {"entity_id": [missing]}
    if indirect:
        exclusion["label_id"] = [label_id]
    else:
        exclusion["entity_id"].append(hidden)

    user = MockUser(
        is_owner=False,
        groups=[
            Group(
                name="Exclusion control",
                policy={
                    CAT_ENTITIES: {
                        ENTITY_ENTITY_IDS: {
                            visible: {POLICY_READ: True, POLICY_CONTROL: True},
                            hidden: {POLICY_READ: True},
                        }
                    }
                },
            )
        ],
    )
    user.add_to_hass(hass)
    context = Context(user_id=user.id)
    with pytest.raises(HomeAssistantError, match="does not have permission to control"):
        await async_authorize_ha_action(
            hass, domain, "turn_on", target=selection, context=context
        )
    # A target block wins over data exactly as in Core dispatch.
    assert await async_authorize_ha_action(
        hass,
        domain,
        "turn_on",
        data={"exclude": {"entity_id": [visible]}},
        target={**selection, "exclude": exclusion},
        context=context,
    ) == {visible}

    native = NativeFunction()
    arguments = {"domain": domain, "service": "turn_on"}
    exposed = [{"entity_id": visible}]
    with pytest.raises(EntityNotExposed):
        await native.execute_service_single(
            hass, {}, {**arguments, "service_data": selection}, None, exposed
        )
    assert not effects

    selected = {**selection, "exclude": exclusion}
    _, receipt = await prepare_service_dispatch(
        hass, domain, "turn_on", {"service_data": selected, "context": context}
    )
    _, explicit_receipt = await prepare_service_dispatch(
        hass,
        domain,
        "turn_on",
        {"service_data": {"entity_id": [visible]}, "context": context},
    )
    assert receipt == explicit_receipt
    assert receipt["data"] == {"entity_id": [visible]}

    result = await native.execute_service_single(
        hass,
        {},
        {**arguments, "service_data": selected},
        SimpleNamespace(context=context),
        exposed,
    )
    assert result == {"success": True, "previous_state": {visible: {"state": "off"}}}
    assert effects == [(visible, {})]
    assert hass.states.get(hidden).state == "off"


@pytest.mark.parametrize("domain", ["switch", "homeassistant"])
async def test_area_filters_only_actual_nonparticipants(hass, domain):
    """Compare an unavailable sibling and a domain without a power service."""
    visible, hidden, area_id, _, effects = await _switch_targets(
        hass, hidden_unavailable=True
    )
    registry = entity_registry.async_get(hass)
    sensor = registry.async_get_or_create("sensor", "test", "no_turn_on").entity_id
    registry.async_update_entity(sensor, area_id=area_id)
    hass.states.async_set(sensor, "42")
    async_expose_entity(hass, "conversation", sensor, False)
    assert not hass.services.has_service("sensor", "turn_on")
    assert hass.states.is_state(hidden, "unavailable")
    data = {"area_id": area_id}
    context = Context(user_id=MockUser(is_owner=True).add_to_hass(hass).id)
    await hass.services.async_call(
        domain, "turn_on", deepcopy(data), blocking=True, context=context
    )
    await hass.async_block_till_done()
    assert effects == [(visible, {})]
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": visible}, blocking=True, context=context
    )
    assert hass.states.is_state(visible, "off")
    effects.clear()

    assert resolve_action_entity_ids(hass, domain, "turn_on", data) == {visible}
    result = await NativeFunction().execute_service_single(
        hass,
        {},
        {"domain": domain, "service": "turn_on", "service_data": data},
        SimpleNamespace(context=context),
        [{"entity_id": visible}],
    )
    await hass.async_block_till_done()
    assert result == {"success": True, "previous_state": {visible: {"state": "off"}}}
    assert effects == [(visible, {})]
    assert hass.states.is_state(hidden, "unavailable")
    assert hass.states.is_state(sensor, "42")

    # A missing delegate must not look like a successful call with no recipients.
    with pytest.raises(HomeAssistantError, match="participating entities"):
        NativeFunction().validate_service_targets(
            hass,
            {"entity_id": sensor},
            [{"entity_id": sensor}],
            domain="homeassistant",
            service="turn_on",
        )


@pytest.mark.parametrize("selector", ["area", "label", "floor", "device", "entity"])
async def test_power_checks_indirect_targets_still_visible_to_custom_delegate(
    hass, switch_targets, selector
):
    """Core replaces entity_id but forwards each indirect selector unchanged."""
    visible, _, _, _, effects = switch_targets
    floor = floor_registry.async_get(hass).async_create("Mixed targets")
    area = area_registry.async_get(hass).async_create(
        "Mixed targets", floor_id=floor.floor_id
    )
    label = label_registry.async_get(hass).async_create("Mixed targets")
    entry = MockConfigEntry(domain="test")
    entry.add_to_hass(hass)
    device = device_registry.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={("test", "mixed-switch-and-sensor")},
        name="Switch with sensor",
    )
    device_registry.async_get(hass).async_update_device(device.id, area_id=area.id)
    registry = entity_registry.async_get(hass)
    sensor = registry.async_get_or_create("sensor", "test", "additional").entity_id
    for target in (sensor, visible):
        registry.async_update_entity(
            target, area_id=None, device_id=device.id, labels={label.label_id}
        )
    hass.states.async_set(sensor, "42")
    async_expose_entity(hass, "conversation", sensor, False)
    assert not hass.services.has_service("sensor", "turn_on")
    calls = []

    async def observe(call):
        calls.append(deepcopy(dict(call.data)))

    hass.services.async_register("switch", "turn_on", observe)
    data = {
        f"{selector}_id": {
            "area": area.id,
            "floor": floor.floor_id,
            "label": label.label_id,
            "device": device.id,
            "entity": [visible, sensor],
        }[selector]
    }
    if selector == "area":
        # Core drops this unrelated explicit ID from the call to switch.turn_on.
        # Its area selector still includes the sensor on the switch itself.
        hass.states.async_set("sensor.other_room", "10")
        data["entity_id"] = ["sensor.other_room"]
    await hass.services.async_call(
        "homeassistant", "turn_on", deepcopy(data), blocking=True
    )
    (reference,) = calls
    assert reference["entity_id"] == [visible]
    if selector != "entity":
        assert reference[f"{selector}_id"] == data[f"{selector}_id"]
    calls.clear()
    arguments = {"domain": "homeassistant", "service": "turn_on", "service_data": data}
    exposed = [{"entity_id": visible}]
    native = NativeFunction()
    if selector != "entity":
        with pytest.raises(EntityNotExposed):
            await native.execute_service_single(hass, {}, arguments, None, exposed)
        assert resolve_action_entity_ids(hass, "homeassistant", "turn_on", data) == {
            visible,
            sensor,
        }
        assert not calls
        exposed.append({"entity_id": sensor})
    assert (await native.execute_service_single(hass, {}, arguments, None, exposed))[
        "success"
    ]
    assert calls == [reference] and not effects


@pytest.mark.parametrize("preserve_name", [False, True])
async def test_unknown_power_wrapper_keeps_all_selected_entities(
    hass, switch_targets, preserve_name
):
    """A replacement might inspect targets that Core would normally skip."""
    visible, _, _, _, effects = switch_targets
    private = "sensor.local_only"
    hass.states.async_set(private, "off")
    async_expose_entity(hass, "conversation", private, False)
    original = hass.services.async_services_for_domain("homeassistant")["turn_on"]
    observed = []

    async def wrapper(call):
        observed.append(dict(call.data))

    handler = wraps(original.job.target)(wrapper) if preserve_name else wrapper
    hass.services.async_register("homeassistant", "turn_on", handler)
    data = {"entity_id": [visible, private]}
    if _SUPPORTS_EXCLUSIONS:
        data["exclude"] = {"entity_id": [private]}
    native = NativeFunction()
    args = {"domain": "homeassistant", "service": "turn_on", "service_data": data}
    with pytest.raises(EntityNotExposed):
        await native.execute_service_single(
            hass, {}, args, None, [{"entity_id": visible}]
        )
    assert not observed and not effects
    _, receipt = await prepare_service_dispatch(
        hass, "homeassistant", "turn_on", {"service_data": deepcopy(data)}
    )
    assert receipt == {"data": data, "target": {}}
    forwarded = await native.execute_service_single(
        hass, {}, args, None, [{"entity_id": visible}, {"entity_id": private}]
    )
    assert forwarded["success"] and observed == [data] and not effects


@pytest.mark.parametrize("phase", ["authorization", "prepared", "dispatch"])
async def test_delegated_power_registration_cannot_inherit_an_earlier_check(
    hass, switch_targets, monkeypatch, phase
):
    """Changing just the entity registration must also retire generic calls."""
    from custom_components.extended_openai_conversation_responses import (
        ha_actions,
        ha_service_compat as compat,
        native_action_plan as plans,
    )

    visible, _, _, _, effects = switch_targets
    data = {"entity_id": [visible]}
    context = Context(user_id=MockUser(is_owner=True).add_to_hass(hass).id)
    exposed = [{"entity_id": visible}]
    arguments = {"domain": "homeassistant", "service": "turn_on", "service_data": data}
    original = hass.services.async_services_for_domain("switch")["turn_on"]
    calls = []

    async def replacement(call):
        calls.append(dict(call.data))
        await original.job.target(call)

    def reload_switch():
        hass.services.async_register(
            "switch", "turn_on", replacement, schema=original.schema
        )

    if phase == "prepared":
        plan = await plans.async_prepare_native_plan(
            hass, "execute_service_single", arguments, context, exposed
        )
        reload_switch()
        with pytest.raises(HomeAssistantError, match="changed"):
            await plans.async_authorize_prepared_action(
                hass, plan.actions[0], context, exposed
            )
    else:
        owner, name = (
            (ha_actions, "async_require_control_permission")
            if phase == "authorization"
            else (compat, "async_recheck_dispatch_access")
        )
        check = getattr(owner, name)

        async def change_while_awaiting(*args, **kwargs):
            await check(*args, **kwargs)
            hass.loop.call_soon(reload_switch)
            await asyncio.sleep(0)

        with monkeypatch.context() as patch:
            patch.setattr(owner, name, change_while_awaiting)
            with pytest.raises(HomeAssistantError, match="changed"):
                await ha_actions.async_call_ha_action(
                    hass,
                    "homeassistant",
                    "turn_on",
                    data=data,
                    context=context,
                    blocking=True,
                )

    await hass.async_block_till_done()
    assert not effects and not calls
    assert hass.states.is_state(visible, "off")
    # A new command with a fresh check may use the new registration.
    result = await NativeFunction().execute_service_single(
        hass, {}, arguments, SimpleNamespace(context=context), exposed
    )
    assert result["success"] and calls == [data] and effects == [(visible, {})]


@pytest.mark.parametrize("domain", ["switch", "homeassistant"])
@pytest.mark.parametrize("selector", ["area", "floor", "label", "group"])
async def test_core_and_prepared_calls_reach_the_same_switches(
    hass, switch_targets, domain, selector
):
    """Match actual HA calls, including a delegated call and raw event context."""
    visible, hidden, area_id, private_label_id, effects = switch_targets
    floor = floor_registry.async_get(hass).async_create("Reference floor")
    area_registry.async_get(hass).async_update(area_id, floor_id=floor.floor_id)
    shared_label = label_registry.async_get(hass).async_create("Reference label")
    registry = entity_registry.async_get(hass)
    registry.async_update_entity(visible, labels={shared_label.label_id})
    registry.async_update_entity(
        hidden, labels={shared_label.label_id, private_label_id}
    )
    if selector == "group":
        assert await async_setup_component(
            hass, "group", {"group": {"probe_pair": {"entities": [visible, hidden]}}}
        )
        await hass.async_block_till_done()
        assert set(hass.states.get("group.probe_pair").attributes["entity_id"]) == {
            visible,
            hidden,
        }
        selection = {"entity_id": ["group.probe_pair", visible]}
    else:
        selection = {
            f"{selector}_id": {
                "area": area_id,
                "floor": floor.floor_id,
                "label": shared_label.label_id,
            }[selector]
        }
    context = Context(user_id=MockUser(is_owner=True).add_to_hass(hass).id)
    exposed = [{"entity_id": visible}]
    native = NativeFunction()

    async def dispatch(data):
        return await native.execute_service_single(
            hass,
            {},
            {"domain": domain, "service": "turn_on", "service_data": deepcopy(data)},
            SimpleNamespace(context=context),
            exposed,
        )

    with pytest.raises(EntityNotExposed):
        await dispatch(selection)
    assert not effects
    expected = {visible, hidden}
    if _SUPPORTS_EXCLUSIONS:
        selection["exclude"] = {"label_id": [private_label_id]}
        expected = {visible}
    else:
        async_expose_entity(hass, "conversation", hidden, True)
        exposed.append({"entity_id": hidden})

    events = []
    await hass.async_block_till_done()

    @callback
    def observe_call(event):
        # Executor jobs can finish out of order. Observe dispatch on HA's loop.
        events.append(event)

    unsubscribe = hass.bus.async_listen(EVENT_CALL_SERVICE, observe_call)

    def observe():
        assert sorted(effects) == [(item, {}) for item in sorted(expected)]
        assert {
            item for item in (visible, hidden) if hass.states.is_state(item, "on")
        } == expected
        assert all(event.context is context for event in events)
        assert [event.data["domain"] for event in events] == (
            ["homeassistant", "switch"] if domain == "homeassistant" else ["switch"]
        )
        return [deepcopy(dict(event.data)) for event in events]

    try:
        await hass.services.async_call(
            domain, "turn_on", deepcopy(selection), blocking=True, context=context
        )
        await hass.async_block_till_done()
        reference = observe()
        await hass.services.async_call(
            "switch",
            "turn_off",
            {"entity_id": sorted(expected)},
            blocking=True,
            context=context,
        )
        await hass.async_block_till_done()
        assert all(hass.states.is_state(item, "off") for item in (visible, hidden))
        effects.clear()
        events.clear()

        result = await dispatch(selection)
        await hass.async_block_till_done()
        assert result == {
            "success": True,
            "previous_state": {item: {"state": "off"} for item in expected},
        }
        assert observe() == reference
    finally:
        unsubscribe()


async def test_wrapped_entity_dispatch_keeps_the_whole_uncertain_scope(
    hass, switch_targets
):
    """An unfamiliar wrapper may consume selectors or interpret exclude as data."""
    visible, hidden, area_id, _, effects = switch_targets
    original = hass.services.async_services_for_domain("switch")["turn_on"]
    observed = []

    async def wrapper(call):
        observed.append(deepcopy(dict(call.data)))
        await original.job.target(call)

    hass.services.async_register("switch", "turn_on", wrapper, schema=original.schema)
    data = {"area_id": [area_id]}
    if _SUPPORTS_EXCLUSIONS:
        data["exclude"] = {"entity_id": [hidden]}
    _, receipt = await prepare_service_dispatch(
        hass, "switch", "turn_on", {"service_data": deepcopy(data)}
    )
    assert receipt["data"] == data
    assert "_power_recovery" not in receipt
    with pytest.raises(EntityNotExposed):
        await NativeFunction().execute_service_single(
            hass,
            {},
            {"domain": "switch", "service": "turn_on", "service_data": data},
            None,
            [{"entity_id": visible}],
        )
    assert not observed and not effects
    await hass.services.async_call("switch", "turn_on", deepcopy(data), blocking=True)
    assert observed == [data]
    assert sorted(effects) == (
        [(visible, {})]
        if _SUPPORTS_EXCLUSIONS
        else sorted([(visible, {}), (hidden, {})])
    )


@pytest.mark.parametrize(
    "exclusion", ["opaque option", {"entity_id": "switch.exclusion_hidden"}]
)
async def test_custom_service_keeps_exclude_data_and_target_checks(
    hass, switch_targets, exclusion
):
    visible, hidden, area_id, _, effects = switch_targets
    calls = []

    async def custom_handler(call):
        calls.append(dict(call.data))

    hass.services.async_register("switch", "custom_action", custom_handler)
    data = {"area_id": area_id, "exclude": exclusion}
    assert resolve_action_entity_ids(hass, "switch", "custom_action", data) == {
        visible,
        hidden,
    }
    _, prepared = await prepare_service_dispatch(
        hass, "switch", "custom_action", {"service_data": data}
    )
    assert prepared["data"] == data
    args = {"domain": "switch", "service": "custom_action", "service_data": data}
    assert describe_native_action(hass, "execute_service_single", args, list) == (
        "switch.custom_action (area Exclusion test)"
    )
    native = NativeFunction()
    with pytest.raises(EntityNotExposed):
        await native.execute_service_single(
            hass, {}, args, None, [{"entity_id": visible}]
        )
    assert not calls

    await hass.services.async_call(
        "switch", "custom_action", deepcopy(data), blocking=True
    )
    assert len(calls) == 1
    reference = calls.pop()
    result = await native.execute_service_single(
        hass, {}, args, None, [{"entity_id": visible}, {"entity_id": hidden}]
    )
    assert result["success"]
    assert set(result["previous_state"]) == {visible, hidden}
    assert calls == [reference] == [data]
    assert not effects


@pytest.mark.skipif(
    not _SUPPORTS_EXCLUSIONS, reason="HA has no target exclusion support"
)
async def test_generic_power_checks_targets_forwarded_to_an_opaque_delegate(
    hass, switch_targets
):
    visible, hidden, area_id, _, _ = switch_targets
    calls = []

    async def custom_handler(call):
        calls.append(dict(call.data))

    hass.services.async_register("switch", "turn_on", custom_handler)
    data = {"area_id": area_id, "exclude": {"entity_id": [hidden]}}
    assert resolve_action_entity_ids(hass, "homeassistant", "turn_on", data) == {
        visible,
        hidden,
    }
    arguments = {"domain": "homeassistant", "service": "turn_on", "service_data": data}
    native = NativeFunction()
    with pytest.raises(EntityNotExposed):
        await native.execute_service_single(
            hass, {}, arguments, None, [{"entity_id": visible}]
        )
    assert not calls
    result = await native.execute_service_single(
        hass, {}, arguments, None, [{"entity_id": visible}, {"entity_id": hidden}]
    )
    assert result["success"]
    assert calls == [{**data, "entity_id": [visible]}]


async def test_broad_targets_and_unsupported_exclusions_fail_closed(
    hass, switch_targets, monkeypatch
):
    from homeassistant.helpers import config_validation as cv

    visible, hidden, _, _, effects = switch_targets
    data = {"entity_id": "all", "exclude": {"entity_id": [hidden]}}
    with pytest.raises(HomeAssistantError, match="'all' is not supported"):
        resolve_action_entity_ids(hass, "switch", "turn_on", data)
    data["entity_id"] = [visible, hidden]
    if not _SUPPORTS_EXCLUSIONS:
        assert resolve_action_entity_ids(hass, "switch", "turn_on", data) == {
            visible,
            hidden,
        }
    else:
        for invalid in ("invalid exclusion", {"entity_id": "all"}):
            with pytest.raises(
                HomeAssistantError, match="Invalid Home Assistant target exclusion"
            ):
                resolve_action_entity_ids(
                    hass, "switch", "turn_on", {**data, "exclude": invalid}
                )
        # A partial HA API must not narrow the authorized set without validation.
        monkeypatch.delattr(cv, "TARGET_EXCLUDE_SCHEMA")
        with pytest.raises(HomeAssistantError, match="cannot validate target exclusions"):
            resolve_action_entity_ids(hass, "switch", "turn_on", data)
    assert not effects
