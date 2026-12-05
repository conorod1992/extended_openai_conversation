"""Verify speech cleanup at ambiguous Markdown, URL, and provider boundaries."""

from unittest.mock import Mock

import pytest

from custom_components.extended_openai_conversation_responses import speech

_LONG_URL = "https://example.invalid/" + "section/" * 16


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("Read [unfinished](", "Read [unfinished]("),
        ("Read [broken](  ", "Read [broken]("),
        ("Read [broken](\n\nhttps://example.invalid) now.", "Read [broken]() now."),
        ("Read [\\`example](https://example.invalid) now.", "Read `example now."),
        ("A `literal\r\n\r\nparagraph after.", "A `literal\r\nparagraph after."),
        ("Before\r\n---\r\nAfter.", "Before\r\nAfter."),
        (
            "Before\n" + "-" * 85 + " a separator\nAfter.",
            "Before\n" + "-" * 85 + " a separator\nAfter.",
        ),
        ("Before\n   ===\nAfter.", "Before\nAfter."),
        ("Before \\*literal\\* and \\_value\\_.", "Before *literal* and _value_."),
        (
            "Use function()**2 and sensor.room__temperature.",
            "Use function()**2 and sensor.room__temperature.",
        ),
        (
            "Move from [here](<https://example.invalid/>) to the hall.",
            "Move from here to the hall.",
        ),
        (
            f'Before [Guide]({_LONG_URL} "unfinished title',
            'Before Guide "unfinished title',
        ),
        ("1. First https://example.invalid\n2. Next.", "1. First\n2. Next."),
        ("First https://example.invalid\n# Next.", "First\nNext."),
        ("First https://example.invalid\n> Next.", "First\nNext."),
        ("First https://example.invalid\n- Next.", "First\nNext."),
        ("First https://example.invalid\n1", "First 1"),
    ],
)
def test_speech_handles_bounded_ambiguity_across_provider_chunks(source, expected):
    results = []
    for chunks in (
        [source],
        list(source),
        [source[i : i + 17] for i in range(0, len(source), 17)],
    ):
        sanitizer = speech.StreamingSpeechSanitizer(max_buffer_chars=64)
        emitted = [sanitizer.feed(chunk) for chunk in chunks]
        result = speech._final_whitespace_cleanup("".join(emitted) + sanitizer.finish())
        assert sanitizer.buffered_chars == 0
        results.append(result)
    assert results == [expected] * 3


@pytest.mark.parametrize(
    ("source", "readable_tail"),
    [
        (
            "A `" + "literal " * 22 + "\n\nRead https://example.invalid next.",
            "\nRead next.",
        ),
        (f"Before [Guide]({_LONG_URL}(nested broken) after.", "broken) after."),
        (f"Before <{_LONG_URL} title after.", "title after."),
        ("Open **https://example.invalid**—" + "word" * 24 + " done.", "done."),
    ],
)
def test_overlong_ambiguous_destinations_do_not_consume_readable_tail(
    source, readable_tail
):
    for chunks in ([source], list(source)):
        sanitizer = speech.StreamingSpeechSanitizer(max_buffer_chars=64)
        output = [sanitizer.feed(chunk) for chunk in chunks]
        result = speech._final_whitespace_cleanup("".join(output) + sanitizer.finish())
        assert result.endswith(readable_tail)
        assert "https://example.invalid" not in result
        assert sanitizer.buffered_chars == 0


def test_markdown_links_do_not_read_bare_address_labels_with_url_filter_off():
    source = "Read [https://example.invalid](https://example.invalid/guide) first."
    assert (
        speech.StreamingSpeechSanitizer(urls=False).process_complete(source)
        == "Read first."
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("Read [unfinished](", "Read [unfinished]("),
        ("Read [unfinished]( \t", "Read [unfinished]("),
        ("Read [broken](\n\nhttps://example.invalid) now.", "Read [broken]() now."),
        ("Read [\\`example](https://example.invalid) now.", "Read `example now."),
        (
            "Read [broken](\u00a0https://example.invalid) now.",
            "Read [broken]() now.",
        ),
        ("Before\n   ===\nAfter.", "Before\nAfter."),
        ("Before\r\n---\r\nAfter.", "Before\r\nAfter."),
    ],
)
def test_complete_speech_keeps_prose_around_unrecognized_links_and_block_markers(
    source, expected
):
    parser = speech.StreamingSpeechSanitizer()
    spoken = speech._final_whitespace_cleanup(parser.process_complete(source))
    assert spoken == expected


def test_complete_speech_keeps_readable_link_after_many_failed_destination_probes():
    malformed = "[broken](<https://example.invalid/no-close " * 1200
    valid = '\n\nRead [the guide](<https://example.invalid/guide> "help") next.'
    parser = speech.StreamingSpeechSanitizer()
    spoken = speech._final_whitespace_cleanup(
        parser.process_complete(malformed + valid)
    )
    assert spoken.endswith("Read the guide next.")
    assert "https://example.invalid" not in spoken


def test_progressive_speech_forwards_raw_deltas_after_constructor_failure(
    monkeypatch, caplog
):
    parser = Mock(side_effect=RuntimeError("private parser details"))
    monkeypatch.setattr(speech, "StreamingSpeechSanitizer", parser)
    listener = Mock()
    delta_listener = speech._SpeechDeltaListener(listener, {})
    chat_log = object()
    delta = {"content": "Text must still be spoken"}
    delta_listener(chat_log, delta)
    delta_listener.flush(chat_log)
    listener.assert_called_once_with(chat_log, delta)
    assert "Progressive speech cleanup failed" in caplog.text
    assert "private parser details" not in caplog.text


def test_progressive_speech_flush_failure_preserves_next_message(monkeypatch, caplog):
    parser = Mock()
    parser.finish.side_effect = RuntimeError("private parser details")
    parser.feed.return_value = "first "
    monkeypatch.setattr(speech, "StreamingSpeechSanitizer", Mock(return_value=parser))
    listener = Mock()
    delta_listener = speech._SpeechDeltaListener(listener, {})
    chat_log = object()
    delta_listener(chat_log, {"content": "first pending"})
    delta_listener(chat_log, {"role": "assistant", "content": "next message"})
    assert [call.args[1] for call in listener.call_args_list] == [
        {"content": "first "},
        {"role": "assistant", "content": "next message"},
    ]
    assert "Progressive speech cleanup failed" in caplog.text
    assert "private parser details" not in caplog.text
