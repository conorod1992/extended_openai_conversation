"""Provider failure taxonomy exercised through the installed OpenAI SDK wire."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from unittest.mock import Mock

import httpx
from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAIError
import pytest

from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
)
from custom_components.extended_openai_conversation_responses.provider_errors import (
    classify_config_provider_error,
    provider_authentication_rejected,
    provider_user_message,
    request_reauthentication,
)
from tests.test_openai_sdk_wire import (
    _chat_log,
    _chat_text_stream,
    _chat_tool_stream,
    _client,
    _close_client,
    _entity,
    _responses_text_stream,
    _responses_tool_stream,
    _sse,
    _stream_response,
    _tool,
    _tool_result,
    _Wire,
)

API_MODES = (API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS)
STATUS_CASES = (
    (400, "provider_error"),
    (401, "invalid_auth"),
    (403, "provider_forbidden"),
    (404, "provider_error"),
    (408, "provider_error"),
    (409, "provider_error"),
    (429, "provider_rate_limited"),
    (500, "provider_unavailable"),
    (502, "provider_unavailable"),
    (503, "provider_unavailable"),
)


def _text_reply(api_mode: str) -> Callable[[httpx.Request], httpx.Response]:
    return _stream_response(
        _responses_text_stream("Recovered")
        if api_mode == API_MODE_RESPONSES
        else _chat_text_stream("Recovered")
    )


@pytest.mark.parametrize("api_mode", API_MODES)
@pytest.mark.parametrize(("status", "category"), STATUS_CASES)
async def test_real_sdk_http_error_is_classified_once_then_next_turn_succeeds(
    hass, api_mode: str, status: int, category: str
) -> None:
    """HTTP errors cannot create tool work or poison the next provider request."""

    def failure(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status,
            headers={"content-type": "application/json", "x-request-id": "req-wire"},
            json={
                "error": {
                    "message": "model not found" if status == 404 else "wire failure",
                    "type": "invalid_request_error" if status < 500 else "server_error",
                    "code": "model_not_found" if status == 404 else "wire_error",
                }
            },
            request=request,
        )

    wire = _Wire([failure, _text_reply(api_mode)])
    client = _client(wire)
    entity = _entity(hass, client, api_mode)
    chat_log = _chat_log(hass)
    try:
        with pytest.raises(APIStatusError) as caught:
            await entity._async_handle_chat_log(chat_log, [], [])
        assert caught.value.status_code == status
        assert classify_config_provider_error(caught.value) == category
        message = provider_user_message(caught.value)
        assert f"HTTP {status}" in message
        assert "sk-wire-test" not in message
        assert len(wire.requests) == 1
        await entity._async_handle_chat_log(chat_log, [], [])
    finally:
        await _close_client(client)
    assert len(wire.requests) == 2
    assert chat_log.content[-1].content == "Recovered"


@pytest.mark.parametrize("api_mode", API_MODES)
@pytest.mark.parametrize(
    ("transport_error", "sdk_error"),
    [
        (httpx.ConnectError("connection failed"), APIConnectionError),
        (httpx.ConnectTimeout("connect timeout"), APITimeoutError),
        (httpx.ReadTimeout("read timeout"), APITimeoutError),
        (httpx.RemoteProtocolError("closed before headers"), APIConnectionError),
        (httpx.ReadError("connection closed"), APIConnectionError),
    ],
)
async def test_real_sdk_transport_error_is_cleaned_up_and_next_turn_succeeds(
    hass,
    api_mode: str,
    transport_error: httpx.RequestError,
    sdk_error: type[Exception],
) -> None:
    """Connection failures and timeouts are delivered by the SDK without replay."""

    def failure(_request: httpx.Request) -> httpx.Response:
        raise transport_error

    wire = _Wire([failure, _text_reply(api_mode)])
    client = _client(wire)
    entity = _entity(hass, client, api_mode)
    chat_log = _chat_log(hass)
    try:
        with pytest.raises(sdk_error) as caught:
            await entity._async_handle_chat_log(chat_log, [], [])
        assert classify_config_provider_error(caught.value) == "cannot_connect"
        assert len(wire.requests) == 1
        await entity._async_handle_chat_log(chat_log, [], [])
    finally:
        await _close_client(client)
    assert len(wire.requests) == 2
    assert chat_log.content[-1].content == "Recovered"


class _InterruptedBody(httpx.AsyncByteStream):
    """Return headers and partial SSE before interrupting the real SDK reader."""

    def __init__(self, payload, error):
        self.payload = payload
        self.error = error
        self.closed = False

    async def __aiter__(self):
        yield self.payload
        raise self.error

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize("api_mode", API_MODES)
@pytest.mark.parametrize(
    "error_type",
    [
        httpx.ReadError,
        httpx.RemoteProtocolError,
        httpx.ReadTimeout,
        asyncio.CancelledError,
    ],
)
@pytest.mark.parametrize("after_tool", [False, True])
async def test_real_sdk_open_body_interruption(hass, api_mode, error_type, after_tool):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    tool_bytes = (
        _responses_tool_stream()
        if api_mode == API_MODE_RESPONSES
        else _chat_tool_stream()
    )
    # Emit a partial function call, before the completion marker/arguments finish.
    partial = (
        (tool_bytes.split(b"\n\n")[0] + b"\n\n")
        .replace(b"call_response_1", b"call_partial")
        .replace(b"call_chat_1", b"call_partial")
        .replace(b"fc_response_1", b"fc_partial")
    )
    raw = error_type("private transport detail")
    body = _InterruptedBody(partial, raw)

    def failure(request):
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=body,
            request=request,
        )

    wire = _Wire(([_stream_response(tool_bytes)] if after_tool else []) + [failure])
    client = _client(wire)
    entity = _entity(hass, client, api_mode)
    entity._execute_function_tool = AsyncMock(
        side_effect=lambda _tool, call, *_: _tool_result(entity, call)
    )
    entity._usage = SimpleNamespace(
        async_record_conversation=AsyncMock(), async_record_request=AsyncMock()
    )
    log = _chat_log(hass)
    try:
        with pytest.raises(
            asyncio.CancelledError
            if error_type is asyncio.CancelledError
            else OpenAIError
        ) as caught:
            await entity._async_handle_chat_log(log, [_tool()], [])
        if error_type is asyncio.CancelledError:
            assert caught.value is raw
        else:
            assert caught.value.__cause__ is raw
            assert "private transport detail" not in str(caught.value)
            assert classify_config_provider_error(caught.value) == "cannot_connect"
        assert len(wire.requests) == (2 if after_tool else 1)
        assert entity._execute_function_tool.await_count == int(after_tool)
        accounting = entity._usage.async_record_request.await_args_list
        assert [entry.kwargs["successful"] for entry in accounting] == (
            [True, False] if after_tool else [False]
        )
        assert accounting[-1].kwargs["request_stage"] == (
            "after_tool" if after_tool else "initial"
        )
        assert body.closed
        calls = [
            call
            for item in log.content
            for call in (getattr(item, "tool_calls", None) or [])
        ]
        results = {getattr(item, "tool_call_id", None) for item in log.content}
        assert all(call.id in results for call in calls)
    finally:
        await _close_client(client)


@pytest.mark.parametrize("api_mode", API_MODES)
@pytest.mark.parametrize(
    "error_type", [httpx.ReadError, httpx.RemoteProtocolError, httpx.ReadTimeout]
)
async def test_ai_task_real_sdk_body_failure_uses_ha_error_and_hooks(
    hass, monkeypatch, api_mode, error_type
):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from custom_components.extended_openai_conversation_responses import ai_task
    from homeassistant.exceptions import HomeAssistantError

    body = _InterruptedBody(
        b": opened stream\n\n", error_type("private stream details")
    )

    def failure(request):
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=body,
            request=request,
        )

    wire = _Wire([failure])
    client = _client(wire)
    base = _entity(hass, client, api_mode)
    base.entry.entry_id = "entry"
    base.subentry.subentry_id = "task"
    entity = ai_task.ExtendedOpenAITaskEntity.__new__(ai_task.ExtendedOpenAITaskEntity)
    entity.__dict__.update(base.__dict__)
    record, log = Mock(), Mock()
    monkeypatch.setattr(ai_task, "record_current_provider_failure", record)
    monkeypatch.setattr(ai_task, "log_provider_failure", log)
    try:
        with pytest.raises(
            HomeAssistantError, match="AI Task provider request failed"
        ) as caught:
            await entity._async_generate_data(
                SimpleNamespace(name="plain", structure=None), _chat_log(hass)
            )
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None
        record.assert_called_once()
        assert isinstance(record.call_args.args[0], OpenAIError)
        log.assert_called_once()
        assert body.closed
        assert len(wire.requests) == 1
        assert "private stream details" not in str(caught.value)
    finally:
        await _close_client(client)


@pytest.mark.parametrize("api_mode", API_MODES)
@pytest.mark.parametrize(
    ("code", "category", "guidance"),
    [
        ("invalid_api_key", "invalid_auth", "reauthenticate"),
        ("rate_limit_exceeded", "provider_rate_limited", "limit clears"),
        ("insufficient_quota", "insufficient_quota", "billing"),
    ],
    ids=["key", "rate", "quota"],
)
async def test_stream_failure_and_recovery_with_no_http_error_status(
    hass, api_mode, code, category, guidance
) -> None:
    """The SDK can establish HTTP 200 before the provider rejects the request."""
    error = {"code": code, "message": "private provider text"}
    event = (
        {"type": "response.failed", "response": {"status": "failed", "error": error}}
        if api_mode == API_MODE_RESPONSES
        else {"error": error}
    )
    wire = _Wire([_stream_response(_sse([event])), _text_reply(api_mode)])
    client = _client(wire)
    entity = _entity(hass, client, api_mode)
    entity.entry.entry_id = "wire-stream"
    entity.entry.async_start_reauth = Mock()
    try:
        with pytest.raises(OpenAIError) as caught:
            await entity._async_handle_chat_log(_chat_log(hass), [], [])
        message = provider_user_message(caught.value)
        assert classify_config_provider_error(caught.value) == category
        assert guidance in message and "private provider text" not in message
        rejected = category == "invalid_auth"
        assert request_reauthentication(hass, entity.entry, caught.value) is rejected
        assert provider_authentication_rejected(hass, entity.entry) is rejected
        assert entity.entry.async_start_reauth.call_count == int(rejected)
        assert len(wire.requests) == 1

        await entity._async_handle_chat_log(_chat_log(hass), [], [])
        assert not provider_authentication_rejected(hass, entity.entry)
        assert len(wire.requests) == 2
    finally:
        await _close_client(client)


@pytest.mark.parametrize("api_mode", API_MODES)
async def test_older_sdk_success_cannot_clear_a_newer_rejection_of_the_same_key(
    hass, api_mode
) -> None:
    """Fingerprint equality alone cannot establish that a failed key recovered."""
    from custom_components.extended_openai_conversation_responses.provider_errors import (
        ProviderStreamError,
    )

    def reject() -> None:
        assert request_reauthentication(
            hass, entity.entry, ProviderStreamError("rejected", status_code=401)
        )

    def delayed_reply(request: httpx.Request) -> httpx.Response:
        reject()
        return _text_reply(api_mode)(request)

    wire = _Wire([delayed_reply, _text_reply(api_mode)])
    client = _client(wire)
    entity = _entity(hass, client, api_mode)
    entity.entry.entry_id = "wire-rejection"
    entity.entry.async_start_reauth = Mock()
    try:
        reject()
        await entity._async_handle_chat_log(_chat_log(hass), [], [])
        assert provider_authentication_rejected(hass, entity.entry)
        await entity._async_handle_chat_log(_chat_log(hass), [], [])
        assert not provider_authentication_rejected(hass, entity.entry)
        assert len(wire.requests) == 2
    finally:
        await _close_client(client)


@pytest.mark.parametrize("api_mode", API_MODES)
async def test_stream_error_is_bound_to_the_key_that_opened_the_stream(
    hass, api_mode
) -> None:
    """A later in-stream failure is raised outside the client's create() call."""
    def rotate(request: httpx.Request) -> httpx.Response:
        entity.entry.data = {"api_key": "replacement"}
        error = {"code": "invalid_api_key", "message": "old key"}
        event = (
            {"type": "response.failed", "response": {"status": "failed", "error": error}}
            if api_mode == API_MODE_RESPONSES
            else {"error": error}
        )
        return _stream_response(_sse([event]))(request)

    wire = _Wire([rotate])
    client = _client(wire)
    entity = _entity(hass, client, api_mode)
    entity.entry.entry_id = "wire-rotated"
    entity.entry.async_start_reauth = Mock()
    try:
        with pytest.raises(OpenAIError) as caught:
            await entity._async_handle_chat_log(_chat_log(hass), [], [])
        assert classify_config_provider_error(caught.value) == "invalid_auth"
        assert not request_reauthentication(hass, entity.entry, caught.value)
        assert not provider_authentication_rejected(hass, entity.entry)
        entity.entry.async_start_reauth.assert_not_called()
        assert len(wire.requests) == 1
    finally:
        await _close_client(client)
