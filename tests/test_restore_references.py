"""Destination reference review follows the incoming privacy policy."""

from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses import restore_references
from custom_components.extended_openai_conversation_responses.restore_references import (
    _REFERENCE_SAMPLE_LIMIT,
    _reference_report,
)


def test_inactive_guest_and_voice_settings_are_informational() -> None:
    options = {
        "guest_policy_version": 2,
        "guest_control_excluded_entities": ["light.old"],
        "voice_device_mappings": {"old-device": "unretained"},
    }
    inventory = {"entity": set(), "device": set()}
    report = _reference_report(options, inventory)
    assert report is not None
    assert report["requires_acknowledgement"] is False
    assert report["warning"] == ""
    assert {issue["field"] for issue in report["issues"]} == {
        "guest_control_excluded_entities",
        "voice_device_mappings",
    }

    enabled = _reference_report(
        {
            **options,
            "guest_separate_control_restrictions": True,
            "voice_scope_policy": "device_mapping",
        },
        inventory,
    )
    assert enabled is not None
    assert enabled["requires_acknowledgement"] is True
    assert enabled["revision"] != report["revision"]


def test_missing_allowlist_reference_does_not_expand_guest_access() -> None:
    report = _reference_report(
        {"guest_readable_areas": ["unknown-area"]}, {"area": set()}
    )
    assert report is not None
    assert report["requires_acknowledgement"] is False
    assert report["issues"][0]["ids"] == ["unknown-area"]


def test_reference_revision_includes_ids_outside_display_sample() -> None:
    references = [
        f"light.missing_{index:02}" for index in range(_REFERENCE_SAMPLE_LIMIT + 2)
    ]
    options = {"guest_policy_version": 2, "guest_excluded_entities": references}
    first = _reference_report(options, {"entity": {references[-1]}})
    second = _reference_report(options, {"entity": {references[-2]}})
    assert first is not None and second is not None
    assert first["issues"] == second["issues"]
    assert first["revision"] != second["revision"]


@pytest.mark.parametrize("legacy_mapping", [False, True])
async def test_destination_device_references_work_across_registry_shapes(
    hass, monkeypatch, legacy_mapping
) -> None:
    device = SimpleNamespace(id="present-device")
    devices = {device.id: device} if legacy_mapping else (device,)
    monkeypatch.setattr(
        restore_references.dr,
        "async_get",
        lambda _hass: SimpleNamespace(devices=devices),
    )
    monkeypatch.setattr(
        restore_references.er, "async_get", lambda _hass: SimpleNamespace(entities={})
    )
    hass.states.async_entity_ids.return_value = []
    report = await restore_references.async_restore_destination_references(
        hass,
        {
            "voice_scope_policy": "device_mapping",
            "voice_device_mappings": {device.id: "unretained", "missing": "unretained"},
        },
    )
    assert report is not None
    assert report["requires_acknowledgement"] is True
    assert [issue["ids"] for issue in report["issues"]] == [["missing"]]
