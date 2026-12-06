"""Tests for effective-prompt ordering and side-effect-free preview rendering."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from custom_components.extended_openai_conversation_responses.agent_config import (
    AgentConfigError,
    agent_config_defaults,
    normalize_agent_config,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_API_MODE,
    CONF_ARCHIVE_ENABLED,
    CONF_ARCHIVE_MODEL_SEARCH_ENABLED,
    CONF_CHAT_MODEL,
    CONF_CONTINUE_CONVERSATION,
    CONF_CONVERSATION_CONTINUITY,
    CONF_CURRENT_DATETIME_ENABLED,
    CONF_CURRENT_DATETIME_TEMPLATE,
    CONF_EXPOSED_ENTITIES_ENABLED,
    CONF_EXPOSED_ENTITIES_TEMPLATE,
    CONF_FUNCTION_GROUPS,
    CONF_FUNCTION_TOOLS,
    CONF_KNOWLEDGE_ENABLED,
    CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION,
    CONF_MEMORY_MODE,
    CONF_PROMPT,
    CONF_SKILLS,
    CONF_TEMPORARY_MEMORY,
    CONF_WEB_SEARCH,
    CONTINUE_CONVERSATION_CONDITIONAL,
    CONVERSATION_CONTINUITY_USER,
    DEFAULT_CONF_FUNCTION_TOOLS,
    DEFAULT_PROMPT,
    LEGACY_DEFAULT_PROMPT_6_8_3,
    LEGACY_DEFAULT_PROMPT_WITH_SKILLS,
    MEMORY_MODE_AUTOMATIC,
    SUBSYSTEM_STATUS_KEY,
    TEMPORARY_MEMORY_BALANCED,
)
from custom_components.extended_openai_conversation_responses.conversation import (
    ExtendedOpenAIAgentEntity,
)
from custom_components.extended_openai_conversation_responses.management_request_preview import (
    async_preview_effective_request,
)
from custom_components.extended_openai_conversation_responses.memory import (
    MemoryRecord,
    PersistentMemory,
)
from custom_components.extended_openai_conversation_responses.prompt import (
    _DEFAULT_PROMPT_STABLE_PREFIX,
    render_effective_prompt,
)
from custom_components.extended_openai_conversation_responses.temporary_memory import (
    TemporaryMemory,
    TemporaryMemoryRecord,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
    template as ha_template,
)


def test_new_agent_defaults_use_first_class_volatile_context() -> None:
    """New agents opt in without duplicating volatile context in the user prompt."""
    options = agent_config_defaults()

    assert options[CONF_CURRENT_DATETIME_ENABLED] is True
    assert options[CONF_EXPOSED_ENTITIES_ENABLED] is True
    assert options[CONF_CURRENT_DATETIME_TEMPLATE] == ""
    assert options[CONF_EXPOSED_ENTITIES_TEMPLATE] == ""
    assert options[CONF_PROMPT] == DEFAULT_PROMPT
    assert "now()" not in DEFAULT_PROMPT
    assert "exposed_entities" not in DEFAULT_PROMPT
    assert "{% if skills" not in DEFAULT_PROMPT
    assert "load_skill" not in DEFAULT_PROMPT


@pytest.mark.parametrize(
    "legacy_prompt",
    [LEGACY_DEFAULT_PROMPT_6_8_3, LEGACY_DEFAULT_PROMPT_WITH_SKILLS],
    ids=["6.8.3", "previous"],
)
def test_legacy_default_prompt_normalizes_to_clean_default(hass, legacy_prompt) -> None:
    """Untouched historical defaults adopt the current integration-owned guidance."""
    normalized = normalize_agent_config({CONF_PROMPT: legacy_prompt})

    assert normalized[CONF_PROMPT] == DEFAULT_PROMPT


def test_custom_prompt_is_not_migrated(hass) -> None:
    """Prompt migration is exact-match only."""
    custom = LEGACY_DEFAULT_PROMPT_6_8_3 + "\nCustom instruction"
    normalized = normalize_agent_config({CONF_PROMPT: custom})

    assert normalized[CONF_PROMPT] == custom


def _options() -> dict:
    options = agent_config_defaults()
    options.update(
        {
            CONF_PROMPT: "USER-BEGIN\n{{ ha_name }} / {{ exposed_entities[0].state }}\nUSER-END",
            CONF_MEMORY_MODE: MEMORY_MODE_AUTOMATIC,
            CONF_TEMPORARY_MEMORY: TEMPORARY_MEMORY_BALANCED,
            CONF_KNOWLEDGE_ENABLED: True,
            CONF_ARCHIVE_ENABLED: True,
            CONF_CONTINUE_CONVERSATION: CONTINUE_CONVERSATION_CONDITIONAL,
        }
    )
    return options


def _memory() -> MemoryRecord:
    return MemoryRecord(
        memory_id="persistent-1",
        user_id="admin",
        content="User prefers Celsius.",
        category="preference",
        source="explicit",
        created_at="2026-08-01T10:00:00+00:00",
        updated_at="2026-08-01T10:00:00+00:00",
    )


def _temporary() -> TemporaryMemoryRecord:
    return TemporaryMemoryRecord(
        memory_id="temporary-1",
        scope_id="user:admin",
        content="A delivery is due today.",
        category="delivery",
        source="automatic",
        expires_at="2099-08-16T23:59:00+01:00",
        created_at="2026-08-16T10:00:00+01:00",
        updated_at="2026-08-16T10:00:00+01:00",
    )


def _setup_area_template_registries(hass) -> None:
    """Set up registries required by Home Assistant's area_id template helper."""
    hass.data[ar.DATA_REGISTRY] = SimpleNamespace(
        async_get_area_by_name=lambda _value: None,
        async_get_areas_by_alias=lambda _value: [],
    )
    hass.data[dr.DATA_REGISTRY] = SimpleNamespace(async_get=lambda _value: None)
    hass.data[er.DATA_REGISTRY] = SimpleNamespace(async_get=lambda _value: None)


