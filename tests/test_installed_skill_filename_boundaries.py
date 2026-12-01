"""Check discovery skips unusable on-disk filenames without hiding valid Skills."""

import os

import pytest

from custom_components.extended_openai_conversation_responses.skills import SkillManager


@pytest.mark.skipif(
    os.name != "posix", reason="Requires a filesystem with non-UTF-8 byte paths"
)
def test_invalid_utf8_directory_does_not_prevent_other_skill_discovery(
    hass, tmp_path, caplog
):
    os.mkdir(os.fsencode(tmp_path) + b"/fixture-\xff")
    good = tmp_path / "garden"
    good.mkdir()
    content = "---\nname: garden\ndescription: Garden notes\n---\nFixture"
    (good / "SKILL.md").write_text(content, encoding="utf-8")
    assert list(SkillManager(hass)._iter_skill_texts_sync(tmp_path)) == [
        (good / "SKILL.md", content)
    ]
    assert "invalid Unicode path" in caplog.text
