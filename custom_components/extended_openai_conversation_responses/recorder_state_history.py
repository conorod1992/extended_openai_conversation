"""Bounded Recorder evidence for targeted raw-state questions."""

from __future__ import annotations

import asyncio
from bisect import bisect_left
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from homeassistant.components import recorder
from homeassistant.components.recorder.const import SupportedDialect
from homeassistant.components.recorder.core import Recorder
from homeassistant.components.recorder.db_schema import (
    EventData,
    Events,
    EventTypes,
    RecorderRuns,
    States,
    StatesMeta,
)
from homeassistant.components.recorder.models.time import process_timestamp
from homeassistant.components.recorder.tasks import SynchronizeTask
from homeassistant.components.recorder.util import session_scope
from homeassistant.const import EVENT_CALL_SERVICE, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .state_history_contract import MAX_STATE_HISTORY_ROWS, StateHistoryRequest

_MAX_COVERAGE_ROWS = 256
_COMMIT_TIMEOUT_SECONDS = 1.0
_NON_OBSERVABLE = {None, STATE_UNKNOWN, STATE_UNAVAILABLE}
_PAUSES_KEY = f"{DOMAIN}.recorder_pauses"
_PAUSE_SERVICES = {"enable", "disable"}

# HA emits compact call_service data and can omit empty service_data. Exact
# hashed lookups avoid scanning unrelated service payloads.
_PAUSE_PAYLOADS = {
    payload: service
    for service in _PAUSE_SERVICES
    for payload in (
        f'{{"domain":"recorder","service":"{service}"}}',
        f'{{"domain":"recorder","service":"{service}","service_data":{{}}}}',
    )
}


@callback
def async_track_recorder_pauses(hass: HomeAssistant) -> None:
    """Keep pause boundaries observed during this process, even if writes stop."""
    if _PAUSES_KEY in hass.data:
        return
    pauses: deque[tuple[float, str]] = deque(maxlen=_MAX_COVERAGE_ROWS + 1)

    @callback
    def observe(event: Event) -> None:
        service = event.data.get("service")
        if (
            event.data.get("domain") == "recorder"
            and isinstance(service, str)
            and service in _PAUSE_SERVICES
        ):
            pauses.append((event.time_fired_timestamp, service))

    hass.bus.async_listen(EVENT_CALL_SERVICE, observe)
    hass.data[_PAUSES_KEY] = pauses


@dataclass(frozen=True, slots=True)
class StateRow:
    id: int
    time: float
    state: str | None
    old_id: int | None
    changed: float | None = None

    def follows(self, previous: StateRow) -> bool:
        """Check the Recorder link and reject contradictory state timestamps."""
        if self.old_id != previous.id:
            return False
        if self.changed is None:
            # This includes force_update writes of the same raw value.
            return True
        return self.state == previous.state and self.changed == (
            previous.changed if previous.changed is not None else previous.time
        )


@dataclass(frozen=True, slots=True)
class RecordingSpan:
    start: float
    end: float
    tail_issue: str | None = None


@dataclass(frozen=True, slots=True)
class RecorderSnapshot:
    through: datetime
    committed: bool
    stopped: bool
    excluded: bool
    pauses: tuple[tuple[float, str], ...] = ()


class _CoverageLimit(Exception):
    """Recorder run or pause metadata exceeded the bounded read."""


def _pause_markers(
    session: Session, start: float, end: float
) -> list[tuple[float, str]]:
    data_ids = select(EventData.data_id).where(
        EventData.hash.in_(
            [
                EventData.hash_shared_data_bytes(payload.encode())
                for payload in _PAUSE_PAYLOADS
            ]
        ),
        EventData.shared_data.in_(_PAUSE_PAYLOADS),
    )
    markers = session.execute(
        select(Events.time_fired_ts, EventData.shared_data)
        .join(EventData, Events.data_id == EventData.data_id)
        .where(
            Events.data_id.in_(data_ids),
            Events.event_type_id
            == select(EventTypes.event_type_id)
            .where(EventTypes.event_type == EVENT_CALL_SERVICE)
            .scalar_subquery(),
            Events.time_fired_ts >= start,
            Events.time_fired_ts < end,
        )
        .order_by(Events.time_fired_ts, Events.event_id)
        .limit(_MAX_COVERAGE_ROWS + 1)
    ).all()
    if len(markers) > _MAX_COVERAGE_ROWS:
        raise _CoverageLimit
    return [
        (stamp, _PAUSE_PAYLOADS[payload])
        for stamp, payload in markers
        if stamp is not None and payload is not None
    ]


