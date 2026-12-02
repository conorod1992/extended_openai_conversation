"""Distinguish unavailable registry adapters from unexpected lookup failures."""

from unittest.mock import Mock

import pytest

from tests.test_quiet_hours_discovery import (
    MEDIA,
    MID,
    setup_controls as _setup_controls,
)

setup_controls = _setup_controls


async def test_registry_lookup_failure_does_not_dispatch_or_claim_control(
    setup_controls, monkeypatch
):
    s = setup_controls
    original = s.registry.async_get

    def lookup(entity_id):
        if entity_id == MEDIA:
            raise AttributeError(
                "registry storage unexpectedly disconnected", name="unexpected_store"
            )
        return original(entity_id)

    # Discovery can still enumerate the device; the per-control identity read fails.
    monkeypatch.setattr(s.registry, "async_get", Mock(side_effect=lookup))
    with pytest.raises(AttributeError, match="unexpectedly disconnected"):
        await s.manager.async_reconcile(now=MID)
    assert (MEDIA, 0.2) not in s.calls
    assert MEDIA not in (s.manager.active or {}).get("controls", {})

    monkeypatch.setattr(s.registry, "async_get", original)
    await s.manager.async_reconcile(now=MID)
    assert (MEDIA, 0.2) in s.calls
    assert s.manager.active["controls"][MEDIA]["original_value"] == 0.8
