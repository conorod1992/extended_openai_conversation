"""Check native automation archive edits leave unrelated local YAML intact."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError

from custom_components.extended_openai_conversation_responses.functions import native


@pytest.mark.parametrize(
    ("source", "kind", "attribute"),
    [
        ("[]", yaml.FlowSequenceEndToken, "start_mark"),
        ("- id: existing\n", yaml.BlockSequenceStartToken, "start_mark"),
        ("- id: existing\n  alias: |\n    Example", yaml.ScalarToken, "end_mark"),
    ],
)
def test_missing_yaml_position_leaves_automations_untouched(
    tmp_path, monkeypatch, source, kind, attribute
):
    path = tmp_path / "automations.yaml"
    path.write_bytes(source.encode())
    scan = yaml.scan

    def missing_position(*args, **kwargs):
        for token in scan(*args, **kwargs):
            if isinstance(token, kind):
                setattr(token, attribute, None)
            yield token

    monkeypatch.setattr(yaml, "scan", missing_position)
    with pytest.raises(HomeAssistantError, match="without source positions"):
        native._append_automation_atomic(path, {"id": "new"})
    assert path.read_bytes() == source.encode()
    assert list(tmp_path.iterdir()) == [path]


def test_remapping_colliding_yaml_anchor_preserves_unrelated_aliases():
    original = """- id: existing
  variables:
    values: &shared {a: 1}
"""
    appended = """- id: appended
  variables:
    values: &shared {a: 2}
    nested: &local {b: 3}
    combined: {<<: [*shared, *local]}
"""
    rewritten = native._disambiguate_yaml_anchors(appended, {"shared"})

    first, second = yaml.safe_load(original + rewritten)
    assert first["variables"]["values"] == {"a": 1}
    assert second["variables"]["combined"] == {"a": 2, "b": 3}
    assert "*local" in rewritten and "*shared" not in rewritten


@pytest.mark.parametrize("loaded", [True, False])
@pytest.mark.parametrize("change", ["replace", "link"])
async def test_managed_reload_preserves_identical_external_revision(
    hass, monkeypatch, tmp_path, loaded, change
):
    """Neither confirm nor roll back another editor's identical file."""
    hass.config.config_dir = str(tmp_path)
    hass.auth.async_get_user.return_value = SimpleNamespace(
        is_active=True, is_admin=True
    )
    monkeypatch.setattr(native, "_async_validate_automation", AsyncMock())
    path = tmp_path / "eoai_automations.yaml"
    path.write_bytes(b"[]")
    other = tmp_path / "editor.yaml"
    written = b""

    async def reload(*args, **kwargs):
        nonlocal written
        if written:
            return
        written = path.read_bytes()
        if change == "replace":
            other.write_bytes(written)
            other.replace(path)
        else:
            other.hardlink_to(path)
        saved = yaml.safe_load(written)
        hass.data[native.automation.DOMAIN] = SimpleNamespace(
            entities=[SimpleNamespace(unique_id=saved[0]["id"])] if loaded else []
        )

    hass.services.async_call = AsyncMock(side_effect=reload)
    with pytest.raises(
        HomeAssistantError, match=r"eoai_automations\.yaml.*eoai-recovery"
    ):
        await native.NativeFunction().add_automation(
            hass,
            {"automation_mode": "managed"},
            {"automation_config": "alias: Test\ntriggers: []\nactions: []\n"},
            SimpleNamespace(context=Context(user_id="owner")),
            [],
        )
    hass.services.async_call.assert_awaited_once()
    hass.bus.async_fire.assert_not_called()
    assert path.read_bytes() == written
    if change == "link":
        assert path.samefile(other)
    (recovery,) = tmp_path.glob(".eoai-recovery-*")
    assert recovery.read_bytes() == b"[]"
