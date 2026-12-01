"""Verify Management distinguishes unavailable data from an empty valid store."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    feature_status,
    management_configuration_guidance as guidance,
    management_history_queries as history,
    restore_references as refs,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_FUNCTION_TOOLS,
    CONF_KNOWLEDGE_ENABLED,
)


def test_enabled_knowledge_with_unreadable_count_reports_unavailable():
    result = feature_status.management_feature_status(
        {CONF_KNOWLEDGE_ENABLED: True}, knowledge_source_count=None
    )["knowledge"]
    assert result["state"] == "unavailable"
    assert "unavailable" in result["summary"]


@pytest.mark.parametrize("decoded", [False, True])
def test_unreadable_function_tools_report_skill_repair_required(decoded):
    result = guidance.configuration_skill_loader_status(
        {CONF_FUNCTION_TOOLS: "[invalid"}, decoded_functions=decoded
    )
    assert not result.available
    assert "Repair unavailable Function Tools" in result.reason


@pytest.mark.parametrize(
    "completed_at", [None, "0001-01-01T00:00:00+00:00", "9999-12-31T23:59:59+00:00"]
)
def test_legacy_period_excludes_unknown_local_dates_at_calendar_limits(completed_at):
    run = SimpleNamespace(completed_at=completed_at)
    assert history._legacy_run_in_period(run, "2026-05-01", "2026-05-31") is None


async def test_valid_label_only_configuration_does_not_read_entity_or_device_registries(
    hass, monkeypatch
):
    get_entities = Mock(side_effect=AssertionError("unnecessary entity read"))
    get_devices = Mock(side_effect=AssertionError("unnecessary device read"))
    monkeypatch.setattr(refs.er, "async_get", get_entities)
    monkeypatch.setattr(refs.dr, "async_get", get_devices)
    monkeypatch.setattr(
        refs.lr,
        "async_get",
        lambda _hass: SimpleNamespace(
            async_list_labels=lambda: [SimpleNamespace(label_id="present")]
        ),
    )
    result = await refs.async_restore_destination_references(
        hass, {refs.CONF_GUEST_READABLE_LABELS: ["present"]}
    )
    assert result is None
    get_entities.assert_not_called()
    get_devices.assert_not_called()


async def test_voice_reference_report_accepts_iterable_device_registry(
    hass, monkeypatch
):
    hass.states.async_entity_ids.return_value = []
    monkeypatch.setattr(
        refs.er, "async_get", lambda _hass: SimpleNamespace(entities={})
    )
    monkeypatch.setattr(
        refs.dr,
        "async_get",
        lambda _hass: SimpleNamespace(devices=[SimpleNamespace(id="present")]),
    )
    result = await refs.async_restore_destination_references(
        hass,
        {
            refs.CONF_VOICE_DEVICE_MAPPINGS: {
                7: "ignored",
                "present": "alice",
                "absent": "bob",
            }
        },
    )
    assert [issue["ids"] for issue in result["issues"]] == [["absent"]]


def test_invalid_legacy_selector_field_is_not_reported_as_a_list_of_missing_ids():
    result = refs._reference_report(
        {refs.CONF_GUEST_READABLE_AREAS: "kitchen"}, {"area": set()}
    )
    assert result is None
