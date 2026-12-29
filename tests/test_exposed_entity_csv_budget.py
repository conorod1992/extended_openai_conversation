"""Regression tests for safe exposed-device CSV rendering and prompt budgets."""

from __future__ import annotations

import csv
from io import StringIO
from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses import exposed_attributes
from custom_components.extended_openai_conversation_responses.const import (
    CONF_EXPOSED_ENTITIES_ENABLED,
    CONF_EXPOSED_ENTITIES_TEMPLATE,
    DEFAULT_EXPOSED_ENTITIES_CONTEXT_TEMPLATE,
)
from custom_components.extended_openai_conversation_responses.exposed_attributes import (
    CONF_EXPOSED_ENTITY_ATTRIBUTES,
    MAX_TOTAL_ATTRIBUTE_CONTEXT_CHARACTERS,
    _attribute_context_size,
    _csv_row,
    _render_grouped_default,
    _render_legacy_default,
    enrich_exposed_entities,
)
from homeassistant.helpers import entity_registry as er


def _install_registry(hass, entry_id: str, entity_id: str) -> None:
    entry = SimpleNamespace(id=entry_id, entity_id=entity_id)
    hass.data[er.DATA_REGISTRY] = SimpleNamespace(
        async_get=lambda requested: entry if requested == entity_id else None,
        entities=SimpleNamespace(
            get_entry=lambda requested: entry if requested == entry_id else None,
            values=lambda: [entry],
        ),
    )


def test_csv_row_round_trips_commas_quotes_and_line_breaks() -> None:
    fields = [
        "light.kitchen",
        'Kitchen, "secondary"\nupstairs',
        "on\rready",
        'Main/Alias, two/Quote "three"',
        '{"note":"line\\nvalue,with comma"}',
    ]

    rendered = _csv_row(fields)

    assert next(csv.reader(StringIO(rendered))) == fields


def test_grouped_default_uses_csv_writer_without_attributes(hass, monkeypatch) -> None:
    monkeypatch.setattr(
        exposed_attributes.ar,
        "async_get",
        lambda _: SimpleNamespace(async_get_area=lambda _: None),
    )
    monkeypatch.setattr(
        exposed_attributes,
        "get_entity_prompt_metadata",
        lambda _hass, _entity_id: SimpleNamespace(area_id="kitchen"),
    )
    entities = [
        {
            "entity_id": "light.kitchen",
            "name": 'Kitchen, "main"',
            "state": "on",
            "aliases": ["Ceiling, primary"],
        }
    ]

    rendered = _render_grouped_default(hass, entities, include_attributes=False)
    lines = rendered.splitlines()

    assert next(csv.reader([lines[1]])) == ["entity_id", "name", "state", "aliases"]
    assert lines[2] == "area_id=kitchen"
    assert next(csv.reader([lines[3]])) == [
        "light.kitchen",
        'Kitchen, "main"',
        "on",
        "Ceiling, primary",
    ]


def test_grouped_default_keeps_area_with_missing_floor(hass, monkeypatch) -> None:
    area = SimpleNamespace(name="Kitchen", floor_id="removed")
    monkeypatch.setattr(
        exposed_attributes.ar,
        "async_get",
        lambda _: SimpleNamespace(async_get_area=lambda _: area),
    )
    monkeypatch.setattr(
        exposed_attributes.fr,
        "async_get",
        lambda _: SimpleNamespace(async_get_floor=lambda _: None),
    )
    monkeypatch.setattr(
        exposed_attributes,
        "get_entity_prompt_metadata",
        lambda *_: SimpleNamespace(area_id="kitchen"),
    )
    entities = [{"entity_id": "light.ceiling", "name": "Ceiling", "state": "on"}]

    rendered = _render_grouped_default(hass, entities, include_attributes=False)

    area.floor_id = None
    assert rendered == _render_grouped_default(hass, entities, include_attributes=False)
    assert "area_name,Kitchen\nlight.ceiling,,on,\n" in rendered


