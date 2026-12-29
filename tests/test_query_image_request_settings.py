"""Image auxiliary budgets preserve explicit limits and provider wire contracts."""

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
import yaml

from custom_components.extended_openai_conversation_responses import request, services
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from tests.test_service_handlers import _call, _handlers


@pytest.mark.parametrize("mode", ["responses", "chat_completions"])
@pytest.mark.parametrize(
    "model,effort,budget",
    [
        ("gpt-4.1", None, 300),
        ("gpt-5", "minimal", 8192),
        ("gpt-5.6", "low", 8192),
        ("o3-pro", None, 8192),
    ],
)
@pytest.mark.parametrize("explicit", [None, 16, 300])
async def test_image_query_defaults_and_explicit_limits(
    hass, monkeypatch, mode, model, effort, budget, explicit
):
    raw = {
        "id": "response",
        "provider_extra": {"untouched": [1, 2]},
        "usage": {"total_tokens": 27},
    }
    response = SimpleNamespace(
        status="completed",
        choices=[SimpleNamespace(finish_reason="stop")],
        model_dump=lambda: raw,
    )
    create = AsyncMock(return_value=response)
    hass.config_entries.async_get_entry.return_value = SimpleNamespace(
        domain=services.DOMAIN,
        state=ConfigEntryState.LOADED,
        data={},
        runtime_data=SimpleNamespace(
            responses=SimpleNamespace(create=create),
            chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        ),
    )
    data = {
        "config_entry": "entry",
        "model": model,
        "api_mode": mode,
        "prompt": "Describe",
        "images": [{"url": "https://example.test/image.png"}],
    }
    if explicit is not None:
        data["max_tokens"] = explicit
    # The schema must leave omission intact; explicit 300 remains explicit.
    validated = services.QUERY_IMAGE_SCHEMA(data)
    assert ("max_tokens" in validated) is (explicit is not None)
    handler = (await _handlers(hass))["query_image"]
    if model == "o3-pro" and mode == "chat_completions":
        with pytest.raises(ValueError, match="does not support chat_completions"):
            await handler(_call(validated))
        create.assert_not_awaited()
        return
    assert await handler(_call(validated)) is raw
    create.assert_awaited_once()
    sent = create.await_args.kwargs
    assert sent[
        "max_output_tokens" if mode == "responses" else "max_completion_tokens"
    ] == (budget if explicit is None else explicit)
    if effort is None:
        assert "reasoning" not in sent and "reasoning_effort" not in sent
    elif mode == "responses":
        assert sent["reasoning"] == {"effort": effort}
    else:
        assert sent["reasoning_effort"] == effort
    assert not {"tools", "temperature", "include", "service_tier"} & sent.keys()


@pytest.mark.parametrize("mode", ["responses", "chat_completions"])
async def test_incomplete_answers_do_not_retry_or_reauthenticate(
    hass, monkeypatch, mode
):
    response = SimpleNamespace(
        status="incomplete",
        incomplete_details={"reason": "max_output_tokens"},
        choices=[SimpleNamespace(finish_reason="length")],
        model_dump=Mock(),
    )
    create = AsyncMock(return_value=response)
    hass.config_entries.async_get_entry.return_value = SimpleNamespace(
        domain=services.DOMAIN,
        state=ConfigEntryState.LOADED,
        data={},
        runtime_data=SimpleNamespace(
            responses=SimpleNamespace(create=create),
            chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        ),
    )
    reauth = Mock()
    monkeypatch.setattr(services, "request_reauthentication", reauth)
    handler = (await _handlers(hass))["query_image"]
    with pytest.raises(HomeAssistantError, match=r"output token limit.*completing"):
        await handler(
            _call(
                {
                    "config_entry": "entry",
                    "model": "gpt-5",
                    "api_mode": mode,
                    "prompt": "Describe",
                    "images": [{"url": "https://example.test/image.png"}],
                    "max_tokens": 16,
                }
            )
        )
    create.assert_awaited_once()
    reauth.assert_not_called()
    response.model_dump.assert_not_called()


def test_other_incomplete_status_has_clear_error():
    with pytest.raises(HomeAssistantError, match="incomplete response"):
        services._ensure_complete_image_result(
            {
                "status": "incomplete",
                "incomplete_details": {"reason": "content_filter"},
            },
            "responses",
        )


async def test_chat_image_query_rejects_provider_filtered_answer(hass):
    response = SimpleNamespace(
        choices=[SimpleNamespace(finish_reason="content_filter")],
        model_dump=Mock(),
    )
    create = AsyncMock(return_value=response)
    hass.config_entries.async_get_entry.return_value = SimpleNamespace(
        domain=services.DOMAIN,
        state=ConfigEntryState.LOADED,
        data={},
        runtime_data=SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        ),
    )

    handler = (await _handlers(hass))["query_image"]
    with pytest.raises(HomeAssistantError, match="provider content filter"):
        await handler(
            _call(
                {
                    "config_entry": "entry",
                    "model": "gpt-4.1",
                    "api_mode": "chat_completions",
                    "prompt": "Describe",
                    "images": [{"url": "https://example.test/image.png"}],
                }
            )
        )
    create.assert_awaited_once()
    response.model_dump.assert_not_called()


