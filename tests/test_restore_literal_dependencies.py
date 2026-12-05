"""Restore previews report only confirmed literal destination dependencies."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    ha_llm_tools,
    management_function_quarantine,
    restore_references,
)


async def test_restore_preview_counts_literal_scenes_and_caps_display(
    hass, monkeypatch
):
    cap = restore_references._REFERENCE_SAMPLE_LIMIT
    missing = [f"scene.missing_{number:03}" for number in range(cap + 2)]
    hass.states.async_entity_ids.return_value = ["scene.present"]
    monkeypatch.setattr(
        restore_references.er, "async_get", lambda _: SimpleNamespace(entities={})
    )
    hass.services.has_service.return_value = True
    steps = [
        {"scene": "scene.present"},
        {"scene": "{{ selected_scene }}"},
        {"scene": "scene.disabled", "enabled": False},
        {"action": "light.turn_on", "target": {"entity_id": "light.missing"}},
        *({"scene": scene} for scene in reversed(missing)),
    ]
    rules = {
        "rules": [
            {"action_type": "local_action", "action": {"actions": steps}},
            # Compatibility preview can display a partially damaged older export.
            {"action_type": "local_action", "action": {"actions": [None]}},
        ]
    }
    [warning] = await restore_references.async_restore_compatibility_warnings(
        hass, None, rules, user_id="admin", subentry_id="agent"
    )

    assert warning["kind"] == "entity"
    assert warning["count"] == len(missing) + 1
    assert "light.missing, " + ", ".join(missing[: cap - 1]) in warning["summary"]
    assert warning["summary"].endswith(" and 3 more).")
    for excluded in ("scene.present", "selected_scene", "scene.disabled", missing[-1]):
        assert excluded not in warning["summary"]
    hass.services.has_service.assert_called_once_with("light", "turn_on")


@pytest.mark.parametrize("unavailable", ["assistant", "assistant/tools", None])
async def test_unavailable_tool_source_cannot_establish_a_missing_dependency(
    hass, monkeypatch, unavailable
):
    reference = {
        "type": ha_llm_tools.TOOL_TYPE,
        "source_type": "api",
        "source_id": "tools",
        "api_id": "assistant",
        "tool_name": "read_temperature",
    }
    monkeypatch.setattr(
        management_function_quarantine,
        "inspect_function_tools",
        lambda _: [{"spec": {"name": reference["tool_name"]}, "function": reference}],
    )
    discover = AsyncMock(
        return_value=ha_llm_tools.ToolSnapshot(
            tools={}, unavailable_sources=[unavailable] if unavailable else []
        )
    )
    monkeypatch.setattr(ha_llm_tools, "async_discover", discover)
    warnings = await restore_references.async_restore_compatibility_warnings(
        hass, {}, None, user_id="admin", subentry_id="agent"
    )

    discover.assert_awaited_once()
    if unavailable:
        assert warnings == []
    else:
        [warning] = warnings
        assert warning["kind"] == "ha_tool"
        assert warning["count"] == 1
        assert "assistant/tools/read_temperature" in warning["summary"]