def _recording_spans(
    session: Session, start: datetime, end: datetime, snapshot: RecorderSnapshot
) -> tuple[list[RecordingSpan], set[str]]:
    """Use run boundaries and durable pause evidence to limit continuity."""
    runs = session.execute(
        select(RecorderRuns.start, RecorderRuns.end, RecorderRuns.closed_incorrect)
        .where(
            RecorderRuns.start < end,
            or_(RecorderRuns.end > start, RecorderRuns.end.is_(None)),
        )
        .order_by(RecorderRuns.start)
        .limit(_MAX_COVERAGE_ROWS + 1)
    ).all()
    if len(runs) > _MAX_COVERAGE_ROWS:
        raise _CoverageLimit
    if not runs:
        return [], {"outside_recorder_runs"}

    upper = snapshot.through.timestamp()
    markers = _pause_markers(
        session,
        process_timestamp(runs[0].start).timestamp(),
        min(upper, process_timestamp(runs[-1].end).timestamp())
        if runs[-1].end
        else upper,
    )
    markers = sorted(
        dict.fromkeys((*snapshot.pauses, *markers)), key=lambda marker: marker[0]
    )
    marker_times = [stamp for stamp, _ in markers]
    issues: set[str] = set()
    spans: list[RecordingSpan] = []
    window_start, window_end = start.timestamp(), end.timestamp()
    next_expected = window_start
    previous_end = float("-inf")
    for run_start, run_end, crashed in runs:
        left = process_timestamp(run_start).timestamp()
        right = process_timestamp(run_end).timestamp() if run_end else upper
        if left < previous_end or right <= left:
            return [], {"recorder_runs_unverified"}
        previous_end = right
        if next_expected < left:
            issues.add("outside_recorder_runs")
        next_expected = right

        active = run_end is None
        if active and snapshot.excluded:
            issues.add("excluded")
            continue
        if active and len(snapshot.pauses) > _MAX_COVERAGE_ROWS:
            issues.add("coverage_limit")
            continue
        tail_issue = "unclean_shutdown" if crashed else None
        if active and not snapshot.committed:
            tail_issue = "unverified_tail"

        run_markers = markers[
            bisect_left(marker_times, left) : bisect_left(marker_times, right)
        ]
        segments = []
        paused_at = None
        for stamp, service in run_markers:
            if service == "disable":
                if paused_at is None:
                    paused_at = stamp
                continue
            # An enable can be saved even when the disable was discarded by
            # Recorder. Without a starting marker this preceding span is opaque.
            if paused_at is not None and left < paused_at:
                segments.append(RecordingSpan(left, paused_at))
            if (
                paused_at if paused_at is not None else left
            ) < window_end and stamp > window_start:
                issues.add("recording_interrupted")
            left, paused_at = stamp, None
        if paused_at is not None:
            if paused_at < window_end:
                issues.add("recording_interrupted")
            if left < paused_at:
                segments.append(RecordingSpan(left, paused_at))
        elif active and snapshot.stopped:
            issues.add("recording_interrupted")
        elif left < right:
            segments.append(RecordingSpan(left, right, tail_issue))
        spans.extend(segments)
    if next_expected < window_end:
        issues.add("outside_recorder_runs")
    return spans, issues


def _state_rows(
    session: Session, entity_id: str, start: float, end: float, through: float
) -> tuple[list[StateRow], bool]:
    # Use the per-entity timestamp index, including for the nearest observation
    # on either side. Read no attributes and enforce the cap in SQL.
    statement = select(
        States.state_id,
        States.last_updated_ts,
        States.state,
        States.old_state_id,
        States.last_changed_ts,
    ).where(
        States.metadata_id
        == select(StatesMeta.metadata_id)
        .where(StatesMeta.entity_id == entity_id)
        .scalar_subquery()
    )
    ascending = (States.last_updated_ts, States.state_id)
    prior = session.execute(
        statement.where(States.last_updated_ts < start)
        .order_by(States.last_updated_ts.desc(), States.state_id.desc())
        .limit(1)
    ).first()
    rows = session.execute(
        statement.where(States.last_updated_ts >= start, States.last_updated_ts < end)
        .order_by(*ascending)
        .limit(MAX_STATE_HISTORY_ROWS + 1)
    ).all()
    truncated = len(rows) > MAX_STATE_HISTORY_ROWS
    after = (
        None
        if truncated
        else session.execute(
            statement.where(
                States.last_updated_ts >= end, States.last_updated_ts < through
            )
            .order_by(*ascending)
            .limit(1)
        ).first()
    )
    observations = list(rows[:MAX_STATE_HISTORY_ROWS])
    if prior is not None:
        observations.insert(0, prior)
    if after is not None:
        observations.append(after)
    return [
        StateRow(state_id, stamp, state, old_id, changed)
        for state_id, stamp, state, old_id, changed in observations
        if stamp is not None
    ], truncated