@pytest.mark.parametrize(
    ("entity_id", "name", "expected"),
    [
        ("light.", "Ceiling", "Ceiling"),
        ("light.kitchen_light", "Kitchen Light", ""),
        ("light.bedroom_lamp_2", "Bedroom Lamp 2", ""),
        ("light.kitchen_light", "kitchen_light", ""),
        ("light.ke_ting_deng", "客厅灯", "客厅灯"),
        ("light.svet_kukhnia", "Свет кухня", "Свет кухня"),
        ("light.lumiere", "Lumière", "Lumière"),
        ("light.athena", "Αθήνα", "Αθήνα"),
        ("light.almTbk", "المطبخ", "المطبخ"),
        ("light.ri_ben_yu", "日本語", "日本語"),
        ("light.kitchen_light", "Kitchen-Light", "Kitchen-Light"),
        ("light.kitchen_light", "Kitchen Light!", "Kitchen Light!"),
        ("light.kitchen_light", "Kitchen  Light", "Kitchen  Light"),
        ("light.kitchen_light", "Kitchen_Light", "Kitchen_Light"),
        ("light.kitchen_light", "kitchen Light", ""),
    ],
)
def test_prompt_name_compaction_preserves_original_nonredundant_text(
    entity_id: str, name: str, expected: str
) -> None:
    from custom_components.extended_openai_conversation_responses.prompt import (
        _entity_prompt_name,
    )

    assert _entity_prompt_name({"entity_id": entity_id, "name": name}) == expected


@pytest.mark.parametrize(
    ("entity_id", "name", "expected"),
    [
        ("light.ke_ting_deng", "客厅灯", "客厅灯"),
        ("light.lumiere", "Lumière", "Lumière"),
        ("light.kitchen_light", "Kitchen Light", ""),
        ("light.kitchen_light", "Kitchen-Light", "Kitchen-Light"),
    ],
)
def test_grouped_default_prompt_retains_nonlatin_names_without_changing_csv(
    hass, monkeypatch, entity_id: str, name: str, expected: str
) -> None:
    monkeypatch.setattr(
        exposed_attributes,
        "get_entity_prompt_metadata",
        lambda _hass, _entity_id: SimpleNamespace(area_id=None),
    )
    rendered = _render_grouped_default(
        hass,
        [{"entity_id": entity_id, "name": name, "state": "on", "aliases": []}],
        include_attributes=False,
    )
    lines = rendered.splitlines()
    assert lines[0] == "## Available Devices"
    assert next(csv.reader([lines[1]])) == ["entity_id", "name", "state", "aliases"]
    assert lines[2] == "area_id="
    assert next(csv.reader([lines[3]])) == [entity_id, expected, "on", ""]


@pytest.mark.parametrize(
    ("entity_id", "expected_name"),
    [("light.bedroom", ""), ("light.lamp_plug", "Bedroom")],
)
def test_default_device_table_drops_only_aliases_matching_original_name(
    hass, monkeypatch, entity_id, expected_name
) -> None:
    from custom_components.extended_openai_conversation_responses.prompt import (
        _render_template,
    )

    monkeypatch.setattr(
        exposed_attributes,
        "get_entity_prompt_metadata",
        lambda _hass, _entity_id: SimpleNamespace(area_id=None),
    )
    entities = [
        {
            "entity_id": entity_id,
            "name": "Bedroom",
            "state": "on",
            "aliases": ["Bedroom", " Bedroom ", "bedroom", " Lamp "],
        }
    ]

    default = _render_grouped_default(hass, entities, include_attributes=False)
    assert next(csv.reader([default.splitlines()[3]])) == [
        entity_id,
        expected_name,
        "on",
        "bedroom/ Lamp ",
    ]
    assert (
        _render_template(
            hass,
            "[{{ exposed_entities[0].aliases | join('/') }}]",
            exposed_entities=entities,
            current_device_id=None,
            user_input=None,
            skills=[],
        )
        == "[Bedroom/ Bedroom /bedroom/ Lamp ]"
    )


