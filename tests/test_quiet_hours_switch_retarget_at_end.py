"""Keep a retargeted wake sound owned until its feedback can be resolved."""

from datetime import datetime, timedelta

import pytest

from custom_components.extended_openai_conversation_responses import (
    quiet_hours_runtime as runtime,
)
from tests.test_quiet_hours_transition_specification import MemoryTransitionDriver


@pytest.mark.parametrize("settlement", ["feedback", "deadline"])
async def test_quiet_hours_end_waits_for_retargeted_wake_sound(
    hass, monkeypatch, settlement
):
    driver = MemoryTransitionDriver(hass, monkeypatch, "switch", deferred=False)
    monkeypatch.setattr(runtime.dt_util, "utcnow", lambda: driver.now)
    await driver.reconcile(0)
    assert driver.current() is False
    await driver.reconcile(8.5 - 1 / 3600)
    driver.hold_feedback = True
    await driver.manager.async_update_config(
        {**driver.manager.config.as_dict(), "wake_sound": "on"}
    )
    control = driver.saved["active"]["controls"][driver.entity]
    deadline = datetime.fromisoformat(control["retarget_feedback_until"])
    assert control["retarget_awaiting_feedback"]
    assert [command[-1] for command in driver.commands] == [False, True]
    assert driver.current() is False

    await driver.reconcile(8.5)
    assert driver.now < deadline
    assert driver.saved["active"]["controls"][driver.entity]["restoration_pending"]
    assert [command[-1] for command in driver.commands] == [False, True]

    driver.hold_feedback = False
    if settlement == "feedback":
        driver.feedback()
        assert driver.current() is True
        await driver.manager.async_reconcile(now=driver.now)
        assert [command[-1] for command in driver.commands] == [False, True]
    else:
        driver.now = deadline + timedelta(seconds=1)
        await driver.manager.async_reconcile(now=driver.now)
        assert [command[-1] for command in driver.commands] == [False, True, True]
    assert driver.current() is True
    active = driver.saved["active"]
    assert active is None or driver.entity not in active["controls"]
