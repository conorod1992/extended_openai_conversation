"""Destination reference review follows the incoming privacy policy."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    ha_llm_tools,
    management_function_quarantine,
    restore_references,
    skills,
)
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
    child = SimpleNamespace(id="child")
    registry = (
        SimpleNamespace(devices={device.id: device})
        if legacy_mapping
        else SimpleNamespace(devices=(device,), child_devices=(child,))
    )
    monkeypatch.setattr(
        restore_references.dr,
        "async_get",
        lambda _hass: registry,
    )
    monkeypatch.setattr(
        restore_references.er, "async_get", lambda _hass: SimpleNamespace(entities={})
    )
    hass.states.async_entity_ids.return_value = []
    report = await restore_references.async_restore_destination_references(
        hass,
        {
            "voice_scope_policy": "device_mapping",
            "voice_device_mappings": {
                device.id: "unretained",
                child.id: "unretained",
                "missing": "unretained",
            },
        },
    )
    assert report is not None
    assert report["requires_acknowledgement"] is True
    expected = ["child", "missing"] if legacy_mapping else ["missing"]
    assert [issue["ids"] for issue in report["issues"]] == [expected]


@pytest.mark.parametrize(
    "failure", [None, "skill", "ha_tool", "service", "entity", "cancel"]
)
async def test_compatibility_warnings_check_only_exact_known_dependencies(
    hass, monkeypatch, caplog, failure
):
    def reference(name, source="registered", api="api"):
        return {
            "type": ha_llm_tools.TOOL_TYPE,
            "source_type": "api",
            "source_id": source,
            "api_id": api,
            "tool_name": name,
        }

    present, missing, unavailable = (
        reference("present"),
        reference("missing"),
        reference("unconfirmed", api="failed-api"),
    )
    monkeypatch.setattr(
        management_function_quarantine,
        "inspect_function_tools",
        lambda _: [
            {"spec": {"name": ref["tool_name"]}, "function": ref}
            for ref in (present, missing, unavailable)
        ],
    )
    monkeypatch.setattr(
        ha_llm_tools,
        "async_discover",
        AsyncMock(
            return_value=ha_llm_tools.ToolSnapshot(
                tools={ha_llm_tools.reference_key(present): object()},
                unavailable_sources=["failed-api"],
            )
        ),
    )
    monkeypatch.setattr(
        skills.SkillManager,
        "get_loaded_instance",
        lambda _: SimpleNamespace(
            get_skill=lambda name: object() if name == "installed" else None
        ),
    )
    monkeypatch.setattr(
        restore_references.er,
        "async_get",
        lambda _: SimpleNamespace(
            entities={"light.offline": SimpleNamespace(entity_id="light.offline")}
        ),
    )
    hass.states.async_entity_ids.return_value = []
    hass.services.has_service.side_effect = lambda domain, service: (
        (domain, service) == ("light", "turn_on")
    )
    rules = {
        "rules": [
            {
                "enabled": True,
                "action_type": "local_action",
                "action": {
                    "actions": [
                        {
                            "action": "light.turn_on",
                            "target": {
                                "entity_id": [
                                    "light.offline",
                                    "light.missing",
                                    "{{ chosen_entity }}",
                                ]
                            },
                        },
                        {
                            "sequence": [
                                {"action": "script.removed"},
                                {"action": "{{ dynamic_service }}"},
                            ]
                        },
                        {"action": "script.disabled", "enabled": False},
                        {
                            "action": "light.turn_on",
                            "data": {"action": "script.lookalike"},
                        },
                    ]
                },
            }
        ]
    }

    private = "synthetic private exception message"

    def fail(*_args, **_kwargs):
        raise RuntimeError(private)

    if failure == "skill":
        monkeypatch.setattr(skills.SkillManager, "get_loaded_instance", fail)
    elif failure in {"ha_tool", "cancel"}:
        ha_llm_tools.async_discover.side_effect = (
            asyncio.CancelledError() if failure == "cancel" else KeyError(private)
        )
    elif failure == "service":
        hass.services.has_service.side_effect = fail
    elif failure == "entity":
        monkeypatch.setattr(restore_references.er, "async_get", fail)

    async def warnings_for_preview():
        return await restore_references.async_restore_compatibility_warnings(
            hass,
            {"skills": ["installed", "missing-skill"]},
            rules,
            user_id="admin",
            subentry_id="agent",
        )

    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await warnings_for_preview()
        return

    warnings = await warnings_for_preview()
    expected = {
        "skill": 1,
        "ha_tool": 1,
        "service": 1,
        "entity": 1,
    }
    expected.pop(failure, None)
    assert {warning["kind"]: warning["count"] for warning in warnings} == expected
    summaries = " ".join(warning["summary"] for warning in warnings)
    for kind, name in {
        "skill": "missing-skill",
        "ha_tool": "api/registered/missing",
        "service": "script.removed",
        "entity": "light.missing",
    }.items():
        assert (name in summaries) is (kind in expected)
    assert private not in summaries + caplog.text
    for name in (
        "present",
        "unconfirmed",
        "dynamic_service",
        "script.disabled",
        "script.lookalike",
        "light.offline",
    ):
        assert name not in summaries
