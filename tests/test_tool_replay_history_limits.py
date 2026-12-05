"""Verify replay admission preserves ambiguity when local history is bounded."""

import hashlib
from types import SimpleNamespace

import pytest
import voluptuous as vol

from custom_components.extended_openai_conversation_responses import (
    tool_replay_guard as replay,
)
from homeassistant.components import conversation
from homeassistant.helpers import llm
from homeassistant.helpers.template import Template


def test_plain_ha_schema_proof_bounds_nesting_and_accepts_literal_values():
    assert replay._ha_schema_preserves_values(vol.Schema({"field": [None, "fixed"]}))
    nested = str
    for _ in range(34):
        nested = [nested]
    assert not replay._ha_schema_preserves_values(nested)


@pytest.mark.parametrize("where", ["properties", "items"])
def test_patterned_normalization_is_required_at_nested_schema_positions(where):
    pattern = {
        "type": "object",
        "patternProperties": {"^level$": {"type": "string"}},
        "additionalProperties": False,
    }
    schema = {where: {"child": pattern} if where == "properties" else pattern}
    assert replay._requires_patterned_key_classification(schema)
    assert not replay._requires_patterned_key_classification({"default": pattern})


def test_replay_template_identity_matches_source_text(hass):
    def signature(text):
        return replay.effect_signature("template", {"value": Template(text, hass)})

    assert signature("{{ name }}") == signature("{{ name }}")
    assert signature("{{ name }}") != signature("{{ other }}")


def test_successful_acknowledgements_bound_the_history_without_affecting_other_ledgers(
    monkeypatch,
):
    entity = SimpleNamespace()
    state = replay.replay_safety(entity)
    state.history_incomplete = True
    state.effects["different"] = {"unacknowledged effect"}
    monkeypatch.setattr(replay, "_MAX_AMBIGUOUS_CONVERSATIONS", 1)
    replay.clear_unacknowledged_calls(entity, "old")
    replay.clear_unacknowledged_calls(entity, "new")
    assert list(state.acknowledged_conversations) == [hashlib.sha256(b"new").digest()]
    assert state.effects == {"different": {"unacknowledged effect"}}


def test_unacknowledged_effect_overflow_keeps_conservative_replay_evidence():
    mutate = llm.ToolInput(id="mutate", tool_name="write", tool_args={"value": 1})
    read = llm.ToolInput(id="read", tool_name="lookup", tool_args={})
    assistant = conversation.AssistantContent(agent_id="a", tool_calls=[mutate, read])
    entity = SimpleNamespace(
        _dispatched_tool_inputs={id(mutate): mutate, id(read): read},
        _read_only_tool_inputs={id(read): read},
        _execution_tool_outcomes={id(mutate): "completed", id(read): "completed"},
        _execution_effect_receipts={
            id(mutate): [SimpleNamespace(outcome="completed", signature="new effect")],
            id(read): [
                SimpleNamespace(outcome="completed", signature="read-only evidence")
            ],
        },
    )
    state = replay.replay_safety(entity)
    state.effects["current"] = {f"effect-{index}" for index in range(4096)}
    log = SimpleNamespace(conversation_id="current", content=[assistant])
    replay.remember_unacknowledged_calls(entity, log, set())
    assert state.effects["current"] == {"*"}
    assert len(state.schemas["current"]) == 1
