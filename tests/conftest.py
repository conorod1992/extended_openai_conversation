"""Fixtures for extended_openai_conversation_responses tests."""

import asyncio
from collections.abc import Iterator
from functools import wraps
from inspect import signature
from pathlib import Path
import sys
from threading import get_ident
from unittest.mock import DEFAULT, AsyncMock, MagicMock

# Add config directory to path for custom_components imports
config_dir = Path(__file__).parent.parent
if str(config_dir) not in sys.path:
    sys.path.insert(0, str(config_dir))

import pytest  # noqa: E402

from homeassistant.components import conversation  # noqa: E402
from homeassistant.helpers import config_validation as cv, llm  # noqa: E402
from homeassistant.helpers.template import TemplateEnvironment  # noqa: E402


@pytest.fixture(autouse=True)
def direct_backend_system_caller():
    """Direct backend probes are intentional userless calls, not HA requests.

    Missing-authority tests use a fresh contextvars.Context so this fixture
    cannot satisfy their prerequisite. Request-entry tests still bind and check
    their real caller rather than inheriting this system actor.
    """
    from custom_components.extended_openai_conversation_responses.ha_permissions import (
        bind_active_ha_context,
    )

    with bind_active_ha_context(None):
        yield


@pytest.fixture(autouse=True)
def mock_ha_action_owners(monkeypatch):
    """Unit HA doubles do not include registries or service ownership records."""
    from custom_components.extended_openai_conversation_responses import ha_actions

    monkeypatch.setattr(ha_actions, "_target_identity", lambda *_: ())
    monkeypatch.setattr(ha_actions, "_service_identity", lambda *_: None)

# Home Assistant dev changed ToolResultContent(tool_result=...) to
# ToolResultContent(result=llm.ToolResult(...)). Keep legacy unit-test fixtures
# valid on both APIs without replacing the class or changing isinstance checks.
if "result" in signature(conversation.ToolResultContent).parameters:
    _tool_result_content_init = conversation.ToolResultContent.__init__

    @wraps(_tool_result_content_init)
    def _compat_tool_result_content_init(self, *args, **kwargs):
        if "tool_result" in kwargs and "result" not in kwargs:
            kwargs["result"] = llm.ToolResult(data=kwargs.pop("tool_result"))
        _tool_result_content_init(self, *args, **kwargs)

    conversation.ToolResultContent.__init__ = _compat_tool_result_content_init


@pytest.fixture
def llm_component():
    """Only platform tests require the LLM integration introduced in Core 2026.8."""
    from homeassistant.const import MAJOR_VERSION, MINOR_VERSION

    if (MAJOR_VERSION, MINOR_VERSION) < (2026, 8):
        pytest.skip("This HA release provides LLM helpers without platform discovery")
    from homeassistant.components import llm as component

    return component


@pytest.fixture
def hass(tmp_path: Path, monkeypatch) -> Iterator[MagicMock]:
    """Mock Home Assistant instance."""
    hass = MagicMock()
    # Create extended_openai_conversation_responses directory in tmp_path
    workdir = tmp_path / "extended_openai_conversation_responses"
    workdir.mkdir(parents=True, exist_ok=True)
    hass.config.config_dir = str(tmp_path)
    hass.config.time_zone = "UTC"
    hass.config.path.side_effect = lambda *parts: str(tmp_path.joinpath(*parts))
    hass.states = MagicMock()
    hass.states.get = MagicMock(return_value=MagicMock(state="on"))
    hass.states.async_all = MagicMock(return_value=[])
    hass.config_entries.async_wait_initialized = AsyncMock()
    def create_chat_log_task(coro, *, name=None, **kwargs):
        # The native stream needs its reader and tool workers. Other mocked
        # subsystems retain independent control of when their workers run.
        if name and name.startswith(("chat_log_stream_", "llm_tool_")):
            return asyncio.create_task(coro, name=name, **kwargs)
        return DEFAULT

    hass.async_create_task.side_effect = create_chat_log_task
    hass.async_create_background_task.side_effect = (
        lambda coro, name, **_kwargs: asyncio.create_task(coro, name=name)
    )
    hass.services = MagicMock()
    hass.services.has_service = MagicMock(return_value=True)
    hass.services.async_call = AsyncMock()
    hass.auth = MagicMock()
    hass.auth.async_get_user = AsyncMock(return_value=MagicMock(name="Test User", is_active=True))
    hass.bus = MagicMock()
    hass.bus.async_fire = MagicMock()

    # Create a minimal template environment for rendering
    template_env = TemplateEnvironment(hass, limited=False, strict=False)
    hass.data = {
        "template.environment": template_env,
        "template.environment_limited": template_env,
        "template.environment_strict": template_env,
    }

    # For async_add_executor_job - run the function directly
    async def run_executor_job(func, *args):
        return func(*args)

    hass.async_add_executor_job = AsyncMock(side_effect=run_executor_job)
    # Core only awaits the import executor on a cold lookup. A plain MagicMock
    # hides this path when an earlier test already imported the integration.
    # Concurrent requests also share the future created by Core's import cache.
    hass.async_add_import_executor_job = asyncio.to_thread
    hass.loop.create_future = lambda: asyncio.get_running_loop().create_future()

    # Provide Core only to the fixture's thread. A direct write to the schema
    # validator's thread-local storage leaks into later tests without hass.
    from custom_components.extended_openai_conversation_responses import agent_config

    owner = get_ident()

    def on_owner_thread(lookup):
        # A real worker may have its own validation context. Do not lend it
        # the loop's Home Assistant instance or the loop's tool cache.
        return lambda: hass if get_ident() == owner else lookup()

    for module in (agent_config, cv):
        monkeypatch.setattr(
            module,
            "async_get_hass_or_none",
            on_owner_thread(module.async_get_hass_or_none),
        )

    yield hass

    # This double never fires HA's stop event. Release any native staging
    # lock after the test has inspected its files and completed its workers.
    from custom_components.extended_openai_conversation_responses import (
        transfer_staging,
    )

    if (owner_task := hass.data.get(transfer_staging._OWNER_KEY)) is not None:
        owner_task.result().close()


