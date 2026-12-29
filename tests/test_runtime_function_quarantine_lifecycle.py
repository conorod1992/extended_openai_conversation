"""Request-lifecycle regression coverage for runtime Function Tool quarantine."""

from unittest.mock import Mock

import yaml

from custom_components.extended_openai_conversation_responses import (
    function_tool_quarantine as quarantine,
)


def _phone_tool(*, min_length):
    return {
        "spec": {
            "name": "invalid_phone_tool",
            "description": "Phone selector.",
            "parameters": {
                "type": "object",
                "properties": {
                    "phone": {
                        "type": "string",
                        "enum": ["home", "mobile"],
                        "minLength": min_length,
                    }
                },
            },
        },
        "function": {"type": "native", "name": "execute_service"},
    }


def test_malformed_group_members_remain_blocked_and_independent_tools_are_available():
    from custom_components.extended_openai_conversation_responses.function_groups import (
        assemble_function_tools,
    )

    tools = [{"spec": {"name": name}} for name in ("protected", "unguarded", "healthy")]
    group = {
        "id": "working",
        "name": "Working",
        "description": "Valid group",
        "loading_mode": "always",
        "functions": ["healthy"],
    }
    damaged = {
        **group,
        "id": "damaged",
        "name": "Damaged",
        "loading_mode": "broken",
        "functions": ["protected"],
    }
    groups = quarantine._runtime_validate_function_groups([group, damaged], tools)
    assembly = assemble_function_tools(tools, groups, set())
    assert [tool["spec"]["name"] for tool in assembly.tools] == ["unguarded", "healthy"]
    assert damaged["functions"] == ["protected"] and damaged["loading_mode"] == "broken"


def test_runtime_quarantine_belongs_to_the_matching_configuration(monkeypatch) -> None:
    broken = _phone_tool(min_length="legacy")
    healthy = _phone_tool(min_length=1)
    healthy["spec"]["name"] = "healthy"
    logger = Mock()
    monkeypatch.setattr(quarantine, "_LOGGER", logger)
    first = {"functions": yaml.safe_dump([broken, healthy], sort_keys=False)}
    first_tools = quarantine._runtime_configured_function_tools(first)
    assert [tool["spec"]["name"] for tool in first_tools] == ["healthy"]
    logger.warning.assert_called_once()
    log_args = logger.warning.call_args.args
    assert "Extended OpenAI > Capabilities > Function Tools" in log_args[0]
    assert log_args[1] == "invalid_phone_tool"

    second = {"functions": yaml.safe_dump([healthy], sort_keys=False)}
    second_tools = quarantine._runtime_configured_function_tools(second)
    groups = [
        {
            "id": "phone_tools",
            "name": "Phone tools",
            "description": "Phone-related tools.",
            "loading_mode": "always",
            "functions": ["healthy", "invalid_phone_tool"],
        }
    ]

    result = quarantine._runtime_validate_function_groups(groups, first_tools, options=first)
    assert result[0]["functions"] == ["healthy"]
    assert result[0]["enabled"] is True
    result = quarantine._runtime_validate_function_groups(groups, second_tools, options=second)
    assert result[0]["functions"] == ["healthy"]
    assert result[0]["enabled"] is False
    assert groups[0]["functions"] == ["healthy", "invalid_phone_tool"]


def test_runtime_quarantine_all_strips_string_group_members_and_warns(
    monkeypatch,
) -> None:
    from custom_components.extended_openai_conversation_responses import agent_config

    def strict_tools(data):
        raw = yaml.safe_load(data["functions"])
        if raw:
            raise ValueError("collection-level failure")
        return []

    captured = {}

    def validate(groups, function_tools):
        captured["groups"] = groups
        if "tool-a" in groups[0]["functions"]:
            raise ValueError("missing references")
        captured["function_tools"] = function_tools
        return groups

    logger = Mock()
    monkeypatch.setattr(agent_config, "configured_function_tools_from_data", strict_tools)
    monkeypatch.setattr(agent_config, "validate_function_groups", validate)
    monkeypatch.setattr(
        quarantine,
        "_isolated_function_tools",
        lambda _data: ([], [], "collection-level failure"),
    )
    monkeypatch.setattr(quarantine, "_LOGGER", logger)

    options = {"functions": yaml.safe_dump([{"broken": True}])}
    assert quarantine._runtime_configured_function_tools(options) == []
    groups = [
        {
            "id": "all",
            "functions": ["tool-a", 123, "tool-b"],
        },
        {"id": "malformed"},
        "not-a-group",
    ]
    result = quarantine._runtime_validate_function_groups(groups, [], options=options)
    assert result[0]["functions"] == [123]
    assert captured["groups"][0]["functions"] == [123]
    logger.warning.assert_called_once()
    assert "All configured Function Tools are invalid" in logger.warning.call_args.args[0]


