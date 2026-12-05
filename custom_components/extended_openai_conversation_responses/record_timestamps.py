"""Chronological comparisons for validated timestamps in stored records."""

from datetime import UTC, datetime
from functools import lru_cache

from homeassistant.util import dt as dt_util

from .strict_json import has_surrogate


def parse_datetime(value: object) -> datetime | None:
    """Return a parsed timestamp or None for an invalid stored or submitted value."""
    if not isinstance(value, str) or has_surrogate(value):
        return None
    try:
        return dt_util.parse_datetime(value)
    except ValueError:
        # HA can raise for syntactically valid dates with impossible fields.
        return None


@lru_cache(maxsize=20_000)
def stored_timestamp_instant(value: str) -> datetime:
    """Compare stored timestamps without changing their representation.

    Legacy naive values use UTC. Aware datetime comparison handles offsets
    directly, including instants that would overflow when converted to UTC.
    """
    parsed = parse_datetime(value)
    assert parsed is not None  # Record validation precedes publication.
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed
