"""Short-lived speech replay for ordinary Assist satellite conversations."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import re
from time import monotonic

from homeassistant.components.conversation import ConversationInput, ConversationResult
from homeassistant.core import HomeAssistant

from .guest_mode import GuestModeManager
from .request_origin import registered_satellite

_REPEAT = re.compile(
    r"(?:(?:please,? |(?:can|could) you (?:please )?)?"
    r"(?:repeat (?:that|your last (?:answer|response))|say that again)"
    r"|what did you just say|come again)(?:,? please)?[.?!]*"
)
_LIFETIME = 120
_MAX_SATELLITES = 128
_MAX_CHARACTERS = 32_768


@dataclass(frozen=True, slots=True)
class SatelliteTurn:
    """Bind the physical source and privacy boundary before the turn runs."""

    entity_id: str
    registry_id: str
    device_id: str | None
    scope_id: str
    guest_epoch: object

    @classmethod
    def resolve(
        cls,
        hass: HomeAssistant,
        request: ConversationInput,
        scope_id: str,
        guest: GuestModeManager | None,
    ) -> SatelliteTurn | None:
        # Authenticated conversation API clients can supply their own satellite
        # and device IDs. Only use the unsigned satellite path for local replay.
        satellite = getattr(request, "satellite_id", None)
        if not satellite or request.context.user_id is not None or guest is None:
            return None
        entry = registered_satellite(hass, satellite)
        if (
            entry is None
            or entry.disabled
            or (request.device_id and request.device_id != entry.device_id)
            or not guest.authoritative_available
            or guest.is_active()
        ):
            return None
        return cls(satellite, entry.id, entry.device_id, scope_id, guest.access_epoch)


@dataclass(slots=True)
class _Answer:
    origin: SatelliteTurn
    speech: str
    expires: float
    timer: asyncio.TimerHandle


class SatelliteReplies:
    """One bounded answer per satellite, owned by a single loaded assistant."""

    def __init__(self) -> None:
        self._answers: dict[str, _Answer] = {}

    def clear(self) -> None:
        for answer in self._answers.values():
            answer.timer.cancel()
        self._answers.clear()

    def forget(self, origin: SatelliteTurn) -> None:
        if previous := self._answers.pop(origin.entity_id, None):
            previous.timer.cancel()

    def remember(self, origin: SatelliteTurn, result: ConversationResult) -> None:
        """Store only completed plain speech, after any configured cleanup."""
        self.forget(origin)
        speech = result.response.speech.get("plain", {}).get("speech")
        if (
            result.response.error_code is not None
            or not isinstance(speech, str)
            or not 0 < len(speech) <= _MAX_CHARACTERS
            or not speech.strip()
        ):
            return
        if len(self._answers) >= _MAX_SATELLITES:
            self.forget(next(iter(self._answers.values())).origin)
        timer = asyncio.get_running_loop().call_later(_LIFETIME, self.forget, origin)
        self._answers[origin.entity_id] = _Answer(
            origin, speech, monotonic() + _LIFETIME, timer
        )

    def lookup(self, origin: SatelliteTurn, text: str) -> str | None:
        """A miss leaves routing untouched. A hit never renews the deadline."""
        answer = self._answers.get(origin.entity_id)
        if answer is None:
            return None
        if answer.origin != origin or monotonic() >= answer.expires:
            self.forget(origin)
            return None
        if _REPEAT.fullmatch(" ".join(text.casefold().split())):
            return answer.speech
        return None
