"""The local support preview is a positive projection, never a debug export."""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    debug,
    diagnostics,
    request_diagnostics,
    support_report,
)
from custom_components.extended_openai_conversation_responses.const import (
    DEFAULT_CONF_FUNCTION_TOOLS,
    DOMAIN,
)
from custom_components.extended_openai_conversation_responses.execution_outcomes import (
    EffectReceipt,
    ExecutionAttempt,
)
from custom_components.extended_openai_conversation_responses.management_ui import (
    async_management_command,
)
from homeassistant.exceptions import HomeAssistantError

PRIVATE = "PRIVATE-NAME-ADDRESS-AND-KEY"
REQUEST = {
    "section": "diagnostics",
    "action": "support_preview",
    "entry_id": PRIVATE + "-entry",
    "subentry_id": PRIVATE + "-assistant",
}


@pytest.fixture
def assistant(hass):
    agent = SimpleNamespace(
        subentry_id=REQUEST["subentry_id"],
        subentry_type="conversation",
        title=PRIVATE,
        data={"chat_model": "gpt-4.1", "api_mode": "responses", "prompt": PRIVATE},
    )
    entry = SimpleNamespace(
        entry_id=REQUEST["entry_id"],
        domain=DOMAIN,
        title=PRIVATE,
        data={"api_key": PRIVATE},
        subentries={agent.subentry_id: agent},
    )
    hass.config_entries.async_get_entry.return_value = entry
    return entry, agent


async def _preview(hass, **options):
    report = await async_management_command(hass, PRIVATE, True, {**REQUEST, **options})
    assert PRIVATE not in json.dumps(report)
    return report


async def test_permission_before_lookup_and_explicit_boolean_only(hass, assistant):
    with pytest.raises(HomeAssistantError, match="Administrator"):
        await async_management_command(hass, PRIVATE, False, REQUEST)
    hass.config_entries.async_get_entry.assert_not_called()
    for bad in [None, 1, "true", [], {}, PRIVATE]:
        with pytest.raises(HomeAssistantError, match="request summary"):
            await _preview(hass, settings={"include_debug": bad})
    for bad_settings in [None, [], {"extra": PRIVATE}]:
        with pytest.raises(HomeAssistantError, match="request summary"):
            await _preview(hass, settings=bad_settings)
    assistant[1].subentry_type = "ai_task_data"
    with pytest.raises(HomeAssistantError, match="Conversation agent"):
        await _preview(hass)


async def test_saved_settings_are_local_and_content_free(hass, assistant, monkeypatch):
    entry, agent = assistant
    dump = AsyncMock(side_effect=AssertionError)
    monkeypatch.setattr(diagnostics, "async_get_config_entry_diagnostics", dump)
    peek = Mock(side_effect=AssertionError)
    monkeypatch.setattr(support_report, "latest_capture_status", peek)
    assert await _preview(hass) == {
        "schema": 1,
        "assistant": "conversation",
        "integration": str(support_report.EOAI_VERSION),
        "core": support_report.HA_VERSION,
        "sdk": support_report.SDK_VERSION,
        "provider": "openai",
        "catalogue_model": True,
        "configured_api": "responses",
        "effective_api": "responses",
        "read_only": False,
        "definitions": len(DEFAULT_CONF_FUNCTION_TOOLS),
    }
    entry.data["base_url"] = "https://private.invalid/" + PRIVATE
    agent.data.update(
        chat_model=PRIVATE,
        api_mode="chat_completions",
        read_only=True,
        functions=f"- spec: {{name: {PRIVATE}}}\n  enabled: false",
    )
    report = await _preview(hass, settings={"include_debug": False})
    assert report["catalogue_model"] is False
    assert report["provider"] == "compatible"
    assert report["read_only"] is True
    assert report["definitions"] == 1
    assert report["configured_api"] == "chat_completions"
    assert "capture" not in report
    peek.assert_not_called()
    dump.assert_not_called()


async def test_private_alias_broken_settings_and_local_build_names(
    hass, assistant, monkeypatch
):
    entry, agent = assistant
    entry.data.update(
        api_provider="azure", base_url="https://private.openai.azure.com/"
    )
    agent.data.update(chat_model=PRIVATE, api_mode=PRIVATE, functions=f"[{PRIVATE}")
    monkeypatch.setattr(support_report, "SDK_VERSION", "3.1.1+" + PRIVATE)
    monkeypatch.setattr(support_report, "HA_VERSION", "2027.1.0.dev0")
    report = await _preview(hass)
    assert report["provider"] == "azure"
    assert report["definitions"] is None
    assert report["catalogue_model"] is False
    assert report["configured_api"] is report["effective_api"] is report["sdk"] is None
    assert report["core"] == "2027.1.0.dev0"
    agent.data.update(functions="[]", api_mode="auto")
    assert (await _preview(hass))["definitions"] == 0
    agent.data["functions"] = "not a list"
    assert (await _preview(hass))["definitions"] is None
    assert support_report._version("2026.1.0b1") == "2026.1.0b1"
    assert support_report._version("7.0.0rc2") == "7.0.0rc2"
    assert support_report._version("7.0.0\n") is None