def test_default_prompt_uses_satellite_area_override(hass):
    _setup_area_template_registries(hass)
    hass.data[dr.DATA_REGISTRY] = SimpleNamespace(
        async_get=lambda value: (
            SimpleNamespace(area_id="hall") if value == "device" else None
        )
    )
    hass.data[er.DATA_REGISTRY] = SimpleNamespace(
        async_get=lambda value: (
            SimpleNamespace(area_id="kitchen", device_id="device")
            if value == "assist_satellite.kitchen"
            else None
        )
    )
    for key in (
        "template.environment",
        "template.environment_limited",
        "template.environment_strict",
    ):
        hass.data[key].globals["extended_openai"] = {
            "working_directory": lambda: "/config"
        }
    options = agent_config_defaults()
    options[CONF_CURRENT_DATETIME_ENABLED] = False
    options[CONF_EXPOSED_ENTITIES_ENABLED] = False
    result = render_effective_prompt(
        hass,
        options,
        exposed_entities=[],
        current_device_id="device",
        user_input=SimpleNamespace(satellite_id="assist_satellite.kitchen"),
        skills=[],
    )
    assert "Current area: kitchen" in result.text
    assert "Current area: hall" not in result.text


@pytest.mark.parametrize(
    ("skills", "device_id", "workspace", "extra_system_prompt"),
    [
        ([], None, "/config/extended_openai", ""),
        (
            [SimpleNamespace(name="lighting", description="Lighting guidance")],
            None,
            "/config/extended_openai",
            "",
        ),
        ([], "device-1", "/config/custom-workspace", ""),
        ([], None, "/config/extended_openai", "Prefer terse spoken responses."),
    ],
    ids=["baseline", "skills", "device-workspace", "extra-system-prompt"],
)
def test_default_prompt_segmentation_is_byte_identical(
    hass,
    monkeypatch,
    skills,
    device_id,
    workspace,
    extra_system_prompt,
) -> None:
    """Internal cache segmentation must not change the provider-visible prompt."""
    from custom_components.extended_openai_conversation_responses.template import (
        ExtendedOpenAITemplateManager,
    )

    _setup_area_template_registries(hass)
    monkeypatch.setattr(
        ExtendedOpenAITemplateManager, "_get_working_directory", lambda self: workspace
    )
    for key in (
        "template.environment",
        "template.environment_limited",
        "template.environment_strict",
    ):
        hass.data[key].globals["extended_openai"] = {
            "working_directory": lambda value=workspace: value,
        }

    user_input = SimpleNamespace(extra_system_prompt=extra_system_prompt)
    variables = {
        "ha_name": hass.config.location_name,
        "exposed_entities": [],
        "current_device_id": device_id,
        "user_input": user_input,
        "skills": skills,
    }
    legacy_rendered = str(
        ha_template.Template(DEFAULT_PROMPT, hass).async_render(
            variables,
            parse_result=False,
        )
    )

    options = agent_config_defaults()
    options[CONF_CURRENT_DATETIME_ENABLED] = False
    options[CONF_EXPOSED_ENTITIES_ENABLED] = False
    result = render_effective_prompt(
        hass,
        options,
        exposed_entities=[],
        current_device_id=device_id,
        user_input=user_input,
        skills=skills,
    )

    expected_keys = ["default_prompt_static", "user_prompt"]
    if skills:
        expected_keys.insert(0, "skills_instructions")
        assert result.text.startswith(
            "## Skills\n"
            "Use load_skill with a skill name when one of these skills is relevant:\n"
            "Read SKILL.md first. If the result has has_more, pass next_offset as "
            "offset on the next call with the same name and file.\n"
            "Resolve relative script paths from the Skill directory listed below, "
            "rather than from the current working directory.\n"
            "- lighting: Lighting guidance\n"
        )
        assert result.text.endswith(legacy_rendered)
    else:
        assert result.text == legacy_rendered

    assert [section.key for section in result.sections] == expected_keys
    default_section = next(
        section for section in result.sections if section.key == "default_prompt_static"
    )
    user_section = next(
        section for section in result.sections if section.key == "user_prompt"
    )
    assert default_section.volatility == "stable"
    assert default_section.text == _DEFAULT_PROMPT_STABLE_PREFIX
    assert user_section.volatility == "mixed"


