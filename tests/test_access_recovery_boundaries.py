"""Missing evidence cannot turn into a grant or an invented healthy status."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    diagnostics,
    ha_actions,
    ha_service_compat as services,
    helpers,
    voice_identity_runtime as voice,
)
from custom_components.extended_openai_conversation_responses.delayed_authorization import (
    bind_delayed_origin,
)
from custom_components.extended_openai_conversation_responses.delayed_tools import (
    DelayedExecutionContext,
)
from custom_components.extended_openai_conversation_responses.functions.composite import (
    CompositeFunction,
)
from custom_components.extended_openai_conversation_responses.ha_permissions import (
    async_setup_ha_permissions,
    bind_active_ha_context,
    get_active_ha_context,
)
from custom_components.extended_openai_conversation_responses.scope import (
    UNRETAINED_SCOPE_ID,
    resolve_data_scope,
)
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from tests.test_diagnostics import (
    _conversation_subentry,
    _entry,
    _patch_healthy_collectors,
)


@pytest.mark.parametrize("scheduled", [False, True])
@pytest.mark.parametrize(
    "account", ["admin", "full", "partial", "inactive", "removed", "unsigned"]
)
async def test_targetless_dispatch_uses_live_authority_without_prompt_cache(
    hass, scheduled, account
):
    """No known entity targets requires full control for a signed caller."""
    caller = Context(user_id=None if account == "unsigned" else "caller")
    user = SimpleNamespace(
        is_active=account != "inactive",
        is_admin=account in {"admin", "inactive"},
        permissions=SimpleNamespace(
            access_all_entities=lambda _policy: account == "full",
        ),
    )
    hass.auth.async_get_user.return_value = None if account == "removed" else user
    delayed = DelayedExecutionContext(
        caller,
        None,
        "script",
        dt_util.utcnow(),
        None,
        require_current_access=lambda: None,
    )
    with (
        bind_active_ha_context(caller),
        ha_actions.action_target_revalidation(lambda _hass, _targets: None),
        bind_delayed_origin(delayed.async_require_active_user)
        if scheduled
        else nullcontext(),
    ):
        dispatch = ha_actions.async_dispatch_ha_service(
            hass, "test", "delegate", {"service_data": {}, "context": caller}
        )
        if account in {"partial", "inactive", "removed"}:
            with pytest.raises(
                HomeAssistantError, match=r"inactive|resolvable|no longer active"
            ):
                await dispatch
            hass.services.async_call.assert_not_called()
        else:
            await dispatch
            hass.services.async_call.assert_awaited_once()
    if account == "unsigned":
        hass.auth.async_get_user.assert_not_awaited()
    else:
        hass.auth.async_get_user.assert_awaited_once_with("caller")


@pytest.mark.parametrize("empty", [True, False])
async def test_live_target_check_only_visits_requested_entities(
    hass, monkeypatch, empty
):
    states = {
        key: SimpleNamespace(entity_id=key, name=key, state="on")
        for key in ["light.allowed", "light.denied", "light.hidden", "light.other"]
    }
    hass.states.get.side_effect = states.get
    hass.auth.async_get_users = AsyncMock(
        return_value=[
            SimpleNamespace(
                id="caller",
                is_active=True,
                is_admin=False,
                permissions=SimpleNamespace(
                    check_entity=lambda key, _policy: key != "light.denied",
                    access_all_entities=lambda _policy: False,
                ),
            )
        ]
    )
    await async_setup_ha_permissions(hass)
    monkeypatch.setattr(
        helpers,
        "async_should_expose",
        lambda _hass, _domain, key: key != "light.hidden",
    )
    monkeypatch.setattr(
        helpers, "get_entity_prompt_metadata", lambda *_: SimpleNamespace(aliases=())
    )
    targets = set() if empty else (set(states) - {"light.other"}) | {"light.gone"}
    with bind_active_ha_context(Context(user_id="caller")):
        visible = helpers.get_exposed_entities(hass, targets)
    assert [row["entity_id"] for row in visible] == ([] if empty else ["light.allowed"])
    hass.states.async_all.assert_not_called()
    assert {call.args[0] for call in hass.states.get.call_args_list} == targets


@pytest.mark.parametrize("configured", [None, "", "user:", [], False])
@pytest.mark.parametrize("mapped", [True, False])
async def test_missing_voice_owner_cannot_grant_identity_or_retention(
    hass, configured, mapped
):
    options = {
        voice.CONF_VOICE_SCOPE_POLICY: (
            voice.VOICE_POLICY_DEVICE_MAPPING
            if mapped
            else voice.VOICE_POLICY_DEFAULT_USER
        ),
        voice.CONF_VOICE_DEFAULT_USER_ID: configured,
        voice.CONF_VOICE_UNMAPPED_POLICY: voice.VOICE_POLICY_DEFAULT_USER,
    }
    request = SimpleNamespace(context=Context(), device_id="voice", satellite_id=None)
    agent = SimpleNamespace(hass=hass, subentry=SimpleNamespace(data=options))
    with bind_active_ha_context(request.context):
        async with voice.voice_identity_scope(agent, request):
            scope = resolve_data_scope(request, options)
            assert scope.scope_id == UNRETAINED_SCOPE_ID
            assert get_active_ha_context() is request.context
            assert request.context.user_id is None
    hass.auth.async_get_user.assert_not_awaited()


async def test_group_fallback_failure_cannot_mask_other_diagnostics_or_expose_source(
    hass, monkeypatch
):
    collectors = _patch_healthy_collectors(monkeypatch)
    diagnostics.validate_function_groups.side_effect = ValueError("private group")
    monkeypatch.setattr(
        diagnostics,
        "safe_function_groups",
        Mock(side_effect=TypeError("private details")),
    )
    result = await diagnostics.async_get_config_entry_diagnostics(
        hass, _entry(_conversation_subentry(data={"function_groups": "private source"}))
    )
    data = result["conversation_agents"][0]
    assert data["function_group_configuration_error"] == "ValueError"
    assert "configured_function_groups" not in data
    assert "configured_on_demand_function_groups" not in data
    assert data["memory_items"] == 2 and data["archive"] == {"archive_items": 4}
    collectors.guest.assert_awaited_once()
    for secret in ("private group", "private details", "private source"):
        assert secret not in repr(result)


async def test_prepared_composite_cannot_fall_back_to_an_unprepared_service(hass):
    config = {
        "type": "composite",
        "scheduling": {"mode": "prepared", "targets": "fixed"},
        "sequence": [{"type": "native", "name": "execute_service"}],
    }
    with pytest.raises(HomeAssistantError, match="no validated native plan"):
        await CompositeFunction().execute(hass, config, {"list": []}, None, [])
    hass.services.async_call.assert_not_called()


@pytest.mark.parametrize("outcome", ["removed", "permission_lost", "unchanged"])
async def test_prepared_entity_service_requires_every_current_grant(
    hass, monkeypatch, outcome
):
    """The late permission check must not silently shrink a prepared batch."""
    targets = {"light.a", "light.b"}
    handler = SimpleNamespace(job=SimpleNamespace(target=object()))
    monkeypatch.setattr(services, "_entity_dispatcher", lambda _target: "entity")
    monkeypatch.setattr(
        ha_actions, "_resolve_action_targets", lambda *_a, **_kw: (targets, targets)
    )
    monkeypatch.setattr(ha_actions, "entity_service_registration", lambda *_a: None)
    monkeypatch.setattr(
        ha_actions, "service_target_entity_ids", lambda *_a, **_kw: set(targets)
    )
    user = SimpleNamespace(
        is_active=True,
        is_admin=False,
        permissions=SimpleNamespace(
            check_entity=lambda entity, _policy: (
                outcome == "unchanged" or entity == "light.a"
            )
        ),
    )
    hass.auth.async_get_user.return_value = None if outcome == "removed" else user
    check = services._entity_target_identity(
        hass,
        handler,
        {"entity_id": sorted(targets)},
        "light",
        "turn_on",
        Context(user_id="caller"),
        require_active=True,
    )
    if outcome == "unchanged":
        identity, _power = await check
        assert identity["entity_id"] == sorted(targets)
    else:
        with pytest.raises(HomeAssistantError, match=r"inactive|permission changed"):
            await check
    hass.auth.async_get_user.assert_awaited_once_with("caller")
    hass.services.async_call.assert_not_called()


@pytest.mark.parametrize("schema", [None, lambda _data: "not a service mapping"])
def test_timing_evidence_distinguishes_no_schema_from_unusable_schema(schema):
    data = {"entity_id": "light.a", "brightness": 128}
    result = services._timing_service_data(SimpleNamespace(schema=schema), data)
    if schema is None:
        assert result == data
    else:
        assert result is None
