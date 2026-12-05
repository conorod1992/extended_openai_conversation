"""Verify attachment-only input and provider answer cardinality."""

from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses import (
    assistant_response,
    non_streaming,
)
from custom_components.extended_openai_conversation_responses.provider_content import (
    answer_text,
)
from custom_components.extended_openai_conversation_responses.provider_errors import (
    ProviderStreamError,
)
from homeassistant.components import conversation
from tests.test_entity_attachments import (
    _add_attachments,
    _attachment,
    _FakeUserContent,
)


@pytest.mark.parametrize(
    ("api_mode", "attachment_type"),
    [("responses", "input_image"), ("chat_completions", "image_url")],
)
async def test_attachment_only_turn_creates_user_message_after_system_prompt(
    monkeypatch, tmp_path, api_mode, attachment_type
):
    image = tmp_path / "photo.png"
    image.write_bytes(b"fixture image")
    system = {"role": "system", "content": "Inspect the attached photo."}
    messages = [system]
    await _add_attachments(
        monkeypatch,
        [_FakeUserContent(attachments=[_attachment(image)])],
        messages,
        api_mode,
    )

    assert messages[0] == system
    assert messages[1]["role"] == "user"
    assert [part["type"] for part in messages[1]["content"]] == [attachment_type]
    if api_mode == "responses":
        assert messages[1]["type"] == "message"


async def test_non_streaming_chat_with_multiple_choices_cannot_publish_a_reply():
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(message=SimpleNamespace(content="First")),
            SimpleNamespace(message=SimpleNamespace(content="Second")),
        ]
    )
    with pytest.raises(
        ProviderStreamError, match="exactly one Chat Completions choice"
    ):
        async for _ in non_streaming.completed_chat_chunks(response):
            pytest.fail("Ambiguous reply was published")


def test_completed_answer_uses_typed_text_and_legacy_string_parts_in_order():
    assert (
        answer_text(
            [
                "First ",
                {"type": "reasoning", "text": "hidden"},
                [{"type": "output_text", "text": "second"}],
            ]
        )
        == "First second"
    )


def test_replayed_nonassistant_message_cannot_be_a_final_answer():
    native = {"type": "message", "role": "user", "content": "original question"}
    assert assistant_response.classify_provider_output(native) == "replay_only"
    history = [
        conversation.AssistantContent(agent_id="agent", content="actual answer"),
        conversation.AssistantContent(agent_id="agent", native=native),
        conversation.AssistantContent(agent_id="agent"),
    ]
    assert assistant_response.final_assistant_answer(history) == "actual answer"
    assert not assistant_response.responses_leave_tool_results_unanswered(history[:0])
