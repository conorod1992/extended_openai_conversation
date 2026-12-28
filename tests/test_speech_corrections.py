"""Interruptions and short corrections keep the same meaning on every split."""

import pytest

from custom_components.extended_openai_conversation_responses.assistant_response import (
    completed_cutoff_prefix,
)
from custom_components.extended_openai_conversation_responses.speech import (
    StreamingSpeechSanitizer,
    _final_whitespace_cleanup,
    process_speech_text,
)

_TOOL = 'execute_services(domain="light", service="turn_off")'
_FALLBACK = (
    "I received a tool request instead of a spoken answer. "
    "Check the result before repeating the command."
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Turn it on at 6 p.m. unless your alarm is armed", ""),
        ("At 6 a.m.\nprovided you", ""),
        ("The estimated wait is approx. 19 minutes", ""),
        ("Ready. Say hello to Dr. Jones in the", "Ready."),
        ("Dr. Jones is here. About 5 min. left on", "Dr. Jones is here."),
        ("Fertig. In ca. drei", "Fertig."),
        ("Prêt. Attendez env. cinq", "Prêt."),
        ("Listo. En aprox. cinco", "Listo."),
        ("OK. Dr.\n", "OK."),
        ("OK.\n~~~yaml\naction: open\n", "OK."),
        ("OK.\n~~~~yaml\naction: open\n~~~\n", "OK."),
        ("OK.\n~~~~yaml\n```\n~~~~\nNow", "OK.\n~~~~yaml\n```\n~~~~"),
        ("OK.\n> - ~~~yaml\n>   open\n>   ```\n", "OK."),
        ("```py\nsay('Off!')\n```", "```py\nsay('Off!')\n```"),
        ("```py\nsay('Off!')\n```continued\n", ""),
        (
            "Complete.\n```py\nx = 1\n````\n~~~a\nstop\n",
            "Complete.\n```py\nx = 1\n````",
        ),
        (
            "Go home. Set the alarm at 6 p.m. unless you are away. Check",
            "Go home. Set the alarm at 6 p.m. unless you are away.",
        ),
    ],
)
def test_cutoff_avoids_incomplete_instructions(text, expected):
    assert completed_cutoff_prefix(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("The lamp is ~~on~~ off.", "The lamp is off."),
        ("Turn ~~on~~off.", "Turn off."),
        ("Set ~~50~~30%.", "Set 30%."),
        ("Use ~~8~~\t9.", "Use 9."),
        ("Keep ~~approx~~~ today.", "Keep approx~ today."),
        ("~~Open~~ Close the door.", "Close the door."),
        ("Use ~~the old code~~ **the new code**.", "Use the new code."),
        ("The lamp is `~~on~~` off.", "The lamp is ~~on~~ off."),
        ("```yaml\nlamp: ~~on~~\n```", "lamp: ~~on~~"),
        ("The lamp is ~~unknown", "The lamp is ~~unknown"),
        (r"Keep \~\~on\~\~", "Keep ~~on~~"),
        (
            "No changes. https://a.invalid?x=1—except when I say so.",
            "No changes. —except when I say so.",
        ),
        ("See https://a.invalid?q=1—unless I say so.", "See —unless I say so."),
        ("Voir https://a.invalid?q=1—sauf le lundi.", "Voir —sauf le lundi."),
        (_TOOL, _FALLBACK),
        (" \n" + _TOOL + " Done.", _FALLBACK),
        (
            'execute_services({"list":[{"domain":"light","service":"toggle"}]})',
            _FALLBACK,
        ),
        ('execute_services({"list":[{}]})', 'execute_services({"list":[{}]})'),
        (
            'execute_services({"list":[{"domain":"notify","service":"send_message",'
            '"service_data":{"message":"private fixture"}}]})',
            _FALLBACK,
        ),
        ("execute_services(null)", "execute_services(null)"),
        ("execute_services(arg)", "execute_services(arg)"),
        ("execute_services(", "execute_services("),
        (_TOOL + " is an example.", _TOOL + " is an example."),
        ("`" + _TOOL + "`", _TOOL),
        ("```py\n" + _TOOL + "\n```", _TOOL),
        ("Example: " + _TOOL, "Example: " + _TOOL),
    ],
)
def test_every_split_preserves_speech_meaning(text, expected):
    options = {"speech_processing_enabled": True}
    assert process_speech_text(text, options) == expected
    for chunks in [list(text), *[(text[:i], text[i:]) for i in range(len(text) + 1)]]:
        sanitizer = StreamingSpeechSanitizer(skip_struck=True)
        actual = "".join(
            [*(sanitizer.feed(chunk) for chunk in chunks), sanitizer.finish()]
        )
        assert _final_whitespace_cleanup(actual) == expected, chunks


def test_speech_corrections_are_configurable_and_bounded():
    options = {"speech_processing_enabled": True}
    original = "The lamp is ~~on~~ off."
    assert process_speech_text(original, {}) == original
    assert (
        process_speech_text(original, {**options, "speech_skip_struck": False})
        == "The lamp is on off."
    )
    for text in (original, _TOOL):
        assert (
            process_speech_text(text, {**options, "speech_strip_markdown": False})
            == text
        )
    # Long or ambiguous programming answers should still stream immediately.
    sanitizer = StreamingSpeechSanitizer()
    overlong = "execute_services(" + "a" * 2048
    for char in overlong[:1024]:
        assert sanitizer.feed(char) == ""
    assert sanitizer.feed(overlong[1024:]).startswith("execute_services(")
    assert process_speech_text(overlong, options) == overlong
