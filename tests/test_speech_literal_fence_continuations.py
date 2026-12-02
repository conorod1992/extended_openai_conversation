"""Speech keeps fenced content literal across irregular provider chunks."""

import pytest

from tests.test_speech_scope_regressions import all_splits


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            "~~~~text\nfirst mid ~~~~\nhttps://example.test/literal\n~~~~ \t\n**Done**",
            "first mid ~~~~\nhttps://example.test/literal\nDone",
        ),
        (
            "~~~~text\n~~~\n```\nhttps://example.test/literal\n~~~~\nAfter",
            "~~~\n```\nhttps://example.test/literal\nAfter",
        ),
        (
            "> - ~~~text\n>   ```\n>   https://example.test/literal\n>   ~~~\n**Done**",
            "  ```\n  https://example.test/literal\nDone",
        ),
        (
            "> - Example\n>   ~~~text\n>   ```\n>   https://example.test/literal\n>   ~~~\n**Done**",
            "Example\n  ```\n  https://example.test/literal\nDone",
        ),
    ],
)
def test_midline_and_shorter_fences_preserve_literal_code(source, expected):
    all_splits(source, expected)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("1) ~~~\nfoo\n~~~", "1. \nfoo"),
        ("1) ```\nfoo\n```", "1. \nfoo"),
        (
            "1. ~~~text\n   https://example.test/literal\n     delay: 5\n   ~~~",
            "1. \n   https://example.test/literal\n     delay: 5",
        ),
        (
            "1) ~~~text\n   https://example.test/literal\n     delay: 5\n   ~~~",
            "1. \n   https://example.test/literal\n     delay: 5",
        ),
        ("Remember this\n~~~", "Remember this\n~~~"),
        ("1) ~~~\nfoo\n~~", "1. \nfoo\n~~"),
        ("1) ~~~\nfoo\nMore prose\n~~~", "1. \nfoo\nMore prose\n~~~"),
    ],
)
def test_numbered_list_fences_at_eof(source, expected):
    all_splits(source, expected)
