"""Provider-discovered API and tool conditions remain catalog driven."""

from copy import deepcopy

import pytest

from custom_components.extended_openai_conversation_responses import model_catalog
from custom_components.extended_openai_conversation_responses.model_capabilities import (
    APIPathError,
    ModelCapabilityError,
    capability_allowed,
    frontend_capabilities,
    get_model_capabilities,
    model_capability_snapshot,
    select_api_path,
    validate_api_path,
)
from custom_components.extended_openai_conversation_responses.request import (
    BasicProviderSettingError,
    build_provider_request_snapshot,
    build_web_search_tool,
    conversation_tools_required,
)
from homeassistant.exceptions import HomeAssistantError


@pytest.mark.parametrize(
    "model", ["gpt-5.6", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna"]
)
def test_gpt_56_api_effort_and_functions(model):
    assert validate_api_path(model, "responses", True, "max") == "responses"
    with pytest.raises(ModelCapabilityError, match="reasoning_effort"):
        validate_api_path(model, "chat_completions", False, "max")
    assert (
        validate_api_path(model, "chat_completions", False, "high")
        == "chat_completions"
    )
    with pytest.raises(ModelCapabilityError, match="function/tool calling"):
        validate_api_path(model, "chat_completions", True, "high")
    assert (
        validate_api_path(model, "chat_completions", True, "none") == "chat_completions"
    )
    assert validate_api_path(model, "responses", True, "high") == "responses"
    assert select_api_path(model, "auto", True, "high") == "responses"
    assert select_api_path(model, "auto", False, "max") == "responses"


@pytest.mark.parametrize("api", ["responses", "auto"])
@pytest.mark.parametrize("model", ["unlisted-model", "o1-mini"])
def test_unsupported_web_search_omits_unset_effort(api, model):
    options = {"chat_model": model, "api_mode": api, "web_search": True}
    entry = {"api_provider": "openai"}
    with pytest.raises(BasicProviderSettingError) as error:
        build_provider_request_snapshot(options, entry, tools_required=False)
    message = str(error.value)
    assert model in message and "Disable Web Search" in message
    assert "None" not in message and "effort" not in message


def test_web_search_tool_guard_omits_unset_effort():
    options = {"chat_model": "unlisted-model", "web_search": True}
    with pytest.raises(HomeAssistantError, match="Disable Web Search") as error:
        build_web_search_tool(options, "responses", {"api_provider": "openai"})
    assert "None" not in str(error.value)
    assert "effort" not in str(error.value)


@pytest.mark.parametrize("api", ["responses", "chat_completions"])
def test_unsupported_functions_omit_unset_effort(api):
    with pytest.raises(ModelCapabilityError, match="function/tool calling") as error:
        validate_api_path("unlisted-model", api, tools_required=True)
    assert "None" not in str(error.value)
    assert "effort" not in str(error.value)


def test_web_search_preserves_explicit_none_and_repair_classification():
    capabilities = deepcopy(get_model_capabilities("gpt-5.4"))
    capabilities["tools"]["web_search"]["responses"] = {"support": "never"}
    capabilities["responses_web_search"] = False
    with (
        model_capability_snapshot("gpt-5.4", capabilities),
        pytest.raises(APIPathError) as error,
    ):
        validate_api_path("gpt-5.4", "responses", effort="none", web_search=True)
    assert "reasoning effort 'none'" in str(error.value)


def test_mini_web_search_condition_and_auto():
    assert not capability_allowed(
        "gpt-5-mini", "web_search", "responses", effort="minimal"
    )
    for effort in ("low", "medium", "high"):
        assert capability_allowed(
            "gpt-5-mini", "web_search", "responses", effort=effort
        )
        assert (
            select_api_path("gpt-5-mini", "auto", effort=effort, web_search=True)
            == "responses"
        )
    with pytest.raises(ModelCapabilityError, match="Web Search") as error:
        validate_api_path("gpt-5-mini", "responses", effort="minimal", web_search=True)
    assert type(error.value) is ModelCapabilityError
    assert "reasoning effort 'minimal'" in str(error.value)


def test_conversation_tool_requirement_tracks_budget_finalizer_and_loader():
    assert not conversation_tools_required(
        {
            "max_function_calls_per_conversation": 0,
            "function_groups": [],
            "continue_conversation": "off",
        }
    )
    assert conversation_tools_required(
        {
            "max_function_calls_per_conversation": 1,
            "function_groups": [],
            "continue_conversation": "off",
        }
    )
    assert conversation_tools_required(
        {
            "max_function_calls_per_conversation": 0,
            "function_groups": [],
            "continue_conversation": "conditional",
        }
    )
    assert not conversation_tools_required(
        {
            "max_function_calls_per_conversation": 0,
            "function_groups": [
                {"enabled": True, "loading_mode": "on_demand"}
            ],
            "continue_conversation": "off",
        }
    )
    assert not conversation_tools_required(
        {
            "max_function_calls_per_conversation": 0,
            "function_groups": [
                {"enabled": False, "loading_mode": "on_demand"}
            ],
            "continue_conversation": "off",
        }
    )


def test_request_snapshot_rejects_invalid_choices_before_provider_call():
    base = {"chat_model": "gpt-5.6", "api_mode": "chat_completions", "max_tokens": 1000}
    with pytest.raises(HomeAssistantError, match="reasoning_effort"):
        build_provider_request_snapshot(
            {**base, "reasoning_effort": "max"}, {}, tools_required=False
        )
    plain = build_provider_request_snapshot(
        {**base, "reasoning_effort": "high"}, {}, tools_required=False
    )
    assert plain.api_kwargs["reasoning_effort"] == "high"
    with pytest.raises(HomeAssistantError, match="function/tool calling"):
        build_provider_request_snapshot(
            {**base, "reasoning_effort": "high"}, {}, tools_required=True
        )
    allowed = build_provider_request_snapshot(
        {**base, "reasoning_effort": "none"}, {}, tools_required=True
    )
    assert allowed.api_mode == "chat_completions"
    responses = build_provider_request_snapshot(
        {**base, "api_mode": "responses", "reasoning_effort": "max"},
        {},
        tools_required=True,
    )
    assert responses.api_kwargs["reasoning"] == {"effort": "max"}


def test_web_search_request_snapshot_condition():
    base = {"chat_model": "gpt-5-mini", "api_mode": "responses", "web_search": True}
    with pytest.raises(HomeAssistantError, match="Web Search"):
        build_provider_request_snapshot(
            {**base, "reasoning_effort": "minimal"}, {"api_provider": "openai"}
        )
    allowed = build_provider_request_snapshot(
        {**base, "reasoning_effort": "low"}, {"api_provider": "openai"}
    )
    assert allowed.provider_tools[0]["type"] == "web_search"


def test_ui_projection_uses_backend_evaluation():
    capabilities = frontend_capabilities("gpt-5.6")
    assert (
        "max" not in capabilities["reasoning"]["by_api"]["chat_completions"]["efforts"]
    )
    assert capabilities["evaluations"]["responses"]["max"]["function"]
    assert not capabilities["evaluations"]["chat_completions"]["high"]["function"]
    assert (
        frontend_capabilities("gpt-5-mini")["evaluations"]["responses"]["minimal"][
            "web_search"
        ]
        is False
    )
    nonreasoning = frontend_capabilities("gpt-4.1")
    assert nonreasoning["evaluations"]["responses"]["null"]["web_search"]
    assert nonreasoning["auto_paths"]["null:0:1"] == "responses"


async def test_v4_catalog_migrates_boolean_tools_and_uses_newer_bundled_data(hass):
    from custom_components.extended_openai_conversation_responses.model_catalog_manager import ModelCatalogManager
    from tests.test_model_catalog_transitions import MemoryStore

    old = deepcopy(model_catalog.BUNDLED_CATALOG)
    old["schema_version"] = 4
    old["catalog_version"] = 6
    for item in (old["defaults"], *old["models"]):
        item.pop("tools", None)
        if "reasoning" in item:
            item["reasoning"].pop("by_api", None)
    previous = next(item for item in old["models"] if item["id"] == "gpt-5.6")
    previous["function_calling"]["chat_completions"] = True
    migrated, changed = model_catalog.validate_or_migrate_catalog(old)
    assert changed and migrated["schema_version"] == 5
    model = next(item for item in migrated["models"] if item["id"] == "gpt-5.6")
    assert model["tools"]["function"]["chat_completions"]["support"] == "always"
    assert "max" in model["reasoning"]["by_api"]["chat_completions"]["efforts"]
    manager = ModelCatalogManager(hass)
    manager.store = MemoryStore({"catalog": old})
    await manager.async_load()
    assert manager.status()["source"] == "bundled"
    assert manager.last_error is None
    assert model_catalog.model_metadata("gpt-5.6")["function_calling"]["chat_completions"] == {
        "support": "conditional", "allowed_reasoning_efforts": ["none"],
    }


def test_catalog_rejects_unknown_condition_dimension():
    candidate = deepcopy(model_catalog.BUNDLED_CATALOG)
    model = next(item for item in candidate["models"] if item["id"] == "gpt-5-mini")
    model["tools"]["web_search"]["responses"]["requires"] = {"location": ["world"]}
    with pytest.raises(ValueError, match="Invalid tool condition"):
        model_catalog.validate_catalog(candidate)
