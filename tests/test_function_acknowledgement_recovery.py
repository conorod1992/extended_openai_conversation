"""Function acknowledgements retain authority across Rule/storage failures."""

import asyncio
from copy import deepcopy
from inspect import unwrap
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from tests.ha_store_test_helpers import disk_write_boundary
import yaml

from custom_components.extended_openai_conversation_responses import management_ui as ui
from custom_components.extended_openai_conversation_responses.request_rules import (
    STORAGE_VERSION,
    RequestRules,
    RequestRuleStore,
)
from tests.test_request_rules import local_rule
from tests.test_save_validation_reuse import _hass_with_agent


@pytest.fixture
async def function_agent(hass, monkeypatch):
    _, entry, subentry = _hass_with_agent()
    monkeypatch.setattr(ui, "entry_and_agent", lambda *_: (entry, subentry))

    def apply(_entry, _subentry, *, data, **_):
        subentry.data = deepcopy(data)

    hass.config_entries.async_update_subentry.side_effect = apply
    store = RequestRuleStore(hass, STORAGE_VERSION, "rename-rules")
    rules = RequestRules(store)
    await rules.async_initialize()
    rule = local_rule("Invoke probe")
    rule["action"]["actions"] = [
        {
            "action": "extended_openai_conversation_responses.call_function",
            "data": {"function": "native_probe", "arguments": {}},
        }
    ]
    await rules.async_create(rule)
    monkeypatch.setattr(ui, "async_get_request_rules", AsyncMock(return_value=rules))
    return hass, entry, subentry, rules, store


async def send(agent, action, *, section="tools", **extra):
    hass, entry, subentry, *_ = agent
    connection = SimpleNamespace(
        user=SimpleNamespace(id="admin", is_admin=True),
        send_error=Mock(),
        send_result=Mock(),
    )
    omit_revision = extra.pop("omit_revision", False)
    message = {
        "id": 1,
        "section": section,
        "action": action,
        "entry_id": entry.entry_id,
        "subentry_id": subentry.subentry_id,
        "revision": ui.persisted_config_projection(subentry).revision,
        **extra,
    }
    if omit_revision:
        message.pop("revision")
    await unwrap(ui.websocket_management)(hass, connection, message)
    return connection


async def test_disable_prepares_references_before_committing(
    function_agent, monkeypatch
):
    hass, _, subentry, rules, _ = function_agent
    original = deepcopy(subentry.data)
    # A failed reference projection must not be a definite rejection *after*
    # disabling the tool. Keep the optional projection on the preparation side.
    monkeypatch.setattr(
        rules, "function_references", Mock(side_effect=ValueError("unavailable"))
    )
    reply = await send(
        function_agent, "set_enabled", name="native_probe", enabled=False
    )
    reply.send_result.assert_not_called()
    assert reply.send_error.call_args.args[1] == "invalid_request"
    assert subentry.data == original
    hass.config_entries.async_update_subentry.assert_not_called()
    monkeypatch.setattr(rules, "function_references", lambda _: [])
    next_reply = await send(
        function_agent, "set_enabled", name="native_probe", enabled=False
    )
    next_reply.send_error.assert_not_called()
    assert next_reply.send_result.call_args.args[1]["functions"][0]["enabled"] is False


@pytest.mark.parametrize("explicit_revision", [False, True])
async def test_disable_does_not_overwrite_a_change_during_reference_preparation(
    function_agent, monkeypatch, explicit_revision
):
    hass, _, subentry, rules, _ = function_agent
    original = deepcopy(subentry.data)

    async def references(*_):
        subentry.data = {**subentry.data, "prompt": "Newer user draft"}
        return rules, {"request_rules": [], "guest_mode": False}

    monkeypatch.setattr(ui, "_function_reference_state", references)
    extra = {} if explicit_revision else {"omit_revision": True}
    reply = await send(
        function_agent, "set_enabled", name="native_probe", enabled=False, **extra
    )
    assert reply.send_error.call_args.args[1] == "invalid_request"
    assert subentry.data == {**original, "prompt": "Newer user draft"}
    hass.config_entries.async_update_subentry.assert_not_called()


