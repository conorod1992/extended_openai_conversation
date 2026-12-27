"""Setup documentation must track the searchable settings and mobile sections."""

from pathlib import Path

import pytest

from scripts.panel_navigation import (
    check_directions,
    check_panel_docs,
    panel_labels,
    setup_table,
)

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "custom_components/extended_openai_conversation_responses/frontend"


def test_navigation_and_setup_table_match_panel_sources():
    assert check_panel_docs(ROOT) == []


@pytest.mark.parametrize(
    ("text", "errors"),
    [
        ("**Extended OpenAI → Assistant → General**", []),
        ("**Settings → Voice assistants**", []),
        ("**Assistant → Basics**", ["Assistant → Basics"]),
        ("**Assistant → Model & responses**", ["Assistant → Model & responses"]),
        ("**Capabilities → Functions → + Add**", ["Capabilities → Functions → + Add"]),
        (
            "**Extended OpenAI → Assistant →\n Speech**",
            ["Extended OpenAI → Assistant →\n Speech"],
        ),
    ],
)
def test_current_panel_directions(text, errors):
    assert check_directions(text, panel_labels(FRONTEND)) == errors


def test_new_destination_or_label_requires_a_documentation_update(tmp_path):
    routes = panel_labels(FRONTEND)
    live = setup_table(FRONTEND, routes)
    for filename in ("management-config-owners.js", "management-setting-lookup.js"):
        text = (FRONTEND / filename).read_text(encoding="utf-8")
        text = text.replace(
            '"chat_model": "assistant/model-responses"',
            '"chat_model": "assistant/basics"',
        )
        text = text.replace('"__title","Assistant name"', '"__title","New name"')
        (tmp_path / filename).write_text(text, encoding="utf-8")
    changed = setup_table(tmp_path, routes)
    assert live != changed
    assert "| Chat model | **Assistant → General** |" in changed
    assert "| New name | **Assistant → General** |" in changed
