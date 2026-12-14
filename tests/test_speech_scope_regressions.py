"""Bounded speech scope, empty citation items and arbitrary provider chunks."""

from hypothesis import given, settings, strategies as st
import pytest

from custom_components.extended_openai_conversation_responses.speech import (
    StreamingSpeechSanitizer as Sanitizer,
    _final_whitespace_cleanup as clean,
    _join_speech,
)


def streamed(source, width=1, **options):
    z = Sanitizer(**options)
    parts = [z.feed(source[i : i + width]) for i in range(0, len(source), width)]
    return clean(_join_speech([*parts, z.finish()], {}))


def all_splits(source, expected, **options):
    assert clean(Sanitizer(**options).process_complete(source)) == expected
    assert streamed(source, **options) == expected
    for split in range(len(source) + 1):
        z = Sanitizer(**options)
        assert (
            clean(_join_speech([z.feed(source[:split]), z.feed(source[split:]), z.finish()], {}))
            == expected
        ), (source, split)


@pytest.mark.parametrize("prefix", ["https://example.com", "www.example.com"])
@pytest.mark.parametrize("suffix,expected", [(" after.", "See after."), (".", "See.")])
def test_overlong_bare_urls_remain_suppressed_after_buffer_limit(prefix, suffix, expected):
    source = f"See {prefix}/signed?signature={'a' * 4200}{suffix}"
    assert clean(Sanitizer().process_complete(source)) == expected
    for width in (29, 128, 1024, 4096, 8192):
        assert streamed(source, width) == expected


@pytest.mark.parametrize(
    "source,expected",
    [
        ("sensor_https://example.com_", "sensor_"),
        ("word*https://example.com*", "word*"),
        (r"\***-https://example.com**", "***-"),
        (
            "Sources:\n- https://example.com/a\n\n1. First step",
            "Sources:\n1. First step",
        ),
        ('Read more:\n- "https://example.com"\n\n2. Next', "Read more:\n2. Next"),
        ("* **https://example.com**", ""),
        ("* https://a.com (https://b.com) **Note** text", "Note text"),
        ("- Read https://example.com now\n2. Next", "Read now\n2. Next"),
        ("**read `code` https://example.com** after", "read code after"),
        ('**"read https://example.com"** after', '"read" after'),
        ('"**read https://example.com**" after', '"read" after'),
        ("2**3 https://example.com**", "2**3"),
        ("2**3** then https://example.com**", "23 then"),
        ("value ** 3 https://example.com**", "value ** 3"),
        ("ordinary_under_scores and 3.14", "ordinary_under_scores and 3.14"),
    ],
)
def test_reported_boundaries_and_negative_controls(source, expected):
    all_splits(source, expected)


@pytest.mark.parametrize("marker", ["-", "+", "*", "1.", "2)", "  -", "> -", "- >"])
@pytest.mark.parametrize(
    "link",
    [
        "https://example.com",
        '"https://example.com"',
        "**https://example.com**",
        "[example.com](https://example.com)",
        "https://a.com (https://b.com)",
    ],
)
def test_link_only_items_are_removed_without_losing_next_paragraph(marker, link):
    all_splits(f"Sources:\n{marker} {link}\n\n2. Next", "Sources:\n2. Next")


@pytest.mark.parametrize("kind", ["prose", "code", "quotes"])
def test_long_local_scope_is_independent_of_output_length(kind):
    prefix = {
        "prose": "Intro " * 800,
        "code": "`" + "x" * 5000 + " **literal` ",
        "quotes": "\"' " * 2000 + "\nIntro ",
    }[kind]
    source = prefix + "**read https://example.com** after"
    expected = clean(Sanitizer().process_complete(source))
    assert expected.endswith("read after") and not expected.endswith("**read after")
    for width in (1, 2, 7, 127, 4096, len(source)):
        assert streamed(source, width) == expected, width