@pytest.mark.parametrize(
    "legacy_prompt",
    [LEGACY_DEFAULT_PROMPT_6_8_3, LEGACY_DEFAULT_PROMPT_WITH_SKILLS],
    ids=["6.8.3", "previous"],
)
def test_legacy_default_prompt_injects_skills_once(hass, legacy_prompt) -> None:
    """Runtime fallback avoids duplicate guidance before persisted config is normalized."""
    _setup_area_template_registries(hass)
    for key in (
        "template.environment",
        "template.environment_limited",
        "template.environment_strict",
    ):
        hass.data[key].globals["extended_openai"] = {
            "working_directory": lambda: "/config/extended_openai"
        }

    options = agent_config_defaults()
    options[CONF_PROMPT] = legacy_prompt
    options[CONF_CURRENT_DATETIME_ENABLED] = False
    options[CONF_EXPOSED_ENTITIES_ENABLED] = False
    result = render_effective_prompt(
        hass,
        options,
        exposed_entities=[],
        current_device_id=None,
        user_input=SimpleNamespace(extra_system_prompt=""),
        skills=[SimpleNamespace(name="lighting", description="Lighting guidance")],
    )

    assert result.text.count("## Skills") == 1
    assert "- lighting: Lighting guidance" in result.text
    assert "{% if skills" not in result.text


@pytest.mark.parametrize(
    "loop",
    [
        "{% for skill in skills %}",
        "{%- for skill in skills %}",
        "{%\nfor skill in skills -%}",
    ],
)
@pytest.mark.parametrize("enabled", [False, True])
def test_custom_embedded_skills_guidance_is_not_duplicated(hass, loop, enabled) -> None:
    """Custom Jinja loops keep their wording and whitespace-control semantics."""
    custom = (
        "Custom instruction\n{% if skills %}\n## Skills\nUse load_skill:\n"
        + loop
        + "\n- {{ skill.name }}: {{ skill.description }}\n{% endfor %}\n{% endif %}"
    )
    options = {CONF_PROMPT: custom}
    skills = (
        [SimpleNamespace(name="lighting", description="Lighting guidance")]
        if enabled
        else []
    )
    result = render_effective_prompt(
        hass,
        options,
        exposed_entities=[],
        current_device_id=None,
        user_input=None,
        skills=skills,
    )

    assert normalize_agent_config(options)[CONF_PROMPT] == custom
    assert [section.key for section in result.sections] == ["user_prompt"]
    assert result.text.startswith("Custom instruction")
    assert result.text.count("## Skills") == int(enabled)
    assert result.text.count("- lighting: Lighting guidance") == int(enabled)


@pytest.mark.parametrize("enabled", [False, True])
def test_custom_prompt_without_skills_receives_conditional_guidance(
    hass, enabled
) -> None:
    """Skills are discoverable with an ordinary custom prompt only when enabled."""
    result = render_effective_prompt(
        hass,
        {CONF_PROMPT: "Custom instruction"},
        exposed_entities=[],
        current_device_id=None,
        user_input=None,
        skills=[SimpleNamespace(name="lighting", description="Lighting guidance")]
        if enabled
        else [],
    )
    assert result.text.endswith("Custom instruction")
    assert result.text.count("## Skills") == int(enabled)


def test_effective_prompt_keeps_user_block_whole_and_moves_volatile_context_last(
    hass,
) -> None:
    """Stable integration guidance precedes request-varying context."""
    _setup_area_template_registries(hass)
    hass.config.location_name = "Current Home"
    hass.config.time_zone = "Europe/Dublin"
    result = render_effective_prompt(
        hass,
        _options(),
        exposed_entities=[
            {
                "entity_id": "light.bedroom",
                "name": "Bedroom Lamp",
                "state": "on",
                "aliases": [],
            }
        ],
        current_device_id=None,
        user_input=SimpleNamespace(text="not serialized"),
        skills=[],
        memories=[_memory()],
        temporary_memories=[_temporary()],
        knowledge_available=True,
    )

    expected_keys = [
        "persistent_memory_instructions",
        "temporary_memory_instructions",
        "temporary_memory_search_instructions",
        "knowledge_instructions",
        "archive_instructions",
        "conditional_continuation_instructions",
        "user_prompt",
        "current_datetime_context",
        "exposed_entities_context",
        "persistent_memory_context",
        "temporary_memory_context",
    ]
    assert [section.key for section in result.sections] == expected_keys
    assert "USER-BEGIN\nCurrent Home / on\nUSER-END" in result.text
    assert result.text.index("USER-BEGIN") < result.text.index("USER-END")
    assert result.text.index("## Persistent memory") < result.text.index("USER-BEGIN")
    assert result.text.index("USER-END") < result.text.index("## Current date and time")
    assert result.text.index("## Current date and time") < result.text.index(
        "## Available Devices"
    )
    assert "entity_id,name,state,aliases" in result.text
    assert "area_id=" in result.text
    assert result.text.index("## Knowledge Library") < result.text.index(
        "Potentially relevant local memories"
    )
    assert result.text.index("Retained conversation archive") < result.text.index(
        "Current temporary context"
    )


