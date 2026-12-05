"""Native condition semantics and listener ownership across rule lifetimes."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components import extended_openai_conversation_responses as integration
from custom_components.extended_openai_conversation_responses import request_rules as rr
from custom_components.extended_openai_conversation_responses.request_rule_match_preview import (
    async_request_rule_match_preview,
)
from homeassistant.components.light import condition as light_conditions
from homeassistant.components.light.condition import BrightnessCondition
from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import condition
from homeassistant.helpers.template import Template
from tests.test_request_rules import MemoryStore, local_rule


async def saved_rule(config):
    raw = local_rule()
    raw["conditions"] = config
    rules = rr.RequestRules(MemoryStore())
    await rules.async_initialize()
    rule = await rules.async_create(raw)
    return rules, rule


async def test_parallel_matches_share_one_initialized_condition_checker(
    hass, monkeypatch
):
    rules, saved = await saved_rule(
        [{"condition": "template", "value_template": "{{ true }}"}]
    )
    entered, release = asyncio.Event(), asyncio.Event()
    unload = Mock()
    check = Mock(return_value=True)

    async def factory(_hass, _config):
        entered.set()
        await release.wait()
        return SimpleNamespace(async_check=check, async_unload=unload)

    create = AsyncMock(side_effect=factory)
    monkeypatch.setattr(condition, "async_from_config", create)
    first = asyncio.create_task(rules.async_match(hass, "good night"))
    second = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        second = asyncio.create_task(rules.async_match(hass, "good night"))
        await asyncio.sleep(0)
        assert not second.done()
        release.set()
        for result in await asyncio.gather(first, second):
            assert result.rule["id"] == saved["id"]
        assert create.await_count == 1
        assert check.call_count == 2
    finally:
        release.set()
        await asyncio.gather(
            *(task for task in (first, second) if task is not None),
            return_exceptions=True,
        )
        rules.async_unload()
    unload.assert_called_once_with()


async def test_match_from_superseded_snapshot_disposes_its_own_checker(
    hass, monkeypatch
):
    config = [{"condition": "template", "value_template": "{{ false }}"}]
    rules, saved = await saved_rule(config)
    old = rules.match("good night")
    await rules.async_update(saved["id"], {**saved, "conditions": []})
    checker = SimpleNamespace(
        config=old.rule["conditions"],
        check=Mock(return_value=False),
        async_unload=Mock(),
    )
    create = AsyncMock(return_value=checker)
    monkeypatch.setattr(rules, "_async_create_condition_checker", create)
    assert not await rules._async_conditions_pass(hass, old)
    checker.check.assert_called_once_with(hass, {"request": {"slots": {}}})
    checker.async_unload.assert_called_once_with()
    assert not rules._condition_checkers
    assert (await rules.async_match(hass, "good night")).rule["conditions"] == []
    create.assert_awaited_once()


@pytest.mark.parametrize(
    ("enabled", "invalid"),
    [
        ("{% if false %}enabled{% endif %}", False),
        ("{{ missing.deeply.undefined }}", True),
    ],
)
async def test_compound_enabled_template_is_resolved_before_creating_children(
    hass, monkeypatch, enabled, invalid
):
    monkeypatch.setattr(condition, "AndConditionChecker", object, raising=False)
    disabled = object()
    factory = AsyncMock(return_value=disabled)
    monkeypatch.setattr(condition, "async_from_config", factory)
    config = {
        "condition": "and",
        "enabled": Template(enabled, hass),
        "conditions": [{"condition": "state"}],
    }
    if not invalid:
        assert (
            await rr._NativeConditions._async_create_checker(hass, config) is disabled
        )
        factory.assert_awaited_once_with(hass, {**config, "enabled": False})
    else:
        with pytest.raises(
            HomeAssistantError, match="Error rendering condition enabled"
        ):
            await rr._NativeConditions._async_create_checker(hass, config)
        factory.assert_not_awaited()


async def test_condition_unload_failure_still_releases_siblings(
    hass, monkeypatch, caplog
):
    unload_first = Mock(side_effect=RuntimeError("listener already detached"))
    unload_second = Mock()
    factory = AsyncMock(
        side_effect=[
            SimpleNamespace(async_check=lambda **_: True, async_unload=unload)
            for unload in (unload_first, unload_second)
        ]
    )
    monkeypatch.setattr(condition, "async_from_config", factory)
    rules, _ = await saved_rule(
        [{"condition": "template", "value_template": "{{ true }}"}] * 2
    )
    assert await rules.async_match(hass, "good night") is not None
    rules.async_unload()
    rules.async_unload()
    assert not rules._condition_checkers
    unload_first.assert_called_once_with()
    unload_second.assert_called_once_with()
    assert "Request Rule condition cleanup failed" in caplog.text


@pytest.mark.parametrize("allowed", [True, False])
async def test_legacy_callable_receives_hass_and_capture_variables(
    hass, monkeypatch, allowed
):
    seen = []

    async def factory(_hass, config):
        def check(actual_hass, variables):
            seen.append((actual_hass, variables))
            return allowed

        return check

    monkeypatch.setattr(condition, "async_from_config", factory)
    rules, _ = await saved_rule(
        [{"condition": "template", "value_template": "{{ true }}"}]
    )
    preview = await async_request_rule_match_preview(hass, rules, "good night")
    assert preview["matched"] is allowed
    assert (await rules.async_match(hass, "good night") is not None) is allowed
    assert seen == [(hass, {"request": {"slots": {}}})] * 2


@pytest.mark.parametrize("other", [None, True, False])
async def test_native_disabled_condition_agrees_in_live_and_preview(hass, other):
    configs = [
        {"condition": "template", "value_template": "{{ false }}", "enabled": False}
    ]
    if other is not None:
        configs.append(
            {
                "condition": "template",
                "value_template": "{{ true }}" if other else "{{ false }}",
            }
        )
    rules, _ = await saved_rule(configs)
    try:
        assert (await async_request_rule_match_preview(hass, rules, "good night"))[
            "matched"
        ] is (other is not False)
        assert (await rules.async_match(hass, "good night") is not None) is (
            other is not False
        )
    finally:
        rules.async_unload()


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
async def test_partial_checker_setup_failure_releases_preceding_checkers(
    hass, monkeypatch, failure
):
    unload = Mock()
    calls = 0

    async def factory(_hass, config):
        nonlocal calls
        calls += 1
        if calls % 2 == 0:
            raise failure()
        return SimpleNamespace(async_check=lambda **_: True, async_unload=unload)

    monkeypatch.setattr(condition, "async_from_config", factory)
    rules, _ = await saved_rule(
        [{"condition": "template", "value_template": "{{ true }}"}] * 2
    )
    expected = HomeAssistantError if failure is RuntimeError else failure
    for attempt in range(2):
        with pytest.raises(expected):
            await rules.async_match(hass, "good night")
        assert unload.call_count == attempt + 1
        assert not rules._condition_checkers


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
async def test_compound_condition_releases_children_after_later_setup_failure(
    hass, monkeypatch, failure
):
    unload = Mock()
    monkeypatch.setattr(condition, "AndConditionChecker", object, raising=False)
    monkeypatch.setattr(condition, "OrConditionChecker", object, raising=False)

    async def factory(_hass, config):
        if config.get("fail"):
            raise failure()
        return SimpleNamespace(async_unload=unload)

    monkeypatch.setattr(condition, "async_from_config", factory)
    config = {"condition": "and", "conditions": [
        {"condition": "state"},
        {"condition": "or", "conditions": [
            {"condition": "state"}, {"condition": "state", "fail": True},
        ]},
    ]}
    with pytest.raises(failure):
        await rr._NativeConditions._async_create_checker(hass, config)
    assert unload.call_count == 2


@pytest.mark.parametrize(("field", "value"), [("ai_input_mode", []), ("matching_behavior", {})])
async def test_malformed_rule_fields_do_not_disable_healthy_siblings(field, value):
    broken = local_rule("Broken")
    broken[field] = value
    healthy = local_rule("Healthy")
    rules = rr.RequestRules(MemoryStore({"rules": [broken, healthy]}))
    await rules.async_initialize()
    assert rules.routing_available
    assert rules.match("good night").rule["id"] == healthy["id"]


@pytest.fixture
def native_duration(hass, monkeypatch):
    listeners = []

    async def track(_hass, target, listener, entity_filter, on_update, **kwargs):
        record = (listener, entity_filter, on_update)
        listeners.append(record)
        return lambda: listeners.remove(record)

    async def platform(_hass, key):
        return "light", light_conditions

    listener_module = condition
    if not hasattr(listener_module, "async_track_target_selector_state_change_event"):
        from homeassistant.helpers.condition import entity_condition

        listener_module = entity_condition
    monkeypatch.setattr(
        listener_module, "async_track_target_selector_state_change_event", track
    )
    monkeypatch.setattr(condition, "_async_get_condition_platform", platform)
    monkeypatch.setattr(
        listener_module,
        "async_extract_referenced_entity_ids",
        lambda *_args, **_kwargs: SimpleNamespace(
            referenced={"light.kitchen"}, indirectly_referenced=set()
        ),
    )
    hass.states.get.return_value = State("light.kitchen", "on", {"brightness": 255})
    return listeners


@pytest.mark.parametrize(
    "operation", ["update", "delete", "restore", "invalidate", "unload"]
)
async def test_native_duration_listener_is_released_on_retirement(
    hass, native_duration, operation
):
    rules, rule = await saved_rule(
        [
            {
                "condition": "light.is_brightness",
                "target": {"entity_id": ["light.kitchen"]},
                "options": {
                    "for": {"minutes": 1},
                    "threshold": {"type": "above", "value": {"number": 50}},
                },
            }
        ]
    )
    # Only the external tracker is instrumented; native validation/setup is real.
    assert await rules.async_match(hass, "good night") is None
    checker = rules._condition_checkers[rule["id"]]._checkers[0]
    assert isinstance(checker, BrightnessCondition)
    assert len(native_duration) == 1
    if operation == "update":
        edited = deepcopy(rule)
        edited["conditions"] = []
        await rules.async_update(rule["id"], edited)
    elif operation == "delete":
        await rules.async_delete(rule["id"])
    elif operation == "restore":
        await rules.async_replace_backup(await rules.async_backup_data())
    elif operation == "invalidate":
        rules._invalidate_after_unreadable_store()
    else:
        unsubscribe = rules._unsubscribe_stop = Mock()
        rules.async_unload()
        unsubscribe.assert_called_once()
    assert not native_duration
    assert checker._unloaded
    rules.async_unload()  # Disposal is idempotent.


@pytest.mark.parametrize("reject_save", [False, True])
async def test_first_request_keeps_duration_across_unrelated_edit_or_rollback(
    hass, native_duration, reject_save
):
    raw = local_rule()
    raw["conditions"] = [
        {
            "condition": "light.is_brightness",
            "target": {"entity_id": ["light.kitchen"]},
            "options": {
                "for": {"minutes": 5},
                "threshold": {"type": "above", "value": {"number": 50}},
            },
        }
    ]
    rules = rr.RequestRules(MemoryStore(), hass=hass)
    await rules.async_initialize()
    try:
        rule = await rules.async_create(raw)
        [(listen, _, _)] = native_duration
        entity = "light.kitchen"
        started = datetime.now(UTC) - timedelta(minutes=10)

        def report(brightness, updated):
            state = State(
                entity, "on", {"brightness": brightness}, last_updated=updated
            )
            hass.states.get.return_value = state
            listen(
                SimpleNamespace(
                    state_change_event=SimpleNamespace(
                        data={"entity_id": entity, "new_state": state}
                    ),
                )
            )

        report(200, started)
        edited = {**rule, "name": "Updated name"}
        if reject_save:
            edited["phrases"] = [*rule["phrases"], "another phrase"]
            check = Mock(side_effect=[None, ValueError("configuration changed")])
            with pytest.raises(ValueError, match="configuration changed"):
                await rules.async_update(rule["id"], edited, check_configuration=check)
            assert rules.rule_snapshot(rule["id"])["name"] == rule["name"]
        else:
            await rules.async_update(rule["id"], edited)
        assert len(native_duration) == 1
        assert native_duration[0][0] is listen
        report(220, datetime.now(UTC))
        assert await rules.async_match(hass, "good night") is not None
    finally:
        rules.async_unload()


@pytest.mark.parametrize("write", ["acknowledged", "lost", "unreadable", "rejected"])
async def test_cancelled_rule_edit_settles_readback_and_duration_tracking(
    hass, native_duration, monkeypatch, write
):
    store = MemoryStore()
    changed = Mock()
    rules = rr.RequestRules(store, on_change=changed, hass=hass)
    await rules.async_initialize()
    raw = local_rule()
    raw["conditions"] = [
        {
            "condition": "light.is_brightness",
            "target": {"entity_id": ["light.kitchen"]},
            "options": {
                "for": {"minutes": 1},
                "threshold": {"type": "above", "value": {"number": 50}},
            },
        }
    ]
    saving, finish_save, followup, finish_followup = (asyncio.Event() for _ in range(4))
    original_save = store.async_save
    original_load = store.async_load
    original_create = rules._async_create_condition_checker

    async def save(data):
        saving.set()
        await finish_save.wait()
        if write != "rejected":
            await original_save(data)
        if write != "acknowledged":
            raise OSError("rule write failed")

    async def load():
        if write in {"unreadable", "rejected"}:
            followup.set()
            await finish_followup.wait()
        if write == "unreadable":
            raise OSError("readback unavailable")
        return await original_load()

    async def create(hass, config):
        followup.set()
        await finish_followup.wait()
        return await original_create(hass, config)

    monkeypatch.setattr(store, "async_save", save)
    monkeypatch.setattr(store, "async_load", load)
    monkeypatch.setattr(rules, "_async_create_condition_checker", create)
    task = asyncio.create_task(rules.async_create(raw))
    try:
        await asyncio.wait_for(saving.wait(), 2)
        task.cancel("while writing")
        finish_save.set()
        await asyncio.wait_for(followup.wait(), 2)
        task.cancel("while reconciling")
        await asyncio.sleep(0)
        assert not task.done() and rules._lock.locked()
        finish_followup.set()
        with pytest.raises(asyncio.CancelledError, match="while writing"):
            await task
        published = write in {"acknowledged", "lost"}
        assert rules.routing_available is (write != "unreadable")
        assert bool(rules.match("good night")) is published
        assert bool(native_duration) is published
        assert changed.call_count == int(published)
        assert store.saves == int(write != "rejected")
    finally:
        finish_save.set()
        finish_followup.set()
        await asyncio.gather(task, return_exceptions=True)
        rules.async_unload()


async def test_entry_unload_disposes_manager_before_eviction(hass, monkeypatch):
    rules, _ = await saved_rule(
        [{"condition": "template", "value_template": "{{ true }}"}]
    )
    await rules.async_match(hass, "good night")
    conditions = next(iter(rules._condition_checkers.values()))
    checker = conditions._checkers[0]
    key = ("entry", "agent")
    hass.data[integration._REQUEST_RULE_MANAGERS] = {key: rules}
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    monkeypatch.setattr(integration, "async_unload_templates", AsyncMock())
    entry = SimpleNamespace(
        entry_id="entry", subentries={"agent": SimpleNamespace(subentry_id="agent")}
    )
    assert await integration.async_unload_entry(hass, entry)
    assert key not in hass.data[integration._REQUEST_RULE_MANAGERS]
    assert not conditions._checkers
    assert checker._unloaded


async def test_manager_stop_listener_disposes_cached_checkers(hass, monkeypatch):
    store = MemoryStore()
    monkeypatch.setattr(
        rr,
        "RequestRuleStore",
        lambda *_args, **_kwargs: SimpleNamespace(bind_agent=lambda *_: store),
    )
    hass.config_entries.async_get_entry.return_value = None
    rules = await rr.async_get_request_rules(hass, "entry", "agent")
    raw = local_rule()
    raw["conditions"] = [{"condition": "template", "value_template": "{{ true }}"}]
    await rules.async_create(raw)
    await rules.async_match(hass, "good night")
    checker = next(iter(rules._condition_checkers.values()))._checkers[0]
    on_stop = hass.bus.async_listen_once.call_args.args[1]
    on_stop(None)
    hass.bus.async_listen_once.return_value.assert_not_called()
    assert checker._unloaded
    assert not rules._condition_checkers
    assert rules._unsubscribe_stop is None


async def test_corrupt_defaults_stop_live_and_preview_routing(hass):
    rules = rr.RequestRules(
        MemoryStore(
            {
                "defaults": {"fuzzy_threshold": 1000},
                "rules": [local_rule()],
            }
        )
    )
    await rules.async_initialize()
    assert not rules.routing_available
    with pytest.raises(HomeAssistantError, match="Request Rules"):
        await async_request_rule_match_preview(hass, rules, "good night")
    with pytest.raises(HomeAssistantError, match="Request Rules"):
        await rr.async_evaluate_rule(
            hass, rules, rr.RequestRuleRuntime(), "good night", "session"
        )
