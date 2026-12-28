"""Recorder evidence survives a clean restart in an independent HA process."""

from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import sqlite3

import pytest

from tests_real_ha.process_harness import run_python_child
from tests_real_ha.recorder_queries import (
    GARAGE as _GARAGE,
    commit_recorder as _commit,
    read_history as _read,
)

_DOMAIN = "extended_openai_conversation_responses"
_PHASE = "EOAI_RECORDER_PAUSE_RESTART_PHASE"
_REPORT = "recorder-pause-restart.json"
_PHASE_TIMEOUT = 90


# Keep each real HA process bounded by its own timeout. An earlier pytest
# interruption bypasses the child harness's timeout and diagnostic collection.
@pytest.mark.timeout(2 * _PHASE_TIMEOUT + 10)
def test_recorder_pause_and_rejected_attempts_across_process_restart(tmp_path):
    source = Path(__file__).resolve().parents[1] / "custom_components" / _DOMAIN
    shutil.copytree(source, tmp_path / "custom_components" / _DOMAIN)
    for phase in ("record", "restart"):
        result = run_python_child(
            __file__, cwd=tmp_path, extra_env={_PHASE: phase}, timeout=_PHASE_TIMEOUT
        )
        assert result.returncode == 0, f"{phase}\n{result.stdout}\n{result.stderr}"


async def _read_windows(hass, windows):
    results = {}
    for key, values in windows.items():
        start, end = map(datetime.fromisoformat, values)
        results[key] = [
            await _read(hass, "get_time_in_state", start, end),
            await _read(hass, "count_state_entries", start, end),
            await _read(hass, "get_last_state_change", start, end),
            await _read(hass, "state_occurred_within_range", start, end, "off"),
        ]
    return results


def _check_results(results, report):
    duration, entries, change, presence = results["paused"]
    assert all(item["coverage"]["status"] == "partial" for item in results["paused"])
    assert "recording_interrupted" in duration["coverage"]["issues"]
    assert duration["observed_seconds_in_state"] == pytest.approx(
        report["after_observation_seconds"], abs=0.000002
    )
    assert duration["coverage"]["observed_seconds"] < report["paused_window_seconds"]
    assert entries["observed_count"] == 0
    assert change["change"] is None and change["change_status"] == "unknown"
    assert presence["occurred"] is True

    duration, entries, change, presence = results["rejected"]
    assert all(item["coverage"]["status"] == "complete" for item in results["rejected"])
    assert duration["observed_seconds_in_state"] == pytest.approx(
        report["rejected_window_seconds"], abs=0.000002
    )
    assert entries["observed_count"] == 0
    assert change["change_status"] == "none"
    assert presence["occurred"] is False


def _check_retained_attempts(config_dir, report):
    start, end = map(datetime.fromisoformat, report["windows"]["rejected"])
    with closing(sqlite3.connect(config_dir / "home-assistant_v2.db")) as db:
        data = db.execute(
            "SELECT shared_data FROM events "
            "JOIN event_data USING(data_id) JOIN event_types USING(event_type_id) "
            "WHERE event_types.event_type = 'call_service' AND time_fired_ts >= ? AND time_fired_ts < ? "
            "ORDER BY time_fired_ts, event_id",
            (start.timestamp(), end.timestamp()),
        ).fetchall()
    attempts = [json.loads(row[0]) for row in data]
    assert [row["service"] for row in attempts if row["domain"] == "recorder"] == [
        "disable",
        "enable",
    ]


async def _record(hass, instance):
    from homeassistant.auth.const import GROUP_ID_USER
    from homeassistant.core import Context
    from homeassistant.exceptions import Unauthorized
    from homeassistant.util import dt as dt_util

    hass.states.async_set(_GARAGE, "off")
    await _commit(hass, instance)
    start = dt_util.utcnow()

    # Give the known pre-pause state a distinct interval.
    await asyncio.sleep(0.01)
    await hass.services.async_call("recorder", "disable", blocking=True)
    assert not instance.enabled
    hass.states.async_set(_GARAGE, "on")
    await _commit(hass, instance)
    await asyncio.sleep(0.05)
    await hass.services.async_call("recorder", "enable", blocking=True)
    assert instance.enabled
    await hass.async_block_till_done()
    # A forced observation has the same Recorder link and timestamps as an
    # apparent off-to-on transition, so the retained pause must break the chain.
    hass.states.async_set(_GARAGE, "on", force_update=True)
    observed = hass.states.get(_GARAGE).last_updated
    await _commit(hass, instance)
    paused_end = dt_util.utcnow()

    await hass.auth.async_create_user("HA owner")
    user = await hass.auth.async_create_user(
        "Recorder reader", group_ids=[GROUP_ID_USER]
    )
    assert not user.is_admin
    rejected_start = dt_util.utcnow()
    for service in ("disable", "enable"):
        with pytest.raises(Unauthorized):
            await hass.services.async_call(
                "recorder", service, blocking=True, context=Context(user_id=user.id)
            )
        assert instance.enabled and instance.recording
    await _commit(hass, instance)
    end = dt_util.utcnow()

    report = {
        "windows": {
            "paused": [start.isoformat(), paused_end.isoformat()],
            "rejected": [rejected_start.isoformat(), end.isoformat()],
        },
        "after_observation_seconds": (paused_end - observed).total_seconds(),
        "paused_window_seconds": (paused_end - start).total_seconds(),
        "rejected_window_seconds": (end - rejected_start).total_seconds(),
    }
    report["results"] = await _read_windows(hass, report["windows"])
    _check_results(report["results"], report)
    return report


async def _child_main():
    from custom_components.extended_openai_conversation_responses.ha_permissions import (
        bind_active_ha_context,
    )
    from custom_components.extended_openai_conversation_responses.recorder_state_history import (
        async_setup_recorder_pauses,
    )
    from homeassistant import bootstrap, loader
    from homeassistant.components import conversation, recorder
    from homeassistant.components.homeassistant.exposed_entities import (
        async_expose_entity,
    )
    from homeassistant.core import HomeAssistant

    config_dir = Path.cwd()
    report_file = config_dir / _REPORT
    phase = os.environ[_PHASE]
    hass = HomeAssistant(str(config_dir))
    hass.config.skip_pip = True
    loader.async_setup(hass)
    assert await bootstrap.async_from_config_dict(
        {"recorder": {"auto_purge": False, "commit_interval": 0}}, hass
    )
    await async_setup_recorder_pauses(hass)
    await hass.async_start()
    instance = recorder.get_instance(hass)
    await _commit(hass, instance)
    async_expose_entity(hass, conversation.DOMAIN, _GARAGE, True)

    try:
        with bind_active_ha_context(None):
            if phase == "record":
                report = await _record(hass, instance)
            else:
                report = json.loads(report_file.read_text(encoding="utf-8"))
                hass.states.async_set(_GARAGE, "on")
                results = await _read_windows(hass, report["windows"])
                _check_results(results, report)
                assert results == report["results"]
    finally:
        await hass.async_stop()
    _check_retained_attempts(config_dir, report)
    if phase == "record":
        report_file.write_text(json.dumps(report), encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(_child_main())
