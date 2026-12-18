"""Preserve Home Assistant's exact unset marker for chats and script results."""

from typing import Final

from homeassistant.helpers import typing as ha_typing

# HA 2026.7 only has the old name. Avoid resolving the deprecated alias on newer HA.
UNDEFINED: Final[object] = (
    ha_typing.Undefined if hasattr(ha_typing, "Undefined") else ha_typing.UNDEFINED
)
