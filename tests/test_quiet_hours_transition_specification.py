"""Execute authored transition/effect histories against the complete manager."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

from custom_components.extended_openai_conversation_responses import (
    quiet_hours_runtime as runtime,
)
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from tests.quiet_hours_transition_histories import (
    HISTORIES,
    Step,
    VOLUME_RETARGET_HISTORIES,
    check,
    exercise_history,
    restore_while_suspended,
    retire_without_restoration,
)
from tests.test_quiet_hours_runtime import (
    _config,
    _install_registry,
    _seed_room,
    _stateful_public_manager,
)


class MemoryTransitionDriver:
    def __init__(self, hass, monkeypatch, kind, deferred):
        self.hass, self.kind, self.deferred = hass, kind, deferred
        self.values = (
            {"quiet": 0.2, "baseline": 0.8, "alternate": 0.6, "retargeted": 0.3}
            if kind == "volume"
            else {"quiet": False, "baseline": True, "alternate": True}
        )
        self.entity = (
            "media_player.bedroom" if kind == "volume" else "switch.bedroom_wake_sound"
        )
        self.commands, self.pending = [], []
        self.command_contexts = []
        self.lose_ack = self.reject = False
        self.contextless = self.hold_feedback = False
        _install_registry(monkeypatch, "bedroom", aliases={"bedroom_alias": "bedroom"})
        self.satellites = ("assist_satellite.bedroom", "assist_satellite.bedroom_alias")
        self.manager = _stateful_public_manager(hass)
        _seed_room(hass, "bedroom", volume=0.8)
        self.manager._config = _config(
            wake_sound="unchanged" if kind == "volume" else "off"
        )
        if kind == "switch":
            # Isolate wake-sound ownership from independent volume application.
            hass.states.async_set("media_player.bedroom", "idle", {"volume_level": 0.1})
        self.report(self.values["baseline"], Context())
        self.now = datetime(2026, 11, 1, 22, 30, tzinfo=UTC)
        monkeypatch.setattr(runtime.dt_util, "now", lambda: self.now)
        self.config = self.manager._config
        self.departed = False
        self.saved = None
        self.bind()
        hass.services.async_call = AsyncMock(side_effect=self.service)

    def bind(self):
        self.manager._reschedule = lambda: None

        async def save(value):
            self.saved = deepcopy(value)

        self.manager._store = SimpleNamespace(
            async_save=save,
            async_load=AsyncMock(side_effect=lambda: deepcopy(self.saved)),
        )
        if self.departed:
            self.manager._discover_capabilities = lambda: []

    def report(self, value, context=None):
        if self.kind == "volume":
            self.hass.states.async_set(self.entity, "idle", {"volume_level": value})
        else:
            self.hass.states.async_set(self.entity, "on" if value else "off")
        self.hass.states.get(self.entity).context = context or Context()

    def offline(self):
        self.hass.states.async_set(self.entity, "unavailable")

    def current(self):
        state = self.hass.states.get(self.entity)
        if state.state == "unavailable":
            return None
        return (
            state.attributes["volume_level"]
            if self.kind == "volume"
            else state.state == "on"
        )

    async def service(self, domain, service, data, **kwargs):
        value = (
            data["volume_level"] if domain == "media_player" else service == "turn_on"
        )
        self.commands.append((domain, service, data["entity_id"], value))
        self.command_contexts.append(kwargs.get("context"))
        assert data["entity_id"] == self.entity
        assert domain == ("media_player" if self.kind == "volume" else "switch")
        if self.reject:
            self.reject = False
            raise HomeAssistantError("Service rejected without a report")
        context = None if self.contextless else kwargs.get("context")
        self.contextless = False
        if self.lose_ack:
            self.lose_ack = False
            self.report(value, context)
            raise HomeAssistantError("Acknowledgement lost after device report")
        if self.deferred or self.hold_feedback:
            self.pending.append((value, context))
        else:
            self.report(value, context)

    def feedback(self):
        if self.hold_feedback:
            return
        for value, context in self.pending:
            self.report(value, context)
        self.pending.clear()

    def policy_active(self):
        return self.hass.states.get(self.manager._state_entity_id()).state == "on"

    def depart(self):
        self.departed = True
        self.manager._discover_capabilities = lambda: []

    def return_to_policy(self):
        self.departed = False
        del self.manager._discover_capabilities

    def associate(self, mode):
        for satellite in self.satellites if mode == "shared" else self.satellites[1:]:
            self.hass.states.async_set(satellite, "idle")
        if mode == "second":
            self.hass.states.async_remove(self.satellites[0])

    def block_dispatch(self, blocked):
        self.hass.services.has_service.return_value = not blocked

    def replace_manager(self):
        retire_without_restoration(self.manager)
        self.manager = type(self.manager)(self.hass)
        self.bind()

    async def startup_restore(self):
        self.replace_manager()
        await restore_while_suspended(self.manager)

    async def crash(self):
        # Drop the manager without executing graceful shutdown restoration.
        self.replace_manager()
        await self.manager.async_setup()

    async def reconcile(self, hour):
        self.now = datetime(2026, 11, 1, 22, 30, tzinfo=UTC) + timedelta(hours=hour)
        await self.manager.async_reconcile(now=self.now)


@pytest.mark.parametrize("history", HISTORIES, ids=list(HISTORIES))
@pytest.mark.parametrize("kind", ["volume", "switch"])
@pytest.mark.parametrize("deferred", [False, True])
async def test_transition_specification(hass, monkeypatch, history, kind, deferred):
    driver = MemoryTransitionDriver(hass, monkeypatch, kind, deferred)
    await exercise_history(driver, HISTORIES[history])


@pytest.mark.parametrize("history", VOLUME_RETARGET_HISTORIES)
@pytest.mark.parametrize("deferred", [False, True])
async def test_contextless_retarget_history(hass, monkeypatch, history, deferred):
    driver = MemoryTransitionDriver(hass, monkeypatch, "volume", deferred)
    await exercise_history(driver, VOLUME_RETARGET_HISTORIES[history])


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    operations=st.lists(
        st.sampled_from(["satellite_missing", "satellite_returns", "suspend", "crash"]),
        max_size=9,
    ),
    independently_adjusted=st.booleans(),
    deferred=st.booleans(),
)
async def test_interruption_sequences_preserve_original_or_independent_volume(
    hass, monkeypatch, operations, independently_adjusted, deferred
):
    with monkeypatch.context() as scoped:
        scoped.setitem(hass.data, "_quiet_hours_test_states", {})
        scoped.setattr(hass.services, "async_call", hass.services.async_call)
        driver = MemoryTransitionDriver(hass, scoped, "volume", deferred)
        history = [check(0, "quiet", "quiet")]
        for index, action in enumerate(operations, 1):
            history.extend((Step(action, state="quiet"), check(index / 10, "quiet")))
        if independently_adjusted:
            history.extend((Step("report", "alternate"), check(1, "alternate"), check(10, "alternate")))
        else:
            history.append(check(10, "baseline", "baseline"))
        try:
            await exercise_history(driver, history)
        finally:
            await driver.manager.async_shutdown()