@pytest.mark.parametrize("search_enabled", [False, True])
@pytest.mark.parametrize("session_state", ["missing", "writable", "read-only", "transient"])
def test_retention_guidance_matches_available_tools(hass, search_enabled, session_state):
    from custom_components.extended_openai_conversation_responses import (
        conversation as runtime,
    )
    from tests.test_runtime_readiness import _agent

    options = normalize_agent_config({
        "prompt": "BASE",
        "temporary_memory": "eager",
        "voice_scope_policy": "unretained",
        "archive_enabled": True,
        "archive_model_search_enabled": search_enabled,
        "current_datetime_enabled": False,
        "exposed_entities_enabled": False,
    })
    agent = _agent(
        hass, SimpleNamespace(entry_id="entry"),
        SimpleNamespace(subentry_id="agent", data=options),
    )
    agent._temporary_memory = object()
    if session_state in {"read-only", "transient"}:
        agent._archive.needs_storage_repair = session_state == "read-only"
        agent._set_subsystem_status("archive", True, OSError("storage unavailable"))
    token = runtime._ACTIVE_TURN.set(runtime.ConversationTurnContext(
        archive=("key", "session") if session_state != "missing" else None,
    ))
    try:
        context = SimpleNamespace(device_id="kitchen")
        prompt = agent._build_system_prompt([], context, None)
        tools = {item["spec"]["name"] for item in agent._get_function_tools()}
    finally:
        runtime._ACTIVE_TURN.reset(token)

    assert "Silently store concise facts" not in prompt
    assert not any(name.startswith("temporary_memory_") for name in tools)
    assert ("Search it only when" in prompt) is search_enabled
    assert ("conversation_search" in tools) is search_enabled
    controls_available = session_state in {"writable", "transient"}
    assert ("privacy/deletion tools" in prompt) is controls_available
    assert ("conversation_private" in tools) is controls_available


@pytest.mark.parametrize("loaded", [False, True])
def test_live_persistent_memory_guidance_and_tools_require_manager(hass, loaded):
    from tests.test_runtime_readiness import _agent

    options = normalize_agent_config({
        CONF_PROMPT: "BASE",
        CONF_MEMORY_MODE: MEMORY_MODE_AUTOMATIC,
        CONF_CURRENT_DATETIME_ENABLED: False,
        CONF_EXPOSED_ENTITIES_ENABLED: False,
    })
    agent = _agent(hass, SimpleNamespace(entry_id="entry"), SimpleNamespace(data=options))
    agent._memory = object() if loaded else None
    context = SimpleNamespace(device_id=None)
    prompt = agent._build_system_prompt([], context, None)
    tools = {tool["spec"]["name"] for tool in agent._get_function_tools()}
    assert ("Personal mode: Automatic" in prompt) is loaded
    assert ("memory_add" in tools) is loaded
    assert ("memory_search" in tools) is loaded


@pytest.mark.parametrize("admitted_tool_names", [None, frozenset()], ids=["configured-budget", "round-admission"])
def test_zero_budget_omits_tool_guidance_but_keeps_memory_context(hass, admitted_tool_names):
    result = render_effective_prompt(
        hass, {
            CONF_PROMPT: "BASE",
            CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION: 0 if admitted_tool_names is None else 5,
            CONF_MEMORY_MODE: MEMORY_MODE_AUTOMATIC,
            CONF_TEMPORARY_MEMORY: TEMPORARY_MEMORY_BALANCED,
            CONF_ARCHIVE_ENABLED: True,
            CONF_CURRENT_DATETIME_ENABLED: False,
            CONF_EXPOSED_ENTITIES_ENABLED: False,
        },
        exposed_entities=[], current_device_id=None, user_input=None, skills=[],
        memories=[_memory()], temporary_memories=[_temporary()], knowledge_available=True,
        admitted_tool_names=admitted_tool_names,
    )
    keys = {section.key for section in result.sections}
    assert {"persistent_memory_context", "temporary_memory_context"} <= keys
    assert not {
        "persistent_memory_instructions", "temporary_memory_instructions",
        "archive_instructions", "knowledge_instructions",
    } & keys


def _entity_context() -> list[dict]:
    return [
        {
            "entity_id": "light.bedroom",
            "name": "Bedroom Lamp",
            "state": "on",
            "aliases": [],
        }
    ]


def test_generated_context_toggles_and_custom_templates(hass) -> None:
    """Date/device blocks are independent and custom formatting stays late."""
    options = agent_config_defaults()
    options[CONF_PROMPT] = "USER BLOCK"
    options[CONF_CURRENT_DATETIME_TEMPLATE] = "## Clock\nLOCAL TIME"
    options[CONF_EXPOSED_ENTITIES_TEMPLATE] = (
        "## Devices\n{{ exposed_entities[0].name }}={{ exposed_entities[0].state }}"
    )
    entities = [{"name": "Lamp", "state": "on"}]
    result = render_effective_prompt(
        hass,
        options,
        exposed_entities=entities,
        current_device_id=None,
        user_input=None,
        skills=[],
    )
    assert "USER BLOCK\n## Clock\nLOCAL TIME\n## Devices\nLamp=on" in result.text

    options[CONF_CURRENT_DATETIME_ENABLED] = False
    result = render_effective_prompt(
        hass,
        options,
        exposed_entities=entities,
        current_device_id=None,
        user_input=None,
        skills=[],
    )
    assert "LOCAL TIME" not in result.text
    assert "Lamp=on" in result.text

    options[CONF_EXPOSED_ENTITIES_ENABLED] = False
    result = render_effective_prompt(
        hass,
        options,
        exposed_entities=entities,
        current_device_id=None,
        user_input=None,
        skills=[],
    )
    assert "Lamp=on" not in result.text


