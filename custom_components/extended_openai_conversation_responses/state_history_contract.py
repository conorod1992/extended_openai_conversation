"""Input and limits for the single-entity Recorder history tools."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from homeassistant.const import MAX_LENGTH_STATE_STATE
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .safety_hardening import (
    MAX_HISTORY_SPAN,
    _offset_datetime,
    _parse_datetime,
    _validate_time_window,
)

STATE_HISTORY_TOOLS = frozenset(
    {
        "get_time_in_state",
        "get_last_state_change",
        "state_occurred_within_range",
        "count_state_entries",
    }
)
LAST_STATE_LOOKBACK_DAYS = 7
MAX_STATE_HISTORY_ROWS = 4096


@dataclass(frozen=True, slots=True)
class StateHistoryRequest:
    entity_id: str
    target: str | None
    start: datetime
    end: datetime
    default_window: bool


def state_history_request(
    name: str, arguments: Mapping[str, object]
) -> StateHistoryRequest:
    """Use the raw state and the same ISO date rules as native history."""
    entity_id = arguments.get("entity_id")
    if not isinstance(entity_id, str) or not entity_id:
        raise HomeAssistantError("entity_id must be one exposed entity ID")
    last_change = name == "get_last_state_change"
    state = arguments.get("state")
    if (not last_change or "state" in arguments) and (
        not isinstance(state, str) or len(state) > MAX_LENGTH_STATE_STATE
    ):
        raise HomeAssistantError("state must be a raw Home Assistant state string")

    default_window = last_change and not {"start_time", "end_time"} & arguments.keys()
    if default_window:
        end = dt_util.utcnow()
        start = _offset_datetime(
            end, -timedelta(days=LAST_STATE_LOOKBACK_DAYS), "start_time"
        )
    else:
        start = _parse_datetime(arguments.get("start_time"), "start_time")
        end = _parse_datetime(arguments.get("end_time"), "end_time")
    _validate_time_window(start, end, MAX_HISTORY_SPAN)
    return StateHistoryRequest(
        entity_id, state if isinstance(state, str) else None, start, end, default_window
    )