@pytest.fixture
def llm_context() -> MagicMock:
    """Mock LLM context."""
    context = MagicMock()
    context.context = MagicMock()
    context.context.user_id = "test_user_id"
    return context


@pytest.fixture
def exposed_entities() -> list:
    """Sample exposed entities."""
    return [
        {
            "entity_id": "light.living_room",
            "name": "Living Room",
            "state": "on",
            "aliases": [],
        },
        {
            "entity_id": "switch.kitchen",
            "name": "Kitchen",
            "state": "off",
            "aliases": [],
        },
        {
            "entity_id": "sensor.temperature",
            "name": "Temperature",
            "state": "22.5",
            "aliases": ["temp"],
        },
        {
            "entity_id": "sensor.humidity",
            "name": "Humidity",
            "state": "45",
            "aliases": [],
        },
    ]


@pytest.fixture
def temp_db_path(tmp_path: Path) -> Path:
    """Create temporary SQLite database for testing."""
    import sqlite3

    db_path = tmp_path / "test.db"
    conn = sqlite3.connect(str(db_path))
    cursor = conn.cursor()

    # Create test table
    cursor.execute("""
        CREATE TABLE states (
            entity_id TEXT,
            state TEXT,
            last_updated TEXT
        )
    """)

    # Insert test data
    cursor.executemany(
        "INSERT INTO states VALUES (?, ?, ?)",
        [
            ("light.living_room", "on", "2024-01-01 12:00:00"),
            ("switch.kitchen", "off", "2024-01-01 12:00:00"),
            ("sensor.temperature", "22.5", "2024-01-01 12:00:00"),
        ],
    )
    conn.commit()
    conn.close()

    return db_path


@pytest.fixture
def management_agent(hass, monkeypatch):
    """Select one mutable agent for Management command contract tests."""
    from types import SimpleNamespace

    from custom_components.extended_openai_conversation_responses import management_ui
    from custom_components.extended_openai_conversation_responses.agent_config import (
        agent_config_defaults,
    )
    from custom_components.extended_openai_conversation_responses.const import DOMAIN

    subentry = SimpleNamespace(
        subentry_id="agent-1",
        subentry_type="conversation",
        title="Jarvis",
        data=agent_config_defaults(),
    )
    entry = SimpleNamespace(
        entry_id="entry-1",
        domain=DOMAIN,
        title="Provider",
        data={},
        subentries={subentry.subentry_id: subentry},
    )
    monkeypatch.setattr(management_ui, "entry_and_agent", lambda *_: (entry, subentry))

    def update(selected_entry, selected_subentry, *, data, title=None):
        assert selected_entry is entry and selected_subentry is subentry
        subentry.data = data
        if title is not None:
            subentry.title = title

    hass.config_entries.async_update_subentry.side_effect = update
    hass.config_entries.async_get_entry.return_value = entry
    return entry, subentry


@pytest.fixture
def management_message(management_agent):
    """Build a request selecting the fixture's existing conversation agent."""
    entry, subentry = management_agent

    def message(section, action, **fields):
        return {
            "entry_id": entry.entry_id,
            "subentry_id": subentry.subentry_id,
            "section": section,
            "action": action,
            **fields,
        }

    return message


@pytest.fixture
def entry_agent(hass, monkeypatch):
    """Exercise the real entry owner with only its inner continuity work stubbed."""
    from types import SimpleNamespace
    from custom_components.extended_openai_conversation_responses import conversation

    agent = object.__new__(conversation.ExtendedOpenAIAgentEntity)
    agent.hass = hass
    agent.entry = SimpleNamespace(entry_id="entry", data={})
    agent.subentry = SimpleNamespace(subentry_id="agent", data={})
    agent._async_process_with_continuity = AsyncMock(return_value="processed")
    monkeypatch.setattr(conversation, "async_reconcile_runtime_configuration", AsyncMock())
    return agent


@pytest.fixture
def entry_input():
    """A caller-owned request with both satellite and device-registry metadata."""
    from types import SimpleNamespace
    from homeassistant.core import Context

    request = SimpleNamespace(
        text="hello", language="en", context=Context(), conversation_id=None,
        device_id="device-registry-id", satellite_id="assist_satellite.kitchen",
    )
    request.as_llm_context = lambda _domain: SimpleNamespace(context=request.context)
    return request
