"""Provider-round capacity regressions for on-demand Function Groups."""

from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses import (
    conversation,
    entity,
    management_request_preview as preview,
)
from custom_components.extended_openai_conversation_responses.agent_config import (
    agent_config_defaults,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONTINUE_CONVERSATION_CONDITIONAL,
    FUNCTION_GROUP_LOADER_TOOL_NAME,
)
from custom_components.extended_openai_conversation_responses.conversation_lifecycle import (
    begin_conversation_lifecycle,
    end_conversation_lifecycle,
)
from custom_components.extended_openai_conversation_responses.function_groups import (
    FunctionGroupRuntime,
    FunctionToolAdmission,
    assemble_function_tools,
    load_function_groups,
)
from custom_components.extended_openai_conversation_responses.function_tool_policy import (
    CONTINUE_CONVERSATION_TOOL_NAME,
)
from custom_components.extended_openai_conversation_responses.guest_mode import (
    GuestCapabilityPolicy,
)
from custom_components.extended_openai_conversation_responses.ha_llm_tools import (
    LiveTool,
    ToolSnapshot,
    current_snapshot,
    reference_key,
    tool_snapshot_scope,
)
from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
    tool_result_data,
)
from custom_components.extended_openai_conversation_responses.local_intents import (
    CONF_LOCAL_INTENT_DELAYED_COMMANDS_TO_AI,
)
from custom_components.extended_openai_conversation_responses.request import (
    ProviderRequestSnapshot,
)
from custom_components.extended_openai_conversation_responses.scheduled_action_tools import (
    scheduled_action_tools,
)
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from tests.test_function_groups import _group, _tool
from tests.test_tool_exchange_protocol import _chat_log, _entity, _function_call_stream


def _delay_tool(name):
    tool = _tool(name)
    tool["spec"]["parameters"]["properties"]["delay"] = {
        "type": "object",
        "properties": {"seconds": {"type": "number"}},
    }
    return tool


@pytest.mark.parametrize("offset", [-3, -1, 0, 1])
@pytest.mark.parametrize("owner", [False, True])
@pytest.mark.parametrize("recognized_delayed", [False, True])
async def test_live_group_load_and_preview_fit_the_actual_provider_round(
    hass, monkeypatch, offset, owner, recognized_delayed
):
    """Reserve Web Search/finalizer and admit schemas exactly as the runtime will."""
    cap = 8
    provider = ProviderRequestSnapshot(
        api_mode="responses",
        api_kwargs={"model": "test"},
        provider_tools=({"type": "web_search"},),
        tool_limit=cap,
    )
    monkeypatch.setattr(
        entity, "build_provider_request_snapshot", lambda *_a, **_k: provider
    )
    monkeypatch.setattr(
        preview, "build_provider_request_snapshot", lambda *_a, **_k: provider
    )
    monkeypatch.setattr(preview, "get_exposed_entities", lambda _: [])

    # Web Search and the finalizer are reserved on every round. For ordinary
    # requests, the group has one extra immediate member and the lifecycle tool
    # is present. The same offsets represent the actual boundary in each turn.
    delayed_count = cap - 2 + offset - 2 * int(not recognized_delayed)
    wanted = [_delay_tool(f"delay_{i}") for i in range(delayed_count)]
    wanted.append(_tool("immediate_member"))
    groups = [
        _group("wanted", [item["spec"]["name"] for item in wanted]),
        _group("later", ["next_delay"]),
        _group("immediate_only", ["other_immediate"]),
    ]
    options = agent_config_defaults()
    options.update(
        {
            "functions": [*wanted, _delay_tool("next_delay"), _tool("other_immediate")],
            "function_groups": groups,
            "continue_conversation": CONTINUE_CONVERSATION_CONDITIONAL,
            "archive_enabled": False,
            "memory_mode": "off",
            "temporary_memory": "off",
            "guest_mode_enabled": False,
            "current_datetime_enabled": False,
            "exposed_entities_enabled": False,
            "prompt": "Be helpful",
        }
    )
    wire = _entity(
        hass,
        [
            _function_call_stream(
                [("load", FUNCTION_GROUP_LOADER_TOOL_NAME, {"groups": ["wanted"]})]
            ),
            _function_call_stream(
                [
                    (
                        "final",
                        CONTINUE_CONVERSATION_TOOL_NAME,
                        {"response": "Done", "continue_conversation": False},
                    )
                ]
            ),
        ],
    )
    subentry = SimpleNamespace(subentry_id="agent-1", title="Agent", data=options)
    agent = conversation.ExtendedOpenAIAgentEntity(wire.entry, subentry)
    agent.hass = hass
    agent.entity_id = "conversation.test"
    agent._usage = None
    monkeypatch.setattr(
        agent, "_effective_guest_policy", GuestCapabilityPolicy.unrestricted
    )
    session = FunctionGroupRuntime().begin("conversation", 30)
    log = _chat_log(hass)
    snapshot = ToolSnapshot(require_positive_delay=recognized_delayed)
    turn = conversation._ACTIVE_TURN.set(
        replace(conversation._ACTIVE_TURN.get(), function_group_session=session)
    )
    caller = conversation._ACTIVE_LLM_CONTEXT.set(
        SimpleNamespace(context=Context(user_id="caller")) if owner else None
    )
    lifecycle = begin_conversation_lifecycle()
    try:
        with tool_snapshot_scope(snapshot):
            await agent._async_handle_chat_log(
                log,
                [],
                [],
                conditional_continue=True,
                function_tools_factory=agent._get_function_tools,
                function_group_loader=agent._load_function_groups,
                function_group_catalogue=agent._preview_function_group_catalogue,
            )
    finally:
        end_conversation_lifecycle(lifecycle)
        conversation._ACTIVE_LLM_CONTEXT.reset(caller)
        conversation._ACTIVE_TURN.reset(turn)

    first, second = [
        recorded.kwargs["tools"]
        for recorded in wire._client.responses.create.await_args_list
    ]
    assert len(first) <= cap and len(second) <= cap
    first_loader = next(
        tool for tool in first if tool.get("name") == FUNCTION_GROUP_LOADER_TOOL_NAME
    )
    expected_groups = (["wanted"] if offset <= 0 else []) + ["later"]
    if not recognized_delayed:
        expected_groups.append("immediate_only")
    assert first_loader["parameters"]["properties"]["groups"]["items"]["enum"] == expected_groups
    assert ("Wanted" in first_loader["description"]) is (offset <= 0)
    response = next(
        content
        for content in log.content
        if getattr(content, "tool_call_id", None) == "load"
    )
    payload = json.loads(tool_result_data(response)["result"])
    admitted = offset <= 0
    assert payload["status"] == ("success" if admitted else "error")
    assert session.loaded_group_ids == ({"wanted"} if admitted else set())
    names = {tool.get("name", tool["type"]) for tool in second}
    assert {"web_search", CONTINUE_CONVERSATION_TOOL_NAME} <= names
    assert ("delay_0" in names) is admitted
    assert ("immediate_member" in names) is (admitted and not recognized_delayed)
    assert ("list_scheduled_actions" in names) is (
        owner and (offset == -3 or not admitted)
    )
    assert ("cancel_scheduled_action" in names) is (
        owner and not recognized_delayed and (offset == -3 or not admitted)
    )
    if admitted:
        assert payload["loadable_groups"] == (
            []
            if offset == 0
            else ["later"]
            if recognized_delayed
            else ["immediate_only", "later"]
        )
    else:
        assert first == second

    # Preview represents a request with no user text and hence no recognition.
    if not recognized_delayed:
        result = await preview.async_preview_effective_request(
            hass, wire.entry, subentry, options, "caller" if owner else ""
        )
        preview_tools = [
            tool
            for section in result["sections"]
            if section["key"]
            in {
                "function_tools",
                "function_group_loader",
                "integration_tools",
                "provider_tools",
            }
            for tool in json.loads(section["content"])
        ]
        assert {tool.get("name", tool["type"]) for tool in preview_tools} == {
            tool.get("name", tool["type"]) for tool in first
        }
        assert next(
            tool for tool in preview_tools if tool.get("name") == FUNCTION_GROUP_LOADER_TOOL_NAME
        ) == first_loader


