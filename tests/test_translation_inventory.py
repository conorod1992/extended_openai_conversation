"""Require current Home Assistant strings for each packaged language."""

from __future__ import annotations

import json

import pytest

from scripts.check_translations import COMPONENT, LANGUAGES, audit, differences, entries


def test_all_shipped_languages_match_the_source():
    result = audit()
    assert {lang: problems for lang, problems in result.items() if problems} == {}


@pytest.mark.parametrize("language", sorted(LANGUAGES))
def test_visible_decisions_and_checks_in_every_language(language):
    text = entries(COMPONENT / "translations" / f"{language}.json")
    english = entries(COMPONENT / "translations/en.json")
    # Keep proper names, examples and terms such as Top P. Require the
    # actual instructions, warnings and choices to be translated.
    if language != "en":
        assert not [
            key
            for key, value in text.items()
            if value == english[key]
            and len(value.split()) > 1
            and value not in {"Azure OpenAI", "Top P"}
        ]
    config = "config.step."
    help_text = text[config + "compatible_endpoint.data_description.base_url"]
    assert "`{example_url}`" in help_text
    assert all(
        path in help_text for path in ("/chat/completions", "/responses", "/models")
    )
    provider = text["selector.setup_provider.options.compatible"]
    assert provider in text[config + "user.description"]
    assert (
        len(
            {
                text["selector.setup_decision.options." + action]
                for action in ["save", "edit", "connection"]
            }
        )
        == 3
    )
    lines = {}
    for suffix in ("", "_reply", "_tools", "_reply_tools"):
        desc = text[config + "setup_review" + suffix + ".description"]
        assert "✓" not in desc
        lines[suffix] = tuple(
            line for line in desc.splitlines() if line.startswith("- ")
        )
        assert len(lines[suffix]) == 2
    # A pass for one check must not imply a pass for the other.
    assert lines["_reply"] == (lines["_reply_tools"][0], lines[""][1])
    assert lines["_tools"] == (lines[""][0], lines["_reply_tools"][1])
    assert len(set(lines.values())) == 4


@pytest.mark.parametrize(
    ("original", "translated", "expected"),
    [
        ("Hi {name}", "Bonjour {name}", []),
        ("{a} of {b}", "{b} / {a}", []),
        ("{a} {b}", "{a} {a}", ["placeholders label"]),
        ("{a} {a}", "{a}", ["placeholders label"]),
        ("Hello", "Bonjour {}", ["placeholders label"]),
        ("[Help]({url})", "[Aide]({url}?test)", ["link target label"]),
        ("OPENAI_BASE_URL", "OPENAI_BASE_URL로", []),
        ("OPENAI_BASE_URL", "OPENAI_BASE_UR", ["literal label"]),
        ("**Cost**", "Coût", ["formatting label"]),
        (
            "Hi",
            "[%key:common::config_flow::error::unknown%]",
            ["unresolved reference label"],
        ),
    ],
)
def test_placeholder_and_link_drift(original, translated, expected):
    assert differences({"label": original}, {"label": translated}) == expected


def test_report_missing_stale_and_unresolved_source_strings(tmp_path):
    (tmp_path / "strings.json").write_text(
        json.dumps({"cost": "May cost money", "title": "Review"})
    )
    locale = tmp_path / "translations"
    locale.mkdir()
    (locale / "en.json").write_text(json.dumps({"old": "Old", "title": "Confirm"}))
    (locale / "new.json").write_text('{"title":"Test","title":"Double"}')
    result = audit(tmp_path)
    assert result["en"] == [
        "missing cost",
        "stale old",
        "English differs from source title",
    ]
    assert result["de"] == ["missing locale"]
    assert result["new"] == ["duplicate key title"]


@pytest.mark.parametrize(
    "address", ["http://server.local:11434/v1", "HTTPS://example.org", "www.example.com"]
)
def test_identical_inline_urls_in_source_and_translations_are_reported(tmp_path, address):
    """A matching value can still break the Home Assistant translations check."""
    directory = tmp_path / "translations"
    directory.mkdir()
    files = [tmp_path / "strings.json", directory / "en.json", directory / "de.json"]
    for path in files:
        path.write_text(json.dumps({"config": {"title": f"See `{address}`"}}))
    result = audit(tmp_path)
    for name in ("strings.json", "en", "de"):
        assert result[name] == ["inline URL config.title"]

    for path in files:
        path.write_text(
            json.dumps(
                {
                    "config": {"title": "See `{example_url}`"},
                    "preview_features": {"opt_in": {"description": address}},
                }
            )
        )
    result = audit(tmp_path)
    assert "strings.json" not in result
    assert result["en"] == result["de"] == []


@pytest.mark.parametrize("bad", [None, 0, False, [], {}, " ", ""])
def test_empty_fields_are_not_translations(tmp_path, bad):
    path = tmp_path / "translation.json"
    path.write_text(json.dumps({"name": bad}))
    with pytest.raises(ValueError, match="expected nonempty text at name"):
        entries(path)


def test_equivalent_english_flow_and_panel_fields_use_the_same_names():
    import re

    panel = (COMPONENT / "frontend/agent-config-editor-base.js").read_text()
    controls = dict(
        re.findall(r'(?:select|field|toggle)\(panel,"([^"]+)","([^"]+)"', panel)
    )
    for file in ("strings.json", "translations/en.json"):
        strings = json.loads((COMPONENT / file).read_text())
        for flow in ("conversation", "ai_task_data"):
            steps = strings["config_subentries"][flow]["step"]
            fields = {**steps["init"]["data"], **steps["advanced"]["data"]}
            for key in (
                "max_tokens",
                "temperature",
                "top_p",
                "service_tier",
                "api_mode",
                "shorten_tool_call_id",
            ):
                assert fields[key] == controls[key]
            if flow == "conversation":
                for key in (
                    "continue_conversation",
                    "max_function_calls_per_conversation",
                    "context_threshold",
                    "archive_enabled",
                ):
                    assert fields[key] == controls[key]
                assert fields["prompt"] == "System prompt"
        services = strings["services"]
        for key in ("max_tokens", "api_mode"):
            assert services["query_image"]["fields"][key]["name"] == controls[key]
            assert key not in services["change_config"]["fields"]
        assert services["query_image"]["fields"]["prompt"]["name"] == "Prompt"
