"""Measurement-aware native statistics and the legacy Recorder request contract."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from homeassistant.components import recorder
from homeassistant.components.recorder import statistics
from homeassistant.components.recorder.models.statistics import StatisticMeanType
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .public_errors import RecorderProblem, RecorderReadError
from .recorder_budget import (
    StatisticPeriod,
    checked_statistics_result,
    statistics_rows,
    statistics_session,
)

_MEAN_TYPES = frozenset({"mean", "min", "max"})
_SUM_TYPES = frozenset({"sum", "state", "change", "last_reset"})
_TYPES = _MEAN_TYPES | _SUM_TYPES
_STEP_MINUTES = {"5minute": 5, "hour": 60}


@dataclass(frozen=True, slots=True)
class StatisticsRequest:
    """A normalized, bounded query with an explicit interpretation of its end."""

    start: datetime
    recorder_end: datetime
    period: StatisticPeriod
    end_mode: str
    types: frozenset[str] | None
    units: dict[str, str] | None


def statistics_request(
    arguments: dict[str, Any], *, measurements: bool
) -> StatisticsRequest:
    """Validate value types and conversion targets before scheduling a read."""
    period = arguments["period"]
    calendar = period not in _STEP_MINUTES
    mode = arguments.get(
        "end_mode", "include_period" if calendar and not measurements else "exclusive"
    )
    if mode not in ("exclusive", "include_period") or (
        not calendar and mode != "exclusive"
    ):
        raise HomeAssistantError(
            "Use end_mode exclusive. Only day, week, month and year also allow include_period."
        )
    end = arguments["end_time"]
    if calendar and mode == "exclusive":
        # HA expands the final *local* bucket. Step back one instant in UTC
        # before alignment so DST and a partial last period both work.
        end -= timedelta(microseconds=1)
    types = arguments.get("types")
    if types is not None and (
        not isinstance(types, (list, tuple, set, frozenset))
        or not types
        or any(not isinstance(key, str) or key not in _TYPES for key in types)
    ):
        raise HomeAssistantError(
            "Use a non-empty list of statistics types: mean, min, max, sum, change, state or last_reset."
        )
    units = arguments.get("units")
    if units is not None and (
        not isinstance(units, dict)
        or any(
            not isinstance(key, str)
            or not isinstance(unit, str)
            or (converter := statistics.UNIT_CLASS_TO_UNIT_CONVERTER.get(key)) is None
            or unit not in converter.VALID_UNITS
            for key, unit in units.items()
        )
    ):
        raise HomeAssistantError(
            'Use supported Home Assistant unit classes and target units, e.g. {"temperature":"°F"}.'
        )
    return StatisticsRequest(
        arguments["start_time"],
        end,
        period,
        mode,
        frozenset(types) if types is not None else None,
        units.copy() if units is not None else None,
    )


def _boundary(value: datetime, period: StatisticPeriod, *, stop: bool) -> datetime:
    """Mirror HA's local calendar ranges and UTC sub-day bucket starts."""
    if step := _STEP_MINUTES.get(period):
        # The short-period query selects on row start >= start and < end.
        floor = value.replace(
            minute=value.minute // step * step, second=0, microsecond=0
        )
        return dt_util.as_local(
            floor if floor == value else floor + timedelta(minutes=step)
        )
    first = dt_util.as_local(value).replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "day":
        return first + timedelta(days=1) if stop else first
    if period == "week":
        return first + timedelta(days=(7 if stop else 0) - first.weekday())
    if period == "month":
        if stop:
            first = first.replace(day=28) + timedelta(days=4)
        return first.replace(day=1)
    return first.replace(year=first.year + int(stop), month=1, day=1)


def _window(query: StatisticsRequest) -> dict[str, str]:
    try:
        start = _boundary(query.start, query.period, stop=False)
        end = _boundary(query.recorder_end, query.period, stop=True)
    except (ValueError, OverflowError) as err:
        raise RecorderReadError(RecorderProblem.WINDOW) from err
    return {
        "time_zone": str(dt_util.DEFAULT_TIME_ZONE),
        "period": query.period,
        "end_mode": query.end_mode,
        "start": start.isoformat(),
        "end_exclusive": end.isoformat(),
    }


