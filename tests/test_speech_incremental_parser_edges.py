"""Verify streamed speech preserves readable text at ambiguous markup boundaries."""

import pytest

from custom_components.extended_openai_conversation_responses import speech

_FENCE = chr(96) * 3
_URL = "https://example.test/a" + "a" * 100


@pytest.mark.parametrize(
    ("text", "options", "expected"),
    [
        (
            f"{_FENCE}\ntext\n{_FENCE}" + " " * 128,
            {"max_buffer_chars": 32},
            f"text\n{_FENCE}",
        ),
        (
            "1. https://example.test/a\n2. ",
            {"max_buffer_chars": 32, "inline": True},
            "1.\n2.",
        ),
        (
            f"**[{_URL}](<{_URL}>)**",
            {"urls": False},
            "",
        ),
    ],
)
def test_character_deltas_keep_literal_or_incomplete_suffixes_safe(
    text, options, expected
):
    parser = speech.StreamingSpeechSanitizer(**options)
    rendered = "".join(parser.feed(char) for char in text) + parser.finish()
    assert speech._final_whitespace_cleanup(rendered) == expected
    assert parser.buffered_chars == 0
