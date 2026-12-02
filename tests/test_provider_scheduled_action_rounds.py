"""Round-trip timed tools through provider streams and the durable scheduler."""

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.extended_openai_conversation_responses.const import DOMAIN
from custom_components.extended_openai_conversation_responses.delayed_tools import (
    DATA_DELAYED_TOOL_MANAGER,
    DelayedToolManager,
)
from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
    tool_result_data,
)
from custom_components.extended_openai_conversation_responses.tool_replay_guard import (
    remember_unacknowledged_calls,
)
from homeassistant.components import conversation
from homeassistant.exceptions import HomeAssistantError
from tests import (
    test_provider_tool_protocol as chat,
    test_tool_exchange_protocol as responses,
)

NAME = "announce_later"
NOW = datetime(2026, 12, 2, 22, tzinfo=UTC)
ZONE = "Europe/Dublin"


def _tools():
    return [
        {
            "action_timing": True,
            "spec": {
                "name": NAME,
                "description": "Queue an announcement",
                "parameters": {
                    "type": "object",
                    "properties": {"message": {"type": "string"}},
                    "required": ["message"],
                    "additionalProperties": False,
                },
            },
            "function": {"type": "script", "sequence": [{"stop": "Done"}]},
        },
        responses._tool("independent"),
    ]


@pytest.fixture
async def scheduler(hass, freezer):
    freezer.move_to(NOW)
    hass.config.time_zone = ZONE
    hass.config_entries.async_get_entry.return_value = None
    manager = DelayedToolManager(hass)
    await manager.async_setup()
    hass.data.setdefault(DOMAIN, {})[DATA_DELAYED_TOOL_MANAGER] = manager
    try:
        yield manager
    finally:
        await manager._async_stop(None)


@pytest.mark.parametrize("api", ["chat", "responses"])
@pytest.mark.parametrize("mode", ["delay", "at"])
async def test_timing_contract_reaches_provider_and_persists_authored_arguments(
    hass, scheduler, api, mode
):
    timing = (
        {"mode": "delay", "delay_seconds": 60}
        if mode == "delay"
        else {"mode": "at", "local_time": "2026-12-02T22:01:00"}
    )
    arguments = {"message": "Dinner is ready", "timing": timing}
    if api == "responses":
        harness = responses
        first = responses._function_call_stream([("schedule", NAME, arguments)])
    else:
        harness = chat
        first = chat._tool_call_stream("schedule", NAME, arguments)
    entity = harness._entity(hass, [first, harness._final_stream("Scheduled.")])
    if api == "chat":
        entity.entry.entry_id = "entry-1"
        entity.subentry.subentry_id = "agent-1"
    log = harness._chat_log(hass)

    await entity._async_handle_chat_log(log, _tools(), [])

    create = (
        entity._client.responses.create
        if api == "responses"
        else entity._client.chat.completions.create
    )
    assert create.await_count == 2
    sent = create.await_args_list[0].kwargs
    definitions = [
        tool if api == "responses" else tool["function"] for tool in sent["tools"]
    ]
    timed = next(item for item in definitions if item["name"] == NAME)
    other = next(item for item in definitions if item["name"] == "independent")
    assert "timing" in timed["parameters"]["required"]
    assert "timing" not in other["parameters"]["properties"]
    assert f"2026-12-02T22:00:00+00:00 ({ZONE})" in str(sent)
    [record] = scheduler._records.values()
    assert record.due_at == (NOW + timedelta(minutes=1)).isoformat()
    assert record.arguments == {"message": "Dinner is ready"}
    assert (await scheduler._store.async_load())["calls"] == [record.as_dict()]
    [result] = responses._retained_results(log)
    assert record.call_id in str(tool_result_data(result))
    assert log.content[-1].content == "Scheduled."