@dataclass(frozen=True, slots=True)
class _Measurement:
    """Only keep the metadata needed to interpret the requested rows."""

    metadata_id: int
    stored_unit: str | None
    unit_class: str | None
    display_unit: str | None
    has_sum: bool
    mean_type: StatisticMeanType


def _measurements(
    hass: HomeAssistant,
    session: Session,
    ids: set[str],
    units: dict[str, str],
) -> dict[str, _Measurement]:
    metadata = statistics.get_metadata_with_session(
        recorder.get_instance(hass), session, statistic_ids=ids
    )
    result = {}
    for key in ids.intersection(metadata):
        row_id, meta = metadata[key]
        declared, stored = meta["unit_class"], meta["unit_of_measurement"]
        # Recorder also infers the primary converter for older statistics
        # with no class or with a class incompatible with their stored unit.
        converter = statistics.UNIT_CLASS_TO_UNIT_CONVERTER.get(declared)
        if converter is None or stored not in converter.VALID_UNITS:
            converter = statistics.STATISTIC_UNIT_TO_UNIT_CONVERTER.get(stored)
        cls = converter.UNIT_CLASS if converter else None
        display = (
            units[cls]
            if cls in units
            else statistics.get_display_unit(hass, key, declared, stored)
        )
        result[key] = _Measurement(
            row_id, stored, cls, display, meta["has_sum"], meta["mean_type"]
        )
    return result


def _select(
    item: _Measurement,
    requested: frozenset[str] | None,
) -> tuple[frozenset[str], dict[str, Any]]:
    available = _SUM_TYPES if item.has_sum else frozenset()
    if item.mean_type is not StatisticMeanType.NONE:
        available |= _MEAN_TYPES
    if requested is None:
        requested = frozenset({"change" if item.has_sum else "mean"})
    selected = requested & available
    summary: dict[str, Any] = {
        "unit": item.display_unit,
        "types": sorted(selected),
        "rows": [],
    }
    if item.display_unit is None:
        summary["unit_status"] = "unitless"
    if missing := requested - available:
        summary.update(
            unavailable_types=sorted(missing), available_types=sorted(available)
        )
    if not selected:
        summary["status"] = "unsupported"
    return selected, summary


def _status(rows: list[dict[str, Any]], selected: frozenset[str]) -> str:
    if not rows:
        return "no_data"
    if not any(row.get(key) is not None for row in rows for key in selected):
        return "no_value"
    return "ok"


def bounded_measurements(
    hass: HomeAssistant, ids: set[str], query: StatisticsRequest
) -> dict[str, Any]:
    """Read only admitted IDs, sharing one work and output budget across groups."""
    window = _window(query)
    units = query.units or {}
    series: dict[str, dict[str, Any]] = {}
    groups: dict[tuple[frozenset[str], str | None, str | None], set[str]] = defaultdict(
        set
    )
    count = 0
    with statistics_session(hass, query.period) as session:
        items = _measurements(hass, session, ids, units)
        if items and units.keys() - {item.unit_class for item in items.values()}:
            raise RecorderReadError(RecorderProblem.UNIT_CLASS)
        for key in sorted(ids):
            if (item := items.get(key)) is None:
                series[key] = {
                    "status": "metadata_unavailable",
                    "unit": None,
                    "rows": [],
                }
                continue
            selected, series[key] = _select(item, query.types)
            if selected:
                display = item.display_unit if item.unit_class else None
                groups[selected, item.unit_class, display].add(key)
        for (selected, cls, display), keys in groups.items():
            # Pin the target per group. Two entities of the same class may
            # have different display units even within a single request.
            # Recorder treats None as the base unit of a unitless ratio.
            # Keep it pinned even if the state briefly switches to percent.
            targets: dict[str, Any] | None = {cls: display} if cls else None
            result = statistics_rows(
                hass,
                session,
                query.start,
                query.recorder_end,
                keys,
                query.period,
                targets,
                set(selected),
            )
            for key in keys:
                rows = result.get(key, [])
                count += len(rows)
                series[key].update(rows=rows, status=_status(rows, selected))
        if items != _measurements(hass, session, ids, units) or window != _window(
            query
        ):
            raise RecorderReadError(RecorderProblem.CHANGED)
    return checked_statistics_result({"window": window, "series": series}, count)
