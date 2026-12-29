"""Tests for optional Home Assistant local intent routing."""

from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import Any, cast

import pytest

from homeassistant.components import conversation
from homeassistant.helpers import intent as ha_intent, llm

from custom_components.extended_openai_conversation_responses import local_intents
from custom_components.extended_openai_conversation_responses.local_intents import (
    CONF_LOCAL_INTENT_DELAYED_COMMANDS_TO_AI,
    CONF_LOCAL_INTENT_EXCLUSIONS,
    CONF_LOCAL_INTENTS_ENABLED,
    async_try_handle_local_intent,
    conflicting_assist_pipelines,
    registered_intent_catalog,
    should_handle_locally,
)


def _recognize(intent_name: str, entities: dict[str, Any] | None = None):
    return cast(
        Any,
        SimpleNamespace(
            intent=SimpleNamespace(name=intent_name),
            entities=entities or {},
        ),
    )


def test_intent_filter_allows_unexcluded_intent() -> None:
    assert should_handle_locally(_recognize("HassTurnOff"), [], False)


def test_intent_filter_rejects_explicit_exclusion() -> None:
    assert not should_handle_locally(
        _recognize("HassBroadcast"), ["HassBroadcast"], False
    )


def test_delayed_command_can_be_sent_to_ai_without_redirecting_normal_timer() -> None:
    delayed = _recognize("HassStartTimer", {"conversation_command": object()})
    ordinary = _recognize("HassStartTimer", {"minutes": object()})

    assert not should_handle_locally(delayed, [], True)
    assert should_handle_locally(ordinary, [], True)


