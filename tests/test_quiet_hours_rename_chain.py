"""Saved Quiet Hours selections survive a chain of colliding registry renames."""

from copy import deepcopy

from tests.test_quiet_hours_discovery import (
    MEDIA,
    MID,
    SAT,
    _entry,
    setup_controls as _setup_controls,
)

setup_controls = _setup_controls


async def test_quiet_hours_defers_entire_rename_chain_until_destination_is_released(
    setup_controls,
):
    s = setup_controls
    middle = "assist_satellite.office"
    destination = "assist_satellite.study"
    office_media = "media_player.office"
    study_media = "media_player.study"
    s.entries[middle] = _entry(middle, device_id="office")
    s.entries[office_media] = _entry(office_media, device_id="office")
    s.entries[study_media] = _entry(study_media, device_id="study")
    s.report(middle, "idle")
    s.report(office_media, 0.7)
    s.report(study_media, 0.6)
    snapshot = s.manager.snapshot()
    await s.manager.async_update_config(
        {
            **snapshot["config"],
            "overrides": {
                SAT: {"media_player_entity_id": MEDIA},
                middle: {"media_player_entity_id": office_media},
                destination: {"media_player_entity_id": study_media},
            },
        },
        expected_revision=snapshot["revision"],
    )
    bindings = deepcopy(s.stored["selection_identities"])
    assert destination not in bindings

    bedroom_entry = s.entries.pop(SAT)
    office_entry = s.entries.pop(middle)
    office_entry.entity_id = destination
    s.entries[destination] = office_entry
    bedroom_entry.entity_id = middle
    s.entries[middle] = bedroom_entry
    s.states.pop(SAT)
    s.report(destination, "idle")

    await s.manager.async_reconcile(now=MID)

    blocked = s.manager.snapshot()
    assert s.stored["selection_identities"] == bindings
    assert {SAT, middle, destination} == set(blocked["config"]["overrides"])
    assert all(
        blocked["selection_issues"][satellite]["status"] == "rename_conflict"
        for satellite in (SAT, middle, destination)
    )
    assert all(entity != study_media for entity, _ in s.calls)

    recovered = deepcopy(blocked["config"])
    del recovered["overrides"][destination]
    await s.manager.async_update_config(
        recovered, expected_revision=blocked["revision"]
    )

    overrides = s.manager.config.as_dict()["overrides"]
    assert SAT not in overrides
    assert overrides[middle]["media_player_entity_id"] == MEDIA
    assert overrides[destination]["media_player_entity_id"] == office_media
    assert s.stored["selection_identities"][middle] == bindings[SAT]
    assert s.stored["selection_identities"][destination] == bindings[middle]
