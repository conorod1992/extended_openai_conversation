"""Regression tests for model-facing exposed-entity aliases."""

from custom_components.extended_openai_conversation_responses.helpers import (
    normalize_entity_aliases,
)
from homeassistant.helpers import entity_registry as er


def test_computed_name_sentinel_is_omitted() -> None:
    assert normalize_entity_aliases([er.COMPUTED_NAME]) == []


def test_computed_name_sentinel_keeps_genuine_aliases() -> None:
    assert normalize_entity_aliases(
        [er.COMPUTED_NAME, "all the lights", "all of the lights"]
    ) == ["all the lights", "all of the lights"]


def test_genuine_aliases_are_unchanged() -> None:
    assert normalize_entity_aliases(["bedroom lamp", "reading light"]) == [
        "bedroom lamp",
        "reading light",
    ]


def test_legacy_alias_fallback_handles_a_registry_entry_without_aliases(
    hass, monkeypatch
):
    from types import SimpleNamespace

    from custom_components.extended_openai_conversation_responses.entity_context_cache import (
        resolve_entity_aliases,
    )

    monkeypatch.delattr(er, "async_get_entity_aliases", raising=False)
    entity = SimpleNamespace(aliases=None)
    assert resolve_entity_aliases(hass, entity) == []
    entity.aliases = ["Kitchen", er.COMPUTED_NAME]
    assert resolve_entity_aliases(hass, entity) == ["Kitchen"]