@pytest.mark.parametrize("fault", ["after_write", "unreadable", "concurrent"])
@pytest.mark.parametrize("route", ["normal", "repair"])
async def test_retained_rename_is_uncertain_through_websocket_and_next_action(
    function_agent,
    monkeypatch,
    fault,
    route,
):
    hass, _, subentry, _rules, store = function_agent
    writer, write_name = disk_write_boundary(store)
    original_write = getattr(writer, write_name)
    original_load = store.async_load

    def fail(*data):
        if fault != "concurrent":
            original_write(*data)
        else:
            subentry.data = {**subentry.data, "prompt": "Concurrent owner edit"}
        raise OSError("directory sync failed")

    monkeypatch.setattr(writer, write_name, fail)
    if fault == "unreadable":
        monkeypatch.setattr(
            store, "async_load", AsyncMock(side_effect=OSError("read failed"))
        )
    tool = yaml.safe_load(subentry.data["functions"])[0]
    tool["spec"]["name"] = "renamed_probe"
    if route == "repair":
        damaged = yaml.safe_load(subentry.data["functions"])
        damaged[0]["function"]["name"] = "missing_legacy_implementation"
        sibling = deepcopy(damaged[0])
        sibling["spec"]["name"] = "unrelated_legacy_tool"
        subentry.data = {
            **subentry.data,
            "functions": yaml.safe_dump([*damaged, sibling]),
        }
        reply = await send(
            function_agent, "save_one", section="function_repair", index=0, tool=tool
        )
    else:
        reply = await send(
            function_agent, "save", original_name="native_probe", tool=tool
        )
    assert reply.send_error.call_args is not None, reply.send_result.call_args
    assert reply.send_error.call_args.args[1] == "eoai_mutation_uncertain"
    assert (
        yaml.safe_load(subentry.data["functions"])[0]["spec"]["name"] == "renamed_probe"
    )
    assert subentry.data["function_groups"][0]["functions"] == ["renamed_probe"]
    monkeypatch.setattr(writer, write_name, original_write)
    monkeypatch.setattr(store, "async_load", original_load)
    fresh = RequestRules(RequestRuleStore(hass, STORAGE_VERSION, store.key))
    await fresh.async_initialize()
    referenced = "native_probe" if fault == "concurrent" else "renamed_probe"
    assert fresh.function_references(referenced)
    # An authoritative recovery identifies the split state in the concurrent
    # case. Repair the retained Rule explicitly before the next Tool edit.
    if fault == "concurrent":
        assert subentry.data["prompt"] == "Concurrent owner edit"
        await fresh.async_rename_function_reference(
            "native_probe", "renamed_probe", expected_revision=fresh.revision()
        )
    monkeypatch.setattr(ui, "async_get_request_rules", AsyncMock(return_value=fresh))
    next_reply = await send(
        function_agent, "set_enabled", name="renamed_probe", enabled=False
    )
    next_reply.send_error.assert_not_called()
    assert next_reply.send_result.call_args.args[1]["functions"][0]["enabled"] is False
    final_rules = RequestRules(RequestRuleStore(hass, STORAGE_VERSION, store.key))
    await final_rules.async_initialize()
    assert final_rules.function_references("renamed_probe")
    if route == "repair":
        assert yaml.safe_load(subentry.data["functions"])[1] == sibling
    assert Path(store.path).exists()


@pytest.mark.parametrize("route", ["normal", "repair"])
@pytest.mark.parametrize("dependent", [False, True])
async def test_concurrent_rule_consumer_prevents_rename_rollback(
    function_agent,
    monkeypatch,
    route,
    dependent,
):
    hass, entry, subentry, rules, store = function_agent
    tool = yaml.safe_load(subentry.data["functions"])[0]
    tool["spec"]["name"] = "renamed_probe"
    if route == "repair":
        damaged = yaml.safe_load(subentry.data["functions"])
        damaged[0]["function"]["name"] = "missing_legacy_implementation"
        subentry.data = {**subentry.data, "functions": yaml.safe_dump(damaged)}
    rename = rules.async_rename_function_reference
    consumer = local_rule("Concurrent consumer")
    if dependent:
        consumer["action"]["actions"] = [
            {
                "action": "extended_openai_conversation_responses.call_function",
                "data": {"function": "renamed_probe", "arguments": {}},
            }
        ]
    created = None

    async def concurrent_create(*args, **kwargs):
        nonlocal created
        created = await ui.async_management_command(
            hass,
            "admin",
            True,
            {
                "section": "request_rules",
                "action": "create",
                "entry_id": entry.entry_id,
                "subentry_id": subentry.subentry_id,
                "revision": rules.revision(),
                "rule": consumer,
            },
        )
        return await rename(*args, **kwargs)

    monkeypatch.setattr(rules, "async_rename_function_reference", concurrent_create)
    response = (
        await send(
            function_agent, "save_one", section="function_repair", index=0, tool=tool
        )
        if route == "repair"
        else await send(function_agent, "save", original_name="native_probe", tool=tool)
    )
    assert created["rule"]["id"] == consumer["id"]
    assert response.send_error.call_args.args[1] == (
        "eoai_mutation_uncertain" if dependent else "invalid_request"
    )
    assert yaml.safe_load(subentry.data["functions"])[0]["spec"]["name"] == (
        "renamed_probe" if dependent else "native_probe"
    )
    assert hass.config_entries.async_update_subentry.call_count == (
        1 if dependent else 2
    )
    fresh = RequestRules(RequestRuleStore(hass, STORAGE_VERSION, store.key))
    await fresh.async_initialize()
    assert fresh.function_references("renamed_probe") == (
        [{"id": consumer["id"], "name": consumer["name"]}] if dependent else []
    )
    monkeypatch.setattr(ui, "async_get_request_rules", AsyncMock(return_value=fresh))
    # The newly acknowledged Rule must remain editable against the Tool it was
    # validated with, even while the original Rule still needs explicit repair.
    edited = await ui.async_management_command(
        hass,
        "admin",
        True,
        {
            "section": "request_rules",
            "action": "update",
            "entry_id": entry.entry_id,
            "subentry_id": subentry.subentry_id,
            "revision": fresh.revision(),
            "rule_id": consumer["id"],
            "rule": {**consumer, "name": "Edited concurrent consumer"},
        },
    )
    assert edited["rule"]["name"] == "Edited concurrent consumer"
    reloaded = RequestRules(RequestRuleStore(hass, STORAGE_VERSION, store.key))
    await reloaded.async_initialize()
    assert (
        reloaded.rule_snapshot(consumer["id"])["name"] == "Edited concurrent consumer"
    )


