"""Persisted and newly requested actions must meet their admission contracts."""

from unittest.mock import Mock

import pytest
import voluptuous as vol

from custom_components.extended_openai_conversation_responses import (
    ha_service_compat as services,
)
from custom_components.extended_openai_conversation_responses.delayed_tools import (
    _ScheduledActionStore,
)


@pytest.mark.parametrize(
    "data", [{}, {"calls": []}, {"calls": [{"call_id": "legacy"}]}]
)
async def test_legacy_queue_migration_preserves_records(hass, data):
    store = _ScheduledActionStore(hass, 2, "test-queue")
    assert await store._async_migrate_func(1, 1, data) == data


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        ([], "malformed"),
        ({"calls": "x"}, "malformed"),
        ({"calls": [{"call_id": "job", "native_plan": {}}]}, "requires V2"),
        ({"calls": [{"call_id": "job"}, {"call_id": "job"}]}, "not unique"),
    ],
)
async def test_legacy_queue_rejects_ambiguous_or_newer_records(hass, data, reason):
    store = _ScheduledActionStore(hass, 2, "test-queue")
    with pytest.raises(ValueError, match=reason):
        await store._async_migrate_func(1, 1, data)


@pytest.mark.parametrize(
    "prepare",
    [services.prepare_native_service_data, services.validate_scheduled_service_data],
)
def test_scheduled_schema_rejection_preserves_model_input(hass, prepare):
    def schema(data):
        data.pop("brightness")
        raise vol.Invalid("not a number")

    hass.services.async_services_for_domain.return_value = {
        "turn_on": Mock(schema=schema)
    }
    arguments = {"brightness": "very"}
    with pytest.raises(services.ScheduledServiceSchemaError, match="registered schema"):
        prepare(hass, "light", "turn_on", arguments)
    assert arguments == {"brightness": "very"}
    hass.services.async_call.assert_not_called()


def test_service_schema_must_prepare_an_object(hass):
    hass.services.async_services_for_domain.return_value = {
        "turn_on": Mock(schema=lambda data: [])
    }
    with pytest.raises(
        services.ScheduledServiceSchemaError, match="did not prepare an object"
    ):
        services.prepare_native_service_data(hass, "light", "turn_on", {})


@pytest.mark.parametrize(
    ("percent", "power"), [(0, False), (0.1, False), (50, True), (True, None)]
)
@pytest.mark.parametrize("nested", [True, False])
def test_light_percent_power_uses_ha_brightness_rounding(percent, power, nested):
    data = {"brightness_pct": percent}
    assert (
        services._light_timing_power("turn_on", {"params": data} if nested else data)
        is power
    )


def test_recursive_service_data_cannot_establish_operation_equivalence():
    data = {}
    data["recursive"] = data
    assert services._timing_operation("light", "turn_on", data) is None


@pytest.mark.parametrize(
    "implementation", ["execute_service", "execute_service_single"]
)
async def test_native_implementation_change_invalidates_saved_scope(
    hass, implementation
):
    from custom_components.extended_openai_conversation_responses.native_action_plan import (
        NativeActionPlan,
        async_prepare_native_plan,
    )
    from homeassistant.exceptions import HomeAssistantError

    other = (
        "execute_service"
        if implementation == "execute_service_single"
        else "execute_service_single"
    )
    with pytest.raises(HomeAssistantError, match="native implementation changed"):
        await async_prepare_native_plan(
            hass, implementation, {}, None, [], saved=NativeActionPlan(other, None, ())
        )
    hass.services.async_call.assert_not_called()


async def test_bad_batch_member_prevents_preparing_even_the_first_action(hass):
    from custom_components.extended_openai_conversation_responses.native_action_plan import (
        async_prepare_native_plan,
    )
    from homeassistant.exceptions import HomeAssistantError

    args = {
        "list": [
            {
                "domain": "light",
                "service": "turn_on",
                "service_data": {"entity_id": "light.kitchen"},
            },
            "oops",
        ]
    }
    with pytest.raises(HomeAssistantError):
        await async_prepare_native_plan(hass, "execute_service", args, None, [])
    hass.services.async_call.assert_not_called()


@pytest.mark.parametrize(
    ("domain", "service"),
    [("light", "turn_on; x"), ("lïght", "turn_on"), ("light", "turn on")],
)
def test_scheduled_summary_omits_non_identifier_services(
    hass, monkeypatch, domain, service
):
    from custom_components.extended_openai_conversation_responses import (
        scheduled_action_summary as summary,
    )
    from custom_components.extended_openai_conversation_responses.native_action_plan import (
        NativeAction,
        NativeActionPlan,
    )

    monkeypatch.setattr(summary.er, "async_get", Mock())
    plan = NativeActionPlan(
        "execute_service", None, (NativeAction(domain, service, {}, (), None),)
    )
    assert summary.describe_native_plan(hass, plan, list) is None
    assert (
        summary.describe_native_plan(
            hass, NativeActionPlan("execute_service", None, ()), list
        )
        is None
    )


def test_summary_omits_replaced_targets_and_bounds_the_visible_sample(
    hass, monkeypatch
):
    from custom_components.extended_openai_conversation_responses import (
        scheduled_action_summary as summary,
    )
    from custom_components.extended_openai_conversation_responses.native_action_plan import (
        NativeAction,
        NativeActionPlan,
    )

    scope = tuple((f"light.room_{i}", str(i)) for i in range(summary._MAX_TARGETS + 1))
    registry = Mock()
    entries = {key: Mock(id=value) for key, value in scope[1:]}
    registry.async_get.side_effect = entries.get
    monkeypatch.setattr(summary.er, "async_get", lambda hass: registry)
    plan = NativeActionPlan(
        "execute_service", None, (NativeAction("light", "turn_on", {}, scope, None),)
    )
    visible = Mock(return_value=["Kitchen"])
    result = summary.describe_native_plan(hass, plan, visible)
    visible.assert_called_once_with([key for key, _ in scope[1:-1]])
    assert result == "light.turn_on (Kitchen, additional targets omitted)"


async def test_prepared_action_authority_cannot_transfer_to_a_different_user(hass):
    from types import SimpleNamespace

    from custom_components.extended_openai_conversation_responses.functions.native import (
        NativeFunction,
    )
    from custom_components.extended_openai_conversation_responses.native_action_plan import (
        NativeActionPlan,
        PreparedNativePlan,
    )
    from homeassistant.core import Context
    from homeassistant.exceptions import HomeAssistantError

    plan = PreparedNativePlan(
        NativeActionPlan("execute_service", None, ()), (), None, "owner"
    )
    with pytest.raises(HomeAssistantError, match="caller changed"):
        await NativeFunction()._async_execute_native_plan(
            hass, plan, SimpleNamespace(context=Context(user_id="other")), []
        )
    hass.services.async_call.assert_not_called()