@dataclass(slots=True)
class _Evidence:
    start: float
    end: float
    target: str | None
    covered_until: float
    observed_seconds: float = 0.0
    target_seconds: float = 0.0
    present: bool = False
    entries: int = 0
    latest: tuple[float, str, str] | None = None
    latest_gap_end: float = float("-inf")
    transition_gap_end: float = float("-inf")
    issues: set[str] = field(default_factory=set)

    def interval(self, left: float, right: float, state: str | None) -> None:
        left, right = max(left, self.start), min(right, self.end)
        if left >= right:
            return
        elapsed = right - left
        if state is not None and state == self.target:
            self.present = True
            self.target_seconds += elapsed
        if state in _NON_OBSERVABLE:
            self.issues.add("unknown_or_unavailable")
            return
        if self.covered_until < left:
            self.latest_gap_end = left
        self.covered_until = right
        self.observed_seconds += elapsed

    def transition(self, row: StateRow, previous: StateRow | None) -> None:
        if not self.start <= row.time < self.end:
            return
        if row.state is None or row.state in _NON_OBSERVABLE:
            self.issues.add("unknown_or_unavailable")
        if (
            previous is None
            or previous.state is None
            or previous.state in _NON_OBSERVABLE
            or row.state is None
            or row.state in _NON_OBSERVABLE
        ):
            self.transition_gap_end = row.time
            return
        if previous.state != row.state and (
            self.target is None or self.target == row.state
        ):
            self.entries += 1
            self.latest = (row.time, previous.state, row.state)


def _summarize(
    name: str,
    request: StateHistoryRequest,
    rows: Sequence[StateRow] = (),
    spans: Sequence[RecordingSpan] = (),
    *,
    issues: set[str] | None = None,
    truncated: bool = False,
    failed: bool = False,
) -> dict[str, Any]:
    start, end = request.start.timestamp(), request.end.timestamp()
    evidence = _Evidence(start, end, request.target, start, issues=set(issues or ()))
    if request.target is not None:
        evidence.present = any(
            start <= row.time < end and row.state == request.target for row in rows
        )
    times = [row.time for row in rows]
    through = rows[-1].time if truncated else end
    if truncated:
        evidence.issues.add("row_limit")

    for span in spans:
        if span.end <= start or span.start >= through:
            continue
        first = bisect_left(times, span.start)
        limit = bisect_left(times, span.end, lo=first)
        previous = None
        for index in range(first, limit):
            row = rows[index]
            linked = previous is not None and row.follows(previous)
            if linked and previous is not None:
                evidence.interval(previous.time, row.time, previous.state)
            elif previous is not None and previous.time < end and row.time >= start:
                evidence.issues.add("state_chain_gap")
            elif previous is None and row.time >= start and span.start < end:
                evidence.issues.add("missing_baseline")
            evidence.transition(row, previous if linked else None)
            previous = row
        segment_end = min(span.end, through, end)
        if previous is None:
            evidence.issues.add("missing_baseline")
            if span.tail_issue:
                evidence.issues.add(span.tail_issue)
        elif previous.time < segment_end:
            if span.tail_issue:
                evidence.issues.add(span.tail_issue)
            else:
                evidence.interval(previous.time, segment_end, previous.state)

    if evidence.covered_until < end:
        evidence.latest_gap_end = end
    change_tool = name in {"get_last_state_change", "count_state_entries"}
    gap_end = (
        max(evidence.latest_gap_end, evidence.transition_gap_end)
        if change_tool
        else evidence.latest_gap_end
    )
    complete = gap_end == float("-inf") and not truncated and not failed
    if name == "state_occurred_within_range" and any(
        start <= row.time < end and row.state in _NON_OBSERVABLE for row in rows
    ):
        # Presence includes points with no elapsed time, for example two
        # observations with the same timestamp during a recovery.
        complete = False
        evidence.issues.add("unknown_or_unavailable")
    if not complete and not evidence.issues:
        evidence.issues.add("missing_baseline")
    result: dict[str, Any] = {
        "entity_id": request.entity_id,
        "window": {
            "start_time": request.start.isoformat(),
            "end_time": request.end.isoformat(),
        },
        "coverage": {
            "status": "failed" if failed else "complete" if complete else "partial",
            "observed_seconds": round(evidence.observed_seconds, 6),
            "issues": sorted(evidence.issues) if not complete else [],
        },
    }
    if request.target is not None:
        result["state"] = request.target
    if request.default_window:
        result["window"]["defaulted"] = True
    if name == "get_time_in_state":
        result["observed_seconds_in_state"] = (
            None if failed else round(evidence.target_seconds, 6)
        )
    elif name == "state_occurred_within_range":
        result["occurred"] = True if evidence.present else False if complete else None
    elif name == "count_state_entries":
        result["observed_count"] = None if failed else evidence.entries
    else:
        result["change"] = None
        if evidence.latest is not None:
            stamp, previous_state, new_state = evidence.latest
            result["change_status"] = (
                "confirmed" if gap_end < stamp and not truncated else "latest_observed"
            )
            result["change"] = {
                "time": dt_util.utc_from_timestamp(stamp).isoformat(),
                "previous_state": previous_state,
                "new_state": new_state,
            }
        else:
            result["change_status"] = "none" if complete else "unknown"
    return result


