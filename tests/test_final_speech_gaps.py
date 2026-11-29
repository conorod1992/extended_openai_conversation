"""Speech output must survive malformed syntax and arbitrary provider boundaries."""

import pytest

from custom_components.extended_openai_conversation_responses.speech import (
    StreamingSpeechSanitizer,
    _final_whitespace_cleanup,
)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Before (![alt](https://example.com/a.png)) after", "Before after"),
        ("Before ([help](https://example.com/help)) after", "Before help after"),
        ("1.example is a hostname", "1.example is a hostname"),
        ("2)words stay together", "2)words stay together"),
        ("3.14 is pi", "3.14 is pi"),
        ("([broken] nope)", "([broken] nope)"),
        ("[unfinished label", "[unfinished label"),
        ("A *unfinished emphasis", "A *unfinished emphasis"),
        ("[label](not a URL)", "[label](not a URL)"),
        ("Before ([label]) after", "Before ([label]) after"),
        ("*one * two*.", "one * two."),
        ("*word*inside* end", "word*inside end"),
    ],
)
def test_streamed_speech_preserves_prose_at_every_provider_boundary(text, expected):
    chunkings = [
        [text],
        list(text),
        *[[text[:split], text[split:]] for split in range(1, len(text))],
    ]
    for chunks in chunkings:
        sanitizer = StreamingSpeechSanitizer()
        actual = "".join(
            [*(sanitizer.feed(chunk) for chunk in chunks), sanitizer.finish()]
        )
        assert actual == expected, chunks
        assert sanitizer.buffered_chars == 0
        assert sanitizer.finish() == ""


_LONG_DESTINATION = "https://example.test/" + "document" * 15


@pytest.mark.parametrize(
    "source,expected",
    [
        (
            "Check www.a-.test, www.bad!host.test and www.e\u0301cole.test now.",
            "Check www.a-.test, www.bad!host.test and now.",
        ),
        (
            f"Before ([Guide]({_LONG_DESTINATION}escaped\\)path)) after.",
            "Before Guide after.",
        ),
        (
            f'Before [Guide](<{_LONG_DESTINATION}> "Description") after.',
            "Before Guide after.",
        ),
        (f"Before ![Details]({_LONG_DESTINATION}(path)) after.", "Before after."),
        (f"Before <{_LONG_DESTINATION}> after.", "Before after."),
        (
            f"Before [Guide]( {_LONG_DESTINATION} (Example title)) after.",
            "Before Guide after.",
        ),
        (
            r'See [manual](<https://example.test/escaped\>path> "title") next.',
            "See manual next.",
        ),
        (
            'See [manual](https://example.test "title"\n\n) next.',
            'See [manual]( "title"\n) next.',
        ),
        (
            "Before [`open folder`](https://example.test/path) then ``keep ` here``.",
            "Before open folder then keep ` here.",
        ),
        (
            "Read *_this [guide](https://example.test) only_* first.",
            "Read this guide only first.",
        ),
        ("Header\r\n===\r\n\r\n   ---\r\nMore prose.", "Header\r\nMore prose."),
        (
            "A**2 means A squared.  a_b remains a variable. 5 ~~6~~ follows.",
            "A**2 means A squared. a_b remains a variable. 5 6 follows.",
        ),
        ("Before\n   \n> ```\n x\n> ```   \nAfter.", "Before\n x\nAfter."),
        ("Before\n> **Quote**\n>    \n> After.\nEnd.", "Before\nQuote\nAfter.\nEnd."),
        (
            "- [https://example.test](https://example.test) before\n- Next",
            "before\nNext",
        ),
        (
            "Before [[*example*]](https://example.test) after.",
            "Before [example] after.",
        ),
        (
            "Before [x `unterminated](https://example.test) after.",
            "Before x `unterminated after.",
        ),
        (
            "Meaningful **(-0.8)** and 5__3 stay readable.",
            "Meaningful (-0.8) and 5__3 stay readable.",
        ),
    ],
)
def test_long_destinations_and_literal_boundaries_match_completed_speech(source, expected):
    complete = StreamingSpeechSanitizer(max_buffer_chars=64).process_complete(source)
    assert _final_whitespace_cleanup(complete) == expected
    for width in (1, 5, 17, 76, len(source)):
        sanitizer = StreamingSpeechSanitizer(max_buffer_chars=64)
        chunks = []
        for offset in range(0, len(source), width):
            chunks.append(sanitizer.feed(source[offset : offset + width]))
            assert sanitizer.buffered_chars <= 128
        assert _final_whitespace_cleanup("".join(chunks) + sanitizer.finish()) == expected
        assert not sanitizer.buffered_chars
