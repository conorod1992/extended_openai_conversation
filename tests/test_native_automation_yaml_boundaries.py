"""Check native automation archive edits leave unrelated local YAML intact."""

import yaml

from custom_components.extended_openai_conversation_responses.functions import native


def test_remapping_colliding_yaml_anchor_preserves_unrelated_aliases():
    original = """- id: existing
  variables:
    values: &shared {a: 1}
"""
    appended = """- id: appended
  variables:
    values: &shared {a: 2}
    nested: &local {b: 3}
    combined: {<<: [*shared, *local]}
"""
    rewritten = native._disambiguate_yaml_anchors(appended, {"shared"})

    first, second = yaml.safe_load(original + rewritten)
    assert first["variables"]["values"] == {"a": 1}
    assert second["variables"]["combined"] == {"a": 2, "b": 3}
    assert "*local" in rewritten and "*shared" not in rewritten
