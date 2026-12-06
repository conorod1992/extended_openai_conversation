"""Skill file reads resolve the names supplied by their actual templates."""

import asyncio

from jinja2 import DictLoader
import pytest

from custom_components.extended_openai_conversation_responses.functions import (
    file as file_module,
)
from custom_components.extended_openai_conversation_responses.functions.file import (
    ReadFileFunction,
)
from custom_components.extended_openai_conversation_responses.skill_availability import (
    CANONICAL_SKILL_LOADER_PATH,
)
from custom_components.extended_openai_conversation_responses.skill_runtime_availability import (
    selected_skill_scope,
)
from custom_components.extended_openai_conversation_responses.skills import SkillManager
from homeassistant.helpers.template import Template


@pytest.fixture
async def skill_reader(hass, tmp_path, monkeypatch):
    monkeypatch.setattr(SkillManager, "_instance", None)
    root = tmp_path / "published-skills"
    for name in ("heating", "lighting"):
        directory = root / name
        (directory / "references").mkdir(parents=True)
        (directory / "SKILL.md").write_bytes(
            b"---\ndescription: Audit Skill\n---\nInstructions"
        )
        (directory / "references" / "setup.md").write_text(f"{name} setup")
    manager = await SkillManager.async_get_instance(hass, user_skills_dir=str(root))
    monkeypatch.setitem(
        hass.data["template.environment"].globals,
        "extended_openai",
        {"skill_dir": lambda name: str(tmp_path / "foreign-skills" / name)},
    )
    return manager, ReadFileFunction()


@pytest.mark.parametrize(
    "path,arguments",
    [
        ("{{ extended_openai.skill_dir('heating') }}/references/setup.md", {}),
        (
            "{{ extended_openai.skill_dir(skill_name) }}/references/setup.md",
            {"skill_name": "heating"},
        ),
        (
            "{{ extended_openai.skill_dir('heating') }}/references/setup.md",
            {"name": "missing"},
        ),
        ("{{ extended_openai['skill_dir']('heating') }}/references/setup.md", {}),
        ("{{ extended_openai.skill_dir(name) }}/SKILL.md", {"name": "heating"}),
        (
            CANONICAL_SKILL_LOADER_PATH,
            {"name": "heating", "file": "references/setup.md", "extended_openai": {}},
        ),
    ],
)
async def test_actual_template_controls_skill_resolution(
    hass, skill_reader, path, arguments
):
    manager, function = skill_reader
    result = await function.execute(
        hass, {"path": Template(path, hass)}, arguments, None, []
    )
    assert result["content"] == (
        "---\ndescription: Audit Skill\n---\nInstructions"
        if path.endswith("SKILL.md")
        else "heating setup"
    )
    assert manager._rendered_directories.get() is None


async def test_custom_file_template_can_shadow_legacy_helper(hass, tmp_path):
    workspace = tmp_path / "extended_openai_conversation_responses"
    (workspace / "selection.txt").write_text("ordinary file")
    arguments = {"extended_openai": {"path": "selection.txt", "offset": 0}}
    result = await ReadFileFunction().execute(
        hass,
        {
            "path": Template("{{ extended_openai.path }}", hass),
            "page_offset": Template("{{ extended_openai.offset }}", hass),
        },
        arguments,
        None,
        [],
    )
    assert result["content"] == "ordinary file"
    assert arguments == {"extended_openai": {"path": "selection.txt", "offset": 0}}


async def test_read_file_binds_all_its_templates_without_skill_manager(
    hass, tmp_path, monkeypatch
):
    monkeypatch.setattr(SkillManager, "_instance", None)
    workspace = tmp_path / "extended_openai_conversation_responses"
    (workspace / "selection.txt").write_text("ordinary file")
    environment = hass.data["template.environment"]
    foreign = {"working_directory": lambda: str(tmp_path / "foreign")}
    monkeypatch.setitem(environment.globals, "extended_openai", foreign)
    directory = "{{ extended_openai.working_directory() }}"
    arguments = {}
    result = await ReadFileFunction().execute(
        hass,
        {
            "path": Template(directory + "/selection.txt", hass),
            "page_offset": Template(
                "{{ 0 if extended_openai.working_directory().endswith('_responses') else 5 }}",
                hass,
            ),
            "allow_dir": [Template(directory, hass)],
            "restrict_to_allow_dir": True,
        },
        arguments,
        None,
        [],
    )
    assert result["content"] == "ordinary file"
    assert not arguments
    assert environment.globals["extended_openai"] is foreign


