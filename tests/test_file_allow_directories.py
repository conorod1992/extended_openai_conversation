"""Verify additive directories through all three file tools."""

import pytest

from custom_components.extended_openai_conversation_responses.functions import (
    get_function,
)


@pytest.mark.parametrize("kind", ["read_file", "write_file", "edit_file"])
async def test_blank_additions_leave_only_workspace_and_explicit_directories(
    hass, tmp_path, kind
):
    function = get_function(kind)
    extra = tmp_path / "extra"
    extra.mkdir()
    separate = tmp_path / "extra_backup"
    separate.mkdir()
    workspace = function.get_working_dir(hass)
    config = function.validate_schema(
        {
            "type": kind,
            "path": "{{ target }}",
            "allow_dir": ["{{ empty }}", "{{ whitespace }}", "extra"],
            **{
                "read_file": {},
                "write_file": {"content": "after"},
                "edit_file": {"old_text": "before", "new_text": "after"},
            }[kind],
        }
    )
    for directory in (workspace, extra, separate):
        target = directory / "test-note.txt"
        target.write_text("before", encoding="utf-8")
        result = await function.execute(
            hass,
            config,
            {"target": str(target), "empty": "", "whitespace": " \t "},
            None,
            [],
        )
        if directory == separate:
            assert "not in allowed directories" in result["error"]
            assert target.read_text(encoding="utf-8") == "before"
        elif kind == "read_file":
            assert result["content"] == "before"
        else:
            assert result["success"]
            assert target.read_text(encoding="utf-8") == "after"
