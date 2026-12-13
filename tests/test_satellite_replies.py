"""Bounds and lifetime of the satellite's in-memory speech slot."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.extended_openai_conversation_responses import satellite_repeat
from custom_components.extended_openai_conversation_responses.satellite_repeat import (
    SatelliteReplies,
    SatelliteTurn,
)

_SOURCE = SatelliteTurn("assist_satellite.a", "registry", "device", "room", object())


def _answer(text="Hello", *, error=None):
    return SimpleNamespace(
        response=SimpleNamespace(
            speech={"plain": {"speech": text}} if text is not None else {},
            error_code=error,
        )
    )


@pytest.fixture
def replies(monkeypatch):
    loop = Mock()
    monkeypatch.setattr(
        satellite_repeat, "asyncio", SimpleNamespace(get_running_loop=lambda: loop)
    )
    cache = SatelliteReplies()
    cache.remember(_SOURCE, _answer())
    return cache, loop


def test_replacement_timer_and_eviction(replies, monkeypatch):
    cache, loop = replies
    first = loop.call_later.return_value
    loop.call_later.return_value = Mock()
    cache.remember(_SOURCE, _answer("New"))
    first.cancel.assert_called_once()
    assert cache.lookup(_SOURCE, "Could you please repeat that?") == "New"
    assert loop.call_later.call_count == 2
    delay, callback, origin = loop.call_later.call_args.args
    assert delay == 120
    callback(origin)
    assert not cache._answers

    monkeypatch.setattr(satellite_repeat, "_MAX_SATELLITES", 1)
    cache.remember(_SOURCE, _answer())
    other = replace(_SOURCE, entity_id="assist_satellite.b")
    cache.remember(other, _answer("Different"))
    assert cache.lookup(_SOURCE, "repeat that") is None
    assert cache.lookup(other, "repeat that") == "Different"
    cache.clear()
    assert not cache._answers


@pytest.mark.parametrize(
    "text,error",
    [
        ("", None),
        (" ", None),
        (None, None),
        ("x" * 32_769, None),
        ("Failed", "unknown"),
    ],
)
def test_unsuitable_speech_invalidates_previous(replies, text, error):
    cache, loop = replies
    cache.remember(_SOURCE, _answer(text, error=error))
    assert cache.lookup(_SOURCE, "repeat that") is None
    loop.call_later.return_value.cancel.assert_called_once()
    loop.call_later.assert_called_once()


@pytest.mark.parametrize(
    "change",
    [
        {"registry_id": "new"},
        {"device_id": "new"},
        {"guest_epoch": object()},
        {"scope_id": "new"},
    ],
)
def test_changed_origin_discards_the_slot(replies, change):
    cache, _ = replies
    assert cache.lookup(replace(_SOURCE, **change), "repeat that") is None
    assert cache.lookup(_SOURCE, "repeat that") is None
