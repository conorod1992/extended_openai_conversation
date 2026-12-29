"""Regression checks for connection settings and automation diagnostics."""

import json
from pathlib import Path

import pytest

from custom_components.extended_openai_conversation_responses.functions import native
from homeassistant.exceptions import HomeAssistantError


def test_repeat_settings_explain_first_call():
    root = Path(native.__file__).parents[1]
    for path in (root / "strings.json", root / "translations/en.json"):
        steps = json.loads(path.read_text(encoding="utf-8"))["options"]["step"]
        for text in (
            steps["init"]["menu_option_descriptions"]["repeat_protection"],
            steps["repeat_protection"]["description"],
        ):
            assert "signed-in caller" in text and "first time" in text
            assert "Voice speakers" in text


@pytest.mark.parametrize("name", ["eoai_automations.yaml", "automations.yaml"])
def test_conflict_identifies_the_actual_automation_file(tmp_path, name):
    path = tmp_path / name
    path.write_text("changed")
    recovery = tmp_path / ".eoai-recovery-test"
    for callback, args in (
        (native._assert_automation_file_unchanged, (path, "original")),
        (native._finish_automation_write, (path, "original", recovery, None)),
        (native._link_automation_file, (tmp_path / "missing", path)),
    ):
        with pytest.raises(HomeAssistantError) as err:
            callback(*args)
        assert str(err.value).startswith(name + " changed")
