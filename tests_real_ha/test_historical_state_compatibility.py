"""Read files created by the released integration on the minimum supported Core."""

from __future__ import annotations

import asyncio
from contextlib import closing
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3

import pytest
from pytest_homeassistant_custom_component.common import MockUser
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_recorder_block_till_done,
    async_wait_recording_done,
)
from tests_real_ha import test_provider_wire_e2e as wire
from tests_real_ha.native_storage import hass_storage  # noqa: F401
from tests_real_ha.test_management_backend_acceptance import (
    _conversation_subentry,
    _entry,
    _setup_entry,
)

from custom_components.extended_openai_conversation_responses import (
    backup,
    conversation_archive,
    request_rules,
    transfer,
)
from custom_components.extended_openai_conversation_responses.exceptions import (
    EntityNotExposed,
)
from custom_components.extended_openai_conversation_responses.functions.native import (
    NativeFunction,
)
from custom_components.extended_openai_conversation_responses.ha_permissions import (
    async_setup_ha_permissions,
    bind_active_ha_context,
)
from custom_components.extended_openai_conversation_responses.native_read_scope import (
    native_read_scope,
)
from custom_components.extended_openai_conversation_responses.persistence_hardening import (
    StorageRepairRequired,
)
from homeassistant.components import conversation, energy
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.core import Context
from homeassistant.exceptions import UnsupportedStorageVersionError
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

FIXTURES = Path(__file__).parents[1] / "tests/fixtures/persistence/ha_2026_7"
ENTRY, AGENT = "fixture-entry", "fixture-assistant"
OWNER = "user:fixture-owner"
STAMP = datetime(2026, 7, 14, 11, tzinfo=UTC)
RULE_KEY = f"{request_rules.STORAGE_KEY_PREFIX}.{ENTRY}.{AGENT}"


def _load(name):
    return json.loads((FIXTURES / name).read_bytes())


def _install(tmp_path, envelopes):
    storage = tmp_path / ".storage"
    storage.mkdir(exist_ok=True)
    for name, envelope in envelopes.items():
        assert name == envelope["key"] and Path(name).name == name
        with (storage / name).open("x", encoding="utf-8") as file:
            json.dump(envelope, file)


async def _check_rules_and_turns(hass, entry_id, subentry_id):
    rules = await request_rules.async_get_request_rules(hass, entry_id, subentry_id)
    assert rules.routing_available
    assert rules.match("good night").rule["id"] == "good-night"
    assert rules.match("good morning") is None
    archive = await conversation_archive.async_get_archive(hass, entry_id, subentry_id)
    [session] = (await archive.async_list_sessions(OWNER))["sessions"]
    turns = (await archive.async_get(OWNER, session["session_id"]))["turns"]
    assert [(turn["user_text"], turn["assistant_text"]) for turn in turns] == [
        ("Question 1", "Answer 1"),
        ("Question 2", "Answer 2"),
    ]
    with pytest.raises(ValueError, match="not found"):
        await archive.async_get("user:other", session["session_id"])


async def test_release_stores_preserve_rules_order_and_archived_owner(hass, tmp_path):
    stores = await asyncio.to_thread(_load, "stores.json")
    await asyncio.to_thread(_install, tmp_path, stores)
    await _check_rules_and_turns(hass, ENTRY, AGENT)
    # A fresh reader must agree with the live manager.
    fresh = request_rules.RequestRuleStore(
        hass, request_rules.STORAGE_VERSION, RULE_KEY
    )
    saved = await fresh.async_load()
    assert [rule["id"] for rule in saved["rules"]] == ["good-night"]


