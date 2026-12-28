"""Schema pointer and concurrent Function repair regressions."""

from copy import deepcopy
import json
from types import SimpleNamespace

from jsonschema import Draft202012Validator
import pytest
from referencing import Registry, Resource
import yaml

from custom_components.extended_openai_conversation_responses import (
    management_function_repair as repair,
    management_ui,
)
from custom_components.extended_openai_conversation_responses.ai_task import (
    _optional_null_plan,
    parse_ai_task_structured_response,
)
from custom_components.extended_openai_conversation_responses.entity import (
    _adjust_schema,
)
from homeassistant.exceptions import HomeAssistantError
from tests.test_ai_task_optional_compositions import _caller_structure
from tests.test_management_function_repair import (
    _entry_and_subentry,
    _FakeConfigEntries,
    _mixed_legacy_tool_data,
)


@pytest.mark.parametrize(
    "reference", ["#/properties/sample/anyOf/0", "#/properties/sample/anyOf/%30"]
)
def test_ai_task_local_reference_can_traverse_composition_arrays(reference):
    schema = {
        "type": "object",
        "properties": {
            "sample": {"anyOf": [{"type": "string"}, {"type": "integer"}]},
            "copy": {"$ref": reference},
        },
        "required": ["sample", "copy"],
        "additionalProperties": False,
    }
    data = {"sample": "hello", "copy": "world"}
    Draft202012Validator(schema).validate(data)
    assert (
        parse_ai_task_structured_response(
            json.dumps(data), _caller_structure(schema), original_schema=schema
        )
        == data
    )


@pytest.mark.parametrize("resource_id", ["https://example.com/payload", "payload"])
@pytest.mark.parametrize("placeholder", [False, True])
@pytest.mark.parametrize("reference_first", [False, True])
def test_ai_task_references_use_nested_resource_scope(
    resource_id, placeholder, reference_first
):
    payload = {
        "$id": resource_id,
        "type": "object",
        "properties": {
            "text": {"type": "string"},
            "copy": {"$ref": "#/properties/text"},
            "optional": {"$ref": "#/$defs/text"},
            "nullable": {"$ref": "#/$defs/nullable"},
        },
        "$defs": {"text": {"type": "string"}, "nullable": {"type": ["string", "null"]}},
        "required": ["text", "copy", "nullable"],
        "additionalProperties": False,
    }
    schema = {
        "$id": "https://example.com/root",
        "type": "object",
        "properties": {"payload": payload},
        "required": ["payload"],
        "additionalProperties": False,
    }
    data = {"payload": {"text": "hello", "copy": "world", "nullable": None}}
    if placeholder:
        data["payload"]["optional"] = None
    if reference_first:
        schema["properties"] = {
            "duplicate": {"$ref": "#/properties/payload"},
            **schema["properties"],
        }
        schema["required"].append("duplicate")
        data["duplicate"] = deepcopy(data["payload"])
    original = deepcopy(schema)
    provider = deepcopy(schema)
    _adjust_schema(provider, root=True)
    # The strict provider schema requires the optional field as a null placeholder.
    provider_data = deepcopy(data)
    provider_data["payload"].setdefault("optional", None)
    if reference_first:
        provider_data["duplicate"].setdefault("optional", None)
    Draft202012Validator(provider).validate(provider_data)
    result = parse_ai_task_structured_response(
        json.dumps(data), _caller_structure(schema), original_schema=schema
    )
    expected = {"payload": {"text": "hello", "copy": "world", "nullable": None}}
    if reference_first:
        expected["duplicate"] = deepcopy(expected["payload"])
    assert result == expected
    assert schema == original
    assert ("optional" in data["payload"]) == placeholder


def test_ai_task_cleanup_preserves_validator_reference_registry():
    schema = {"type": "object", "properties": {"optional": {"$ref": "urn:review:text"}}}
    resource = Resource.from_contents(
        {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "string"}
    )
    validator = Draft202012Validator(
        schema, registry=Registry().with_resource("urn:review:text", resource)
    )
    assert (
        _optional_null_plan(schema, validator=validator).apply({"optional": None})[0]
        == {}
    )


@pytest.mark.parametrize("concurrent_save", [False, True])
@pytest.mark.usefixtures("hass")
async def test_failed_repair_rename_preserves_newer_configuration(
    monkeypatch, concurrent_save
):
    data, mixed, _ = _mixed_legacy_tool_data()
    data["prompt"] = "original"
    entry, subentry = _entry_and_subentry(data)
    hass = SimpleNamespace(data={}, config_entries=_FakeConfigEntries())
    monkeypatch.setattr(management_ui, "entry_and_agent", lambda *_: (entry, subentry))
    original = deepcopy(data)

    class Rules:
        async def async_backup_data(self):
            return {"rules": []}

        def revision(self):
            return "rules-revision"

        async def async_rename_function_reference(self, *_args, **_kwargs):
            if concurrent_save:
                subentry.data = {**subentry.data, "prompt": "newer successful save"}
            raise HomeAssistantError("rules write failed")

    async def references(*_):
        return Rules(), {}

    monkeypatch.setattr(management_ui, "_function_reference_state", references)
    tool = deepcopy(mixed[1])
    tool["spec"]["parameters"].pop("description")
    tool["spec"]["name"] = "repaired_tool"
    with pytest.raises(
        HomeAssistantError,
        match="newer configuration was preserved"
        if concurrent_save
        else "rules write failed",
    ):
        await repair.async_function_repair(
            hass,
            "admin",
            True,
            {
                "action": "save_one",
                "entry_id": entry.entry_id,
                "subentry_id": subentry.subentry_id,
                "revision": repair.repair_revision(subentry),
                "index": 1,
                "tool": tool,
            },
        )
    if concurrent_save:
        assert subentry.data["prompt"] == "newer successful save"
        assert (
            yaml.safe_load(subentry.data["functions"])[1]["spec"]["name"]
            == "repaired_tool"
        )
    else:
        assert subentry.data == original


async def test_repair_rechecks_revision_after_loading_references(monkeypatch):
    data, mixed, _ = _mixed_legacy_tool_data()
    entry, subentry = _entry_and_subentry(data)
    hass = SimpleNamespace(data={}, config_entries=_FakeConfigEntries())
    monkeypatch.setattr(management_ui, "entry_and_agent", lambda *_: (entry, subentry))

    async def references(*_):
        subentry.data = {**subentry.data, "prompt": "newer successful save"}
        return SimpleNamespace(revision=lambda: "rules-revision"), {}

    monkeypatch.setattr(management_ui, "_function_reference_state", references)
    tool = deepcopy(mixed[1])
    tool["spec"]["parameters"].pop("description")
    tool["spec"]["name"] = "repaired_tool"
    with pytest.raises(HomeAssistantError, match="changed"):
        await repair.async_function_repair(
            hass,
            "admin",
            True,
            {
                "action": "save_one",
                "entry_id": entry.entry_id,
                "subentry_id": subentry.subentry_id,
                "revision": repair.repair_revision(subentry),
                "index": 1,
                "tool": tool,
            },
        )
    assert subentry.data["prompt"] == "newer successful save"
    assert subentry.data["functions"] == data["functions"]
    assert hass.config_entries.updates == 0