@pytest.mark.parametrize("mode", ["delay", "at"])
async def test_unacknowledged_timed_action_cannot_be_requeued_with_new_provider_id(
    hass, scheduler, mode
):
    timing = (
        {"mode": "delay", "delay_seconds": 60}
        if mode == "delay"
        else {"mode": "at", "local_time": "2026-12-02T22:01:00"}
    )
    arguments = {"message": "Dinner is ready", "timing": timing}
    retry = {
        **arguments,
        "timing": {
            **timing,
            "local_time" if mode == "delay" else "delay_seconds": None,
        },
    }
    entity = responses._entity(
        hass,
        [
            responses._function_call_stream([("initial", NAME, arguments)]),
            responses._failed_stream(),
            responses._function_call_stream([("retry", NAME, retry)]),
        ],
    )
    log = responses._chat_log(hass)
    existing = {id(content) for content in log.content}
    with pytest.raises(responses.ProviderStreamError):
        await entity._async_handle_chat_log(log, _tools(), [])

    remember_unacknowledged_calls(entity, log, existing)
    [scheduled] = scheduler._records.values()
    log.async_add_user_content(conversation.UserContent(content="What happened?"))
    with pytest.raises(HomeAssistantError, match="prior result was not acknowledged"):
        await entity._async_handle_chat_log(log, _tools(), [])

    assert list(scheduler._records.values()) == [scheduled]
    assert (await scheduler._store.async_load())["calls"] == [scheduled.as_dict()]
    assert [r.tool_call_id for r in responses._retained_results(log)] == [
        "initial",
        "retry",
    ]


async def test_live_config_replacement_during_provider_call_prevents_scheduling(
    hass, scheduler
):
    entity = responses._entity(hass, [])
    log = responses._chat_log(hass)

    async def edited_while_waiting(**_kwargs):
        entity.subentry.data = dict(entity.subentry.data)
        return responses._function_call_stream(
            [
                (
                    "schedule",
                    NAME,
                    {
                        "message": "Dinner is ready",
                        "timing": {"mode": "delay", "delay_seconds": 60},
                    },
                )
            ]
        )

    entity._client.responses.create.side_effect = edited_while_waiting
    with pytest.raises(
        HomeAssistantError, match="configuration changed during the provider request"
    ):
        await entity._async_handle_chat_log(log, _tools(), [])

    assert not scheduler._records
    assert await scheduler._store.async_load() is None
    [result] = responses._retained_results(log)
    assert result.tool_call_id == "schedule"
    assert tool_result_data(result)["result"]["status"] == "error"


async def test_non_answer_chat_delta_stays_out_of_the_completed_reply(hass, caplog):
    stream = chat._FakeStream(
        [
            chat._chat_chunk(
                content=[{"type": "reasoning", "text": "provider-only details"}]
            ),
            chat._chat_chunk(content="Final answer.", finish_reason="stop"),
        ]
    )
    entity, log = chat._entity(hass, [stream]), chat._chat_log(hass)
    deltas = []
    log.delta_listener = lambda _log, delta: deltas.append(delta)

    await entity._async_handle_chat_log(log, [], [])

    assert log.content[-1].content == "Final answer."
    assert "provider-only details" not in str(deltas) + caplog.text
    assert "Ignoring non-string content" in caplog.text


async def test_exact_schedule_rejects_timestamp_with_unrepresentable_expiry(
    hass,
    scheduler,
):
    entity = responses._entity(hass, [])
    tool, _ = _tools()
    from custom_components.extended_openai_conversation_responses.action_timing import (
        ActionTimingError,
        model_timing_spec,
        parse_action_timing,
    )

    timing = parse_action_timing(
        {"timing": {"mode": "at", "local_time": "9999-12-31T23:59:59"}},
        model_timing_spec(tool["spec"]),
        ZONE,
    )
    with pytest.raises(
        ActionTimingError, match="outside the supported scheduling range"
    ):
        await scheduler.async_schedule(
            entity,
            NAME,
            {"message": "Hello"},
            None,
            function_tool=tool,
            action_timing=timing,
        )
    assert not scheduler._records
    assert await scheduler._store.async_load() is None


async def test_rejected_timed_action_write_does_not_confirm_a_job(
    hass,
    scheduler,
    monkeypatch,
):
    from custom_components.extended_openai_conversation_responses.mutation_outcomes import (
        mutation_failure,
    )

    tool, _ = _tools()
    from custom_components.extended_openai_conversation_responses.action_timing import (
        model_timing_spec,
        parse_action_timing,
    )

    entity = responses._entity(hass, [])
    timing = parse_action_timing(
        {"timing": {"mode": "at", "local_time": "2026-12-02T22:01:00"}},
        model_timing_spec(tool["spec"]),
        ZONE,
    )

    async def disk_full(_document):
        raise OSError("no space left on device")

    monkeypatch.setattr(scheduler._store, "async_save", disk_full)
    with pytest.raises(
        HomeAssistantError, match="Scheduled Action could not be saved"
    ) as failure:
        await scheduler.async_schedule(
            entity,
            NAME,
            {"message": "Hello"},
            None,
            function_tool=tool,
            action_timing=timing,
        )
    assert mutation_failure(failure.value).outcome == "rejected"
    assert not scheduler._records
    assert await scheduler._store.async_load() is None
