"""Preserve Home Assistant's exact unset marker for chats and script results."""

try:
    from homeassistant.helpers.typing import Undefined as UNDEFINED
except ImportError:  # Older Core, including 2026.7, only exports the original name.
    from homeassistant.helpers.typing import UNDEFINED as UNDEFINED
