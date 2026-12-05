"""Verify Broadcast replay checks expiry and keeps uncertain admission evidence."""

import pytest

from custom_components.extended_openai_conversation_responses import intercom
from tests.test_broadcast_admission_contract import admission as _admission
from tests.test_broadcast_retry_admission import operation, send

admission = _admission


async def test_broadcast_retry_expires_during_authorization_without_dispatch(
    admission, monkeypatch
):
    manager, *_ = admission
    clock = [1000.0]
    monkeypatch.setattr(intercom.time, "monotonic", lambda: clock[0])
    key = operation(manager)
    first = await send(manager, key)
    auth = intercom.async_broadcast_user

    async def read_user(*args):
        user = await auth(*args)
        clock[0] += intercom.RETRY_WINDOW_SECONDS + 1
        return user

    monkeypatch.setattr(intercom, "async_broadcast_user", read_user)
    with pytest.raises(
        intercom.BroadcastRetryExpired, match="retry window is no longer available"
    ):
        await send(manager, key)
    assert [item["id"] for item in manager.history()] == [first["id"]]


async def test_timer_is_detached_if_retry_window_closes_before_admission(
    admission, monkeypatch
):
    manager, *_ = admission
    clock = [1000.0]
    monkeypatch.setattr(intercom.time, "monotonic", lambda: clock[0])
    key = operation(manager)
    detached = []

    def track(*args):
        clock[0] += intercom.RETRY_WINDOW_SECONDS + 1
        return lambda: detached.append(True)

    monkeypatch.setattr(intercom, "async_call_later", track)
    with pytest.raises(intercom.BroadcastRetryExpired, match="ended before admission"):
        await send(manager, key)
    assert detached == [True]
    assert manager.history() == []
