"""Verify image URL validation at the registered Home Assistant service."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from openai.types.chat import ChatCompletion
import pytest

from custom_components.extended_openai_conversation_responses import services
from custom_components.extended_openai_conversation_responses.const import (
    SERVICE_QUERY_IMAGE,
)
from custom_components.extended_openai_conversation_responses.schema_errors import (
    SCHEMA_ERRORS,
)
from homeassistant.exceptions import HomeAssistantError
from tests_real_ha.test_service_registry_acceptance import (
    _entry,
    _response_service_call,
    _setup_entry,
)


@pytest.mark.parametrize("metadata", ["choice", "prompt", None])
async def test_chat_query_image_checks_azure_filter_metadata(
    hass, hass_admin_user, monkeypatch, metadata
):
    entry = _entry()
    await _setup_entry(hass, entry)
    response = {
        "id": "image-response",
        "object": "chat.completion",
        "created": 1,
        "model": "gpt-4.1",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": "A blue door."},
            }
        ],
    }
    filter_error = {"error": {"code": "content_filter_error"}}
    if metadata == "choice":
        response["choices"][0]["content_filter_results"] = filter_error
    elif metadata == "prompt":
        response["prompt_filter_results"] = [{"content_filter_results": filter_error}]
    completion = ChatCompletion.model_validate(response)
    dispatch = AsyncMock(return_value=completion)
    monkeypatch.setattr(entry.runtime_data.chat.completions, "create", dispatch)
    data = {
        "config_entry": entry.entry_id,
        "api_mode": "chat_completions",
        "model": "gpt-4.1",
        "prompt": "Describe the image",
        "images": [{"url": "https://example.test/door.png"}],
    }

    async def query():
        return await _response_service_call(
            hass, SERVICE_QUERY_IMAGE, data, user_id=hass_admin_user.id
        )

    if metadata:
        with pytest.raises(HomeAssistantError, match="Provider content filtering failed"):
            await query()
    else:
        assert await query() == completion.model_dump()
    dispatch.assert_awaited_once()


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


@pytest.mark.parametrize("limit", [0, 1, 2])
async def test_image_token_limit_at_service_boundary(
    hass, hass_admin_user, monkeypatch, limit
):
    entry = _entry()
    await _setup_entry(hass, entry)
    response = SimpleNamespace(choices=[], model_dump=lambda: {"result": "ok"})
    dispatch = AsyncMock(return_value=response)
    monkeypatch.setattr(entry.runtime_data.chat.completions, "create", dispatch)
    data = {
        "config_entry": entry.entry_id,
        "api_mode": "chat_completions",
        "model": "gpt-4.1",
        "prompt": "Describe this",
        "images": [{"url": "https://example.test/door.png"}],
        "max_tokens": limit,
    }
    call = _response_service_call(
        hass, SERVICE_QUERY_IMAGE, data, user_id=hass_admin_user.id
    )
    if not limit:
        with pytest.raises(SCHEMA_ERRORS, match="max_tokens"):
            await call
        dispatch.assert_not_awaited()
    else:
        assert await call == {"result": "ok"}
        dispatch.assert_awaited_once()
        assert dispatch.await_args.kwargs["max_completion_tokens"] == limit
