"""Only supported, corroborated content may survive a provider interruption."""

import asyncio
from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    assistant_response as speech,
)
from custom_components.extended_openai_conversation_responses.provider_chat_filter import (
    chat_choice_metadata,
    validate_chat_completion_filters,
)
from custom_components.extended_openai_conversation_responses.provider_errors import (
    ProviderStreamError,
)
from custom_components.extended_openai_conversation_responses.responses_stream_order import (
    ResponseCutoff,
    ResponseMessageText,
    ordered_output_events,
)
from homeassistant.components import conversation
from homeassistant.exceptions import HomeAssistantError
from tests.test_responses_cutoff_evidence import _message


@pytest.mark.parametrize("mapping", [True, False])
def test_chat_filter_rejects_late_block_for_raw_and_sdk_choices(mapping):
    results = {"content_filter_results": {"category": {"filtered": True}}}
    blocked = results if mapping else NS(model_extra=results)
    with pytest.raises(HomeAssistantError, match="blocked"):
        validate_chat_completion_filters(NS(), [NS(model_extra={}), blocked])


@pytest.mark.parametrize("extra", [[], ["private body"], "private body", True])
def test_malformed_chat_choice_extras_do_not_leak_or_bypass_filtering(extra):
    with pytest.raises(
        ProviderStreamError, match="invalid Chat choice metadata"
    ) as err:
        chat_choice_metadata(NS(model_extra=extra))
    assert "private" not in str(err.value)


@pytest.mark.parametrize(
    "snapshot,heard,expected",
    [
        ("It is off.", ["It is on."], "\n\nLimit."),
        ("It is off. Limit.", ["It is on."], "\n\nLimit."),
        ("It is off. Limit.", ["It is off. Extra."], "\n\nLimit."),
        ("It is off. Wait. Limit.", ["It ", "is off. "], "Wait. Limit."),
        ("It is off. Wait. Limit.", ["It is off."], " Wait. Limit."),
    ],
)
def test_disagreement_never_repeats_a_spoken_claim(snapshot, heard, expected):
    assert speech.remaining_cutoff_speech(snapshot, heard, "Limit.") == expected


def test_preamble_selection_excludes_tool_calls_and_other_speakers():
    draft = conversation.AssistantContent(agent_id="a", content="Let me check.")
    called = conversation.AssistantContent(
        agent_id="a", content="Calling.", tool_calls=[NS(id="call")]
    )
    final = conversation.AssistantContent(
        agent_id="a", content="It is off.", native={"phase": "final_answer"}
    )
    follow_up = conversation.AssistantContent(agent_id="a", content="Still off.")
    history = [
        conversation.UserContent(content="Is it on?"),
        draft,
        called,
        final,
        follow_up,
    ]
    assert speech.superseded_preambles(history, set()) == {id(draft)}
    assert draft.content == "Let me check."
    assert called.tool_calls[0].id == "call"


@pytest.mark.parametrize("outcome", ["answered", "cancelled", "failed"])
def test_staging_retains_structured_progress_without_premature_speech(outcome):
    heard = []
    log = NS(delta_listener=lambda _log, delta: heard.append(delta))
    listener = log.delta_listener
    action = {"role": "tool_result", "tool_call_id": "id", "tool_name": "read"}
    confirmed = speech.tag_provider_delta(
        {"content": "It is off."}, {"type": "message", "phase": "final_answer"}
    )
    try:
        with speech.provider_output_presentation(log, stage_unconfirmed=True) as commit:
            log.delta_listener(log, {"role": "assistant", "content": "Maybe on."})
            log.delta_listener(log, action)
            assert heard == [action]
            if outcome == "cancelled":
                raise asyncio.CancelledError
            if outcome == "failed":
                raise OSError("stream closed")
            log.delta_listener(log, confirmed)
            commit()
            commit()
    except asyncio.CancelledError, OSError:
        assert outcome != "answered"
    assert log.delta_listener is listener
    expected = [action]
    if outcome == "answered":
        expected.append({"role": "assistant", "content": "It is off."})
    assert heard == expected
    assert "role" not in confirmed  # The native replay delta is untouched.


@pytest.mark.parametrize("cancelled", [True, False])
def test_finished_stream_cannot_restore_an_obsolete_listener(cancelled):
    original, replacement = Mock(), Mock()
    log = NS(delta_listener=original)
    with pytest.raises(asyncio.CancelledError) if cancelled else nullcontext():
        with (
            speech.separate_assistant_messages(log, enabled=True),
            speech.provider_output_presentation(log, stage_unconfirmed=True),
        ):
            log.delta_listener(log, {"content": "Unconfirmed."})
            log.delta_listener = replacement
            if cancelled:
                raise asyncio.CancelledError
    assert log.delta_listener is replacement
    original.assert_not_called()
    replacement.assert_not_called()


@pytest.mark.parametrize(
    "phase,role,expected",
    [
        ("commentary", "assistant", ""),
        ("final_answer", "user", ""),
        ("final_answer", "assistant", "Complete."),
    ],
)
def test_non_answer_messages_never_contribute_a_cutoff_sentence(phase, role, expected):
    active = ResponseMessageText()
    active.start(_message(phase=phase, role=role))
    assert not active.observe(NS(type="response.content_part.added"))
    active.observe(NS(type="response.output_text.delta", delta="Complete."))
    assert active.cutoff_text() == expected


@pytest.mark.parametrize("indexed", [True, False])
@pytest.mark.parametrize("closed", [True, False])
@pytest.mark.parametrize("conflict", [True, False])
async def test_cutoff_cannot_replace_a_streamed_reasoning_slot_with_prose(
    indexed, closed, conflict
):
    """Both open and completed reasoning bind their own position, even without indexes."""
    reason = NS(type="reasoning", id="reason", summary=[])
    answer = _message(phase="final_answer")
    output = [answer] if conflict else [reason, answer]
    terminal = NS(
        type="response.incomplete",
        response=NS(
            status="incomplete",
            output=output,
            incomplete_details=NS(reason="max_output_tokens"),
        ),
    )

    async def frames():
        position = {"output_index": 0} if indexed else {}
        yield NS(type="response.output_item.added", item=reason, **position)
        if closed:
            yield NS(type="response.output_item.done", item=reason, **position)
        yield terminal

    cutoff = ResponseCutoff()
    events = [event async for event in ordered_output_events(frames(), cutoff=cutoff)]
    assert events[-1] is terminal
    assert cutoff.slots[0] == ("reasoning", "reason")
    assert cutoff.answer(
        terminal.response, ResponseMessageText(), prefer_confirmed=True
    ) == ("" if conflict else "Lights are on.")