def _read_evidence(
    instance: Recorder,
    name: str,
    request: StateHistoryRequest,
    snapshot: RecorderSnapshot,
) -> dict[str, Any]:
    end = min(request.end, snapshot.through)
    issues = {"unverified_tail"} if end < request.end else set()
    if request.start >= end:
        return _summarize(name, request, issues=issues)

    with session_scope(session=instance.get_session(), read_only=True) as session:
        # Recorder uses WAL for SQLite. All statements must see the same data
        # while a concurrent purge or commit can change baselines or run rows.
        if instance.dialect_name == SupportedDialect.SQLITE:
            session.execute(text("BEGIN"))
        else:
            session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        rows, truncated = _state_rows(
            session,
            request.entity_id,
            request.start.timestamp(),
            end.timestamp(),
            snapshot.through.timestamp(),
        )
        try:
            spans, run_issues = _recording_spans(session, request.start, end, snapshot)
        except _CoverageLimit:
            spans, run_issues = [], {"coverage_limit"}
    return _summarize(
        name, request, rows, spans, issues=issues | run_issues, truncated=truncated
    )


async def async_state_history(
    hass: HomeAssistant,
    name: str,
    request: StateHistoryRequest,
    authorize: Callable[[], None],
) -> dict[str, Any]:
    """Read committed Recorder evidence on its executor after authorization."""
    through = dt_util.utcnow()
    try:
        instance = recorder.get_instance(hass)
    except KeyError:
        return _summarize(name, request, issues={"recorder_unavailable"}, failed=True)
    excluded = not recorder.is_entity_recorded(hass, request.entity_id)
    stopped = not (instance.recording and instance.enabled)
    committed = False
    if not excluded and not stopped and request.start < through:
        # Queue a barrier even if the queue currently looks empty: the writer
        # may already have dequeued a state event and be processing it.
        synchronized = hass.loop.create_future()
        instance.queue_task(SynchronizeTask(synchronized))
        try:
            async with asyncio.timeout(_COMMIT_TIMEOUT_SECONDS):
                await synchronized
            committed = True
        except TimeoutError:
            pass
        stopped = not (instance.recording and instance.enabled)
        authorize()
    try:
        return await instance.async_add_executor_job(
            _read_evidence,
            instance,
            name,
            request,
            RecorderSnapshot(
                through,
                committed,
                stopped,
                excluded,
                tuple(hass.data.get(_PAUSES_KEY, ())),
            ),
        )
    except HomeAssistantError, OSError, RuntimeError, SQLAlchemyError:
        return _summarize(name, request, issues={"read_failed"}, failed=True)