def test_invalid_custom_context_template_is_rejected_cleanly() -> None:
    """Custom overrides are syntax-validated before save."""
    with pytest.raises(AgentConfigError, match="invalid template"):
        normalize_agent_config({CONF_CURRENT_DATETIME_TEMPLATE: "{% if %}"})


@pytest.mark.parametrize("skill_loader_enabled", [None, False, True])
async def test_preview_matches_production_builder_without_user_or_history(
    hass, monkeypatch, skill_loader_enabled,
) -> None:
    _setup_area_template_registries(hass)
    """Preview and live execution share the same renderer and baseline assembly."""
    hass.config.location_name = "Current Home"
    hass.config.time_zone = "Europe/Dublin"
    options = _options()
    options[CONF_KNOWLEDGE_ENABLED] = False
    options[CONF_ARCHIVE_ENABLED] = False
    options[CONF_TEMPORARY_MEMORY] = "off"
    options[CONF_CURRENT_DATETIME_TEMPLATE] = "## Current date and time\nfixed"
    skill_manager = SimpleNamespace(
        get_all_skills=lambda: [SimpleNamespace(name="weather", description="Local forecast")]
    )
    if skill_loader_enabled is not None:
        options[CONF_SKILLS] = ["weather"]
        loader = next(
            tool for tool in DEFAULT_CONF_FUNCTION_TOOLS
            if tool["spec"]["name"] == "load_skill"
        )
        options[CONF_FUNCTION_TOOLS] = yaml.safe_dump(
            [{**loader, "enabled": skill_loader_enabled}]
        )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.skills.SkillManager.get_loaded_instance",
        lambda: skill_manager,
    )
    subentry = SimpleNamespace(subentry_id="agent-1", data=options)
    entry = SimpleNamespace(entry_id="entry-1")
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.management_request_preview.get_exposed_entities",
        lambda _hass: _entity_context(),
    )

    entity = ExtendedOpenAIAgentEntity.__new__(ExtendedOpenAIAgentEntity)
    entity.hass = hass
    entity.subentry = subentry
    entity.skill_manager = skill_manager
    entity._knowledge = None
    entity._memory = object()
    production = entity._build_system_prompt(
        _entity_context(),
        SimpleNamespace(device_id=None),
        None,
    )
    preview = await async_preview_effective_request(
        hass, entry, subentry, options, "admin"
    )

    assert preview["prompt"] == production
    assert ("weather: Local forecast" in production) is (skill_loader_enabled is True)
    assert "not serialized" not in preview["prompt"]
    assert any("conversation history are excluded" in note for note in preview["notes"])
    function_tools = next(
        section["content"]
        for section in preview["sections"]
        if section["key"] == "function_tools"
    )
    assert '"name":"bash"' not in function_tools
    assert preview["function_group_savings"]["characters"] == 0


@pytest.mark.parametrize("status", ["failed", "healthy", "disabled", "read-only"])
async def test_preview_observes_retained_storage_failure_without_loading_it(
    hass, monkeypatch, status,
):
    _setup_area_template_registries(hass)
    options = _options()
    options.update({
        CONF_PROMPT: "BASE",
        CONF_ARCHIVE_MODEL_SEARCH_ENABLED: True,
        CONF_KNOWLEDGE_ENABLED: False,
        CONF_TEMPORARY_MEMORY: "off",
        CONF_EXPOSED_ENTITIES_ENABLED: False,
    })
    entry = SimpleNamespace(entry_id="entry", data={})
    subentry = SimpleNamespace(subentry_id="assistant", data=options)
    hass.data[SUBSYSTEM_STATUS_KEY] = {
        ("entry", "assistant"): {
            "archive": (
                {"status": "failed", "read_available": True}
                if status == "read-only" else {"status": status}
            ),
            "persistent_memory": {"status": status},
        },
        ("entry", "other-assistant"): {"archive": {"status": "failed"}},
    }
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.management_request_preview.get_exposed_entities",
        lambda _hass: [],
    )
    result = await async_preview_effective_request(hass, entry, subentry, options, "admin")
    tools = next(section["content"] for section in result["sections"] if section["key"] == "integration_tools")
    assert ('"conversation_search"' in tools) is (status != "failed")
    assert ('"memory_search"' in tools) is (status != "failed")
    assert ("Retained conversation archive" in result["prompt"]) is (status != "failed")
    assert any("Conversation Archive is unavailable" in note for note in result["notes"]) is (status == "failed")
    assert any("cannot currently write sessions" in note for note in result["notes"]) is (status == "read-only")
    assert ('"conversation_private"' in tools) is (status not in {"failed", "read-only"})
    assert ("Use the privacy/deletion tools" in result["prompt"]) is (status not in {"failed", "read-only"})
    assert any("Persistent Memory is unavailable" in note for note in result["notes"]) is (status == "failed")


