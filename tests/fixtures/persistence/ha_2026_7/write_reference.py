"""Regenerate these fictional inputs in a disposable 7.0.2 checkout only.

See README.md. Explicit pytest invocation in tests_real_ha of the *release*
uses its own service harness and its native Home Assistant Store writer.
"""

from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
from importlib.metadata import version
import json
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

import pytest
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_recorder_block_till_done,
    async_wait_recording_done,
)
from tests_real_ha import test_provider_wire_e2e as wire
from tests_real_ha.native_storage import hass_storage  # noqa: F401
from tests_real_ha.test_persistence_state_round_trips import _durable_rule

from custom_components.extended_openai_conversation_responses import (
    conversation_archive as archive,
    private_backup,
    request_rules,
    transfer,
)
from custom_components.extended_openai_conversation_responses.model_catalog import (
    EOAI_VERSION,
)
from custom_components.extended_openai_conversation_responses.scope import user_scope
from homeassistant.components import energy
from homeassistant.components.energy.data import (
    DEVICE_CONSUMPTION_SCHEMA,
    ENERGY_SOURCE_SCHEMA,
)
from homeassistant.components.recorder import statistics
from homeassistant.components.recorder.models.statistics import StatisticMeanType
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

STAMP = datetime(2026, 7, 14, 11, tzinfo=UTC)
ENTRY, AGENT = "fixture-entry", "fixture-assistant"


@pytest.fixture
def real_store_io():
    """Ask the release conftest to leave Core's native Store implementation intact."""


@pytest.fixture
def output():
    assert HA_VERSION == "2026.7.0" and str(EOAI_VERSION) == "7.0.2"
    assert version("openai") == "2.21.0"
    assert version("pytest-homeassistant-custom-component") == "0.13.344"
    path = Path(os.environ["EOAI_REFERENCE_DIR"])
    assert path.is_absolute() and path.is_dir()
    return path