@pytest.mark.parametrize("target", ["entry", "parent", "agent", "data"])
async def test_concurrent_replacement_never_mixes_revisions(hass, assistant, target):
    entry, agent = assistant

    async def replaced(func, *args):
        count = func(*args)
        if target == "entry":
            hass.config_entries.async_get_entry.return_value = None
        elif target == "parent":
            entry.data = dict(entry.data)
        elif target == "agent":
            entry.subentries.clear()
        else:
            agent.data = dict(agent.data)
        return count

    hass.async_add_executor_job.side_effect = replaced
    with pytest.raises(HomeAssistantError, match="Preview the report again"):
        await _preview(hass, settings={"include_debug": True})


def _start(manager, agent=REQUEST["subentry_id"]):
    return manager.begin(
        entry_id=REQUEST["entry_id"],
        subentry_id=agent,
        user_input={"text": PRIVATE},
        incoming_conversation_id=PRIVATE,
        credential=PRIVATE,
    )


async def test_opt_in_reads_only_latest_finished_capture_for_this_assistant(
    hass, assistant, monkeypatch
):
    entry, agent = assistant
    other = debug.get_debug_manager(hass, entry.entry_id, "someone else")
    other.finish(_start(other, "someone else"), successful=True)
    opt_in = {"include_debug": True}
    assert (await _preview(hass, settings=opt_in))["capture"] is None
    assert (entry.entry_id, agent.subentry_id) not in hass.data[debug._DEBUG_MANAGERS]
    manager = debug.get_debug_manager(hass, entry.entry_id, agent.subentry_id)
    active = _start(manager)
    assert (await _preview(hass, settings=opt_in))["capture"] is None
    active.record_phase("provider_response", {"answer": PRIVATE})
    active.record_phase("function_tool_execution", {"details": PRIVATE})
    for states in [["completed", "rejected"], []]:
        receipts = [
            EffectReceipt(PRIVATE, i, (i,), "ha_service", PRIVATE, outcome)
            for i, outcome in enumerate(states)
        ]
        request_diagnostics.record_tool_execution(
            active,
            {"spec": {"name": PRIVATE}},
            SimpleNamespace(id=PRIVATE, tool_args={"home": PRIVATE}),
            time.monotonic(),
            True,
            {"result": PRIVATE},
            execution=ExecutionAttempt(None, None, {}, receipts=receipts),
        )
    manager.finish(active, successful=False, error=ValueError(PRIVATE))
    assert active.phase == "completed"
    monkeypatch.setattr(debug.DebugTrace, "run_dict", Mock(side_effect=AssertionError))
    assert "capture" not in await _preview(hass)
    assert (await _preview(hass, settings=opt_in))["capture"] == {
        "incomplete": active.is_capture_incomplete,
        "result": "failed",
        "phase": "function_tool_execution",
        "effect": "partial",
    }
    cancelled = _start(manager)
    assert (await _preview(hass, settings=opt_in))["capture"]["result"] == "failed"
    cancelled.capture_incomplete = True
    cancelled.record_phase(PRIVATE)
    cancelled.memory[request_diagnostics._INTERNAL_TOOL_CALLS] = [
        {"effect_outcome": PRIVATE}
    ]
    manager.finish(cancelled, successful=False, error=asyncio.CancelledError())
    assert (await _preview(hass, settings=opt_in))["capture"] == {
        "incomplete": True,
        "result": "cancelled",
        "phase": None,
        "effect": None,
    }
    manager.finish(_start(manager), successful=True)
    assert (await _preview(hass, settings=opt_in))["capture"] == {
        "incomplete": False,
        "result": "succeeded",
        "phase": None,
        "effect": None,
    }
    manager.clear()
    assert (await _preview(hass, settings=opt_in))["capture"] is None


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("_closed", False),
        ("_invalidated", True),
        ("entry_id", "wrong"),
        ("subentry_id", "wrong"),
    ],
)
async def test_discarded_or_wrong_capture_is_never_used(
    hass, assistant, attribute, value
):
    entry, agent = assistant
    manager = debug.get_debug_manager(hass, entry.entry_id, agent.subentry_id)
    run = _start(manager)
    manager.finish(run, successful=True)
    setattr(run, attribute, value)
    assert (await _preview(hass, settings={"include_debug": True}))["capture"] is None