@pytest.mark.parametrize("mode", ["responses", "chat_completions"])
def test_defaults_respect_model_ceiling_and_api_effort_support(monkeypatch, mode):
    caps = deepcopy(request.get_model_capabilities("gpt-5"))
    caps["limits"]["max_output_tokens"] = 1024
    caps["reasoning"]["by_api"][mode]["efforts"] = []
    monkeypatch.setattr(request, "request_model_capabilities", lambda *_, **_kwargs: caps)
    settings = request.query_image_request_settings("deployment", mode, {}, {})
    assert settings == {
        "max_output_tokens" if mode == "responses" else "max_completion_tokens": 1024
    }
    # A low explicitly supplied budget must never be inflated to the default.
    assert list(
        request.query_image_request_settings(
            "deployment", mode, {"max_tokens": 16}, {}
        ).values()
    ) == [16]


@pytest.mark.parametrize("mode", ["responses", "chat_completions"])
def test_azure_deployment_uses_underlying_model(mode):
    settings = request.query_image_request_settings(
        "deployment", mode, {"azure_model": "gpt-5"}, {"api_provider": "azure"}
    )
    assert settings == (
        {"max_output_tokens": 8192, "reasoning": {"effort": "minimal"}}
        if mode == "responses"
        else {"max_completion_tokens": 8192, "reasoning_effort": "minimal"}
    )


def test_unknown_compatible_model_has_legacy_token_field_and_no_guessed_reasoning():
    assert request.query_image_request_settings(
        "gpt-5-private",
        "chat_completions",
        {},
        {"api_provider": "custom", "base_url": "https://example.test/v1"},
    ) == {"max_tokens": 300}


def test_service_yaml_leaves_token_limit_unset():
    path = Path(services.__file__).with_name("services.yaml")
    assert (
        "default"
        not in yaml.safe_load(path.read_text())["query_image"]["fields"]["max_tokens"]
    )


@pytest.mark.parametrize("mode,limit", [("responses", 1), ("chat_completions", 0)])
def test_explicit_budgets_below_api_minimum_are_rejected_not_inflated(mode, limit):
    with pytest.raises(HomeAssistantError, match="token limit"):
        request.query_image_request_settings("gpt-5", mode, {"max_tokens": limit}, {})


@pytest.mark.parametrize("mode", ["responses", "chat_completions"])
@pytest.mark.parametrize("failure", ["cannot_connect", "insufficient_quota"])
async def test_query_image_failure_does_not_expose_details_or_retry(hass, mode, failure):
    import httpx

    response = SimpleNamespace(
        status="completed",
        choices=[SimpleNamespace(finish_reason="stop")],
        model_dump=lambda: {"ok": True},
    )
    failed = (
        httpx.ReadError("private URL")
        if failure == "cannot_connect"
        else SimpleNamespace(
            error={"code": failure, "message": "private URL"},
            choices=[],
            status="failed",
            model_dump=lambda: {"error": "private URL"},
        )
    )
    create = AsyncMock(side_effect=[failed, response])
    entry = SimpleNamespace(
        domain=services.DOMAIN,
        state=ConfigEntryState.LOADED,
        entry_id="entry",
        data={},
        async_start_reauth=Mock(),
        runtime_data=SimpleNamespace(
            responses=SimpleNamespace(create=create),
            chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        ),
    )
    hass.config_entries.async_get_entry.return_value = entry
    handler = (await _handlers(hass))["query_image"]
    call = _call(services.QUERY_IMAGE_SCHEMA({
        "config_entry": "entry",
        "model": "gpt-4.1",
        "api_mode": mode,
        "prompt": "Describe",
        "images": [{"url": "https://example.test/image.png"}],
    }))

    with pytest.raises(HomeAssistantError, match=failure) as raised:
        await handler(call)
    assert "private URL" not in str(raised.value)
    create.assert_awaited_once()
    entry.async_start_reauth.assert_not_called()
    assert await handler(call) == {"ok": True}
    assert create.await_count == 2


@pytest.mark.parametrize("mode", ["responses", "chat_completions"])
async def test_image_failure_during_key_rotation_names_the_previous_connection(hass, mode):
    from custom_components.extended_openai_conversation_responses.provider_errors import (
        ProviderStreamError,
    )

    async def reject(**kwargs):
        entry.data = {"api_key": "replacement"}
        raise ProviderStreamError("private detail", status_code=401)

    create = AsyncMock(side_effect=reject)
    entry = SimpleNamespace(
        domain=services.DOMAIN,
        state=ConfigEntryState.LOADED,
        entry_id="entry",
        data={"api_key": "original"},
        async_start_reauth=Mock(),
        runtime_data=SimpleNamespace(
            responses=SimpleNamespace(create=create),
            chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        ),
    )
    hass.config_entries.async_get_entry.return_value = entry
    handler = (await _handlers(hass))["query_image"]
    call = _call(services.QUERY_IMAGE_SCHEMA({
        "config_entry": "entry",
        "model": "gpt-4.1",
        "api_mode": mode,
        "prompt": "Describe",
        "images": [{"url": "https://example.test/image.png"}],
    }))
    with pytest.raises(HomeAssistantError) as raised:
        await handler(call)
    assert "previous provider connection" in str(raised.value)
    assert "private detail" not in str(raised.value) and "reauthenticate" not in str(raised.value)
    create.assert_awaited_once()
    entry.async_start_reauth.assert_not_called()


