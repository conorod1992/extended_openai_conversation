"""Verify scheduled action classification and summaries handle ambiguous local inputs."""

from unittest.mock import Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    ha_actions,
    scheduled_action_summary as summary,
)
from custom_components.extended_openai_conversation_responses.functions import security


@pytest.mark.parametrize(
    ("target", "indirect"),
    [
        ("light.kitchen, SCRIPT.scene", True),
        (["light.kitchen", None], False),
        ("", False),
    ],
)
def test_generic_service_without_hass_denies_indirect_entities(target, indirect):
    assert (
        security.contains_indirect_service_call(
            {"service": "homeassistant.turn_on", "target": {"entity_id": target}}
        )
        is indirect
    )


def test_resolved_direct_service_target_is_permitted(hass, monkeypatch):
    resolve = Mock(return_value={"light.kitchen"})
    monkeypatch.setattr(ha_actions, "resolve_action_entity_ids", resolve)
    assert not security.contains_indirect_service_call(
        {"service": "homeassistant.turn_off", "target": {"area_id": "kitchen"}}, hass
    )
    resolve.assert_called_once()


def test_excessive_script_nesting_fails_closed_even_without_template_syntax():
    payload = "ordinary text"
    for _ in range(security._MAX_CLASSIFICATION_DEPTH + 1):
        payload = [payload]
    assert security._contains_template(payload)


def test_summary_collapses_duplicate_targets_and_omits_nonstring_legacy_values(
    hass, monkeypatch
):
    monkeypatch.setattr(
        summary,
        "_target_selection",
        lambda *_: {"entity_id": ["light.kitchen", "light.kitchen", 42]},
    )
    monkeypatch.setattr(
        summary, "resolve_action_entity_ids", lambda *_: {"light.kitchen"}
    )
    assert summary._target_descriptions(
        hass, "light", "turn_on", {}, lambda ids: ids
    ) == ["light.kitchen", "additional targets omitted"]


def test_summary_omits_unknown_area_name(hass, monkeypatch):
    registry = Mock()
    registry.async_get_area.return_value = None
    monkeypatch.setattr(summary.ar, "async_get", Mock(return_value=registry))
    assert summary._indirect_name(hass, "area_id", "removed") is None
