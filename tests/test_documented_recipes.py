"""Keep the copyable guide and the examples exercised by real HA in sync."""

from pathlib import Path
import re

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs/functions/recipes.md"
EXAMPLES = ROOT / "examples"
RECIPES = (
    "energy-script",
    "estimate-energy",
    "shopping-list",
    "area-playlist",
    "calendar-window",
    "daily-forecast",
)


def test_all_documented_recipes_are_exactly_the_tested_files() -> None:
    text = GUIDE.read_text(encoding="utf-8")
    blocks = re.findall(r"^```(yaml|markdown)\n(.*?)^```$", text, flags=re.M | re.S)
    copies = [
        ("yaml", (EXAMPLES / f"recipes/{name}.yaml").read_text(encoding="utf-8"))
        for name in RECIPES
    ]
    skill = (EXAMPLES / "skills/weather_brief/SKILL.md").read_text(encoding="utf-8")
    assert blocks == [*copies, ("markdown", skill)]


@pytest.mark.parametrize("name", RECIPES[1:])
def test_recipe_starts_in_preview_without_an_input_override(name: str) -> None:
    source = (EXAMPLES / f"recipes/{name}.yaml").read_text(encoding="utf-8")
    definition = yaml.safe_load(source)
    schema = definition["spec"]["parameters"]
    assert schema["additionalProperties"] is False
    assert "preview_only" not in schema["properties"]
    assert definition["function"]["sequence"][0]["variables"]["preview_only"] is True
