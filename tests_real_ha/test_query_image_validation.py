"""Verify image URL validation at the registered Home Assistant service."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import services
from custom_components.extended_openai_conversation_responses.const import (
    SERVICE_QUERY_IMAGE,
)
from custom_components.extended_openai_conversation_responses.schema_errors import (
    SCHEMA_ERRORS,
)
from tests_real_ha.test_service_registry_acceptance import (
    _entry,
    _response_service_call,
    _setup_entry,
)


async def test_query_image_validates_each_url_before_preparing_or_dispatching(
    hass, hass_admin_user, monkeypatch, tmp_path
):
    entry = _entry()
    await _setup_entry(hass, entry)
    prepare = Mock(wraps=services.prepare_image_params)
    response = SimpleNamespace(choices=[], model_dump=lambda: {"image": "described"})
    dispatch = AsyncMock(return_value=response)
    monkeypatch.setattr(services, "prepare_image_params", prepare)
    monkeypatch.setattr(entry.runtime_data.chat.completions, "create", dispatch)

    remote = "https://example.test/first.png"
    data = {
        "config_entry": entry.entry_id,
        "api_mode": "chat_completions",
        "model": "gpt-4.1",
        "prompt": "Describe these",
        "images": [{"url": remote}, {}],
    }

    with pytest.raises(SCHEMA_ERRORS, match=r"required key.*images.*1.*url") as err:
        await _response_service_call(
            hass, SERVICE_QUERY_IMAGE, data, user_id=hass_admin_user.id
        )
    assert err.value.path == ["images", 1, "url"]
    prepare.assert_not_called()
    dispatch.assert_not_awaited()

    local = tmp_path / "second.png"
    local.write_bytes(b"png bytes")
    hass.config.allowlist_external_dirs.add(str(tmp_path))
    data["images"][1] = {"url": str(local)}
    assert await _response_service_call(
        hass, SERVICE_QUERY_IMAGE, data, user_id=hass_admin_user.id
    ) == {"image": "described"}
    prepare.assert_called_once()
    dispatch.assert_awaited_once()
    parts = dispatch.await_args.kwargs["messages"][0]["content"]
    assert [
        part["image_url"]["url"] for part in parts if part["type"] == "image_url"
    ] == [
        remote,
        "data:image/png;base64,cG5nIGJ5dGVz",
    ]
