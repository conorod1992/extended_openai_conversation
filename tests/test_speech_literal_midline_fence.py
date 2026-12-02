"""A closing fence's column matters even when provider chunks cross it."""

import pytest

from custom_components.extended_openai_conversation_responses import speech


@pytest.mark.parametrize("width", [1, 13, 4096])
def test_midline_backticks_inside_fence_stay_literal_through_citation_text(width):
    source = "```text\n\n“[note](https://example.test) end``` ”__~~~~- \n```\n# Done"
    sanitizer = speech.StreamingSpeechSanitizer()
    output = (
        "".join(
            sanitizer.feed(source[index : index + width])
            for index in range(0, len(source), width)
        )
        + sanitizer.finish()
    )
    expected = "“[note](https://example.test) end``` ”__~~~~- \nDone"
    assert speech._final_whitespace_cleanup(output) == expected