async def test_preview_uses_retained_memory_readiness_before_status_refresh(
    hass, monkeypatch
):
    _setup_area_template_registries(hass)
    options = _options()
    options[CONF_PROMPT] = "BASE"
    options[CONF_KNOWLEDGE_ENABLED] = False
    entry = SimpleNamespace(entry_id="entry", data={})
    subentry = SimpleNamespace(subentry_id="assistant", data=options)
    persistent_store = SimpleNamespace(async_load=AsyncMock(return_value=None))
    temporary_store = SimpleNamespace(async_load=AsyncMock(return_value=None))
    memory = PersistentMemory(persistent_store)
    temporary = TemporaryMemory(temporary_store)
    hass.data[SUBSYSTEM_STATUS_KEY] = {
        ("entry", "assistant"): {
            "persistent_memory": {"status": "healthy"},
            "temporary_memory": {"status": "healthy"},
        }
    }
    preview_module = "custom_components.extended_openai_conversation_responses.management_request_preview"
    monkeypatch.setattr(f"{preview_module}.get_loaded_memory", lambda *_args: memory)
    monkeypatch.setattr(
        f"{preview_module}.get_loaded_temporary_memory", lambda *_args: temporary
    )
    monkeypatch.setattr(f"{preview_module}.get_exposed_entities", lambda _hass: [])

    def tool_payload(result):
        return next(
            section["content"]
            for section in result["sections"]
            if section["key"] == "integration_tools"
        )

    result = await async_preview_effective_request(
        hass, entry, subentry, options, "admin"
    )
    assert '"memory_search"' not in tool_payload(result)
    assert '"temporary_memory_add"' not in tool_payload(result)
    persistent_store.async_load.assert_not_awaited()
    temporary_store.async_load.assert_not_awaited()

    await memory.async_initialize()
    await temporary.async_initialize()
    result = await async_preview_effective_request(
        hass, entry, subentry, options, "admin"
    )
    assert '"memory_search"' in tool_payload(result)
    assert '"temporary_memory_add"' in tool_payload(result)


async def test_preview_reads_temporary_context_without_mutation(
    hass, monkeypatch
) -> None:
    _setup_area_template_registries(hass)
    """Preview uses the read-only active snapshot and does not invoke mutation APIs."""
    hass.config.location_name = "Current Home"
    hass.config.time_zone = "Europe/Dublin"
    options = _options()
    options[CONF_CONVERSATION_CONTINUITY] = CONVERSATION_CONTINUITY_USER
    options[CONF_KNOWLEDGE_ENABLED] = False
    manager = SimpleNamespace(
        async_active_snapshot=AsyncMock(return_value=[_temporary()]),
        async_active=AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.management_request_preview.get_loaded_temporary_memory",
        lambda *_args: manager,
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.management_request_preview.get_exposed_entities",
        lambda _hass: _entity_context(),
    )

    result = await async_preview_effective_request(
        hass,
        SimpleNamespace(entry_id="entry-1"),
        SimpleNamespace(subentry_id="agent-1"),
        options,
        "admin",
    )

    manager.async_active_snapshot.assert_awaited_once_with(
        "user:admin", owner_scope_id="user:admin"
    )
    manager.async_active.assert_not_awaited()
    assert "A delivery is due today" in result["prompt"]


async def test_preview_reads_stored_temporary_context_before_manager_load(
    hass, monkeypatch
) -> None:
    _setup_area_template_registries(hass)
    """An unsaved enablement draft uses a read-only storage snapshot."""
    hass.config.location_name = "Current Home"
    hass.config.time_zone = "Europe/Dublin"
    options = _options()
    options[CONF_CONVERSATION_CONTINUITY] = CONVERSATION_CONTINUITY_USER
    options[CONF_KNOWLEDGE_ENABLED] = False
    read_snapshot = AsyncMock(return_value=[_temporary()])
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.management_request_preview.get_loaded_temporary_memory",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.management_request_preview.async_read_temporary_memory_snapshot",
        read_snapshot,
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.management_request_preview.get_exposed_entities",
        lambda _hass: _entity_context(),
    )

    result = await async_preview_effective_request(
        hass,
        SimpleNamespace(entry_id="entry-1"),
        SimpleNamespace(subentry_id="agent-1"),
        options,
        "admin",
    )

    read_snapshot.assert_awaited_once_with(
        hass, "entry-1", "agent-1", "user:admin", owner_scope_id="user:admin"
    )
    assert "A delivery is due today" in result["prompt"]