async def test_skill_template_cannot_escape_referenced_directory(hass, skill_reader):
    _, function = skill_reader
    result = await function.execute(
        hass,
        {
            "path": Template(
                "{{ extended_openai.skill_dir('heating') }}/../lighting/references/setup.md",
                hass,
            )
        },
        {},
        None,
        [],
    )
    assert "Access denied" in result["error"]


async def test_skill_template_denies_unselected_skill(hass, skill_reader):
    _, function = skill_reader
    with selected_skill_scope({"skills": ["lighting"]}):
        result = await function.execute(
            hass,
            {"path": Template(CANONICAL_SKILL_LOADER_PATH, hass)},
            {"name": "heating", "file": "SKILL.md"},
            None,
            [],
        )
    assert "Skill is not selected" in result["error"]


async def test_contextless_skill_macro_captures_directory_in_read_scope(
    hass, skill_reader, monkeypatch
):
    manager, function = skill_reader
    source = "{% from 'read_skill.jinja' import path %}{{ path() }}"
    warmed = Template(source, hass)
    environment = warmed._env
    monkeypatch.setattr(
        environment,
        "loader",
        DictLoader(
            {
                "read_skill.jinja": (
                    "{% set directory = extended_openai.skill_dir('heating') %}"
                    "{% macro path() %}{{ directory }}/references/setup.md{% endmacro %}"
                )
            }
        ),
    )
    assert "foreign-skills" in warmed.async_render()
    with selected_skill_scope({"skills": ["heating"]}):
        result = await function.execute(hass, {"path": warmed}, {}, None, [])
    assert result["content"] == "heating setup"
    with selected_skill_scope({"skills": ["lighting"]}):
        denied = await function.execute(hass, {"path": warmed}, {}, None, [])
    assert "Skill is not selected" in denied["error"]
    assert manager._rendered_directories.get() is None
    assert "foreign-skills" in warmed.async_render()


async def test_merely_mentioning_helper_grants_no_access(hass, skill_reader):
    manager, function = skill_reader
    path = manager.get_skill("heating").path.parent / "references" / "setup.md"
    template = Template("{# skill_dir #}" + str(path), hass)
    result = await function.execute(hass, {"path": template}, {}, None, [])
    assert "Access denied" in result["error"]


async def test_missing_skill_uses_rendered_name_not_unrelated_argument(
    hass, skill_reader
):
    _, function = skill_reader
    result = await function.execute(
        hass,
        {"path": Template("{{ extended_openai.skill_dir('missing') }}/SKILL.md", hass)},
        {"name": "heating"},
        None,
        [],
    )
    assert "Skill not found: missing" in result["error"]


async def test_captured_directories_are_isolated_between_tasks(skill_reader):
    manager, _ = skill_reader

    async def render(name):
        with manager.capture_rendered_directories() as directories:
            directory = manager.get_skill_directory(name)
            await asyncio.sleep(0)
            assert directories == {directory}
        assert manager._rendered_directories.get() is None

    await asyncio.gather(render("heating"), render("lighting"))


async def test_read_holds_skill_boundary_until_bounded_read_finishes(
    hass, skill_reader
):
    manager, function = skill_reader
    started, release = asyncio.Event(), asyncio.Event()

    async def executor(operation, *args):
        if operation is file_module._read_text_bounded:
            started.set()
            await release.wait()
        return operation(*args)

    hass.async_add_executor_job.side_effect = executor
    reading = asyncio.create_task(
        function.execute(
            hass,
            {
                "path": Template(
                    "{{ extended_openai.skill_dir('heating') }}/references/setup.md",
                    hass,
                ),
            },
            {},
            None,
            [],
        )
    )
    await started.wait()
    manager.get_skill("heating").path.write_text(
        "---\ndescription: Replacement\n---\nNew instructions"
    )
    reload = asyncio.create_task(manager.async_load_skills())
    await asyncio.sleep(0)
    assert not reload.done()
    release.set()
    assert (await reading)["content"] == "heating setup"
    await reload
    assert manager.get_skill("heating").description == "Replacement"


async def test_literal_helper_mention_needs_no_skill_manager(
    hass, tmp_path, monkeypatch
):
    monkeypatch.setattr(SkillManager, "_instance", None)
    path = tmp_path / "extended_openai_conversation_responses" / "skill_dir_notes.txt"
    path.write_text("ordinary file")
    result = await ReadFileFunction().execute(
        hass, {"path": Template(str(path), hass)}, {}, None, []
    )
    assert result["content"] == "ordinary file"
