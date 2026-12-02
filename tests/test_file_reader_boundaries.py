"""File Tool pagination and local allow-directory failure contracts."""

import pytest

from custom_components.extended_openai_conversation_responses.functions.file import (
    ReadFileFunction,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.template import Template


@pytest.mark.parametrize("allow_dirs", [[], ["   "]])
async def test_restricted_file_reader_requires_nonempty_rendered_directories(
    hass, allow_dirs
):
    with pytest.raises(HomeAssistantError, match="requires nonempty allow_dir"):
        await ReadFileFunction().execute(
            hass,
            {
                "path": Template("notes.txt", hass),
                "allow_dir": [Template(directory, hass) for directory in allow_dirs],
                "restrict_to_allow_dir": True,
            },
            {},
            None,
            [],
        )


async def test_file_read_rejects_offset_past_unicode_character_range(hass):
    function = ReadFileFunction()
    directory = function.get_working_dir(hass)
    (directory / "notes.txt").write_text("a✨b", encoding="utf-8")
    config = {
        "path": Template("notes.txt", hass),
        "page_offset": Template("{{ offset }}", hass),
    }
    at_end = await function.execute(hass, config, {"offset": 3}, None, [])
    assert at_end["content"] == ""
    assert at_end["size"] == len("a✨b".encode())
    assert at_end["has_more"] is False

    outside = await function.execute(hass, config, {"offset": 4}, None, [])
    assert "outside the file's character range" in str(outside.get("error"))
    assert "a✨b" not in str(outside)