async def test_preview_render_failure_is_controlled(hass, monkeypatch) -> None:
    """Template failures become concise management errors without saving config."""
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.management_request_preview.get_exposed_entities",
        lambda _hass: [],
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.management_request_preview.render_effective_prompt",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ValueError("bad template")),
    )

    with pytest.raises(
        HomeAssistantError,
        match="The effective request could not be assembled: bad template",
    ):
        await async_preview_effective_request(
            hass,
            SimpleNamespace(entry_id="entry-1"),
            SimpleNamespace(subentry_id="agent-1"),
            agent_config_defaults(),
            "admin",
        )


async def test_effective_request_preview_allows_text_only_route_at_zero_budget(
    hass, monkeypatch
) -> None:
    options = agent_config_defaults()
    options.update(
        {
            CONF_CHAT_MODEL: "gpt-6.1-sol",
            CONF_API_MODE: "chat_completions",
            CONF_WEB_SEARCH: False,
            CONF_FUNCTION_TOOLS: "[]",
            CONF_FUNCTION_GROUPS: [],
            CONF_EXPOSED_ENTITIES_ENABLED: False,
            CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION: 0,
        }
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.management_request_preview.get_exposed_entities",
        lambda _hass: [],
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.management_request_preview.render_effective_prompt",
        lambda *_args, **_kwargs: SimpleNamespace(text="BASE", sections=[]),
    )

    result = await async_preview_effective_request(
        hass,
        SimpleNamespace(entry_id="entry-1", data={}),
        SimpleNamespace(subentry_id="agent-1"),
        options,
        "admin",
    )

    sections = {section["key"]: section for section in result["sections"]}
    assert '"api_mode":"chat_completions"' in sections["request_settings"]["content"]
    assert "start_fresh_conversation" not in sections["integration_tools"]["content"]


async def test_effective_request_preview_rejects_text_only_route_when_finalizer_needs_tools(
    hass, monkeypatch
) -> None:
    options = agent_config_defaults()
    options.update(
        {
            CONF_CHAT_MODEL: "gpt-6.1-sol",
            CONF_API_MODE: "chat_completions",
            CONF_WEB_SEARCH: False,
            CONF_FUNCTION_TOOLS: "[]",
            CONF_FUNCTION_GROUPS: [],
            CONF_EXPOSED_ENTITIES_ENABLED: False,
            CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION: 0,
            CONF_CONTINUE_CONVERSATION: CONTINUE_CONVERSATION_CONDITIONAL,
        }
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.management_request_preview.get_exposed_entities",
        lambda _hass: [],
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.management_request_preview.render_effective_prompt",
        lambda *_args, **_kwargs: SimpleNamespace(text="BASE", sections=[]),
    )

    with pytest.raises(HomeAssistantError, match="function/tool calling"):
        await async_preview_effective_request(
            hass,
            SimpleNamespace(entry_id="entry-1", data={}),
            SimpleNamespace(subentry_id="agent-1"),
            options,
            "admin",
        )

    options[CONF_CHAT_MODEL] = "gpt-4o"
    result = await async_preview_effective_request(
        hass,
        SimpleNamespace(entry_id="entry-1", data={}),
        SimpleNamespace(subentry_id="agent-1"),
        options,
        "admin",
    )
    sections = {section["key"]: section["content"] for section in result["sections"]}
    assert sections["function_tools"] == sections["function_group_loader"] == "[]"
    [finalizer] = yaml.safe_load(sections["integration_tools"])
    assert finalizer["function"]["name"] == "set_continue_conversation"
    assert yaml.safe_load(sections["request_settings"])["tool_choice"] == "required"


async def test_effective_request_preview_uses_first_request_tool_assembly(
    hass, monkeypatch
) -> None:
    """Preview withholds on-demand schemas and reports exact local counts."""
    options = agent_config_defaults()
    options.update(
        {
            CONF_PROMPT: "BASE",
            CONF_API_MODE: "responses",
            CONF_CHAT_MODEL: "gpt-5.6-luna",
            CONF_WEB_SEARCH: True,
            CONF_ARCHIVE_ENABLED: False,
            CONF_CURRENT_DATETIME_ENABLED: False,
            CONF_EXPOSED_ENTITIES_ENABLED: False,
            CONF_FUNCTION_TOOLS: yaml.safe_dump(
                [
                    {
                        "spec": {
                            "name": "eager_tool",
                            "description": "Eager schema",
                            "parameters": {"type": "object", "properties": {}},
                        },
                        "function": {"type": "native", "name": "execute_service"},
                    },
                    {
                        "spec": {
                            "name": "demand_tool",
                            "description": "Large on-demand schema",
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "long_argument": {
                                        "type": "string",
                                        "description": "x" * 500,
                                    }
                                },
                            },
                        },
                        "function": {"type": "native", "name": "execute_service"},
                    },
                    {
                        "enabled": False,
                        "spec": {
                            "name": "disabled_tool",
                            "description": "Disabled",
                            "parameters": {"type": "object", "properties": {}},
                        },
                        "function": {"type": "native", "name": "execute_service"},
                    },
                ],
                sort_keys=False,
            ),
            CONF_FUNCTION_GROUPS: [
                {
                    "id": "demand",
                    "name": "Demand tools",
                    "description": "Load only when needed",
                    "loading_mode": "on_demand",
                    "functions": ["demand_tool", "disabled_tool"],
                }
            ],
        }
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.management_request_preview.get_exposed_entities",
        lambda _hass: [],
    )
    entry = SimpleNamespace(entry_id="entry-1", data={})
    subentry = SimpleNamespace(subentry_id="agent-1")
    result = await async_preview_effective_request(
        hass, entry, subentry, options, "admin"
    )

    sections = {section["key"]: section for section in result["sections"]}
    assert "eager_tool" in sections["function_tools"]["content"]
    assert "demand_tool" not in sections["function_tools"]["content"]
    assert "disabled_tool" not in "".join(
        section["content"] for section in result["sections"]
    )
    assert "load_function_groups" in sections["function_group_loader"]["content"]
    assert "web_search" in sections["provider_tools"]["content"]
    assert '"api_mode":"responses"' in sections["request_settings"]["content"]
    assert result["total_character_count"] == sum(
        section["character_count"] for section in result["sections"]
    )
    assert result["function_group_savings"]["characters"] > 0
    assert (
        result["function_group_savings"]["grouped_characters"]
        < result["function_group_savings"]["without_on_demand_grouping_characters"]
    )
    always_available = {
        **options,
        CONF_FUNCTION_GROUPS: [
            {**group, "loading_mode": "always"}
            for group in options[CONF_FUNCTION_GROUPS]
        ],
    }
    always_preview = await async_preview_effective_request(
        hass, entry, subentry, always_available, "admin"
    )
    assert (
        result["function_group_savings"]["without_on_demand_grouping_characters"]
        == always_preview["function_group_savings"]["grouped_characters"]
    )