def _write(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as file:
        json.dump(value, file, ensure_ascii=False, indent=2, sort_keys=True)
        file.write("\n")


def _save_envelopes(output, tmp_path):
    stores = {}
    for path in (tmp_path / ".storage").iterdir():
        if path.name == "energy" or path.name.startswith(
            (
                f"{archive.STORAGE_KEY_PREFIX}.{ENTRY}.{AGENT}.",
                f"{request_rules.STORAGE_KEY_PREFIX}.{ENTRY}.{AGENT}",
            )
        ):
            value = json.loads(path.read_bytes())
            assert value["key"] == path.name
            stores[path.name] = value
    assert len(stores) == 4, list(stores)
    _write(output / "stores.json", stores)


async def test_write_stores_and_transfer(hass, tmp_path, output, real_store_io):
    manager = await energy.async_get_manager(hass)
    sources = [
        {
            "type": "grid",
            "stat_energy_from": "sensor.grid",
            "stat_cost": "sensor.cost",
            "cost_adjustment_day": 0,
        },
        {"type": "gas", "stat_energy_from": "sensor.gas"},
        {"type": "water", "stat_energy_from": "sensor.water"},
        {
            "type": "battery",
            "stat_energy_from": "sensor.discharge",
            "stat_energy_to": "sensor.charge",
            "power_config": {
                "stat_rate_from": "sensor.power",
                "stat_rate_to": "sensor.reverse",
            },
            "stat_soc": "sensor.soc",
        },
    ]
    await manager.async_update(
        {
            "energy_sources": ENERGY_SOURCE_SCHEMA(sources),
            "device_consumption": [
                DEVICE_CONSUMPTION_SCHEMA({"stat_consumption": "sensor.load"})
            ],
            "device_consumption_water": [
                DEVICE_CONSUMPTION_SCHEMA({"stat_consumption": "sensor.tap"})
            ],
        }
    )
    # Flush the 60-second delayed write through this release's own Store.
    await manager._store.async_save(manager.data)
    rules = await request_rules.async_get_request_rules(hass, ENTRY, AGENT)
    await rules.async_create(_durable_rule())
    manager = await archive.async_get_archive(hass, ENTRY, AGENT)
    ids = [UUID(int=index) for index in range(1, 4)]
    with (
        patch.object(dt_util, "utcnow", return_value=STAMP),
        patch.object(archive, "uuid4", side_effect=ids),
    ):
        session = await manager.async_begin_session(
            "fixture-session",
            user_scope("fixture-owner", source="context"),
            "fictional-conversation",
            archive_enabled=True,
            shared_archive_enabled=False,
            inactivity_minutes=30,
        )
        for i in (1, 2):
            assert await manager.async_record_turn(
                session.session_id,
                run_id=f"run-{i}",
                user_text=f"Question {i}",
                assistant_text=f"Answer {i}",
                successful=True,
            )
        snapshot = await transfer.async_collect_transfer_snapshot(
            hass,
            SimpleNamespace(entry_id=ENTRY),
            SimpleNamespace(subentry_id=AGENT, title="Example assistant"),
            sections=["request_rules", "conversation_archive"],
        )
    await transfer.async_validate_export_snapshot(snapshot, AGENT)
    await asyncio.to_thread(
        _write, output / "transfer.json", private_backup.encode_document(snapshot)
    )
    await asyncio.to_thread(_save_envelopes, output, tmp_path)


def _dump_recorder(database, output):
    # Keep the actual schema, version and two statistics. Omit runtime events,
    # states and run bookkeeping. Freeze volatile creation times in the copy.
    with (
        closing(sqlite3.connect(database)) as source,
        closing(sqlite3.connect(":memory:")) as copy,
    ):
        source.backup(copy)
        assert copy.execute("SELECT COUNT(*) FROM statistics").fetchone() == (2,)
        assert copy.execute("SELECT COUNT(*) FROM statistics_meta").fetchone() == (1,)
        copy.execute("UPDATE statistics SET created_ts = ?", (STAMP.timestamp(),))
        copy.execute(
            "UPDATE schema_changes SET changed = ?",
            (STAMP.replace(tzinfo=None).isoformat(" "),),
        )
        copy.commit()
        keep = (
            'INSERT INTO "statistics"',
            'INSERT INTO "statistics_meta"',
            'INSERT INTO "schema_changes"',
            'INSERT INTO "migration_changes"',
        )
        with (output / "recorder.sql").open(
            "x", encoding="utf-8", newline="\n"
        ) as file:
            # SQLAlchemy may create independent indexes in a different order
            # across processes. Keep tables and rows in their original order.
            indexes = []
            for stmt in copy.iterdump():
                if stmt.startswith(("CREATE INDEX ", "CREATE UNIQUE INDEX ")):
                    indexes.append(stmt)
                    continue
                if stmt == "COMMIT;":
                    for index in sorted(indexes):
                        file.write(index + "\n")
                if not stmt.startswith("INSERT") or stmt.startswith(keep):
                    for line in stmt.splitlines():
                        file.write(line.rstrip() + "\n")


async def test_write_recorder(hass, tmp_path, output):
    database = tmp_path / "recorder.db"
    assert await async_setup_component(
        hass, "recorder", {"recorder": {"db_url": f"sqlite:///{database}"}}
    )
    await async_recorder_block_till_done(hass)
    await async_wait_recording_done(hass)
    statistics.async_import_statistics(
        hass,
        {
            "statistic_id": "sensor.fixture_temperature",
            "source": "recorder",
            "name": "Fixture temperature",
            "unit_of_measurement": "°C",
            "unit_class": "temperature",
            "has_mean": True,
            "mean_type": StatisticMeanType.ARITHMETIC,
            "has_sum": False,
        },
        [
            {"start": STAMP, "mean": 21.5, "min": 20.0, "max": 23.0},
            {
                "start": STAMP + timedelta(hours=1),
                "mean": 22.5,
                "min": 21.0,
                "max": 24.0,
            },
        ],
    )
    await async_recorder_block_till_done(hass)
    await async_wait_recording_done(hass)
    await asyncio.to_thread(_dump_recorder, database, output)


@pytest.mark.parametrize("api", ["chat_completions", "responses"])
async def test_write_conversation_replay(hass, output, monkeypatch, api):
    agent = await wire._agent(hass, api)
    calls = await wire._prepare_service(hass)
    text = "The test light is off."
    chat = api == "chat_completions"
    replies = (
        [wire._chat_sse_tool_call(), wire._chat_sse_text(text)]
        if chat
        else [wire._responses_sse_tool_call(), wire._responses_sse_text(text)]
    )
    transport = wire._install_wire(monkeypatch, agent, replies)
    result = await wire._say(hass, agent)
    assert wire._speech(result) == text
    assert len(calls) == 1 and len(transport.requests) == 2
    body = transport.requests[1]["body"]
    pair = [
        item
        for item in body["messages" if chat else "input"]
        if item.get("tool_calls")
        or item.get("role") == "tool"
        or item.get("type") in ("function_call", "function_call_output")
    ]
    assert len(pair) == 2
    await asyncio.to_thread(
        _write, output / f"{api}.json", {"sdk": version("openai"), "pair": pair}
    )
