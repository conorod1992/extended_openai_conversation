"""Verify speech preserves readable text across ambiguous parser boundaries."""

import pytest

from custom_components.extended_openai_conversation_responses import speech

_URL = "https://example.invalid"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("**bold***mix***", "boldmix***"),
        (f"{_URL}—", "—"),
        (f'"{_URL}"—next', "—next"),
        (f"{_URL}—contact@example.invalid\n- Next.", "Next."),
        ("[x](" + " " * 65 + "unknown content)", "[x]( unknown content)"),
        (f"([x]({_URL}/{'segment' * 17})\n>", "x\n>"),
    ],
)
def test_single_character_provider_deltas_resolve_only_proven_markup(source, expected):
    parser = speech.StreamingSpeechSanitizer(max_buffer_chars=64)
    rendered = "".join(parser.feed(char) for char in source) + parser.finish()
    assert speech._final_whitespace_cleanup(rendered) == expected
    assert parser.buffered_chars == 0


@pytest.mark.parametrize(
    ("ending", "expected"),
    [
        ("Read [unfinished](", "Read [unfinished]("),
        ("Read [unfinished]( \t", "Read [unfinished]("),
        (f"Read [broken](\u00a0{_URL}) next.", "Read [broken]() next."),
        (
            f"Read [broken]({_URL}/unexpected<token) next.",
            "Read [broken]( <token) next.",
        ),
        ("Read ``ok`literal`` next.", "Read ok`literal next."),
    ],
)
def test_long_completed_reply_preserves_prose_at_final_link_and_code_boundaries(
    ending, expected
):
    prefix = "A longer reply includes context. " * 150
    assert len(prefix) > speech.DEFAULT_STREAMING_BUFFER_LIMIT
    parser = speech.StreamingSpeechSanitizer()
    rendered = speech._final_whitespace_cleanup(
        parser.process_complete(prefix + ending)
    )
    assert rendered == prefix + expected


@pytest.mark.parametrize(
    ("prefix", "next_delta", "expected"),
    [
        ("sensor.room__", "temperature", "sensor.room__temperature"),
        ("2**", "3", "2**3"),
        ("text~", "value", "text~value"),
        ("Opening *", "italic*", "Opening italic"),
    ],
)
def test_formatting_stage_holds_incomplete_tokens_until_the_next_delta(
    prefix, next_delta, expected
):
    parser = speech.StreamingSpeechSanitizer()
    first = parser._format(prefix, final=False)
    assert len(first) < len(prefix)
    assert first + parser._format(next_delta, final=True) == expected
    assert parser.buffered_chars == 0


def test_inline_scope_ignores_short_strike_runs_and_keeps_real_emphasis_open():
    scope = speech._InlineScope(markdown=True)
    scope.feed("~literal **visible ")
    assert scope.url_suffix(f"{_URL}**") == 2
    assert scope.url_suffix(f"{_URL}\\**") == 0
    scope.discard("*")
    assert scope.url_suffix(f"{_URL}**") == 2
    scope.discard("**")
    scope.discard("**")
    assert scope.url_suffix(f"{_URL}**") == 0


def test_held_prefix_recognizers_defer_when_a_line_might_continue():
    parser = speech.StreamingSpeechSanitizer()
    assert parser._setext_equals_line("   ", False, 0) == ("incomplete", 0)
    assert parser._setext_equals_line("   ", True, 0) == ("none", 0)
    assert parser._horizontal_rule_line("---\r", False) == ("incomplete", 0)
    assert parser._horizontal_rule_line("---\r\n", True) == ("strip", 3)
    assert not parser._held_prefix_has_numeric_payload("> > ")
