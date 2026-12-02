"""Changes to Assist aliases and their physical device owners stay privacy-safe."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    voice_identity_runtime as voice,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_VOICE_DEFAULT_USER_ID,
    CONF_VOICE_DEVICE_MAPPINGS,
    CONF_VOICE_SCOPE_POLICY,
    CONF_VOICE_UNMAPPED_POLICY,
    VOICE_POLICY_DEFAULT_USER,
    VOICE_POLICY_DEVICE_MAPPING,
    VOICE_POLICY_SHARED,
)
from custom_components.extended_openai_conversation_responses.scope import (
    SHARED_HOUSEHOLD_SCOPE_ID,
    UNRETAINED_SCOPE_ID,
    resolve_data_scope,
)

DEVICE = "kitchen-device"
SATELLITE = "assist_satellite.kitchen"


@pytest.fixture
def voice_alias(monkeypatch):
    def registered(_hass, entity_id):
        return SimpleNamespace(device_id=DEVICE) if entity_id == SATELLITE else None

    monkeypatch.setattr(voice, "registered_satellite", registered)


def _mapping(assignments):
    return {CONF_VOICE_DEVICE_MAPPINGS: assignments}


@pytest.mark.parametrize(
    ("alias_owner", "device_owner"),
    [
        (VOICE_POLICY_SHARED, SHARED_HOUSEHOLD_SCOPE_ID),
        (UNRETAINED_SCOPE_ID, UNRETAINED_SCOPE_ID),
        ("user:alice", "alice"),
    ],
)
async def test_equivalent_device_and_legacy_alias_assignments_are_accepted(
    hass, voice_alias, alias_owner, device_owner
):
    hass.auth.async_get_user.return_value = SimpleNamespace(is_active=True)
    await voice.async_validate_voice_identity_changes(
        hass, {}, _mapping({SATELLITE: alias_owner, DEVICE: device_owner})
    )

    if alias_owner == "user:alice":
        hass.auth.async_get_user.assert_awaited_once_with("alice")
    else:
        hass.auth.async_get_user.assert_not_awaited()


@pytest.mark.parametrize(
    ("alias_owner", "device_owner"),
    [(VOICE_POLICY_SHARED, "user:alice"), ("user:alice", UNRETAINED_SCOPE_ID)],
)
async def test_new_conflicting_assignments_reject_a_saved_edit(
    hass, voice_alias, alias_owner, device_owner
):
    hass.auth.async_get_user.return_value = SimpleNamespace(is_active=True)
    with pytest.raises(voice.AgentConfigError, match="conflicting assignments"):
        await voice.async_validate_voice_identity_changes(
            hass, {}, _mapping({SATELLITE: alias_owner, DEVICE: device_owner})
        )


async def test_device_privacy_restriction_can_mask_an_existing_alias(hass, voice_alias):
    previous = _mapping({SATELLITE: VOICE_POLICY_SHARED})
    protected = _mapping({SATELLITE: VOICE_POLICY_SHARED, DEVICE: UNRETAINED_SCOPE_ID})
    await voice.async_validate_voice_identity_changes(hass, previous, protected)

    await voice.async_validate_voice_identity_changes(
        hass, protected, _mapping({SATELLITE: UNRETAINED_SCOPE_ID})
    )
    hass.auth.async_get_user.assert_not_awaited()


async def test_removing_device_mapping_cannot_reenable_saved_alias(hass, voice_alias):
    previous = _mapping({SATELLITE: VOICE_POLICY_SHARED, DEVICE: UNRETAINED_SCOPE_ID})
    with pytest.raises(voice.AgentConfigError, match="would re-enable"):
        await voice.async_validate_voice_identity_changes(
            hass, previous, _mapping({SATELLITE: VOICE_POLICY_SHARED})
        )


@pytest.mark.parametrize("as_fallback", [False, True])
async def test_activating_a_previously_inactive_default_rechecks_the_user(
    hass, as_fallback
):
    previous = {
        CONF_VOICE_SCOPE_POLICY: VOICE_POLICY_SHARED,
        CONF_VOICE_DEFAULT_USER_ID: "former-resident",
    }
    config = {
        **previous,
        CONF_VOICE_SCOPE_POLICY: (
            VOICE_POLICY_DEVICE_MAPPING if as_fallback else VOICE_POLICY_DEFAULT_USER
        ),
        CONF_VOICE_UNMAPPED_POLICY: VOICE_POLICY_DEFAULT_USER,
    }
    hass.auth.async_get_user.return_value = None
    with pytest.raises(voice.AgentConfigError, match="Choose an active"):
        await voice.async_validate_voice_identity_changes(hass, previous, config)
    hass.auth.async_get_user.assert_awaited_once_with("former-resident")


@pytest.mark.parametrize("owner", ["user:user:alice", "user:alice"])
async def test_voice_owner_edit_validates_id_and_handles_auth_outage(hass, owner):
    lookup = hass.auth.async_get_user
    lookup.side_effect = OSError("private auth failure")
    invalid = owner.startswith("user:user:")
    message = "Choose a valid" if invalid else "could not verify"
    with pytest.raises(voice.AgentConfigError, match=message) as error:
        await voice.async_validate_voice_identity_changes(
            hass, {}, _mapping({DEVICE: owner})
        )
    assert error.value.field == CONF_VOICE_DEVICE_MAPPINGS
    assert "private auth failure" not in str(error.value)
    if invalid:
        lookup.assert_not_awaited()
    else:
        lookup.assert_awaited_once_with("alice")


@pytest.mark.parametrize("as_fallback", [False, True])
async def test_unavailable_default_owner_leaves_voice_request_unretained(
    as_fallback,
):
    options = {
        CONF_VOICE_SCOPE_POLICY: (
            VOICE_POLICY_DEVICE_MAPPING if as_fallback else VOICE_POLICY_DEFAULT_USER
        ),
        CONF_VOICE_UNMAPPED_POLICY: VOICE_POLICY_DEFAULT_USER,
        CONF_VOICE_DEFAULT_USER_ID: "alice",
    }
    lookup = AsyncMock(side_effect=OSError("auth storage unavailable"))
    agent = SimpleNamespace(
        hass=SimpleNamespace(auth=SimpleNamespace(async_get_user=lookup)),
        subentry=SimpleNamespace(data=options),
    )
    request = SimpleNamespace(device_id=DEVICE, satellite_id=None)
    async with voice.voice_identity_scope(agent, request):
        assert not resolve_data_scope(request, options).allows_retention
    lookup.assert_awaited_once_with("alice")