@pytest.mark.parametrize("route", ["normal", "repair"])
async def test_function_delete_refuses_consumer_created_after_dependency_scan(
    function_agent, monkeypatch, route
):
    """The Tool write must still be safe after the awaited dependency walk."""
    hass, _, subentry, rules, _ = function_agent
    if route == "repair":
        damaged = yaml.safe_load(subentry.data["functions"])
        damaged[0]["function"]["name"] = "missing_legacy_implementation"
        subentry.data = {**subentry.data, "functions": yaml.safe_dump(damaged)}
    original = deepcopy(subentry.data)
    rule = (await rules.async_backup_data())["rules"][0]
    await rules.async_delete(rule["id"])
    scan = ui._function_delete_dependencies

    async def concurrent_create(*args):
        checked = await scan(*args)
        await rules.async_create(rule)
        return checked

    monkeypatch.setattr(ui, "_function_delete_dependencies", concurrent_create)
    reply = (
        await send(
            function_agent,
            "delete_one",
            section="function_repair",
            index=0,
            confirm=True,
        )
        if route == "repair"
        else await send(function_agent, "delete", name="native_probe", confirm=True)
    )
    reply.send_result.assert_not_called()
    assert "Request Rules changed" in reply.send_error.call_args.args[2]
    assert rules.function_references("native_probe")
    assert subentry.data == original
    hass.config_entries.async_update_subentry.assert_not_called()


@pytest.mark.parametrize("concurrent", ["consumer", "configuration"])
async def test_cancelled_rule_rename_preserves_a_newer_writer(
    function_agent, monkeypatch, concurrent
):
    """Cancellation still reaches the caller when a rollback would lose data."""
    hass, _, subentry, rules, _ = function_agent
    tool = yaml.safe_load(subentry.data["functions"])[0]
    tool["spec"]["name"] = "renamed_probe"

    async def interrupted(*args, **kwargs):
        if concurrent == "consumer":
            consumer = local_rule("New consumer")
            consumer["action"]["actions"] = [
                {
                    "action": "extended_openai_conversation_responses.call_function",
                    "data": {"function": "renamed_probe", "arguments": {}},
                }
            ]
            await rules.async_create(consumer)
        else:
            subentry.data = {**subentry.data, "prompt": "A later edit"}
        raise asyncio.CancelledError

    monkeypatch.setattr(rules, "async_rename_function_reference", interrupted)
    with pytest.raises(asyncio.CancelledError):
        await send(function_agent, "save", original_name="native_probe", tool=tool)
    assert (
        yaml.safe_load(subentry.data["functions"])[0]["spec"]["name"] == "renamed_probe"
    )
    assert rules.function_references("native_probe")
    if concurrent == "consumer":
        assert rules.function_references("renamed_probe")
    else:
        assert subentry.data["prompt"] == "A later edit"
    hass.config_entries.async_update_subentry.assert_called_once()


@pytest.mark.parametrize("owner", ["target", "sibling"])
def test_function_delete_distinguishes_local_calls_and_named_state_controls(
    hass, monkeypatch, owner
):
    """A local call and a state control can address different assistants."""
    from homeassistant.helpers import entity_registry as er

    registry = Mock()
    registry.async_get.return_value = SimpleNamespace(
        config_entry_id="entry", config_subentry_id=owner
    )
    monkeypatch.setattr(er, "async_get", lambda _: registry)
    rule = local_rule("Mixed reference")
    rule["id"] = "mixed"
    rule["action"]["actions"] = [
        {
            "action": "extended_openai_conversation_responses.call_function",
            "data": {"function": "probe", "arguments": {}},
        },
        {
            "action": "extended_openai_conversation_responses.disable_function_tools",
            "data": {"agent_id": "conversation.named", "functions": ["probe"]},
        },
    ]
    calls, controls = ui.function_delete_references(
        hass, [rule], "probe", "entry", "target"
    )
    registry.async_get.assert_called_once_with("conversation.named")
    assert calls == [{"id": "mixed", "name": "Mixed reference"}]
    assert controls == (["Mixed reference"] if owner == "target" else [])
