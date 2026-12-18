"""Only corroborated answer text can survive a provider token cutoff."""

from types import SimpleNamespace as NS

import pytest

from custom_components.extended_openai_conversation_responses.responses_stream_order import (
    ResponseCutoff,
    ResponseMessageText,
)


def _message(identifier="msg", text="Lights are on.", **changes):
    fields = dict(
        type="message",
        id=identifier,
        role="assistant",
        status="completed",
        content=[NS(type="output_text", text=text, annotations=[])],
    )
    return NS(**(fields | changes))


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ([_message(), _message()], ""),
        ([_message(), _message("other")], ""),
        ([_message("other")], ""),
        ([_message(status="in_progress")], ""),
        ([_message(status="incomplete")], ""),
        ([_message(phase="commentary")], ""),
        ([_message(role="user")], ""),
        (
            [
                _message(),
                NS(
                    type="function_call",
                    id="fn",
                    call_id="call",
                    name="lights",
                    arguments="{}",
                ),
            ],
            "",
        ),
        ([NS(type="reasoning", id="rs", summary=[]), _message()], ""),
        ([_message()], "Lights are on."),
    ],
)
def test_cutoff_requires_consistent_stream_and_terminal_identity(output, expected):
    cutoff = ResponseCutoff()
    cutoff.finish(ResponseMessageText(), NS(item=_message(), output_index=0))
    assert (
        cutoff.answer(NS(output=output), ResponseMessageText(), prefer_confirmed=False)
        == expected
    )


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (_message(), "Lights are on."),
        (_message(content=[NS(type="refusal", refusal="Declined.")]), ""),
        (_message(status="incomplete", text="Lights are on. Next"), "Lights are on."),
    ],
)
def test_terminal_only_cutoff_after_reasoning(message, expected):
    response = NS(output=[NS(type="reasoning", id="rs", summary=[]), message])
    assert (
        ResponseCutoff().answer(response, ResponseMessageText(), prefer_confirmed=False)
        == expected
    )


def test_unindexed_final_answer_supersedes_unconfirmed_preamble():
    cutoff = ResponseCutoff()
    cutoff.finish(ResponseMessageText(), NS(item=_message("first", "Checking.")))
    active = ResponseMessageText()
    active.start(_message("second", phase="final_answer"))
    response = NS(
        output=[
            _message("first", "Checking."),
            _message("second", phase="final_answer"),
        ]
    )
    assert cutoff.answer(response, active, prefer_confirmed=True) == "Lights are on."


def test_unknown_content_cannot_be_spoken_as_answer_text():
    snapshot = _message(content=[NS(type="future_part", text="private")])
    assert (
        ResponseCutoff().answer(
            NS(output=[snapshot]), ResponseMessageText(), prefer_confirmed=False
        )
        == ""
    )
