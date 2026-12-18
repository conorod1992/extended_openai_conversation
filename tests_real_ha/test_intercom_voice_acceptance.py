"""Real-HA acceptance coverage for local voice broadcast delivery."""

from __future__ import annotations

from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import intercom
from custom_components.extended_openai_conversation_responses.const import (
    SERVICE_PROCESS,
)
from custom_components.extended_openai_conversation_responses.intercom import (
    ANNOUNCE_FEATURE,
    async_get_intercom,
)
from custom_components.extended_openai_conversation_responses.tool_replay_guard import (
    replay_safety,
)
from homeassistant.components import conversation
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.const import ATTR_SUPPORTED_FEATURES
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from tests_real_ha.test_local_intent_exclusions import _make_entry, _setup_entry
from tests_real_ha.test_service_registry_acceptance import (
    _conversation_entity_id,
    _response_service_call,
)


@pytest.mark.asyncio
async def test_real_ha_voice_broadcast_waits_for_idle_target_and_skips_origin(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A local voice broadcast must queue while busy, then announce only to peers."""
    monkeypatch.setattr(intercom, "IDLE_STABILITY_SECONDS", 0)
    # This journey validates delivery, not TTL expiry. Avoid leaving the production
    # 120-second expiry callback behind for the Real-HA lingering-timer assertion.
    monkeypatch.setattr(intercom, "async_call_later", lambda *_args, **_kwargs: None)

    entry = _make_entry()
    await _setup_entry(hass, entry)
    entity_id = _conversation_entity_id(hass, entry)

    agent = conversation.async_get_agent(hass, entry.entry_id)
    assert agent is not None
    provider_path = AsyncMock(
        side_effect=AssertionError(
            "Built-in Broadcast unexpectedly fell through to the provider"
        )
    )
    monkeypatch.setattr(agent, "_async_handle_message_with_ha_tools", provider_path)

    manager = await async_get_intercom(hass)
    await manager.async_set_enabled(True)

    hass.states.async_set(
        "assist_satellite.kitchen",
        "idle",
        {ATTR_SUPPORTED_FEATURES: ANNOUNCE_FEATURE},
    )
    hass.states.async_set(
        "assist_satellite.hall",
        "responding",
        {ATTR_SUPPORTED_FEATURES: ANNOUNCE_FEATURE},
    )

    announce_calls: list[dict] = []

    async def announce(call) -> None:
        announce_calls.append(dict(call.data))

    hass.services.async_register("assist_satellite", "announce", announce)

    response = await _response_service_call(
        hass,
        SERVICE_PROCESS,
        {
            "text": "broadcast dinner is ready",
            "agent_id": entity_id,
            "satellite_id": "assist_satellite.kitchen",
            "language": "en",
        },
    )
    await hass.async_block_till_done()

    assert response["response"] == "Broadcast queued."
    assert response["handled_locally"] is True
    assert response["matched_intent"] == "ExtendedBroadcast"
    assert "matched_rule" not in response
    provider_path.assert_not_awaited()
    assert announce_calls == []

    queued = manager.history()
    assert len(queued) == 1
    assert queued[0]["message"] == "dinner is ready"
    assert queued[0]["source"] == "local_voice"
    assert queued[0]["origin_entity_id"] == "assist_satellite.kitchen"
    assert queued[0]["targets"] == ["assist_satellite.hall"]
    assert queued[0]["deliveries"]["assist_satellite.hall"]["status"] == "queued_busy"

    hass.states.async_set(
        "assist_satellite.hall",
        "idle",
        {ATTR_SUPPORTED_FEATURES: ANNOUNCE_FEATURE},
    )
    await hass.async_block_till_done()

    assert announce_calls == [
        {
            "message": "dinner is ready",
            "entity_id": "assist_satellite.hall",
        }
    ]
    delivered = manager.history()[0]
    assert delivered["deliveries"]["assist_satellite.hall"]["status"] == "delivered"


@pytest.mark.parametrize("route", ["local", "native", "native-null-destination", "native-null-mode"])
async def test_public_broadcast_preserves_originating_context(hass, monkeypatch, route):
    """Both voice routes retain the original context through queued service delivery."""
    from pytest_homeassistant_custom_component.common import MockUser

    from tests_real_ha.test_cross_feature_acceptance import _agent
    from tests_real_ha.test_provider_wire_e2e import (
        _chat_sse_text,
        _chat_sse_tool_call,
        _install_wire,
    )
    from tests_stress.test_native_broadcast_authorization import _send_broadcast_tool

    monkeypatch.setattr(intercom, "IDLE_STABILITY_SECONDS", 0)
    user = MockUser(is_owner=True)
    user.add_to_hass(hass)
    tool = _send_broadcast_tool()
    arguments = {"whole_home": True, "message": "Dinner is ready"}
    properties = tool["spec"]["parameters"]["properties"]
    if route == "native-null-destination":
        properties["destination"]["type"] = ["string", "null"]
        arguments["destination"] = None
    elif route == "native-null-mode":
        properties["whole_home"]["type"] = ["boolean", "null"]
        arguments.update(whole_home=None, destination="Hall")
    agent = await _agent(hass, functions=[tool], local_intents_enabled=False)
    manager = await async_get_intercom(hass)
    await manager.async_set_enabled(True)
    for name in ("kitchen", "hall"):
        hass.states.async_set(
            f"assist_satellite.{name}",
            "idle",
            {ATTR_SUPPORTED_FEATURES: ANNOUNCE_FEATURE, "friendly_name": name.title()},
        )
    contexts = []

    async def announce(call):
        contexts.append(call.context)

    hass.services.async_register("assist_satellite", "announce", announce)
    if route != "local":
        _install_wire(
            monkeypatch,
            agent,
            [
                _chat_sse_tool_call(
                    "broadcast",
                    "send_broadcast",
                    arguments,
                ),
                _chat_sse_text("Done"),
            ],
        )
    context = Context(user_id=user.id, parent_id="originating-broadcast-request")
    try:
        result = await _response_service_call(
            hass,
            SERVICE_PROCESS,
            {
                "text": "broadcast dinner is ready"
                if route == "local"
                else "Announce dinner",
                "agent_id": agent.entity_id,
                "satellite_id": "assist_satellite.kitchen",
                "language": "en",
            },
            context=context,
        )
        await hass.async_block_till_done()
        assert result["successful"]
        assert contexts == [context]
        assert contexts[0] is context
        assert manager.history()[0]["targets"] == ["assist_satellite.hall"]
    finally:
        await manager.async_shutdown()


@pytest.mark.parametrize(
    "selector", ["entity_ids", "device_ids", "area_ids", "floor_ids", "label_ids"]
)
async def test_conflicting_whole_home_selectors_never_queue(hass, selector):
    """Reject contradictory destinations at the common resolver before mutation."""
    manager = await async_get_intercom(hass)
    await manager.async_set_enabled(True)
    try:
        with pytest.raises(HomeAssistantError, match="either whole_home"):
            await manager.async_send(
                "Private message",
                whole_home=True,
                **{selector: ["assist_satellite.kitchen" if selector == "entity_ids" else "specific-destination"]},
            )
        assert not manager.history()
        assert not manager.pending()
    finally:
        await manager.async_shutdown()


@pytest.mark.parametrize("route", ["native", "service", "websocket"])
async def test_public_broadcast_rejects_conflicting_destinations(hass, route):
    from custom_components.extended_openai_conversation_responses.const import DOMAIN
    from custom_components.extended_openai_conversation_responses.functions.native import (
        NativeFunction,
    )
    from custom_components.extended_openai_conversation_responses.intercom_panel import (
        websocket_broadcast,
    )
    from custom_components.extended_openai_conversation_responses.intercom_services import (
        async_setup_intercom_services,
    )

    manager = await async_get_intercom(hass)
    await manager.async_set_enabled(True)
    await async_setup_intercom_services(hass)
    hass.states.async_set(
        "assist_satellite.kitchen", "idle", {ATTR_SUPPORTED_FEATURES: ANNOUNCE_FEATURE}
    )
    try:
        if route == "websocket":
            connection = SimpleNamespace(
                context=lambda _: Context(), send_result=Mock(), send_error=Mock()
            )
            await unwrap(websocket_broadcast)(
                hass,
                connection,
                {
                    "id": 1,
                    "action": "send",
                    "message": "Private message",
                    "whole_home": True,
                    "entity_ids": ["assist_satellite.kitchen"],
                },
            )
            connection.send_result.assert_not_called()
            assert "either whole_home" in connection.send_error.call_args.args[2]
        else:
            with pytest.raises(HomeAssistantError, match="either whole_home"):
                if route == "native":
                    await NativeFunction().send_broadcast(
                        hass,
                        {},
                        {
                            "whole_home": True,
                            "destination": "Kitchen",
                            "message": "Private message",
                        },
                        None,
                        [],
                    )
                else:
                    await hass.services.async_call(
                        DOMAIN,
                        "broadcast",
                        {
                            "whole_home": True,
                            "entity_id": "assist_satellite.kitchen",
                            "message": "Private message",
                        },
                        blocking=True,
                    )
        assert not manager.history()
        assert not manager.pending()
    finally:
        await manager.async_shutdown()


@pytest.mark.parametrize("completion", ["expiry", "delivery", "disable", "shutdown"])
async def test_pending_broadcast_survives_history_eviction_and_expiry(
    hass, monkeypatch, completion
):
    """Recent completions cannot hide an older active delivery from snapshots."""
    from custom_components.extended_openai_conversation_responses.intercom_panel import (
        websocket_broadcast,
    )

    monkeypatch.setattr(intercom, "IDLE_STABILITY_SECONDS", 0)
    manager = await async_get_intercom(hass)
    await manager.async_set_enabled(True)
    for name, state in (("kitchen", "responding"), ("hall", "idle")):
        hass.states.async_set(
            f"assist_satellite.{name}",
            state,
            {ATTR_SUPPORTED_FEATURES: ANNOUNCE_FEATURE},
        )
    hass.services.async_register("assist_satellite", "announce", AsyncMock())
    connection = SimpleNamespace(
        user=SimpleNamespace(is_admin=True), send_result=Mock(), send_error=Mock()
    )
    try:
        old = await manager.async_send(
            "Still pending", entity_ids=["assist_satellite.kitchen"], context=Context()
        )
        for i in range(intercom.HISTORY_LIMIT):
            await manager.async_send(
                f"Finished {i}", entity_ids=["assist_satellite.hall"], context=Context()
            )
            await hass.async_block_till_done()
        assert len(manager.history()) == intercom.HISTORY_LIMIT
        assert old["id"] not in {item["id"] for item in manager.history()}
        await unwrap(websocket_broadcast)(
            hass, connection, {"id": 1, "action": "snapshot"}
        )
        snapshot = connection.send_result.call_args.args[1]
        assert [item["id"] for item in snapshot["pending"]] == [old["id"]]
        assert len(snapshot["terminal_history"]) == intercom.HISTORY_LIMIT
        if completion == "expiry":
            manager._expire(old["id"])
        elif completion == "delivery":
            hass.states.async_set(
                "assist_satellite.kitchen",
                "idle",
                {ATTR_SUPPORTED_FEATURES: ANNOUNCE_FEATURE},
            )
            await hass.async_block_till_done()
        elif completion == "disable":
            await manager.async_set_enabled(False)
        else:
            await manager.async_shutdown()
        assert manager.pending() == []
        assert len(manager.terminal_history()) == intercom.HISTORY_LIMIT
        assert manager.terminal_history()[0]["id"] == old["id"]
        completed = next(item for item in manager.history() if item["id"] == old["id"])
        assert completed["deliveries"]["assist_satellite.kitchen"]["status"] == (
            "delivered" if completion == "delivery" else "expired"
        )
    finally:
        await manager.async_shutdown()


async def test_active_broadcasts_cannot_crowd_terminal_snapshot_history(hass, monkeypatch):
    from custom_components.extended_openai_conversation_responses.intercom_panel import (
        websocket_broadcast,
    )

    monkeypatch.setattr(intercom, "IDLE_STABILITY_SECONDS", 0)
    manager = await async_get_intercom(hass)
    await manager.async_set_enabled(True)
    capable = {ATTR_SUPPORTED_FEATURES: ANNOUNCE_FEATURE}
    idle = "assist_satellite.ready"
    hass.states.async_set(idle, "idle", capable)
    announce = AsyncMock()
    hass.services.async_register("assist_satellite", "announce", announce)
    try:
        terminal = await manager.async_send("Already announced", entity_ids=[idle], context=Context())
        await hass.async_block_till_done()
        announce.assert_awaited_once()
        assert announce.await_args.args[0].data["message"] == "Already announced"

        busy_targets = [
            f"assist_satellite.busy_{i}"
            for i in range((intercom.HISTORY_LIMIT - 1) // intercom.MAX_BROADCAST_QUEUE_PER_TARGET + 1)
        ]
        for target in busy_targets:
            hass.states.async_set(target, "responding", capable)
        for i in range(intercom.HISTORY_LIMIT):
            await manager.async_send(
                f"Waiting {i}", entity_ids=[busy_targets[i % len(busy_targets)]], context=Context()
            )
        connection = SimpleNamespace(
            user=SimpleNamespace(is_admin=True), send_result=Mock(), send_error=Mock()
        )
        await unwrap(websocket_broadcast)(hass, connection, {"id": 1, "action": "snapshot"})
        snapshot = connection.send_result.call_args.args[1]
        assert snapshot["history"] == manager.history()
        assert len(snapshot["pending"]) == intercom.HISTORY_LIMIT
        assert terminal["id"] not in {item["id"] for item in snapshot["history"]}
        assert [item["id"] for item in snapshot["terminal_history"]] == [terminal["id"]]
        assert snapshot["terminal_history"][0]["deliveries"][idle]["status"] == "delivered"
        announce.assert_awaited_once()
    finally:
        await manager.async_shutdown()


@pytest.mark.parametrize("fault", ["task_creation", "before_start", "worker_exception"])
async def test_broadcast_worker_failure_never_blocks_later_service_calls(hass, monkeypatch, fault):
    import asyncio

    monkeypatch.setattr(intercom, "IDLE_STABILITY_SECONDS", 0)
    manager = await async_get_intercom(hass)
    await manager.async_set_enabled(True)
    entity_id = "assist_satellite.kitchen"
    hass.states.async_set(entity_id, "idle", {ATTR_SUPPORTED_FEATURES: ANNOUNCE_FEATURE})
    announce = AsyncMock()
    hass.services.async_register("assist_satellite", "announce", announce)
    create = hass.async_create_task
    drain = manager._async_drain

    def faulty_create(coro, *args, **kwargs):
        if getattr(coro, "__qualname__", "") != drain.__qualname__:
            return create(coro, *args, **kwargs)
        monkeypatch.setattr(hass, "async_create_task", create)
        if fault == "task_creation":
            coro.close()
            raise RuntimeError("worker creation failed")
        task = create(coro, *args, **{**kwargs, "eager_start": False})
        task.cancel()
        return task

    async def faulty_drain(target):
        monkeypatch.setattr(manager, "_async_drain", drain)
        raise RuntimeError("unexpected worker failure")

    if fault == "worker_exception":
        monkeypatch.setattr(manager, "_async_drain", faulty_drain)
    else:
        monkeypatch.setattr(hass, "async_create_task", faulty_create)
    try:
        first = await manager.async_send("First", entity_ids=[entity_id], context=Context())
        await hass.async_block_till_done()
        second = await manager.async_send("Second", entity_ids=[entity_id], context=Context())
        await hass.async_block_till_done()
        assert manager.pending() == []
        calls = [call.args[0].data["message"] for call in announce.await_args_list]
        assert calls == (["First", "Second"] if fault == "before_start" else ["Second"])
        statuses = {item["id"]: item["deliveries"][entity_id]["status"] for item in manager.history()}
        assert statuses[first["id"]] == ("delivered" if fault == "before_start" else "failed")
        assert statuses[second["id"]] == "delivered"
    finally:
        await manager.async_shutdown()


async def test_broadcast_ha_stop_retires_pending_and_inflight_delivery(hass, monkeypatch):
    import asyncio

    from homeassistant.const import EVENT_HOMEASSISTANT_STOP

    monkeypatch.setattr(intercom, "IDLE_STABILITY_SECONDS", 0)
    manager = await async_get_intercom(hass)
    await manager.async_set_enabled(True)
    kitchen, hall = "assist_satellite.kitchen", "assist_satellite.hall"
    hass.states.async_set(kitchen, "idle", {ATTR_SUPPORTED_FEATURES: ANNOUNCE_FEATURE})
    hass.states.async_set(hall, "responding", {ATTR_SUPPORTED_FEATURES: ANNOUNCE_FEATURE})
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def announce(call):
        assert call.data["message"] == "Admitted before shutdown"
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    service = AsyncMock(side_effect=announce)
    hass.services.async_register("assist_satellite", "announce", service)
    await manager.async_send("Admitted before shutdown", whole_home=True, context=Context())
    try:
        await asyncio.wait_for(started.wait(), 5)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()
        assert cancelled.is_set()
        assert manager.pending() == []
        deliveries = manager.history()[0]["deliveries"]
        assert deliveries[kitchen]["status"] == "uncertain"
        assert deliveries[hall]["status"] == "expired"
        assert not manager._workers and not manager._expiry_by_message
        assert manager._unsub_state is None and manager._unsub_stop is None
        with pytest.raises(HomeAssistantError, match="Broadcast is unavailable"):
            await manager.async_send("After shutdown", whole_home=True, context=Context())
        service.assert_awaited_once()
    finally:
        await manager.async_shutdown()


async def test_broadcast_service_completion_after_target_disappears_is_uncertain(hass, monkeypatch):
    monkeypatch.setattr(intercom, "IDLE_STABILITY_SECONDS", 0)
    manager = await async_get_intercom(hass)
    await manager.async_set_enabled(True)
    entity_id = "assist_satellite.kitchen"
    hass.states.async_set(entity_id, "idle", {ATTR_SUPPORTED_FEATURES: ANNOUNCE_FEATURE})

    async def disappear(call):
        assert call.data["entity_id"] == entity_id
        hass.states.async_remove(entity_id)

    service = AsyncMock(side_effect=disappear)
    hass.services.async_register("assist_satellite", "announce", service)
    try:
        await manager.async_send("Dinner", entity_ids=[entity_id], context=Context())
        await hass.async_block_till_done()
        delivery = manager.history()[0]["deliveries"][entity_id]
        assert (delivery["status"], delivery["detail"]) == ("uncertain", "satellite_lost")
        assert manager.pending() == []
        service.assert_awaited_once()
    finally:
        await manager.async_shutdown()


@pytest.mark.parametrize(
    "first,second",
    [
        ("native", "service"),
        ("service", "native"),
        ("native", "script"),
        ("script", "native"),
    ],
)
async def test_broadcast_replay_identity_is_shared_across_routes(
    hass, monkeypatch, first, second
):
    """A failed real provider continuation cannot repeat an announcement via another tool."""
    from tests_real_ha.test_cross_feature_acceptance import _agent, _say
    from tests_real_ha.test_provider_wire_e2e import (
        _chat_sse_text,
        _chat_sse_tool_call,
        _install_wire,
    )
    from tests_stress.test_native_broadcast_authorization import _send_broadcast_tool

    monkeypatch.setattr(intercom, "IDLE_STABILITY_SECONDS", 0)
    target = "assist_satellite.hall"
    tools = [_send_broadcast_tool()]
    for name in ("service", "script"):
        function = (
            {"type": "native", "name": "execute_service_single"}
            if name == "service"
            else {
                "type": "script",
                "sequence": [
                    {
                        "action": "extended_openai_conversation_responses.broadcast",
                        "data": {"message": "{{ message }}", "entity_id": target},
                    }
                ],
            }
        )
        tools.append(
            {
                "spec": {
                    "name": name,
                    "description": "Send announcement",
                    "parameters": {"type": "object", "additionalProperties": True},
                },
                "function": function,
            }
        )
    agent = await _agent(
        hass,
        functions=tools,
        local_intents_enabled=False,
        function_tool_error_recovery=True,
    )
    manager = await async_get_intercom(hass)
    await manager.async_set_enabled(True)
    hass.states.async_set(target, "idle", {ATTR_SUPPORTED_FEATURES: ANNOUNCE_FEATURE})
    async_expose_entity(hass, "conversation", target, True)
    announcements = []

    async def announce(call):
        announcements.append(call.data["message"])

    hass.services.async_register("assist_satellite", "announce", announce)

    def invoke(route, call_id, message="Dinner is ready"):
        args = (
            {"message": message, "whole_home": True}
            if route == "native"
            else (
                {
                    "domain": "extended_openai_conversation_responses",
                    "service": "broadcast",
                    "service_data": {"message": message, "entity_id": target},
                }
                if route == "service"
                else {"message": message}
            )
        )
        return _chat_sse_tool_call(
            call_id, "send_broadcast" if route == "native" else route, args
        )

    try:
        _install_wire(
            monkeypatch,
            agent,
            [
                invoke(first, "first"),
                (
                    400,
                    {
                        "error": {
                            "message": "Failed continuation",
                            "type": "invalid_request_error",
                        }
                    },
                ),
            ],
        )
        result = await _say(hass, agent, "Make an announcement")
        await hass.async_block_till_done()
        assert result.response.error_code is not None
        assert announcements == ["Dinner is ready"]
        _install_wire(
            monkeypatch,
            agent,
            [invoke(second, "retry"), _chat_sse_text("Not repeated")],
        )
        retry = await _say(
            hass, agent, "Recover previous request", result.conversation_id
        )
        await hass.async_block_till_done()
        assert retry.response.error_code is not None
        assert announcements == ["Dinner is ready"]
        assert replay_safety(agent).effects
        # A different message remains executable before acknowledgement.
        _install_wire(
            monkeypatch,
            agent,
            [invoke("native", "different", "Good morning"), _chat_sse_text("Done")],
        )
        changed = await _say(
            hass, agent, "Send a different announcement", retry.conversation_id
        )
        await hass.async_block_till_done()
        assert changed.response.error_code is None
        assert announcements == ["Dinner is ready", "Good morning"]
        # Successful acknowledgement allows a deliberate later repetition.
        _install_wire(
            monkeypatch, agent, [invoke(second, "acknowledged"), _chat_sse_text("Done")]
        )
        final = await _say(hass, agent, "Announce it again", changed.conversation_id)
        await hass.async_block_till_done()
        assert final.response.error_code is None
        assert announcements == ["Dinner is ready", "Good morning", "Dinner is ready"]
    finally:
        await manager.async_shutdown()


@pytest.mark.parametrize("tool_enabled", [False, True])
async def test_documented_kitchen_rule_uses_real_script_and_current_tool_state(hass, monkeypatch, tool_enabled):
    from custom_components.extended_openai_conversation_responses.const import CONF_FUNCTION_TOOLS
    from tests_real_ha.test_cross_feature_acceptance import _agent, _say, _speech
    from tests_real_ha.test_provider_wire_e2e import _install_wire
    from tests_real_ha.test_request_rules_script_semantics import _local
    from tests_stress.test_native_broadcast_authorization import _send_broadcast_tool
    tool = _send_broadcast_tool()
    tool["enabled"] = tool_enabled
    agent = await _agent(hass, **{CONF_FUNCTION_TOOLS:[tool]})
    wire = _install_wire(monkeypatch, agent, [])
    manager = await async_get_intercom(hass)
    await manager.async_set_enabled(True)
    await manager.async_set_builtin_voice_command(False)
    hass.states.async_set("assist_satellite.kitchen", "responding", {
        "friendly_name":"Kitchen", ATTR_SUPPORTED_FEATURES:ANNOUNCE_FEATURE})
    monkeypatch.setattr(manager, "_schedule_drain", lambda _: None)
    monkeypatch.setattr(intercom, "async_call_later", lambda *_: lambda: None)
    rule = _local([{
        "action":"extended_openai_conversation_responses.call_function",
        "data":{"function":"send_broadcast", "arguments":{"destination":"kitchen", "message":"{{ message }}"}},
    }], phrase="tell the kitchen {message}", match_type="sentence_pattern", success="Broadcast queued.")
    await agent._request_rules.async_create(rule)
    result = await _say(hass, agent, "tell the kitchen dinner is ready")
    assert _speech(result, successful=tool_enabled) == ("Broadcast queued." if tool_enabled else "Failed safely")
    assert wire.requests == []
    assert len(manager.history()) == int(tool_enabled)
    if tool_enabled:
        assert manager.history()[0]["message"] == "dinner is ready"
        assert manager.history()[0]["targets"] == ["assist_satellite.kitchen"]
    await manager.async_shutdown()


@pytest.mark.parametrize("reason", ["master-off", "shortcut-off", "legacy-exclusion", "targeted", "timed"])
async def test_unmatched_or_disabled_command_never_uses_generic_hass_broadcast(hass, monkeypatch, reason):
    from tests_real_ha.test_cross_feature_acceptance import _agent, _say, _speech
    from tests_real_ha.test_provider_wire_e2e import _install_wire, _chat_sse_text
    agent = await _agent(hass, local_intents_enabled=True,
        local_intent_exclusions=["HassBroadcast"] if reason == "legacy-exclusion" else [])
    manager = await async_get_intercom(hass)
    await manager.async_set_enabled(reason != "master-off")
    await manager.async_set_builtin_voice_command(reason != "shortcut-off")
    wire = _install_wire(monkeypatch, agent, [_chat_sse_text("AI fallback")])
    text = {"targeted":"Broadcast to kitchen saying hello", "timed":"Broadcast in ten minutes dinner"}.get(reason, "Broadcast dinner")
    result = await _say(hass, agent, text)
    assert _speech(result) == "AI fallback"
    assert len(wire.requests) == 1
    assert manager.history() == []
    await manager.async_shutdown()


@pytest.mark.parametrize("change", ["guest", "shortcut"])
async def test_pending_builtin_admission_rechecks_live_policy(hass, monkeypatch, change):
    import asyncio
    from pytest_homeassistant_custom_component.common import MockUser
    from tests_real_ha.test_cross_feature_acceptance import _agent
    from tests_real_ha.test_provider_wire_e2e import _install_wire

    agent = await _agent(hass, local_intents_enabled=False)
    wire = _install_wire(monkeypatch, agent, [])
    manager = await async_get_intercom(hass)
    await manager.async_set_enabled(True)
    hass.states.async_set("assist_satellite.kitchen", "responding", {ATTR_SUPPORTED_FEATURES:ANNOUNCE_FEATURE})
    monkeypatch.setattr(manager, "_schedule_drain", lambda _: None)
    monkeypatch.setattr(intercom, "async_call_later", lambda *_: lambda: None)
    user = MockUser(is_owner=True)
    user.add_to_hass(hass)
    context = Context(user_id=user.id)
    entered, release = asyncio.Event(), asyncio.Event()
    authorize = intercom.async_broadcast_user
    async def blocked_authorization(*args, **kwargs):
        result = await authorize(*args, **kwargs)
        entered.set()
        await release.wait()
        return result
    monkeypatch.setattr(intercom, "async_broadcast_user", blocked_authorization)
    pending = asyncio.create_task(conversation.async_converse(
        hass=hass, text="Broadcast Dinner", conversation_id=None, context=context,
        language="en", agent_id=agent.entry.entry_id))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        if change == "guest":
            await agent._guest_mode.async_update_trusted(indefinite=True)
        else:
            await manager.async_set_builtin_voice_command(False)
        release.set()
        result = await asyncio.wait_for(pending, 5)
        assert result.response.error_code is not None
        assert manager.history() == []
        assert manager.pending() == []
        assert wire.requests == []
        if change == "shortcut":
            await manager.async_send("Manual send still works", whole_home=True, context=context)
            assert len(manager.history()) == 1
    finally:
        release.set()
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await manager.async_shutdown()


@pytest.fixture
def real_store_io():
    """Use actual queue storage for the admission race fixture."""


@pytest.mark.parametrize("api", ["chat_completions", "responses"])
@pytest.mark.parametrize(
    ("route", "change"),
    [
        ("immediate", "guest"),
        ("scheduled", "guest"),
        ("scheduled", "expired"),
        ("deferred", "guest"),
        ("deferred", "expired"),
    ],
)
async def test_pending_native_broadcast_rechecks_admission(
    hass, monkeypatch, freezer, real_store_io, api, route, change
):
    """Apply live Guest rules and the correct clock boundary at insertion."""
    import asyncio

    from custom_components.extended_openai_conversation_responses.delayed_tools import (
        delayed_tool_manager,
    )
    from pytest_homeassistant_custom_component.common import MockUser
    from tests_real_ha.test_delayed_tool_due_reauthorization import _execute_now
    from tests_real_ha.test_exact_action_timing import (
        _converse,
        _timed_agent,
        _wire_batch,
        _wire_formats,
    )
    from tests_real_ha.test_provider_wire_e2e import _install_wire
    from tests_stress.test_native_broadcast_authorization import (
        _SATELLITE,
        _send_broadcast_tool,
    )

    freezer.move_to("2026-12-02T22:00:00Z")
    monkeypatch.setattr(intercom, "IDLE_STABILITY_SECONDS", 0)
    monkeypatch.setattr(intercom, "async_call_later", lambda *_: lambda: None)
    caller = MockUser(is_owner=True).add_to_hass(hass)
    context = Context(user_id=caller.id)
    tool = _send_broadcast_tool()
    if route == "deferred":
        tool["function"] = {
            "type": "composite",
            "scheduling": {"mode": "deferred", "targets": "dynamic"},
            "sequence": [tool["function"]],
        }
    agent = await _timed_agent(hass, api, tool=tool)
    manager = await async_get_intercom(hass)
    await manager.async_set_enabled(True)
    hass.states.async_set(
        _SATELLITE, "idle", {ATTR_SUPPORTED_FEATURES: ANNOUNCE_FEATURE}
    )
    announced = []

    async def announce(call):
        announced.append((call.context.user_id, call.data["entity_id"]))

    hass.services.async_register("assist_satellite", "announce", announce)
    entered, release = asyncio.Event(), asyncio.Event()
    authorize = intercom.async_broadcast_user

    async def pause_first_authorization(*args):
        user = await authorize(*args)
        if not entered.is_set():
            entered.set()
            await release.wait()
        return user

    monkeypatch.setattr(intercom, "async_broadcast_user", pause_first_authorization)
    arguments = {
        "whole_home": True,
        "message": "Fixture announcement",
        "timing": {"mode": "now"}
        if route == "immediate"
        else {"mode": "delay", "delay_seconds": 30},
    }
    _, text, _ = _wire_formats(api)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _wire_batch(api, ("broadcast-admission", tool["spec"]["name"], arguments)),
            text("Done."),
        ],
    )

    async def ask():
        return await _converse(hass, agent, "Announce to everyone", context=context)

    scheduler = delayed_tool_manager(hass)
    assert scheduler is not None
    record = None
    try:
        if route != "immediate":
            result = await ask()
            assert result.response.error_code is None
            (record,) = scheduler._records.values()
        async with asyncio.TaskGroup() as tasks:
            execution = tasks.create_task(
                ask()
                if record is None
                else _execute_now(hass, scheduler, record.call_id, freezer)
            )
            try:
                # Taking over the delayed waiter advances the frozen clock by 30s.
                reached = tasks.create_task(asyncio.wait_for(entered.wait(), 60))
                done, _ = await asyncio.wait(
                    (execution, reached), return_when=asyncio.FIRST_COMPLETED
                )
                assert reached in done
                reached.result()
                assert manager.history() == []
                if change == "guest":
                    await agent._guest_mode.async_update_trusted(indefinite=True)
                else:
                    freezer.move_to("2026-12-02T22:16:00Z")
            finally:
                release.set()
        await hass.async_block_till_done()
        if route == "deferred" and change == "expired":
            assert announced == [(caller.id, _SATELLITE)]
            (message,) = manager.history()
            assert message["deliveries"][_SATELLITE]["status"] == "delivered"
        else:
            assert manager.history() == []
            assert announced == []
        assert not manager.pending()
        if record is not None:
            assert (await scheduler._store.async_load())["calls"] == []
            assert not await scheduler._async_execute_due(record.call_id)
            assert len(wire.requests) == 2
    finally:
        await manager.async_shutdown()


@pytest.mark.parametrize("change", ["active", "deactivated", "control", "read", "busy", "expired"])
async def test_queued_broadcast_rechecks_current_sender_authority(hass, monkeypatch, change):
    import asyncio

    from homeassistant.auth.permissions.const import POLICY_READ
    from tests_stress.test_native_broadcast_authorization import _SATELLITE, _user

    monkeypatch.setattr(intercom, "IDLE_STABILITY_SECONDS", 0)
    monkeypatch.setattr(intercom, "async_call_later", lambda *_: lambda: None)
    entry = _make_entry()
    await _setup_entry(hass, entry)
    caller = _user(can_control=True).add_to_hass(hass)
    manager = await async_get_intercom(hass)
    await manager.async_set_enabled(True)
    announced = []
    attrs = {ATTR_SUPPORTED_FEATURES: ANNOUNCE_FEATURE}

    async def announce(call):
        announced.append(call.context.user_id)

    hass.services.async_register("assist_satellite", "announce", announce)
    hass.states.async_set(_SATELLITE, "responding", attrs)
    try:
        await manager.async_send(
            "Queued fixture", entity_ids=[_SATELLITE], context=Context(user_id=caller.id)
        )
        assert manager.pending() and not announced
        if change == "deactivated":
            caller.is_active = False
        elif change in {"control", "read"}:
            actual = caller.permissions.check_entity
            monkeypatch.setattr(
                caller.permissions, "check_entity",
                lambda entity, policy: False
                if (policy == POLICY_READ) == (change == "read")
                else actual(entity, policy),
            )
        if change in {"busy", "expired"}:
            entered, release = asyncio.Event(), asyncio.Event()
            authorize = intercom.async_broadcast_user

            async def waiting_authorization(*args):
                user = await authorize(*args)
                entered.set()
                await release.wait()
                return user

            with monkeypatch.context() as during_check:
                during_check.setattr(intercom, "async_broadcast_user", waiting_authorization)
                hass.states.async_set(_SATELLITE, "idle", attrs)
                try:
                    await asyncio.wait_for(entered.wait(), 5)
                    if change == "busy":
                        hass.states.async_set(_SATELLITE, "responding", attrs)
                    else:
                        manager._queues[_SATELLITE][0].deadline = 0
                finally:
                    release.set()
                await hass.async_block_till_done()
            assert not announced
        if change == "busy":
            assert manager.pending()
        hass.states.async_set(_SATELLITE, "idle", attrs)
        await hass.async_block_till_done()
        assert not manager.pending()
        (row,) = manager.terminal_history()
        delivery = row["deliveries"][_SATELLITE]
        if change in {"active", "busy"}:
            assert announced == [caller.id]
            assert delivery["status"] == "delivered"
        elif change == "expired":
            assert delivery["status"] == "expired"
            assert delivery["detail"] == "queue_expired"
        else:
            assert announced == []
            assert delivery["status"] == "failed"
            assert delivery["detail"] == "authorization_refused"
        hass.states.async_set(_SATELLITE, "responding", attrs)
        hass.states.async_set(_SATELLITE, "idle", attrs)
        await hass.async_block_till_done()
        assert len(announced) == int(change in {"active", "busy"})
    finally:
        await manager.async_shutdown()