@pytest.mark.asyncio
async def test_disabled_local_handling_does_not_call_home_assistant(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = False

    async def fake_handle(*args, **kwargs):
        nonlocal called
        called = True
        return None

    monkeypatch.setattr(conversation, "async_handle_intents", fake_handle)
    result = await async_try_handle_local_intent(
        hass,
        cast(Any, SimpleNamespace()),
        cast(Any, SimpleNamespace()),
        {CONF_LOCAL_INTENTS_ENABLED: False},
        guest_active=False,
    )

    assert result is None
    assert not called


@pytest.mark.asyncio
async def test_guest_mode_keeps_existing_policy_path(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = False

    async def fake_handle(*args, **kwargs):
        nonlocal called
        called = True
        return None

    monkeypatch.setattr(conversation, "async_handle_intents", fake_handle)
    result = await async_try_handle_local_intent(
        hass,
        cast(Any, SimpleNamespace()),
        cast(Any, SimpleNamespace()),
        {CONF_LOCAL_INTENTS_ENABLED: True},
        guest_active=True,
    )

    assert result is None
    assert not called


@pytest.mark.asyncio
async def test_home_assistant_response_is_preserved_and_intent_is_reported(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    response = ha_intent.IntentResponse(language="en")
    response.async_set_speech("Done")

    async def fake_handle(hass, user_input, chat_log, *, intent_filter=None):
        assert intent_filter is not None
        assert not intent_filter(_recognize("HassTurnOn"))
        return response

    monkeypatch.setattr(conversation, "async_handle_intents", fake_handle)
    result = await async_try_handle_local_intent(
        hass,
        cast(Any, SimpleNamespace()),
        cast(Any, SimpleNamespace()),
        {CONF_LOCAL_INTENTS_ENABLED: True},
        guest_active=False,
    )

    assert result is not None
    assert result.intent_name == "HassTurnOn"
    assert result.response is response


@pytest.mark.asyncio
@pytest.mark.parametrize("executed", ["GardenRoutine", "EveningRoutine", None])
async def test_multiple_candidates_use_only_current_ha_execution(hass, monkeypatch, executed):
    response = ha_intent.IntentResponse(language="en")

    def record(name):
        return conversation.AssistantContent(
            agent_id="test", content=None,
            tool_calls=[llm.ToolInput(tool_name=name, tool_args={}, external=True)],
        )

    log = SimpleNamespace(content=[record("EveningRoutine")])

    async def handle(hass, user_input, chat_log, *, intent_filter):
        assert not intent_filter(_recognize("GardenRoutine"))
        assert not intent_filter(_recognize("EveningRoutine"))
        if executed:
            chat_log.content.append(record(executed))
        return response

    monkeypatch.setattr(conversation, "async_handle_intents", handle)
    result = await async_try_handle_local_intent(
        hass, SimpleNamespace(), log, {CONF_LOCAL_INTENTS_ENABLED: True}, guest_active=False
    )
    assert result.response is response
    assert result.intent_name == (executed or "unknown")


@pytest.mark.asyncio
async def test_excluded_match_falls_through(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_handle(hass, user_input, chat_log, *, intent_filter=None):
        assert intent_filter is not None
        assert intent_filter(_recognize("HassBroadcast"))
        return None

    monkeypatch.setattr(conversation, "async_handle_intents", fake_handle)
    result = await async_try_handle_local_intent(
        hass,
        cast(Any, SimpleNamespace()),
        cast(Any, SimpleNamespace()),
        {
            CONF_LOCAL_INTENTS_ENABLED: True,
            CONF_LOCAL_INTENT_EXCLUSIONS: ["HassBroadcast"],
        },
        guest_active=False,
    )

    assert result is None


@pytest.mark.asyncio
async def test_unresolved_targeted_broadcast_blocks_greedy_whole_home_intent(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_handle(hass, user_input, chat_log, *, intent_filter=None):
        assert intent_filter is not None
        assert intent_filter(_recognize("HassBroadcast"))
        assert not intent_filter(_recognize("HassTurnOn"))
        return None

    monkeypatch.setattr(conversation, "async_handle_intents", fake_handle)

    result = await async_try_handle_local_intent(
        hass,
        cast(
            Any, SimpleNamespace(text="Broadcast to Granny's room that dinner is ready")
        ),
        cast(Any, SimpleNamespace()),
        {CONF_LOCAL_INTENTS_ENABLED: True},
        guest_active=False,
    )

    assert result is None


@pytest.mark.asyncio
async def test_generic_broadcast_is_blocked_without_a_broadcast_manager(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_handle(hass, user_input, chat_log, *, intent_filter=None):
        assert intent_filter is not None
        assert intent_filter(_recognize("HassBroadcast"))
        return None

    monkeypatch.setattr(conversation, "async_handle_intents", fake_handle)

    result = await async_try_handle_local_intent(
        hass,
        cast(Any, SimpleNamespace(text="Broadcast to kitchen that dinner is ready")),
        cast(Any, SimpleNamespace()),
        {CONF_LOCAL_INTENTS_ENABLED: True},
        guest_active=False,
    )

    assert result is None


def test_registered_intent_catalog_is_live_and_keeps_saved_missing_choices(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    handlers = [
        SimpleNamespace(intent_type="HassTurnOn"),
        SimpleNamespace(intent_type="HassNewFutureIntent"),
    ]
    monkeypatch.setattr(ha_intent, "async_get", lambda hass: handlers)

    catalog = registered_intent_catalog(hass, ["HassOldRemovedIntent"])
    by_name = {item["intent"]: item for item in catalog}

    assert by_name["HassTurnOn"]["available"] is True
    assert by_name["HassNewFutureIntent"]["available"] is True
    assert by_name["HassOldRemovedIntent"]["available"] is False
    assert by_name["HassNewFutureIntent"]["label"] == "New Future Intent"


def test_pipeline_conflicts_are_limited_to_this_agent(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        local_intents,
        "_conversation_entity_id",
        lambda hass, entry_id, subentry_id: "conversation.extended_openai",
    )
    monkeypatch.setattr(
        local_intents,
        "_get_assist_pipelines",
        lambda hass: [
            SimpleNamespace(
                id="one",
                name="Kitchen Assist",
                conversation_engine="conversation.extended_openai",
                prefer_local_intents=True,
            ),
            SimpleNamespace(
                id="two",
                name="Bedroom Assist",
                conversation_engine="conversation.extended_openai",
                prefer_local_intents=False,
            ),
            SimpleNamespace(
                id="three",
                name="Other agent",
                conversation_engine="conversation.home_assistant",
                prefer_local_intents=True,
            ),
        ],
    )

    assert conflicting_assist_pipelines(hass, "entry", "agent") == [
        {"id": "one", "name": "Kitchen Assist"}
    ]


@pytest.mark.asyncio
async def test_delayed_command_setting_is_applied_to_home_assistant_filter(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_handle(hass, user_input, chat_log, *, intent_filter=None):
        assert intent_filter is not None
        assert intent_filter(
            _recognize("HassStartTimer", {"conversation_command": object()})
        )
        assert not intent_filter(_recognize("HassStartTimer", {"minutes": object()}))
        return None

    monkeypatch.setattr(conversation, "async_handle_intents", fake_handle)
    assert (
        await async_try_handle_local_intent(
            hass,
            cast(Any, SimpleNamespace()),
            cast(Any, SimpleNamespace()),
            {
                CONF_LOCAL_INTENTS_ENABLED: True,
                CONF_LOCAL_INTENT_DELAYED_COMMANDS_TO_AI: True,
            },
            guest_active=False,
        )
        is None
    )


@pytest.mark.asyncio
async def test_missing_home_assistant_intent_handler_falls_through(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(conversation, "async_handle_intents", None)

    assert (
        await async_try_handle_local_intent(
            hass,
            cast(Any, SimpleNamespace(text="turn on the kitchen")),
            cast(Any, SimpleNamespace()),
            {CONF_LOCAL_INTENTS_ENABLED: True},
            guest_active=False,
        )
        is None
    )


@pytest.mark.asyncio
async def test_response_without_filter_match_reports_unknown_intent(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    response = ha_intent.IntentResponse(language="en")

    async def fake_handle(hass, user_input, chat_log, *, intent_filter=None):
        return response

    monkeypatch.setattr(conversation, "async_handle_intents", fake_handle)

    result = await async_try_handle_local_intent(
        hass,
        cast(Any, SimpleNamespace(text="hello")),
        cast(Any, SimpleNamespace()),
        {CONF_LOCAL_INTENTS_ENABLED: True},
        guest_active=False,
    )

    assert result is not None
    assert result.response is response
    assert result.intent_name == "unknown"


def test_registered_intent_catalog_ignores_invalid_names(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    handlers = [
        SimpleNamespace(intent_type="HassTurnOn"),
        SimpleNamespace(intent_type=""),
        SimpleNamespace(intent_type=None),
        SimpleNamespace(intent_type=123),
    ]
    monkeypatch.setattr(ha_intent, "async_get", lambda hass: handlers)

    catalog = registered_intent_catalog(hass, ["", "   ", 123, "HassMissing"])

    assert [item["intent"] for item in catalog] == ["HassMissing", "HassTurnOn"]
    assert [item["available"] for item in catalog] == [False, True]


def test_conversation_entity_resolution_handles_registry_compatibility(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = object()
    monkeypatch.setattr(local_intents.er, "async_get", lambda _hass: registry)

    def unsupported(_registry, _entry_id):
        raise AttributeError

    monkeypatch.setattr(local_intents.er, "async_entries_for_config_entry", unsupported)
    assert local_intents._conversation_entity_id(hass, "entry", "agent") is None


def test_conversation_entity_resolution_selects_exact_agent(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = object()
    monkeypatch.setattr(local_intents.er, "async_get", lambda _hass: registry)
    monkeypatch.setattr(
        local_intents.er,
        "async_entries_for_config_entry",
        lambda _registry, _entry_id: [
            SimpleNamespace(
                config_subentry_id="other",
                domain="conversation",
                entity_id="conversation.other",
            ),
            SimpleNamespace(
                config_subentry_id="agent",
                domain="sensor",
                entity_id="sensor.agent",
            ),
            SimpleNamespace(
                config_subentry_id="agent",
                domain="conversation",
                entity_id="conversation.agent",
            ),
        ],
    )

    assert (
        local_intents._conversation_entity_id(hass, "entry", "agent")
        == "conversation.agent"
    )


def test_get_assist_pipelines_returns_snapshot_list(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    pipeline = SimpleNamespace(id="one")
    fake_assist_pipeline = SimpleNamespace(
        async_get_pipelines=lambda _hass: (item for item in [pipeline])
    )
    components = sys.modules["homeassistant.components"]
    monkeypatch.setitem(
        sys.modules, "homeassistant.components.assist_pipeline", fake_assist_pipeline
    )
    monkeypatch.setattr(
        components, "assist_pipeline", fake_assist_pipeline, raising=False
    )

    assert local_intents._get_assist_pipelines(hass) == [pipeline]


@pytest.mark.parametrize("has_pipeline", [False, True])
def test_pipeline_conflicts_stop_when_agent_entity_is_missing(
    hass, monkeypatch: pytest.MonkeyPatch, has_pipeline: bool
) -> None:
    monkeypatch.setattr(
        local_intents,
        "_get_assist_pipelines",
        lambda _hass: [object()] if has_pipeline else [],
    )
    monkeypatch.setattr(
        local_intents,
        "_conversation_entity_id",
        lambda hass, entry_id, subentry_id: None,
    )

    assert conflicting_assist_pipelines(hass, "entry", "agent") == []
    result = local_intents.inspect_assist_pipeline_conflicts(hass, "entry", "agent")
    assert result.complete is (not has_pipeline)


@pytest.mark.parametrize("error", [ImportError, KeyError, RuntimeError])
def test_pipeline_conflicts_tolerate_unavailable_pipeline_state(
    hass, monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    monkeypatch.setattr(
        local_intents,
        "_conversation_entity_id",
        lambda hass, entry_id, subentry_id: "conversation.agent",
    )

    def fail(_hass):
        raise error("unavailable")

    monkeypatch.setattr(local_intents, "_get_assist_pipelines", fail)

    assert conflicting_assist_pipelines(hass, "entry", "agent") == []


@pytest.mark.parametrize("lookup_raises", [False, True])
def test_unresolved_legacy_pipeline_preserves_known_conflicts(
    hass, monkeypatch: pytest.MonkeyPatch, lookup_raises: bool
) -> None:
    monkeypatch.setattr(
        local_intents, "_conversation_entity_id", lambda *_args: "conversation.agent"
    )
    monkeypatch.setattr(
        local_intents,
        "_get_assist_pipelines",
        lambda _hass: [
            SimpleNamespace(
                id="legacy",
                name="Legacy",
                conversation_engine="entry",
                prefer_local_intents=True,
            ),
            SimpleNamespace(
                id="known",
                name="Known",
                conversation_engine="conversation.agent",
                prefer_local_intents=True,
            ),
        ],
    )

    def lookup(*_args):
        if lookup_raises:
            raise RuntimeError("Legacy registration unavailable")
        return SimpleNamespace(entity_id=None)

    monkeypatch.setattr(conversation, "async_get_agent", lookup)
    result = local_intents.inspect_assist_pipeline_conflicts(hass, "entry", "agent")
    assert result.complete is False
    assert result.conflicts == [{"id": "known", "name": "Known"}]


def test_conversation_entity_resolution_returns_none_when_no_agent_matches(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = object()
    monkeypatch.setattr(local_intents.er, "async_get", lambda _hass: registry)
    monkeypatch.setattr(
        local_intents.er,
        "async_entries_for_config_entry",
        lambda _registry, _entry_id: [
            SimpleNamespace(
                config_subentry_id="other",
                domain="conversation",
                entity_id="conversation.other",
            ),
            SimpleNamespace(
                config_subentry_id="agent",
                domain="sensor",
                entity_id="sensor.agent",
            ),
        ],
    )

    assert local_intents._conversation_entity_id(hass, "entry", "agent") is None


def test_local_handling_snapshot_tolerates_lightweight_hass_standin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken_catalog(_hass, _configured):
        raise TypeError("not a real HomeAssistant registry key")

    monkeypatch.setattr(local_intents, "registered_intent_catalog", broken_catalog)

    snapshot = local_intents.local_handling_snapshot(
        SimpleNamespace(),
        "entry",
        "agent",
        ["HassTurnOn", "", "HassFutureIntent"],
    )

    assert snapshot["pipeline_conflicts"] == []
    assert [item["intent"] for item in snapshot["intents"]] == [
        "HassFutureIntent",
        "HassTurnOn",
    ]
    assert all(item["available"] is False for item in snapshot["intents"])
    assert isinstance(snapshot["supported"], bool)


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("completed", [False, True])
async def test_local_failure_repairs_only_unanswered_calls_and_preserves_cancellation(
    hass, monkeypatch, cancel, completed
):
    import asyncio
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import llm
    from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
        make_tool_result_content,
        tool_result_data,
    )

    content = [conversation.UserContent(content="current")]
    log = SimpleNamespace(
        content=content, async_add_assistant_content_without_tools=content.append
    )
    call = llm.ToolInput(
        id="native-local-call", tool_name="HassTurnOn", tool_args={}, external=True
    )
    result = make_tool_result_content(
        agent_id="homeassistant",
        tool_call_id=call.id,
        tool_name=call.tool_name,
        tool_result={"success": True},
    )
    error = (
        asyncio.CancelledError("PRIVATE_CANCEL")
        if cancel
        else HomeAssistantError("PRIVATE_ERROR")
    )

    async def fail(*_args, **_kwargs):
        content.append(
            conversation.AssistantContent(agent_id="homeassistant", tool_calls=[call])
        )
        if completed:
            content.append(result)
        raise error

    monkeypatch.setattr(conversation, "async_handle_intents", fail)
    with pytest.raises(type(error)):
        await async_try_handle_local_intent(
            hass,
            SimpleNamespace(text="turn on", context=None),
            log,
            {CONF_LOCAL_INTENTS_ENABLED: True},
            guest_active=False,
        )
    results = [item for item in content if getattr(item, "role", None) == "tool_result"]
    assert len(results) == 1
    if completed:
        assert results[0] is result
    else:
        assert "PRIVATE_" not in str(tool_result_data(results[0]))


@pytest.mark.parametrize("exclusions", [[], ["HassBroadcast"]])
def test_broadcast_is_never_eligible_for_generic_delegation(exclusions):
    assert not should_handle_locally(_recognize("HassBroadcast"), exclusions, False)
    assert should_handle_locally(_recognize("HassTurnOn"), exclusions, False)


def test_catalog_hides_broadcast_unless_retaining_saved_opt_out(hass, monkeypatch):
    monkeypatch.setattr(
        ha_intent,
        "async_get",
        lambda _: [
            SimpleNamespace(intent_type="HassBroadcast"),
            SimpleNamespace(intent_type="HassTurnOn"),
        ],
    )
    assert [row["intent"] for row in registered_intent_catalog(hass)] == ["HassTurnOn"]
    saved = registered_intent_catalog(hass, ["HassBroadcast"])
    assert (
        next(row for row in saved if row["intent"] == "HassBroadcast")["available"]
        is False
    )


@pytest.mark.parametrize(("enabled", "guest_active"), [(False, False), (True, True)])
async def test_recognition_only_filter_cannot_accept_an_ordinary_local_action(
    hass, monkeypatch, enabled, guest_active
):
    """Looking for a delayed command must leave all local execution disabled."""
    seen = []

    async def recognize(_hass, _user_input, _chat_log, *, intent_filter):
        assert intent_filter(_recognize("HassTurnOn"))
        assert intent_filter(_recognize("HassStartTimer", {"seconds": 10}))
        assert seen == []
        assert intent_filter(
            _recognize("HassStartTimer", {"conversation_command": "turn on"})
        )

    monkeypatch.setattr(conversation, "async_handle_intents", recognize)
    result = await async_try_handle_local_intent(
        hass,
        SimpleNamespace(),
        SimpleNamespace(content=[]),
        {CONF_LOCAL_INTENTS_ENABLED: enabled},
        guest_active=guest_active,
        on_delayed_action=lambda: seen.append("delayed"),
    )
    assert result is None
    assert seen == ["delayed"]
