"""Short-lived, one-use repeat approvals for selected native HA actions."""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from homeassistant.helpers import entity_registry as er

from .const import DOMAIN
from .public_errors import RepeatProblem, RepeatRefusal

_STORE = f"{DOMAIN}.repeat_protection"
CHOICES = {
    "lock.unlock": "Unlock a lock",
    "cover.open_cover": "Open a cover, door or gate",
    "script.turn_on": "Start a script",
}
WINDOW = 60


type _Bindings = tuple[tuple[str, str | None, str, str] | None, ...]


def _bindings(hass: Any, targets: tuple[str, ...]) -> _Bindings:
    """Keep the original registry identities even if an entity ID is reused."""
    registry = er.async_get(hass)
    return tuple(
        (row.id, row.device_id, row.platform, row.unique_id)
        if (row := registry.async_get(target)) is not None
        else None
        for target in targets
    )


@dataclass(slots=True)
class Repeat:
    agent: str
    caller: str
    operation: str
    targets: tuple[str, ...]
    expires: float
    bindings: _Bindings
    pending: bool = False
    approved: bool = False
    token: str = ""
    signature: str = ""
    timer: asyncio.TimerHandle | None = None

    def cancel(self) -> None:
        if self.timer is not None:
            self.timer.cancel()


def _live(hass: Any, entry_id: str) -> dict[tuple[Any, ...], Repeat]:
    records: dict[tuple[Any, ...], Repeat] = hass.data.setdefault(
        _STORE, {}
    ).setdefault(entry_id, {})
    now = asyncio.get_running_loop().time()
    for key in list(records):
        if records[key].expires <= now:
            records[key].cancel()
            del records[key]
    return records


def forget(hass: Any, entry_id: str) -> None:
    for item in hass.data.get(_STORE, {}).pop(entry_id, {}).values():
        item.cancel()


def pending(hass: Any, entry_id: str) -> list[Repeat]:
    return [
        item
        for item in _live(hass, entry_id).values()
        if item.pending and item.bindings == _bindings(hass, item.targets)
    ]


def approve(hass: Any, entry_id: str, token: str) -> bool:
    for item in pending(hass, entry_id):
        if item.token == token:
            item.approved = True
            item.pending = False
            return True
    return False


def check_repeat(entity: Any, effect: dict[str, Any], signature: str) -> None:
    """Check at the final dispatch boundary, after normal permissions and replay checks."""
    operation = f"{effect.get('domain')}.{effect.get('service')}"
    entry = getattr(entity, "entry", None)
    options = getattr(entry, "options", None)
    if (
        entry is None
        or operation not in CHOICES
        or not isinstance(options, Mapping)
        or options.get(operation.replace(".", "_")) is not True
    ):
        return
    agent = getattr(getattr(entity, "subentry", None), "subentry_id", None)
    caller = effect.get("user_id")
    data = effect.get("data")
    if not agent or not caller or not isinstance(data, dict) or signature == "*":
        raise RepeatRefusal(RepeatProblem.CALLER)
    targets = data.get("entity_id")
    if isinstance(targets, str):
        targets = [targets]
    if (
        not isinstance(targets, list)
        or not targets
        or not all(isinstance(t, str) for t in targets)
    ):
        raise RepeatRefusal(RepeatProblem.TARGETS)
    key = (agent, caller, operation, tuple(sorted(set(targets))))
    hass = entity.hass
    records = _live(hass, entry.entry_id)
    previous = records.get(key)
    bindings = _bindings(hass, key[-1])
    if previous and bindings != previous.bindings:
        previous.approved = previous.pending = False
        raise RepeatRefusal(RepeatProblem.CHANGED)
    if previous:
        if set(data) != {"entity_id"}:
            raise RepeatRefusal(RepeatProblem.ARGUMENTS)
        # Only the selection is unordered. Keep the actual service payload,
        # replay receipts, action order and all other effect fields unchanged.
        from .tool_replay_guard import effect_signature

        signature = effect_signature(
            "ha_service", {**effect, "data": {"entity_id": list(key[-1])}}
        )
        if not (previous.approved and previous.signature == signature):
            if not previous.pending or previous.signature != signature:
                previous.pending = True
                previous.approved = False
                previous.token = uuid4().hex
                previous.signature = signature
            raise RepeatRefusal(RepeatProblem.REVIEW)
    if len(records) >= 128 and previous is None:
        raise RepeatRefusal(RepeatProblem.BUSY)
    loop = asyncio.get_running_loop()
    record = Repeat(agent, caller, operation, key[-1], loop.time() + WINDOW, bindings)
    if previous:
        previous.cancel()
    records[key] = record

    def expire() -> None:
        if records.get(key) is record:
            records[key].cancel()
            del records[key]

    record.timer = loop.call_at(record.expires, expire)