@pytest.mark.parametrize("kind", ["future", "truncated", "empty"])
async def test_future_and_partial_stores_are_not_empty_configurations(
    hass, tmp_path, kind
):
    envelope = (await asyncio.to_thread(_load, "stores.json"))[RULE_KEY]
    path = tmp_path / ".storage" / RULE_KEY
    if kind == "future":
        envelope["version"] = request_rules.STORAGE_VERSION + 1
    elif kind == "empty":
        envelope["data"]["rules"] = []
    raw = json.dumps(envelope).encode()
    if kind == "truncated":
        raw = raw[: len(raw) // 2]

    def seed():
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(raw)

    await asyncio.to_thread(seed)
    if kind == "empty":
        manager = await request_rules.async_get_request_rules(hass, ENTRY, AGENT)
        assert manager.routing_available and manager.snapshot()["rules"] == []
        return
    store = request_rules.RequestRuleStore(
        hass, request_rules.STORAGE_VERSION, RULE_KEY
    )
    failure = (
        UnsupportedStorageVersionError if kind == "future" else StorageRepairRequired
    )
    with pytest.raises(failure):
        await store.async_load()
    with pytest.raises(failure):
        await store.async_save({"rules": []})

    def evidence():
        # HA may quarantine an unreadable document on the first attempt.
        return [p.read_bytes() for p in path.parent.glob(path.name + "*")]

    assert await asyncio.to_thread(evidence) == [raw]


async def test_release_energy_rechecks_every_reference_after_migration(hass, tmp_path):
    stores = await asyncio.to_thread(_load, "stores.json")
    await asyncio.to_thread(_install, tmp_path, {"energy": stores["energy"]})
    expected = stores["energy"]["data"]
    manager = await energy.async_get_manager(hass)
    original = deepcopy(manager.data)
    # Core migrated this field away at Energy format 1.5, before the v2
    # resource layout. All other July fields remain part of the tool response.
    if (energy.data.STORAGE_VERSION, energy.data.STORAGE_MINOR_VERSION) >= (1, 5):
        assert expected["energy_sources"][0].pop("cost_adjustment_day") == 0
    owner = MockUser(id="energy-fixture-owner", is_owner=True)
    owner.add_to_hass(hass)
    await async_setup_ha_permissions(hass)
    battery = expected["energy_sources"][3]
    assert battery["stat_rate"] == "sensor.energy_battery_power_reverse_net_power"
    ids = {
        *(
            "sensor." + name
            for name in (
                "grid",
                "cost",
                "gas",
                "water",
                "power",
                "reverse",
                "discharge",
                "charge",
                "soc",
                "load",
                "tap",
            )
        ),
        battery["stat_rate"],
    }
    refs = [{"entity_id": key} for key in sorted(ids)]
    for key in ids:
        hass.states.async_set(key, "42")
        async_expose_entity(hass, conversation.DOMAIN, key, True)

    async def read():
        return await NativeFunction().get_energy(hass, {}, {}, None, refs)

    with bind_active_ha_context(Context(user_id=owner.id)):
        projected = await read()
        # Later versions add an optional list for gas-consuming devices.
        assert projected.pop("device_consumption_gas", []) == []
        assert projected == expected
        for hidden, removed in (
            ("sensor.cost", "grid"),
            ("sensor.gas", "gas"),
            ("sensor.water", "water"),
            ("sensor.reverse", "battery"),
            ("sensor.soc", "battery"),
            (battery["stat_rate"], "battery"),
        ):
            with native_read_scope(
                lambda: [r for r in refs if r["entity_id"] != hidden]
            ):
                scoped = await read()
            assert scoped["energy_sources"] == [
                s for s in expected["energy_sources"] if s["type"] != removed
            ]
        for hidden, field in (
            ("sensor.load", "device_consumption"),
            ("sensor.tap", "device_consumption_water"),
        ):
            with native_read_scope(
                lambda: [r for r in refs if r["entity_id"] != hidden]
            ):
                assert (await read()).get(field, []) == []
    assert manager.data == original


def _rebuild_database(path):
    with closing(sqlite3.connect(path)) as db:
        db.executescript((FIXTURES / "recorder.sql").read_text(encoding="utf-8"))
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("SELECT schema_version FROM schema_changes").fetchall() == [
            (53,)
        ]
        assert db.execute("SELECT COUNT(*) FROM statistics").fetchone() == (2,)


async def test_recorder_opens_july_database_and_preserves_samples_units_and_exposure(
    hass, tmp_path
):
    path = tmp_path / "historical.db"
    await asyncio.to_thread(_rebuild_database, path)
    assert await async_setup_component(
        hass, "recorder", {"recorder": {"db_url": f"sqlite:///{path}"}}
    )
    await async_recorder_block_till_done(hass)
    await async_wait_recording_done(hass)
    sensor = "sensor.fixture_temperature"
    refs = [{"entity_id": sensor}]
    hass.states.async_set(sensor, "23")
    async_expose_entity(hass, conversation.DOMAIN, sensor, True)
    args = {
        "statistic_ids": [sensor],
        "start_time": STAMP.isoformat(),
        "end_time": (STAMP + timedelta(hours=2)).isoformat(),
        "period": "hour",
        "types": ["mean", "min", "max"],
    }
    reader = NativeFunction()
    legacy = await reader.get_statistics(hass, {}, args, None, refs)
    assert [row["mean"] for row in legacy[sensor]] == [21.5, 22.5]
    assert [row["start"] for row in legacy[sensor]] == [
        STAMP.timestamp(),
        STAMP.timestamp() + 3600,
    ]
    config = {
        "type": "native",
        "name": "get_statistics",
        "statistics_format": "measurements",
    }
    result = await reader.get_statistics(
        hass, config, {**args, "units": {"temperature": "°F"}}, None, refs
    )
    report = result["series"][sensor]
    assert report["unit"] == "°F"
    assert [row["mean"] for row in report["rows"]] == pytest.approx([70.7, 72.5])
    assert [row["min"] for row in report["rows"]] == pytest.approx([68, 69.8])
    assert [row["max"] for row in report["rows"]] == pytest.approx([73.4, 75.2])
    async_expose_entity(hass, conversation.DOMAIN, sensor, False)
    with pytest.raises(EntityNotExposed):
        await reader.get_statistics(hass, config, args, None, refs)


async def test_release_transfer_restore_survives_reload_without_changing_provider(
    hass, monkeypatch
):
    document = await asyncio.to_thread(_load, "transfer.json")
    entry = _entry("Upgrade destination")
    await _setup_entry(hass, entry)
    agent = _conversation_subentry(entry)
    before = dict(entry.data)
    # Read as of the writer's session to keep a historical example inside
    # the configured retention period without weakening retention itself.
    monkeypatch.setattr(dt_util, "utcnow", lambda: STAMP + timedelta(hours=1))
    prepared = await transfer.async_inspect_transfer(document, agent.subentry_id)
    assert prepared.integration_version == "7.0.2"
    assert prepared.summary()["archive_turns"] == 2
    assert prepared.summary()["request_rules"] == 1
    for damaged in [{**document, "version": 10000}, json.dumps(document)[:-3]]:
        with pytest.raises(backup.BackupError):
            await transfer.async_inspect_transfer(damaged, agent.subentry_id)
    restored = await transfer.async_restore_transfer(
        hass,
        entry,
        agent,
        prepared,
        confirm_destination_references=True,
    )
    assert restored["status"] == "restored"
    await hass.async_block_till_done()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.data == before
    await _check_rules_and_turns(hass, entry.entry_id, agent.subentry_id)


@pytest.mark.parametrize("api", ["chat_completions", "responses"])
async def test_recorded_tool_exchange_replays_once_in_current_sdk(
    hass, monkeypatch, api
):
    reference = await asyncio.to_thread(_load, api + ".json")
    assert reference["sdk"] == "2.21.0"
    agent = await wire._agent(hass, api)
    calls = await wire._prepare_service(hass)
    chat = api == "chat_completions"
    text = "The test light is off."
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
    assert pair == reference["pair"]
