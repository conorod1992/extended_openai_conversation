"""Stable coverage for native service ownership helper branches."""

from __future__ import annotations

import asyncio
from functools import partial
from types import SimpleNamespace

import pytest
import yaml

from custom_components.extended_openai_conversation_responses import ha_actions
from custom_components.extended_openai_conversation_responses.functions import native
from homeassistant.exceptions import HomeAssistantError


def _registered(target):
    return SimpleNamespace(job=SimpleNamespace(target=target))


def _services(hass, target):
    hass.services.async_services_for_domain.return_value = {
        "turn_on": _registered(target)
    }


@pytest.mark.parametrize(
    "data", [None, [], {"energy_sources": "invalid", "device_consumption": False}]
)
def test_native_energy_projection_drops_invalid_source_collections(data):
    projected = native._filtered_energy_preferences(data, {"sensor.allowed"})
    assert projected == (
        {"energy_sources": [], "device_consumption": []}
        if isinstance(data, dict)
        else {}
    )


def test_secret_reference_must_have_a_scalar_name():
    with pytest.raises(yaml.constructor.ConstructorError, match="Expected a scalar"):
        yaml.load("value: !secret [first, second]", Loader=native._AutomationLoader)


def test_native_append_renames_anchors_past_all_reserved_prefixes():
    source = "- shared: &alias original\n  copy: *alias\n- shared: &eoc_alias second\n  copy: *eoc_alias\n"
    body = "- shared: &alias added\n  copy: *alias\n"
    result = native._disambiguate_yaml_anchors(body, {"alias", "eoc_alias"})
    assert "&eoc_eoc_alias" in result and "*eoc_eoc_alias" in result
    assert yaml.safe_load(source + result) == [
        {"shared": "original", "copy": "original"},
        {"shared": "second", "copy": "second"},
        {"shared": "added", "copy": "added"},
    ]


@pytest.mark.parametrize(
    "prefix", ["- description: |-\n    trim this", "- description: plain"]
)
def test_native_append_preserves_earlier_yaml_scalar_at_eof(tmp_path, prefix):
    path = tmp_path / "automations.yaml"
    path.write_text(prefix, encoding="utf-8")
    previous, _, _ = native._append_automation_atomic(
        path, {"id": "new", "alias": "test"}
    )
    assert previous == prefix
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == [
        *yaml.safe_load(prefix),
        {"id": "new", "alias": "test"},
    ]


async def test_native_dispatch_rejects_non_object_before_using_ha(hass):
    action = native.NativeFunction()
    with pytest.raises(HomeAssistantError, match="input must be an object"):
        await action.execute(hass, {"name": "execute_service"}, [], None, [])
    hass.services.async_call.assert_not_awaited()


def test_empty_service_selection_cannot_resolve_to_an_implicit_target(hass):
    action = native.NativeFunction()
    with pytest.raises(HomeAssistantError, match="requires a nonempty target"):
        action.validate_service_targets(hass, {"color_name": "white"}, [])
    hass.services.async_call.assert_not_awaited()


def test_service_participants_filters_mapping_entities(hass) -> None:
    entities = {"light.one": object(), "light.two": object()}
    target = partial(ha_actions.service_helpers.entity_service_call, object(), entities)
    _services(hass, target)

    assert native._service_participants(
        hass,
        "light",
        "turn_on",
        {"light.one", "light.missing"},
    ) == {"light.one"}


def test_service_participants_accepts_callable_entity_mapping(hass) -> None:
    entities = {"switch.one": object()}
    target = partial(
        ha_actions.service_helpers.entity_service_call,
        object(),
        lambda: entities,
    )
    _services(hass, target)

    assert native._service_participants(
        hass,
        "switch",
        "turn_on",
        {"switch.one", "switch.two"},
    ) == {"switch.one"}


def test_service_participants_filters_legacy_platform_collection(hass) -> None:
    platforms = [
        SimpleNamespace(entities={"light.one": object()}),
        SimpleNamespace(entities={"light.two": object()}),
    ]
    target = partial(ha_actions.service_helpers.entity_service_call, object(), platforms)
    _services(hass, target)

    assert native._service_participants(
        hass,
        "light",
        "turn_on",
        {"light.two", "light.three"},
    ) == {"light.two"}


@pytest.mark.parametrize(
    "registered",
    [
        None,
        SimpleNamespace(job=SimpleNamespace(target=lambda: None)),
        _registered(partial(ha_actions.service_helpers.entity_service_call, object())),
        _registered(
            partial(
                ha_actions.service_helpers.entity_service_call,
                object(),
                object(),
            )
        ),
    ],
)
def test_service_participants_returns_none_for_non_entity_service_shapes(
    hass, registered
) -> None:
    hass.services.async_services_for_domain.return_value = (
        {} if registered is None else {"turn_on": registered}
    )

    assert native._service_participants(hass, "light", "turn_on", {"light.one"}) is None


@pytest.mark.asyncio
async def test_settle_automation_update_returns_native_result() -> None:
    async def operation():
        await asyncio.sleep(0)
        return "saved"

    assert await native._async_settle_automation_update(operation()) == "saved"


@pytest.mark.asyncio
async def test_settle_automation_update_surfaces_native_failure() -> None:
    async def operation():
        await asyncio.sleep(0)
        raise OSError("reload failed")

    with pytest.raises(OSError, match="reload failed"):
        await native._async_settle_automation_update(operation())


@pytest.mark.asyncio
async def test_settle_automation_update_finishes_owned_operation_after_cancellation() -> (
    None
):
    started = asyncio.Event()
    finish = asyncio.Event()

    async def operation():
        started.set()
        await finish.wait()
        return "saved"

    owner = asyncio.create_task(native._async_settle_automation_update(operation()))
    await started.wait()
    owner.cancel()
    # Cancellation is deferred until the write has settled so the file and HA
    # reload cannot be left in an unknown half-completed state.
    await asyncio.sleep(0)
    owner.cancel()
    await asyncio.sleep(0)
    finish.set()

    with pytest.raises(asyncio.CancelledError):
        await owner


def test_exposed_entity_ids_ignores_non_string_ids() -> None:
    assert native._exposed_entity_ids(
        [
            {"entity_id": "light.one"},
            {"entity_id": 123},
            {},
        ]
    ) == {"light.one"}


def test_energy_entity_ids_recurses_only_entity_like_values() -> None:
    value = {
        "energy_sources": [
            {
                "stat_energy_from": "sensor.grid_import",
                "stat_energy_to": "sensor.grid_export",
                "price": "not-an-entity",
            },
            {
                "nested": {
                    "entity_id": "sensor.solar",
                }
            },
        ]
    }

    result = native._energy_entity_ids(value)

    assert "sensor.grid_import" in result
    assert "sensor.grid_export" in result
    assert "sensor.solar" in result