def test_runtime_quarantine_named_tools_only_removes_matching_group_members(
    monkeypatch,
) -> None:
    from custom_components.extended_openai_conversation_responses import agent_config

    captured = {}

    def validate(groups, function_tools):
        captured["groups"] = groups
        if "broken" in groups[0]["functions"]:
            raise ValueError("missing reference")
        return groups

    monkeypatch.setattr(agent_config, "validate_function_groups", validate)
    broken = _phone_tool(min_length="legacy")
    broken["spec"]["name"] = "broken"
    result = quarantine._runtime_validate_function_groups(
        [{"id": "group", "functions": ["keep", "broken", 123]}],
        [{"spec": {"name": "keep"}}],
        options={"functions": [broken]},
    )

    assert result[0]["functions"] == ["keep", 123]
    assert captured["groups"][0]["functions"] == ["keep", 123]


def test_runtime_quarantine_re_raises_when_isolation_finds_no_issue(
    monkeypatch,
) -> None:
    from custom_components.extended_openai_conversation_responses import agent_config

    def fail(_data):
        raise ValueError("strict failure")

    monkeypatch.setattr(agent_config, "configured_function_tools_from_data", fail)
    monkeypatch.setattr(
        quarantine,
        "_isolated_function_tools",
        lambda _data: ([], [], None),
    )

    import pytest

    with pytest.raises(ValueError, match="strict failure"):
        quarantine._runtime_configured_function_tools({"functions": "[]"})


def test_runtime_group_validation_without_quarantine_uses_strict_value(
    monkeypatch,
) -> None:
    from custom_components.extended_openai_conversation_responses import agent_config

    marker = object()
    validate = Mock(return_value=marker)
    monkeypatch.setattr(agent_config, "validate_function_groups", validate)
    isolate = Mock(side_effect=AssertionError("healthy groups need no Tool isolation"))
    monkeypatch.setattr(quarantine, "_isolated_function_tools", isolate)
    groups = [{"id": "clean", "functions": ["tool"]}]
    tools = [{"spec": {"name": "tool"}}]
    assert quarantine._runtime_validate_function_groups(groups, tools, options={}) is marker

    validate.assert_called_once_with(groups, tools)
    isolate.assert_not_called()


def test_group_quarantine_blocks_tools_when_membership_cannot_be_determined():
    from custom_components.extended_openai_conversation_responses.function_groups import (
        assemble_function_tools,
    )

    tools = [{"spec": {"name": name}} for name in ("protected", "independent")]
    group = {
        "id": "valid",
        "name": "Valid",
        "description": "Valid group",
        "loading_mode": "always",
        "functions": ["protected"],
    }
    for damaged in ({"groups": [group]}, [group, {"functions": "independent"}]):
        groups = quarantine._runtime_validate_function_groups(damaged, tools)
        assert assemble_function_tools(tools, groups, set()).tools == []
    assert group["functions"] == ["protected"]


def test_group_quarantine_preserves_only_unambiguous_independent_tools():
    from custom_components.extended_openai_conversation_responses.function_groups import (
        assemble_function_tools,
    )

    tools = [
        {"spec": {"name": name}}
        for name in ("protected", "other", "independent")
    ]
    group = {
        "id": "valid",
        "name": "Valid",
        "description": "Valid group",
        "loading_mode": "always",
        "functions": ["protected"],
    }
    # Each group is valid alone; their duplicate ID makes the collection invalid.
    conflicting = {**group, "name": "Other", "functions": ["other"]}
    groups = quarantine._runtime_validate_function_groups(
        [group, conflicting], tools
    )
    assembly = assemble_function_tools(tools, groups, set())
    assert [tool["spec"]["name"] for tool in assembly.tools] == ["independent"]

    # A group with only an unknown reference cannot claim an existing tool.
    unknown = {
        **group,
        "id": "unknown",
        "name": "Unknown",
        "functions": ["missing"],
    }
    groups = quarantine._runtime_validate_function_groups([group, unknown], tools)
    assembly = assemble_function_tools(tools, groups, set())
    assert {tool["spec"]["name"] for tool in assembly.tools} == {
        "protected",
        "other",
        "independent",
    }
    assert conflicting["functions"] == ["other"]


def test_unnamed_damage_cannot_release_a_restricted_tool_from_its_invalid_group():
    """Unidentifiable damage cannot justify dropping a real group restriction."""
    from custom_components.extended_openai_conversation_responses.function_groups import (
        assemble_function_tools,
    )

    protected = _phone_tool(min_length=1)
    protected["spec"]["name"] = "protected"
    independent = _phone_tool(min_length=1)
    independent["spec"]["name"] = "independent"
    source = {"functions": yaml.safe_dump([protected, {"spec": {}}, independent])}
    tools = quarantine._runtime_configured_function_tools(source)
    raw_groups = [
        {
            "id": "restricted",
            "name": "Restricted",
            "description": "Incomplete saved group",
            "loading_mode": "always",
            "functions": ["protected", "missing_name"],
        }
    ]
    groups = quarantine._runtime_validate_function_groups(
        raw_groups, tools, options=source
    )
    active = assemble_function_tools(tools, groups, set()).tools
    assert [tool["spec"]["name"] for tool in active] == ["independent"]
    assert raw_groups[0]["functions"] == ["protected", "missing_name"]