@pytest.mark.parametrize("mode", ["responses", "chat_completions"])
@pytest.mark.parametrize(
    "change",
    [
        "removed",
        "unloading",
        "reloaded",
        "demoted",
        "late_reload",
        "late_rename",
        "late_disabled",
        "late_removed",
        "late_replaced",
        "late_endpoint",
        "late_runtime_rotation",
        "late_unloading",
        "late_header",
        "late_rotation",
        "late_demotion",
        "late_rejection",
    ],
)
async def test_image_query_rechecks_live_connection_and_caller(hass, mode, change):
    from custom_components.extended_openai_conversation_responses.provider_errors import (
        ProviderStreamError,
    )

    user = SimpleNamespace(is_admin=True, is_active=True)
    hass.auth.async_get_user.return_value = user

    async def prepare(fn, *args):
        images = fn(*args)
        if change == "removed":
            hass.config_entries.async_get_entry.return_value = None
        elif change == "unloading":
            entry.state = ConfigEntryState.UNLOAD_IN_PROGRESS
        elif change == "reloaded":
            entry.runtime_data = object()
        elif change == "demoted":
            user.is_admin = False
        return images

    async def respond(**kwargs):
        if change == "late_rotation":
            entry.data = {"api_key": "replacement"}
        elif change == "late_demotion":
            user.is_admin = False
        elif change == "late_removed":
            hass.config_entries.async_get_entry.return_value = None
        elif change == "late_replaced":
            hass.config_entries.async_get_entry.return_value = SimpleNamespace(**vars(entry))
        elif change == "late_disabled":
            entry.disabled_by = "user"
        elif change == "late_header":
            entry.data = {**entry.data, "custom_http_headers": {"headers": {"X-Route": "new"}}}
        elif change == "late_unloading":
            entry.state = ConfigEntryState.UNLOAD_IN_PROGRESS
        elif change == "late_runtime_rotation":
            entry.runtime_data = SimpleNamespace(
                base_url="https://original.example/v1",
                _eoai_authentication_snapshot=("entry", "different"),
            )
        elif change == "late_endpoint":
            entry.runtime_data = SimpleNamespace(base_url="https://other.example/v1")
        elif change in {"late_reload", "late_rename", "late_rejection"}:
            if change == "late_rename":
                entry.title = "Renamed"
            entry.runtime_data = SimpleNamespace(base_url="https://original.example/v1")
            if change == "late_rejection":
                raise ProviderStreamError("private detail", status_code=401)
        return SimpleNamespace(
            status="completed",
            choices=[SimpleNamespace(finish_reason="stop")],
            model_dump=lambda: {"description": "old result"},
        )

    create = AsyncMock(side_effect=respond)
    entry = SimpleNamespace(
        domain=services.DOMAIN,
        state=ConfigEntryState.LOADED,
        entry_id="entry",
        data={"api_key": "original"},
        async_start_reauth=Mock(),
        runtime_data=SimpleNamespace(
            base_url="https://original.example/v1",
            responses=SimpleNamespace(create=create),
            chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        ),
    )
    hass.async_add_executor_job = AsyncMock(side_effect=prepare)
    hass.config_entries.async_get_entry.return_value = entry
    handler = (await _handlers(hass))["query_image"]
    call = _call(
        services.QUERY_IMAGE_SCHEMA({
            "config_entry": "entry",
            "model": "gpt-4.1",
            "api_mode": mode,
            "prompt": "Describe",
            "images": [{"url": "https://example.test/image.png"}],
        }),
        "admin",
    )
    if change in {"late_reload", "late_rename", "late_unloading"}:
        with patch.object(services, "clear_provider_authentication_rejection") as clear:
            assert await handler(call) == {"description": "old result"}
            clear.assert_not_called()
        create.assert_awaited_once()
        entry.async_start_reauth.assert_not_called()
        return
    with pytest.raises(HomeAssistantError) as raised:
        await handler(call)
    assert create.await_count == int(change.startswith("late_"))
    entry.async_start_reauth.assert_not_called()
    if change == "late_rejection":
        assert "previous provider connection" in str(raised.value)
    elif change in {"demoted", "late_demotion"}:
        assert "Administrator permission" in str(raised.value)
    else:
        assert "connection changed" in str(raised.value)
