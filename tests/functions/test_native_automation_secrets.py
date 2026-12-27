"""Secret references in newly registered automations stay unresolved outside HA."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import voluptuous as vol
import yaml

from custom_components.extended_openai_conversation_responses import (
    execution_outcomes,
    yaml_serialization,
)
from custom_components.extended_openai_conversation_responses.const import (
    EVENT_AUTOMATION_REGISTERED,
)
from custom_components.extended_openai_conversation_responses.functions import native
from custom_components.extended_openai_conversation_responses.public_errors import (
    AutomationValidationError,
    safe_operational_explanation,
    sanitize_backend_error,
)
from custom_components.extended_openai_conversation_responses.yaml_serialization import (
    YamlLimits,
    dump_yaml,
)
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.yaml import Secrets, load_yaml

_PRIVATE_MARKER = "private-automation-marker"
_SOURCE = (
    "- id: caller-id\n"
    "  alias: !secret automation_alias\n"
    "  triggers: []\n"
    "  actions:\n"
    "    - action: example.record\n"
    "      data: {marker: !secret automation_marker}\n"
)


def _validated(hass, *, config_key, config):
    assert config_key == config["id"]
    return native.automation.config.AutomationConfig(config)


@pytest.fixture
def automation_admin(hass):
    hass.auth.async_get_user = AsyncMock(
        return_value=SimpleNamespace(is_active=True, is_admin=True)
    )
    return SimpleNamespace(context=Context(user_id="admin-user"))


def test_automation_applies_yaml_budget_before_construction(monkeypatch):
    monkeypatch.setattr(yaml_serialization, "_AUTHORED_LIMITS", YamlLimits(max_nodes=2))
    loader = Mock(
        side_effect=AssertionError("automation YAML should never be constructed")
    )
    monkeypatch.setattr(native, "_AutomationLoader", loader)
    with pytest.raises(HomeAssistantError, match="node limit"):
        native._parse_automation_config(_SOURCE)
    loader.assert_not_called()


@pytest.mark.parametrize(
    ("marker_key", "authored_key"),
    [("automation_marker", "automation_marker"), ("marker\x85line", r'"marker\Nline"')],
)
async def test_add_automation_keeps_secrets_in_native_validation_and_reload(
    hass, monkeypatch, automation_admin, marker_key, authored_key
):
    config_dir = Path(hass.config.config_dir)
    (config_dir / "secrets.yaml").write_text(
        dump_yaml({"automation_alias": "Private alias", marker_key: _PRIVATE_MARKER}),
        encoding="utf-8",
    )
    source = _SOURCE.replace("!secret automation_marker", f"!secret {authored_key}")
    path = config_dir / "automations.yaml"
    validation = AsyncMock(side_effect=_validated)
    monkeypatch.setattr(
        native.automation.config, "async_validate_config_item", validation
    )
    receipt = Mock(return_value=None)
    monkeypatch.setattr(execution_outcomes, "execution_started", receipt)

    async def reload(*args, **kwargs):
        loaded = load_yaml(path, Secrets(config_dir))[0]
        assert loaded["alias"] == "Private alias"
        assert loaded["actions"][0]["data"]["marker"] == _PRIVATE_MARKER
        hass.data[native.automation.DOMAIN] = SimpleNamespace(
            entities=[SimpleNamespace(unique_id=loaded["id"])]
        )

    hass.services.async_call = AsyncMock(side_effect=reload)
    assert (
        await native.NativeFunction().add_automation(
            hass, {}, {"automation_config": source}, automation_admin, []
        )
        == "Success"
    )
    validation.assert_awaited_once()
    resolved = validation.await_args.kwargs["config"]
    assert resolved["id"] != "caller-id"
    assert resolved["alias"] == "Private alias"
    assert resolved["actions"][0]["data"]["marker"] == _PRIVATE_MARKER

    written = path.read_text(encoding="utf-8")
    tags = yaml.compose(written).value[0].value
    assert next(value for key, value in tags if key.value == "alias").tag == "!secret"
    event, data = hass.bus.async_fire.call_args.args
    assert event == EVENT_AUTOMATION_REGISTERED
    assert data["automation_config"]["alias"] == "!secret automation_alias"
    assert data["automation_config"]["actions"][0]["data"]["marker"] == (
        f"!secret {marker_key}"
    )
    assert data["raw_config"] == written
    for retained in (written, json.dumps(data), json.dumps(receipt.call_args.kwargs)):
        assert _PRIVATE_MARKER not in retained
        assert "Private alias" not in retained


@pytest.mark.parametrize("failure", ["missing", "invalid", "reload", "rollback"])
async def test_automation_secret_failures_do_not_disclose_resolved_values(
    hass, monkeypatch, caplog, automation_admin, failure
):
    config_dir = Path(hass.config.config_dir)
    marker_line = (
        "" if failure == "missing" else f"automation_marker: {_PRIVATE_MARKER}\n"
    )
    (config_dir / "secrets.yaml").write_text(
        "automation_alias: Private alias\n" + marker_line, encoding="utf-8"
    )
    path = config_dir / "automations.yaml"
    original = "- id: existing\n  alias: Existing\n"
    path.write_text(original, encoding="utf-8")
    validation = AsyncMock(
        side_effect=vol.Invalid(f"Invalid value {_PRIVATE_MARKER}")
        if failure == "invalid"
        else _validated
    )
    monkeypatch.setattr(
        native.automation.config, "async_validate_config_item", validation
    )
    hass.services.async_call = AsyncMock(
        side_effect=HomeAssistantError(f"Internal reload failure {_PRIVATE_MARKER}")
    )
    if failure == "rollback":

        def fail_rollback(*args):
            raise HomeAssistantError(f"Internal rollback failure {_PRIVATE_MARKER}")

        monkeypatch.setattr(native, "_restore_automation_file", fail_rollback)

    with pytest.raises(HomeAssistantError, match="!secret references") as err:
        await native.NativeFunction().add_automation(
            hass, {}, {"automation_config": _SOURCE}, automation_admin, []
        )

    assert err.value.__cause__ is err.value.__context__ is None
    assert _PRIVATE_MARKER not in str(err.value)
    assert _PRIVATE_MARKER not in caplog.text
    written = path.read_text(encoding="utf-8")
    if failure == "rollback":
        assert written.startswith(original) and "!secret" in written
        assert _PRIVATE_MARKER not in written
    else:
        assert written == original
    hass.bus.async_fire.assert_not_called()
    assert hass.services.async_call.await_count == {"reload": 2, "rollback": 1}.get(
        failure, 0
    )


@pytest.mark.parametrize(
    "failure",
    [
        "absent",
        "signature",
        "missing",
        "different",
        "rejected",
        "unverified",
        "raises",
        "cancelled",
    ],
)
async def test_editor_must_confirm_the_correct_automation_before_any_write(
    hass, monkeypatch, caplog, automation_admin, failure
):
    """No private fallback, file update, registration or receipt on API drift."""
    from asyncio import CancelledError

    path = Path(hass.config.config_dir) / "automations.yaml"
    original = b"# Existing automations\r\n[]\r\n"
    path.write_bytes(original)
    receipt = Mock()
    monkeypatch.setattr(execution_outcomes, "execution_started", receipt)
    hass.services.async_call = AsyncMock()
    api = native.automation.config

    async def changed_signature(hass, item, force):
        pytest.fail("The editor arguments were matched by position")

    async def validate(hass, *, config_key, config):
        result = _validated(hass, config_key=config_key, config=config)
        if failure == "missing":
            return None
        if failure == "different":
            result["id"] = "some-other-id"
        if failure == "rejected":
            result.validation_status = api.ValidationStatus.FAILED_ACTIONS
        if failure == "unverified":
            return dict(config)
        if failure == "raises":
            raise RuntimeError(_PRIVATE_MARKER)
        if failure == "cancelled":
            raise CancelledError
        return result

    if failure == "absent":
        monkeypatch.delattr(api, "async_validate_config_item")
    else:
        monkeypatch.setattr(
            api,
            "async_validate_config_item",
            changed_signature if failure == "signature" else validate,
        )
    with pytest.raises(
        CancelledError if failure == "cancelled" else AutomationValidationError
    ) as err:
        await native.NativeFunction().add_automation(
            hass,
            {},
            {"automation_config": "alias: Test\ntriggers: []\nactions: []"},
            automation_admin,
            [],
        )
    if failure != "cancelled":
        assert err.value.__cause__ is err.value.__context__ is None
        assert _PRIVATE_MARKER not in str(err.value)
        err.value.args = (_PRIVATE_MARKER,)
        assert "Nothing was written" in safe_operational_explanation(err.value)
        assert _PRIVATE_MARKER not in str(sanitize_backend_error(err.value))
    assert _PRIVATE_MARKER not in caplog.text
    assert path.read_bytes() == original
    assert not list(path.parent.glob(".eoai-recovery-*"))
    receipt.assert_not_called()
    hass.services.async_call.assert_not_awaited()
    hass.bus.async_fire.assert_not_called()


async def test_editor_cannot_replace_authored_yaml_or_publish_its_internal_config(
    hass, monkeypatch, automation_admin
):
    """Simulate Core versions that normalize old aliases in place during validation."""

    async def normalize(hass, *, config_key, config):
        result = _validated(hass, config_key=config_key, config=config)
        config["alias"] = _PRIVATE_MARKER
        config["actions"] = config.pop("action")
        config["actions"][0]["data"]["message"] = _PRIVATE_MARKER
        return result

    monkeypatch.setattr(
        native.automation.config, "async_validate_config_item", normalize
    )
    path = Path(hass.config.config_dir) / "automations.yaml"

    async def reload(*args, **kwargs):
        config = load_yaml(path)[0]
        hass.data[native.automation.DOMAIN] = SimpleNamespace(
            entities=[SimpleNamespace(unique_id=config["id"])]
        )

    hass.services.async_call = AsyncMock(side_effect=reload)
    source = "alias: Authored\ntrigger: []\naction:\n  - action: notify.test\n    data: {message: Original}\n"
    await native.NativeFunction().add_automation(
        hass, {}, {"automation_config": source}, automation_admin, []
    )
    event, data = hass.bus.async_fire.call_args.args
    assert event == EVENT_AUTOMATION_REGISTERED
    assert data["automation_config"] == load_yaml(path)[0]
    assert data["automation_config"]["action"][0]["data"]["message"] == "Original"
    assert _PRIVATE_MARKER not in json.dumps(data)