@pytest.mark.parametrize("markdown", [True, False])
@pytest.mark.parametrize("urls", [True, False])
@settings(max_examples=80, deadline=None, derandomize=True)
@given(
    prefix=st.text(alphabet="abc XYZ_012 ", min_size=0, max_size=70),
    wrapper=st.sampled_from(["**", "*", "_", "~~", '"']),
    width=st.integers(min_value=1, max_value=17),
)
def test_supported_scopes_are_chunk_invariant(prefix, wrapper, width, markdown, urls):
    source = prefix + " " + wrapper + "read https://example.com" + wrapper + " after."
    expected = clean(Sanitizer(markdown=markdown, urls=urls).process_complete(source))
    assert streamed(source, width, markdown=markdown, urls=urls) == expected
    if not markdown and not urls:
        assert expected == clean(source)


@settings(max_examples=180, deadline=None, derandomize=True)
@given(
    sentences=st.lists(st.sampled_from([
        ("**Never** press Reset after https://example.test/guide.", "Never press Reset"),
        ("At -0.75 °C, use [the manual](https://example.test).", "-0.75 °C"),
        ("Energy is 8.25 kWh; do not round.", "8.25 kWh; do not round"),
        ("Read `a  !=  b` literally.", "a  !=  b"),
        ("Use ~~old~~ **new** value, exactly 12.5 m/s.", "12.5 m/s"),
        ("Example: ![diagram](https://example.test/image.png) then wait.", "then wait"),
    ]), min_size=1, max_size=8),
    tail=st.sampled_from(["", " [unfinished", " *unterminated", " http:", " `open"]),
    data=st.data(),
)
def test_mixed_speech_preserves_semantics_under_arbitrary_fragmentation(sentences, tail, data):
    source = "\n\n".join(sentence for sentence, _ in sentences) + tail
    bounds = sorted(data.draw(
        st.sets(st.integers(min_value=1, max_value=len(source) - 1), max_size=35)
    ))
    sanitizer = Sanitizer(max_buffer_chars=64)
    parts = []
    start = 0
    for end in [*bounds, len(source)]:
        parts.append(sanitizer.feed(source[start:end]))
        assert sanitizer.buffered_chars <= 128
        start = end
    parts.append(sanitizer.finish())
    completed = clean(Sanitizer(max_buffer_chars=64).process_complete(source))
    assert clean(_join_speech(parts, {})) == completed
    position = 0
    for _, anchor in sentences:
        position = completed.index(anchor, position) + len(anchor)
    assert "https://example.test" not in completed
    assert sanitizer.buffered_chars == 0


def test_scope_memory_is_bounded_for_adversarial_unmatched_input():
    z = Sanitizer(max_buffer_chars=64)
    for _ in range(2000):
        z.feed("\"' **_ ")
        assert len(z._inline_scope.opened) <= 32
        assert len(z._pending_list_prefix) <= 32
        assert z.buffered_chars <= 128
    z.finish()


@pytest.mark.parametrize(
    "source",
    [
        '"\n2.  (https://example.com',
        "\\\n*https://example.com* next",
        "- \nhttps://example.com",
        "*\n2. https://example.com",
    ],
)
def test_incomplete_prefixes_keep_source_order_at_every_split(source):
    expected = clean(Sanitizer().process_complete(source))
    all_splits(source, expected)


def test_removed_link_whitespace_can_be_pending_in_either_stage():
    source = "*. \n2. https://example.com*"
    all_splits(source, clean(Sanitizer().process_complete(source)))


def test_rendered_labels_are_counted_in_the_pending_buffer():
    sanitizer = Sanitizer(max_buffer_chars=64)
    label = "Read the complete label"
    sanitizer.feed("*Before ")
    heard = []
    for _ in range(80):
        heard.append(sanitizer.feed(f"[{label}](https://example.com) "))
        assert sanitizer.buffered_chars <= 128
    heard.append(sanitizer.finish())
    assert "".join(heard).count(label) == 80


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("see https://example.com\uff0cdone", "see\uff0cdone"),
        ("Run this:\n```\nls -la", "Run this:\nls -la"),
        ("Run this:\n```\nls -la   ", "Run this:\nls -la   "),
        ("Hello\n```\n:world", "Hello\n:world"),
    ],
)
def test_full_width_punctuation_and_unclosed_literal_spans(source, expected):
    all_splits(source, expected)
