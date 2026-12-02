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