def test_remaining_groups_must_fit_and_offered_loader_uses_its_reserved_slot():
    configured = [_tool(name) for name in ("first", "small", "big_one", "big_two")]
    groups = [
        _group("first", ["first"]),
        _group("small", ["small"]),
        _group("big", ["big_one", "big_two"]),
    ]
    session = FunctionGroupRuntime().begin("conversation", 30)
    admission = FunctionToolAdmission(max_tools=3, extra_tool_count=1)
    result = load_function_groups(
        session, ["first"], groups, configured, admission=admission
    )
    assert result["loadable_groups"] == ["small"]
    rejected = load_function_groups(
        session, ["big"], groups, configured, admission=admission
    )
    assert rejected["status"] == "error"
    assert "3-tool limit" in rejected["error"]
    assert session.loaded_group_ids == {"first"}

    scheduled = scheduled_action_tools()
    tools = assemble_function_tools(configured, groups, session.loaded_group_ids).tools
    admission = FunctionToolAdmission(max_tools=4, extra_tool_count=1)
    assert admission.admit([*tools, *scheduled]) == tools
    without_loader = replace(admission, loader_available=False)
    assert without_loader.admit([*tools, *scheduled]) == [configured[0], *scheduled]


def test_strict_delayed_turn_keeps_previously_loaded_immediate_group_for_later():
    immediate = _tool("immediate")
    configured = [immediate, _delay_tool("delayed")]
    groups = [_group("immediate", ["immediate"]), _group("delayed", ["delayed"])]
    session = FunctionGroupRuntime().begin("conversation", 30)
    session.loaded_group_ids.add("immediate")
    predicate = ToolSnapshot.delayed_action_tool_available
    admission = FunctionToolAdmission(request_tool_available=predicate)
    result = load_function_groups(
        session, ["delayed"], groups, configured, admission=admission
    )
    assert result["loadable_groups"] == []
    assert session.loaded_group_ids == {"delayed", "immediate"}
    strict = assemble_function_tools(
        configured, groups, session.loaded_group_ids, request_tool_available=predicate
    )
    ordinary = assemble_function_tools(configured, groups, session.loaded_group_ids)
    assert strict.tools == [configured[1]]
    assert ordinary.tools == configured