@pytest.mark.parametrize("with_attributes", [False, True])
def test_saved_legacy_device_template_uses_csv_in_effective_prompt(
    hass, monkeypatch, with_attributes
):
    from custom_components.extended_openai_conversation_responses.prompt import (
        render_effective_prompt,
    )

    monkeypatch.setattr(exposed_attributes, "resolve_area_id", lambda *_: "study")
    sensor = {
        "entity_id": "sensor.air",
        "name": 'Conservatory, "Wall"',
        "state": "Air,quality",
        "aliases": ["Terrace, west"],
    }
    if with_attributes:
        sensor["attributes"] = {"reading": "fresh, dry"}

    def render(template):
        prompt = render_effective_prompt(
            hass,
            {
                "prompt": "Hello",
                CONF_EXPOSED_ENTITIES_ENABLED: True,
                CONF_EXPOSED_ENTITIES_TEMPLATE: template,
            },
            exposed_entities=[sensor],
            current_device_id=None,
            user_input=None,
            skills=[],
        )
        return next(
            s.text for s in prompt.sections if s.key == "exposed_entities_context"
        )

    for template in (
        DEFAULT_EXPOSED_ENTITIES_CONTEXT_TEMPLATE,
        DEFAULT_EXPOSED_ENTITIES_CONTEXT_TEMPLATE.strip(),
    ):
        header, row = list(csv.reader(render(template).splitlines()[2:4]))
        assert header == ["entity_id", "name", "state", "area_id", "aliases"] + (
            ["attributes"] if with_attributes else []
        )
        assert row == [
            "sensor.air",
            sensor["name"],
            sensor["state"],
            "study",
            "Terrace, west",
        ] + (['{"reading":"fresh, dry"}'] if with_attributes else [])
    assert render("Custom: {{ exposed_entities[0].state }}") == "Custom: Air,quality"


def test_legacy_default_quotes_fields_and_passes_raw_json_to_writer(
    hass, monkeypatch
) -> None:
    monkeypatch.setattr(exposed_attributes, "resolve_area_id", lambda *_args: "kitchen")
    entities = [
        {
            "entity_id": "light.kitchen",
            "name": "Kitchen, main",
            "state": 'on, "bright"',
            "aliases": ["Ceiling, primary"],
            "attributes": {"note": 'value, "quoted"'},
        }
    ]

    rendered = _render_legacy_default(hass, entities, include_attributes=True)
    lines = rendered.splitlines()

    assert next(csv.reader([lines[2]])) == [
        "entity_id",
        "name",
        "state",
        "area_id",
        "aliases",
        "attributes",
    ]
    assert next(csv.reader([lines[3]])) == [
        "light.kitchen",
        "Kitchen, main",
        'on, "bright"',
        "kitchen",
        "Ceiling, primary",
        '{"note":"value, \\"quoted\\""}',
    ]


def test_aggregate_budget_counts_final_csv_encoded_attribute_cell(hass) -> None:
    entity_id = "sensor.verbose"
    _install_registry(hass, "stable", entity_id)
    attributes = {f"attribute_{index}": '"' * 300 for index in range(64)}
    hass.states.get.return_value = SimpleNamespace(attributes=attributes)

    result = enrich_exposed_entities(
        hass,
        {
            CONF_EXPOSED_ENTITIES_ENABLED: True,
            CONF_EXPOSED_ENTITY_ATTRIBUTES: {
                "registry:stable": sorted(attributes),
            },
        },
        [
            {
                "entity_id": entity_id,
                "name": "Verbose",
                "state": "on",
                "aliases": [],
            }
        ],
    )
    emitted = result[0]["attributes"]

    assert 0 < len(emitted) < len(attributes)
    assert _attribute_context_size(emitted) <= MAX_TOTAL_ATTRIBUTE_CONTEXT_CHARACTERS

    next_name = next(name for name in sorted(attributes) if name not in emitted)
    assert (
        _attribute_context_size({**emitted, next_name: attributes[next_name]})
        > MAX_TOTAL_ATTRIBUTE_CONTEXT_CHARACTERS
    )
