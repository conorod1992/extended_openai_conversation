"""Verify schema projection advertises only provably callable Skill loaders."""

import pytest

from custom_components.extended_openai_conversation_responses import (
    skill_availability as skills,
)


@pytest.mark.parametrize(
    "pattern",
    [
        r"^((a)\2)$",
        r"^(?:a+|bb)$",
        r"(?=(a)\1)a",
    ],
)
def test_loader_declines_pattern_when_search_work_cannot_be_proven(pattern):
    assert skills._patterned_loader_keys({"name", "file"}, {pattern: {}}) is None


def test_loader_declines_pattern_when_work_budget_expires_between_keys(monkeypatch):
    times = iter((0.0, 0.001, 0.002, 0.02))
    monkeypatch.setattr(skills, "thread_time", lambda: next(times))
    assert skills._patterned_loader_keys({"name", "file"}, {"^[a-z]+$": {}}) is None


@pytest.mark.parametrize(
    "parameters",
    [
        {"required": "name"},
        {"required": ["name", 3]},
        {"enum": {"name": "example", "file": "SKILL.md"}},
        {"additionalProperties": False, "patternProperties": "invalid"},
        {
            "additionalProperties": False,
            "patternProperties": {f"^{index}$": {} for index in range(65)}
            | {"[^0-9]": {}},
        },
    ],
)
def test_malformed_or_unbounded_loader_schema_does_not_authorize_a_skill(parameters):
    assert (
        skills._loader_allowed_names({"spec": {"parameters": parameters}}, ("example",))
        is None
    )