async def test_delayed_turn_preserves_loaded_ha_groups_for_next_turn(hass, monkeypatch):
    """Resolve existing group membership without offering HA tools on this turn."""
    ha_groups = ["ha_only", "mixed", "unavailable", "disabled", "removed", "unloaded"]
    ha_tools = {
        name: {
            "spec": {"name": name},
            "function": {
                "type": "ha_llm",
                "source_type": "platform",
                "source_id": "test",
                "api_id": "assist",
                "tool_name": name,
            },
        }
        for name in ha_groups
    }
    groups = [
        _group(name, [name, "disabled_native"] if name == "mixed" else [name])
        for name in ha_groups
    ]
    options = agent_config_defaults()
    options.update(
        functions=[
            *ha_tools.values(),
            {**_tool("disabled_native"), "enabled": False},
            _delay_tool("delayed"),
        ],
        function_groups=groups,
    )
    options[CONF_LOCAL_INTENT_DELAYED_COMMANDS_TO_AI] = True
    subentry = SimpleNamespace(subentry_id="agent-1", title="Agent", data=options)
    agent = conversation.ExtendedOpenAIAgentEntity(_entity(hass, []).entry, subentry)
    agent.hass = hass
    monkeypatch.setattr(
        agent, "_effective_guest_policy", GuestCapabilityPolicy.unrestricted
    )
    discovery_calls = []
    unavailable = set()

    async def discover(_hass, _context, references):
        discovery_calls.append({reference["tool_name"] for reference in references})
        return ToolSnapshot(
            tools={
                reference_key(reference): LiveTool(
                    reference,
                    SimpleNamespace(),
                    SimpleNamespace(),
                    "HA",
                    "",
                    _tool(reference["tool_name"])["spec"],
                )
                for reference in references
                if reference["tool_name"] not in unavailable
            }
        )

    async def handle(_input, _log, _options):
        names = {tool["spec"]["name"] for tool in agent._get_function_tools()}
        recognized = current_snapshot().require_positive_delay
        if not session.loaded_group_ids and not recognized:
            result = agent._load_function_groups(
                ha_groups[:-1], FunctionToolAdmission()
            )
            assert result["status"] == "success"
        if recognized:
            with pytest.raises(HomeAssistantError, match="requires a positive"):
                await entity.ExtendedOpenAIBaseLLMEntity._execute_function_tool(
                    agent,
                    ha_tools["ha_only"],
                    llm.ToolInput(tool_name="ha_only", id="ha", tool_args={}),
                    None,
                    [],
                )
        return names

    monkeypatch.setattr(conversation, "async_discover", discover)
    monkeypatch.setattr(agent, "_async_handle_message", handle)
    session = FunctionGroupRuntime().begin("conversation-id", 30)
    token = conversation._ACTIVE_TURN.set(
        replace(conversation._ACTIVE_TURN.get(), function_group_session=session)
    )
    user_input = SimpleNamespace(as_llm_context=lambda _platform: None)
    log = _chat_log(hass)
    try:
        first_delayed = await agent._async_handle_message_with_ha_tools(
            user_input, log, recognized_delayed=True
        )
        assert "delayed" in first_delayed
        assert not discovery_calls
        first = await agent._async_handle_message_with_ha_tools(user_input, log)
        assert FUNCTION_GROUP_LOADER_TOOL_NAME in first
        assert session.loaded_group_ids == set(ha_groups[:-1])
        unavailable.add("unavailable")
        subentry.data = {
            **options,
            "functions": [
                tool
                for tool in options["functions"]
                if tool["spec"]["name"] != "removed"
            ],
            "function_groups": [
                {**group, "enabled": False} if group["id"] == "disabled" else group
                for group in groups
                if group["id"] != "removed"
            ],
        }
        strict = await agent._async_handle_message_with_ha_tools(
            user_input, log, recognized_delayed=True
        )
        assert "delayed" in strict
        assert not strict.intersection([*ha_groups, FUNCTION_GROUP_LOADER_TOOL_NAME])
        assert discovery_calls[1] == {"ha_only", "mixed", "unavailable"}
        assert session.loaded_group_ids == {"ha_only", "mixed"}
        ordinary = await agent._async_handle_message_with_ha_tools(user_input, log)
        assert ordinary.intersection(ha_groups) == {"ha_only", "mixed"}
        assert FUNCTION_GROUP_LOADER_TOOL_NAME in ordinary
        assert session.loaded_group_ids == {"ha_only", "mixed"}
    finally:
        conversation._ACTIVE_TURN.reset(token)
def test_empty_capacity_catalogue_releases_slot_to_scheduled_action_tools():
    configured = [_tool(name) for name in ("first", "second", "third")]
    groups = [_group("large", [tool["spec"]["name"] for tool in configured])]
    session = FunctionGroupRuntime().begin("conversation", 30)
    admission = FunctionToolAdmission(max_tools=2)
    scheduled = scheduled_action_tools()
    tools = assemble_function_tools(configured, groups, session.loaded_group_ids).tools

    def catalogue(policy):
        return load_function_groups(
            session,
            None,
            groups,
            configured,
            admission=policy,
            integration_tools=scheduled,
            catalogue_only=True,
        )["catalogue"]

    assert any(
        tool["spec"]["name"] == FUNCTION_GROUP_LOADER_TOOL_NAME
        for tool in admission.admit([*tools, *scheduled])
    )
    assert (
        admission.admit_with_group_catalogue([*tools, *scheduled], catalogue)
        == scheduled
    )
    assert not session.loaded_group_ids