@pytest.mark.parametrize(
    ("group_enabled", "budget"),
    [(False, 5), (True, 0)],
    ids=["disabled-group", "zero-budget"],
)
async def test_preview_counts_only_effective_tools_in_both_savings_estimates(
    hass, monkeypatch, group_enabled, budget
) -> None:
    options = agent_config_defaults()
    options.update(
        {
            CONF_PROMPT: "BASE",
            CONF_FUNCTION_TOOLS: yaml.safe_dump(
                [
                    {
                        "spec": {
                            "name": "held_tool",
                            "description": "This schema cannot be sent",
                            "parameters": {"type": "object", "properties": {}},
                        },
                        "function": {"type": "template", "value_template": "Done"},
                    }
                ]
            ),
            CONF_FUNCTION_GROUPS: [
                {
                    "id": "held",
                    "name": "Held tools",
                    "description": "For later use",
                    "enabled": group_enabled,
                    "loading_mode": "on_demand",
                    "functions": ["held_tool"],
                }
            ],
            CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION: budget,
            CONF_TEMPORARY_MEMORY: "off",
            CONF_CURRENT_DATETIME_ENABLED: False,
            CONF_EXPOSED_ENTITIES_ENABLED: False,
        }
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.management_request_preview.get_exposed_entities",
        lambda _hass: [],
    )
    result = await async_preview_effective_request(
        hass,
        SimpleNamespace(entry_id="entry-1", data={}),
        SimpleNamespace(subentry_id="agent-1"),
        options,
        "admin",
    )
    assert result["function_group_savings"] == {
        "characters": 0,
        "percent": 0,
        "grouped_characters": 2,
        "without_on_demand_grouping_characters": 2,
    }


@pytest.mark.parametrize("cached", [False, True], ids=["saved-store", "failed-manager"])
async def test_preview_degrades_when_temporary_memory_generation_is_damaged(hass, cached):
    from custom_components.extended_openai_conversation_responses.persistence_hardening import (
        StorageRepairRequired,
    )
    from custom_components.extended_openai_conversation_responses.temporary_memory import (
        _temporary_memory_store,
        async_get_temporary_memory,
    )

    options = _options()
    options.update({
        CONF_PROMPT: "BASE",
        CONF_KNOWLEDGE_ENABLED: False,
        CONF_TEMPORARY_MEMORY: TEMPORARY_MEMORY_BALANCED,
        CONF_EXPOSED_ENTITIES_ENABLED: False,
        CONF_CURRENT_DATETIME_ENABLED: False,
    })
    entry = SimpleNamespace(entry_id="entry-1", data={})
    subentry = SimpleNamespace(subentry_id="agent-1", data=options)
    store = _temporary_memory_store(hass, entry.entry_id, subentry.subentry_id)
    damaged = {"records": [None]}
    await store.async_save(damaged)
    if cached:
        with pytest.raises(StorageRepairRequired):
            await async_get_temporary_memory(hass, entry.entry_id, subentry.subentry_id)
        hass.data[SUBSYSTEM_STATUS_KEY] = {
            (entry.entry_id, subentry.subentry_id): {"temporary_memory": {"status": "failed"}}
        }

    result = await async_preview_effective_request(hass, entry, subentry, options, "admin")
    tools = next(section["content"] for section in result["sections"] if section["key"] == "integration_tools")
    assert "BASE" in result["prompt"]
    assert '"memory_search"' in tools
    assert "temporary_memory_" not in tools
    assert any("Temporary Memory is unavailable" in note for note in result["notes"])
    assert await store.async_load() == damaged
