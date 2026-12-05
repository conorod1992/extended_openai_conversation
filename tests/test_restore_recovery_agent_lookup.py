"""Regression coverage for exact live-agent lookup during restore cleanup."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.extended_openai_conversation_responses import restore_recovery
from homeassistant.components import conversation
from homeassistant.components.conversation.const import DATA_COMPONENT
from tests.restore_participants import participants
from tests.test_subsystem_lifecycle_apis import _seeded_continuity


@pytest.mark.parametrize(
    "unavailable",
    [
        "detached",
        "uninitialized",
        "needs repair",
        "unreadable",
        "disabled",
        "unselected",
    ],
)
def test_restore_health_requires_the_available_selected_runtime(
    monkeypatch, unavailable
):
    archive = SimpleNamespace(
        initialized=unavailable != "uninitialized",
        needs_storage_repair=unavailable == "needs repair",
        read_available=unavailable != "unreadable",
    )
    failed = {"configured": True, "status": "failed", "error_type": "OSError"}
    key = ("entry", "agent")
    hass = SimpleNamespace(
        data={restore_recovery.SUBSYSTEM_STATUS_KEY: {key: {"archive": failed}}}
    )
    setter = Mock()
    agent = SimpleNamespace(
        _archive=None if unavailable == "detached" else archive,
        _set_subsystem_status=setter,
    )
    monkeypatch.setattr(restore_recovery, "_active_agent", lambda *_: agent)
    prepared = SimpleNamespace(
        config={
            "archive_enabled": unavailable != "disabled",
            "archive_model_search_enabled": False,
        },
        restores=lambda section: section == "archive" and unavailable != "unselected",
    )
    restore_recovery._reconcile_restored_subsystem_health(
        hass, *key, participants(archive=archive), prepared
    )
    setter.assert_not_called()
    assert (
        hass.data[restore_recovery.SUBSYSTEM_STATUS_KEY][key]["archive"]["error_type"]
        == "OSError"
    )


def test_active_agent_finds_exact_subentry_when_parent_mapping_points_elsewhere(
    monkeypatch,
) -> None:
    """Multiple conversation subentries cannot hide the restored live entity."""
    parent = SimpleNamespace(entry_id="entry-1")
    other = SimpleNamespace(
        entry=parent,
        subentry=SimpleNamespace(subentry_id="agent-other"),
    )
    target = SimpleNamespace(
        entry=parent,
        subentry=SimpleNamespace(subentry_id="agent-target"),
    )
    hass = SimpleNamespace(
        data={DATA_COMPONENT: SimpleNamespace(entities=(other, target))}
    )
    monkeypatch.setattr(conversation, "async_get_agent", lambda *_args: other)

    assert restore_recovery._active_agent(hass, "entry-1", "agent-target") is target


def test_active_agent_prefers_exact_registered_agent(monkeypatch) -> None:
    from homeassistant.components import conversation

    exact = SimpleNamespace(
        entry=SimpleNamespace(entry_id="entry-1"),
        subentry=SimpleNamespace(subentry_id="agent-new"),
    )
    hass = SimpleNamespace(data={})
    monkeypatch.setattr(conversation, "async_get_agent", lambda *_args: exact)

    assert restore_recovery._active_agent(hass, "entry-1", "agent-new") is exact


@pytest.mark.parametrize("exc", [KeyError("missing"), ValueError("bad")])
def test_active_agent_scans_loaded_entities_when_core_lookup_fails(
    monkeypatch, exc
) -> None:
    from homeassistant.components import conversation

    wrong = SimpleNamespace(
        entry=SimpleNamespace(entry_id="entry-1"),
        subentry=SimpleNamespace(subentry_id="other-agent"),
    )
    exact = SimpleNamespace(
        entry=SimpleNamespace(entry_id="entry-1"),
        subentry=SimpleNamespace(subentry_id="agent-new"),
    )
    component = SimpleNamespace(entities=[wrong, exact])
    hass = SimpleNamespace(data={conversation.DATA_COMPONENT: component})

    def fail_lookup(*_args):
        raise exc

    monkeypatch.setattr(conversation, "async_get_agent", fail_lookup)

    assert restore_recovery._active_agent(hass, "entry-1", "agent-new") is exact


def test_active_agent_returns_none_when_no_exact_agent_exists(monkeypatch) -> None:
    from homeassistant.components import conversation

    wrong = SimpleNamespace(
        entry=SimpleNamespace(entry_id="entry-1"),
        subentry=SimpleNamespace(subentry_id="other-agent"),
    )
    hass = SimpleNamespace(
        data={conversation.DATA_COMPONENT: SimpleNamespace(entities=[wrong])}
    )
    monkeypatch.setattr(conversation, "async_get_agent", lambda *_args: wrong)

    assert restore_recovery._active_agent(hass, "entry-1", "agent-new") is None


def test_runtime_reset_clears_distinct_registry_and_agent_runtime_objects(
    monkeypatch,
) -> None:
    from custom_components.extended_openai_conversation_responses import (
        continuity,
        function_groups,
        request_rules,
    )

    def continuity_state(label):
        return _seeded_continuity(
            label=label,
            _sessions={"x": 1},
            _memory_bundles={"x": 1},
            _pending_ends={"x"},
        )

    def rule_state(label):
        return _rule_runtime(label)

    def group_state(label):
        return _group_runtime(label)

    key = ("entry-1", "agent-new")
    registry_continuity = continuity_state("registry")
    agent_continuity = continuity_state("agent")
    registry_rules = rule_state("registry")
    agent_rules = rule_state("agent")
    registry_groups = group_state("registry")
    agent_groups = group_state("agent")
    agent = SimpleNamespace(
        _continuity=agent_continuity,
        _request_rule_runtime=agent_rules,
        _function_groups_runtime=agent_groups,
        _usage=None,
    )
    hass = SimpleNamespace(
        data={
            continuity._MANAGERS: {key: registry_continuity},
            request_rules._RUNTIMES: {key: registry_rules},
            function_groups._RUNTIMES: {key: registry_groups},
        }
    )
    monkeypatch.setattr(restore_recovery, "_active_agent", lambda *_args: agent)

    restore_recovery.reset_restored_runtime(hass, *key)

    for current in (registry_continuity, agent_continuity):
        assert current._sessions == {}
        assert current._memory_bundles == {}
        assert current._pending_ends == set()
    for current in (registry_rules, agent_rules):
        assert current._conversation_overrides == {}
        assert not current._requests
    for current in (registry_groups, agent_groups):
        assert current._sessions == {}
        assert current._last_request == {}
        assert not current._requests
    assert hass.data[continuity._MANAGERS][key] is agent_continuity
    assert hass.data[request_rules._RUNTIMES][key] is agent_rules
    assert hass.data[function_groups._RUNTIMES][key] is agent_groups


def _continuity_runtime(marker: str):
    return _seeded_continuity(
        _sessions={marker: object()},
        _memory_bundles={marker: object()},
        _pending_ends={marker},
    )


def _rule_runtime(marker: str):
    from custom_components.extended_openai_conversation_responses.request_rules import (
        RequestRuleRuntime,
    )

    runtime = RequestRuleRuntime()
    runtime.set(marker, {"model": marker})
    runtime.begin_request(marker, 5)
    return runtime


def _group_runtime(marker: str):
    from custom_components.extended_openai_conversation_responses.function_groups import (
        FunctionGroupRuntime,
    )

    runtime = FunctionGroupRuntime()
    runtime.begin_request(runtime.begin(marker, 5))
    runtime._last_request = {marker: object()}
    return runtime


def test_runtime_reset_reconciles_distinct_registry_and_agent_objects(
    monkeypatch,
) -> None:
    """Restore clears both stale copies then makes the live agent copy authoritative."""
    from custom_components.extended_openai_conversation_responses import (
        continuity,
        function_groups,
        request_rules,
        usage,
    )

    key = ("entry-1", "agent-1")
    registry_continuity = _continuity_runtime("registry")
    agent_continuity = _continuity_runtime("agent")
    registry_rules = _rule_runtime("registry")
    agent_rules = _rule_runtime("agent")
    registry_groups = _group_runtime("registry")
    agent_groups = _group_runtime("agent")
    fallback_usage = object()
    unrelated_usage = object()
    durable_usage = object()
    agent = SimpleNamespace(
        _continuity=agent_continuity,
        _request_rule_runtime=agent_rules,
        _function_groups_runtime=agent_groups,
        _usage=unrelated_usage,
    )
    hass = SimpleNamespace(
        data={
            continuity._MANAGERS: {key: registry_continuity},
            request_rules._RUNTIMES: {key: registry_rules},
            function_groups._RUNTIMES: {key: registry_groups},
            usage._VOLATILE_USAGE_MANAGERS: {key: fallback_usage},
            restore_recovery.SUBSYSTEM_STATUS_KEY: {
                key: {"knowledge": {"configured": True, "status": "failed"}}
            },
        }
    )
    managers = participants(
        memory=object(),
        temporary=object(),
        knowledge=None,
        archive=object(),
        usage=durable_usage,
        guest_mode=object(),
        request_rules=object(),
    )
    monkeypatch.setattr(restore_recovery, "_active_agent", lambda *_args: agent)

    restore_recovery.reset_restored_runtime(hass, *key, managers)

    for runtime in (registry_continuity, agent_continuity):
        assert runtime._sessions == {}
        assert runtime._memory_bundles == {}
        assert runtime._pending_ends == set()
    for runtime in (registry_rules, agent_rules):
        assert runtime._conversation_overrides == {}
        assert not runtime._requests
    for runtime in (registry_groups, agent_groups):
        assert runtime._sessions == {}
        assert runtime._last_request == {}
        assert not runtime._requests

    assert hass.data[continuity._MANAGERS][key] is agent_continuity
    assert hass.data[request_rules._RUNTIMES][key] is agent_rules
    assert hass.data[function_groups._RUNTIMES][key] is agent_groups
    assert key not in hass.data[usage._VOLATILE_USAGE_MANAGERS]
    # Only the exact volatile fallback pointer may be replaced.
    assert agent._usage is unrelated_usage
    assert hass.data[restore_recovery.SUBSYSTEM_STATUS_KEY][key] == {
        "knowledge": {"configured": True, "status": "failed"}
    }
