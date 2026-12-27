"""Tests for the safe Test agent action."""

import asyncio
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import httpx
from openai import AsyncOpenAI, AuthenticationError, OpenAIError
import pytest
import yaml

from custom_components.extended_openai_conversation_responses import agent_test
from custom_components.extended_openai_conversation_responses.agent_test import (
    async_test_agent,
)
from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
    CONF_API_MODE,
    CONF_CHAT_MODEL,
    CONF_FUNCTION_TOOLS,
    CONF_MEMORY_MODE,
    CONF_REASONING_EFFORT,
    CONF_WEB_SEARCH,
    DEFAULT_API_PROVIDER,
    MEMORY_MODE_MANUAL,
    MEMORY_MODE_OFF,
)
from custom_components.extended_openai_conversation_responses.debug import (
    DebugOpenAIClientProxy,
    get_debug_manager,
    request_debug_trace,
)
from custom_components.extended_openai_conversation_responses.usage import (
    RequestUsage,
    extract_usage,
)


@pytest.fixture(autouse=True)
def _load_routing_and_guest_storage(monkeypatch):
    """Give synthetic diagnostic connections healthy policy storage by default."""
    monkeypatch.setattr(
        agent_test,
        "async_get_request_rules",
        AsyncMock(return_value=SimpleNamespace(routing_available=True)),
    )
    monkeypatch.setattr(
        agent_test,
        "async_get_guest_mode",
        AsyncMock(return_value=SimpleNamespace(
            status=lambda: {"state": "inactive"}, is_active=lambda: False,
        )),
    )


def _chat_reply(usage: Any = None) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="OK"))
        ],
        usage=usage,
    )


def _responses_reply(usage: Any = None) -> SimpleNamespace:
    message = SimpleNamespace(
        type="message",
        role="assistant",
        content=[SimpleNamespace(type="output_text", text="OK")],
    )
    return SimpleNamespace(status="completed", output=[message], usage=usage)


def _objects(options: dict | None = None):
    subentry = SimpleNamespace(
        subentry_id="agent-1",
        subentry_type="conversation",
        title="Assistant",
        data={
            CONF_CHAT_MODEL: "gpt-4.1-mini",
            CONF_API_MODE: API_MODE_CHAT_COMPLETIONS,
            CONF_FUNCTION_TOOLS: "[]",
            CONF_MEMORY_MODE: MEMORY_MODE_OFF,
            **(options or {}),
        },
    )
    response = _chat_reply(
        SimpleNamespace(prompt_tokens=4, completion_tokens=1, total_tokens=5)
    )
    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=AsyncMock(return_value=response))
        )
    )
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={},
        runtime_data=client,
    )
    hass = MagicMock()
    usage = SimpleNamespace(async_record_request=AsyncMock())
    return hass, entry, subentry, client, usage


def _usage_attribution(
    *,
    provider: str = DEFAULT_API_PROVIDER,
    model: str = "gpt-4.1-mini",
    api_mode: str = API_MODE_CHAT_COMPLETIONS,
    error_type: str | None = None,
) -> dict[str, Any]:
    return {
        "provider": provider,
        "model": model,
        "api_mode": api_mode,
        "request_stage": "test_assistant",
        "duration_ms": ANY,
        "error_type": error_type,
        "affects_run_success": False,
    }


async def test_invalid_saved_tier_does_not_skip_the_connectivity_probe():
    hass, entry, subentry, client, usage = _objects({"service_tier": "ultrafast"})
    with patch.object(agent_test, "async_get_usage", AsyncMock(return_value=usage)):
        result = await async_test_agent(hass, entry, subentry)
    checks = {item.name: item for item in result.checks}
    assert result.status == "Failed"
    assert checks["Saved request settings"].status == "Failed"
    assert "processing tier" in checks["Saved request settings"].message
    serialized = next(item for item in result.as_dict()["checks"] if item["name"] == "Saved request settings")
    assert "recovery_setting" not in serialized
    client.chat.completions.create.assert_awaited_once()
    assert "service_tier" not in client.chat.completions.create.await_args.kwargs


@pytest.mark.parametrize("key", ["provider_timeout", "satellite_provider_timeout"])
async def test_invalid_reply_limit_links_to_specific_setting(key):
    hass, entry, subentry, _, usage = _objects({key: 3601})
    with patch.object(agent_test, "async_get_usage", AsyncMock(return_value=usage)):
        result = await async_test_agent(hass, entry, subentry)
    check = next(item for item in result.as_dict()["checks"] if item["name"] == "Saved request settings")
    assert check["status"] == "Failed"
    assert check["recovery_setting"] == key
    assert "5 to 3600 seconds" in check["message"]


async def test_invalid_saved_output_limit_targets_output_limit_setting():
    hass, entry, subentry, client, usage = _objects({"max_tokens": 999999999})
    with patch.object(agent_test, "async_get_usage", AsyncMock(return_value=usage)):
        result = await async_test_agent(hass, entry, subentry)
    check = next(item for item in result.as_dict()["checks"] if item["name"] == "Saved request settings")
    assert check["status"] == "Failed"
    assert check["recovery_setting"] == "max_tokens"
    client.chat.completions.create.assert_awaited_once()


@pytest.mark.parametrize(
    "content,finish,refusal,passed",
    [
        ("OK", "stop", None, True),
        ([{"type": "text", "text": "OK"}], "stop", None, True),
        ([], "stop", None, False),
        ([{"type": "reasoning", "text": "Private"}], "stop", None, False),
        (None, "stop", "I refuse", False),
        ("partial", "content_filter", None, False),
    ],
    ids=["string", "typed", "empty", "reasoning", "refusal", "filtered"],
)
async def test_chat_probe_uses_live_text_parser_on_sdk_replies(
    content, finish, refusal, passed
):
    hass, entry, subentry, _, usage = _objects()
    body = {
        "id": "chat-probe",
        "object": "chat.completion",
        "created": 0,
        "model": "gpt-4.1-mini",
        "choices": [
            {
                "index": 0,
                "finish_reason": finish,
                "message": {
                    "role": "assistant",
                    "content": content,
                    "refusal": refusal,
                },
            }
        ],
    }
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    async with AsyncOpenAI(
        api_key="test", http_client=httpx.AsyncClient(transport=transport)
    ) as client:
        entry.runtime_data = client
        with (
            patch.object(agent_test, "get_exposed_entities", return_value=[{}]),
            patch.object(agent_test, "async_get_usage", AsyncMock(return_value=usage)),
        ):
            result = await async_test_agent(hass, entry, subentry)
    model_access = next(
        check for check in result.checks if check.name == "Model access"
    )
    assert model_access.status == ("Passed" if passed else "Failed")
    assert usage.async_record_request.await_args.kwargs["successful"] is passed


async def _run(options: dict | None = None, *, exposed: int = 1):
    hass, entry, subentry, client, usage = _objects(options)
    entities = [SimpleNamespace()] * exposed
    with (
        patch(
            "custom_components.extended_openai_conversation_responses.agent_test.get_exposed_entities",
            return_value=entities,
        ),
        patch(
            "custom_components.extended_openai_conversation_responses.agent_test.async_get_usage",
            AsyncMock(return_value=usage),
        ),
    ):
        result = await async_test_agent(hass, entry, subentry)
    return result, client, usage


async def test_successful_agent_test() -> None:
    result, client, usage = await _run()

    assert result.status == "Passed"
    assert result.authentication_rejected is False
    assert result.as_dict()["authentication_rejected"] is False
    assert {check.name for check in result.checks} >= {
        "Authentication",
        "Model access",
        "API mode",
        "Function calling",
        "Web Search",
        "Long-term memory",
        "Exposed entities",
        "Skills",
        "Configuration",
    }
    client.chat.completions.create.assert_awaited_once()
    usage.async_record_request.assert_awaited_once_with(
        successful=True,
        usage=extract_usage(client.chat.completions.create.return_value.usage),
        **_usage_attribution(),
    )


async def test_run_diagnostics_explains_blocked_inherited_model_upgrade(monkeypatch):
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    hass, entry, subentry, _client, usage = _objects({"reasoning_effort": "minimal"})
    subentry.data.pop(CONF_CHAT_MODEL)
    with (
        patch(
            "custom_components.extended_openai_conversation_responses.agent_test.get_exposed_entities",
            return_value=[],
        ),
        patch(
            "custom_components.extended_openai_conversation_responses.agent_test.async_get_usage",
            AsyncMock(return_value=usage),
        ),
    ):
        result = await async_test_agent(hass, entry, subentry)

    check = next(check for check in result.checks if check.name == "Inherited model")
    assert check.status == "Warning"
    assert "gpt-5-mini" in check.message
    assert "Select a current model" in check.message
    assert "Assistant → Model & provider" in check.message
    assert CONF_CHAT_MODEL not in subentry.data


async def test_probe_preparation_failure_does_not_count_as_provider_request(
    monkeypatch,
):
    hass, entry, subentry, client, usage = _objects()
    monkeypatch.setattr(agent_test, "async_get_usage", AsyncMock(return_value=usage))
    monkeypatch.setattr(
        agent_test,
        "auxiliary_output_token_limit",
        MagicMock(side_effect=ValueError("Probe settings are invalid")),
    )

    result = await async_test_agent(hass, entry, subentry)

    assert (
        _coverage_checks(result)["Model access"].message == "Probe settings are invalid"
    )
    client.chat.completions.create.assert_not_awaited()
    usage.async_record_request.assert_not_awaited()


@pytest.mark.parametrize("usage_failure", [False, True])
async def test_cancelled_probe_accounts_once_and_propagates_cancellation(
    monkeypatch, usage_failure
):
    hass, entry, subentry, client, usage = _objects()
    cancellation = asyncio.CancelledError("probe was cancelled")
    client.chat.completions.create.side_effect = cancellation
    if usage_failure:
        usage.async_record_request.side_effect = OSError("Usage unavailable")
    monkeypatch.setattr(agent_test, "async_get_usage", AsyncMock(return_value=usage))
    clock = iter((10.0, 10.125))
    monkeypatch.setattr(
        agent_test, "time", SimpleNamespace(monotonic=lambda: next(clock))
    )

    with pytest.raises(asyncio.CancelledError) as caught:
        await async_test_agent(hass, entry, subentry)

    assert caught.value is cancellation
    client.chat.completions.create.assert_awaited_once()
    usage.async_record_request.assert_awaited_once_with(
        successful=False,
        usage=None,
        **(_usage_attribution(error_type="CancelledError") | {"duration_ms": 125}),
    )


@pytest.mark.parametrize(
    ("finish_reason", "content", "expected_status"),
    [
        (None, None, "Failed"),
        ("content_filter", None, "Failed"),
        ("stop", " ", "Failed"),
        ("stop", "**", "Failed"),
        ("stop", "\u200b\u2060", "Failed"),
        ("tool_calls", None, "Failed"),
        ("length", None, "Warning"),
    ],
)
async def test_chat_probe_requires_a_completed_text_reply(
    finish_reason, content, expected_status
) -> None:
    hass, entry, subentry, client, usage = _objects()
    response = client.chat.completions.create.return_value
    response.choices = (
        [
            SimpleNamespace(
                finish_reason=finish_reason, message=SimpleNamespace(content=content)
            )
        ]
        if finish_reason is not None
        else []
    )
    with (
        patch.object(agent_test, "get_exposed_entities", return_value=[{}]),
        patch.object(agent_test, "async_get_usage", AsyncMock(return_value=usage)),
    ):
        result = await async_test_agent(hass, entry, subentry)
    model_check = next(check for check in result.checks if check.name == "Model access")
    assert model_check.status == expected_status
    usage.async_record_request.assert_awaited_once_with(
        successful=expected_status == "Warning",
        usage=extract_usage(response.usage),
        **_usage_attribution(
            error_type="HomeAssistantError" if expected_status == "Failed" else None
        ),
    )


@pytest.mark.parametrize(
    ("case", "expected_status"),
    [
        ("answer", "Passed"),
        ("empty", "Failed"),
        ("whitespace", "Failed"),
        ("ornament", "Failed"),
        ("invisible", "Failed"),
        ("refusal", "Failed"),
        ("commentary", "Failed"),
        ("incomplete_message", "Failed"),
        ("content_filter", "Failed"),
        ("budget", "Warning"),
    ],
)
async def test_responses_probe_requires_a_completed_final_answer(case, expected_status):
    hass, entry, subentry, client, usage = _objects({CONF_API_MODE: API_MODE_RESPONSES})
    response = _responses_reply(
        SimpleNamespace(input_tokens=4, output_tokens=1, total_tokens=5)
    )
    message = response.output[0]
    if case == "empty":
        response.output = []
    elif case == "whitespace":
        message.content[0].text = "  "
    elif case in {"ornament", "invisible"}:
        message.content[0].text = "**" if case == "ornament" else "\u200b\u2060"
    elif case == "refusal":
        message.content = [SimpleNamespace(type="refusal", refusal="I cannot answer")]
    elif case == "commentary":
        message.phase = "commentary"
    elif case == "incomplete_message":
        message.status = "incomplete"
    elif case == "content_filter":
        response.output = []
        response.status = "incomplete"
        response.incomplete_details = SimpleNamespace(reason="content_filter")
    elif case == "budget":
        response.output = []
        response.status = "incomplete"
        response.incomplete_details = SimpleNamespace(reason="max_output_tokens")
    client.responses = SimpleNamespace(create=AsyncMock(return_value=response))
    with (
        patch.object(agent_test, "get_exposed_entities", return_value=[{}]),
        patch.object(agent_test, "async_get_usage", AsyncMock(return_value=usage)),
    ):
        result = await async_test_agent(hass, entry, subentry)
    model_check = next(check for check in result.checks if check.name == "Model access")
    assert model_check.status == expected_status
    usage.async_record_request.assert_awaited_once_with(
        successful=expected_status != "Failed",
        usage=extract_usage(response.usage),
        **_usage_attribution(
            api_mode=API_MODE_RESPONSES,
            error_type="ProviderStreamError"
            if case == "content_filter"
            else "HomeAssistantError"
            if expected_status == "Failed"
            else None,
        ),
    )


async def test_azure_deployment_probe_uses_bound_underlying_capabilities() -> None:
    hass, entry, subentry, client, usage = _objects(
        {CONF_CHAT_MODEL: "ha-production", "azure_model": "gpt-4.1"}
    )
    entry.data = {"api_provider": "azure"}
    with (
        patch.object(agent_test, "get_exposed_entities", return_value=[{}]),
        patch.object(agent_test, "async_get_usage", AsyncMock(return_value=usage)),
    ):
        result = await async_test_agent(hass, entry, subentry)
    assert result.status == "Passed", result.as_text()
    request = client.chat.completions.create.await_args.kwargs
    assert request["model"] == "ha-production"
    assert request["tools"]
    assert usage.async_record_request.await_args.kwargs["model"] == "ha-production"


@pytest.mark.parametrize(
    "entry_data",
    [
        {"api_provider": "azure"},
        {"base_url": "https://test-resource.openai.azure.com"},
    ],
    ids=["explicit-provider", "provider-from-hostname"],
)
async def test_azure_o3_pro_probe_sends_configured_reasoning_effort(entry_data) -> None:
    hass, entry, subentry, client, usage = _objects(
        {
            CONF_API_MODE: API_MODE_RESPONSES,
            CONF_CHAT_MODEL: "ha-o3-deployment",
            "azure_model": "o3-pro",
            CONF_REASONING_EFFORT: "high",
        }
    )
    entry.data = entry_data
    client.responses = SimpleNamespace(create=AsyncMock(return_value=_responses_reply()))
    with (
        patch.object(agent_test, "get_exposed_entities", return_value=[{}]),
        patch.object(agent_test, "async_get_usage", AsyncMock(return_value=usage)),
    ):
        result = await async_test_agent(hass, entry, subentry)
    assert result.status == "Passed", result.as_text()
    request = client.responses.create.await_args.kwargs
    assert request["model"] == "ha-o3-deployment"
    assert request["reasoning"] == {"effort": "high"}
    assert usage.async_record_request.await_args.kwargs["provider"] == "azure"


async def test_underlying_model_binding_requires_azure_before_probe() -> None:
    hass, entry, subentry, client, usage = _objects({"azure_model": "gpt-4.1"})
    with (
        patch.object(agent_test, "get_exposed_entities", return_value=[{}]),
        patch.object(agent_test, "async_get_usage", AsyncMock(return_value=usage)),
    ):
        result = await async_test_agent(hass, entry, subentry)
    assert result.status == "Failed"
    assert "only supported with Azure" in result.as_text()
    check = next(item for item in result.as_dict()["checks"] if item["name"] == "Configuration")
    assert check["recovery_setting"] == "azure_model"
    client.chat.completions.create.assert_not_awaited()


async def test_auto_web_search_probes_production_responses_path():
    hass, entry, subentry, client, usage = _objects({CONF_API_MODE: "auto", CONF_WEB_SEARCH: True})
    client.responses = SimpleNamespace(create=AsyncMock(return_value=_responses_reply()))
    with patch.object(agent_test, "get_exposed_entities", return_value=[{"entity_id": "light.test"}]), patch.object(agent_test, "async_get_usage", AsyncMock(return_value=usage)):
        result = await async_test_agent(hass, entry, subentry)
    assert result.status == "Passed"
    client.responses.create.assert_awaited_once()
    client.chat.completions.create.assert_not_awaited()


async def test_read_only_probe_leaves_web_search_and_skills_dormant():
    result, client, _ = await _run(
        {"read_only": True, CONF_WEB_SEARCH: True, "skills": ["weather"]}
    )
    checks = {check.name: check for check in result.checks}
    assert checks["Read-only assistant"].status == "Passed"
    assert checks["Web Search"].message == "Inactive while read-only"
    assert checks["Skills"].status == "Skipped"
    sent = client.chat.completions.create.await_args.kwargs
    assert all(t["type"] != "web_search" for t in sent.get("tools", []))


async def test_invalid_authentication() -> None:
    hass, entry, subentry, client, usage = _objects()
    request = MagicMock()
    response = MagicMock(status_code=401, request=request)
    authentication_error = AuthenticationError(
        "invalid key", response=response, body=None
    )
    client.chat.completions.create.side_effect = authentication_error
    reauth = MagicMock(return_value=True)
    with (
        patch(
            "custom_components.extended_openai_conversation_responses.agent_test.get_exposed_entities",
            return_value=[SimpleNamespace()],
        ),
        patch(
            "custom_components.extended_openai_conversation_responses.agent_test.async_get_usage",
            AsyncMock(return_value=usage),
        ),
        patch(
            "custom_components.extended_openai_conversation_responses.agent_test.request_reauthentication",
            reauth,
        ),
    ):
        result = await async_test_agent(hass, entry, subentry)

    assert result.status == "Failed"
    assert result.authentication_rejected is True
    assert result.as_dict()["authentication_rejected"] is True
    assert any(
        check.name == "Authentication" and check.status == "Failed"
        for check in result.checks
    )
    reauth.assert_called_once_with(hass, entry, authentication_error)


async def test_generic_openai_http_401_uses_runtime_reauth_rule() -> None:
    class Generic401Error(OpenAIError):
        status_code = 401

    hass, entry, subentry, client, usage = _objects()
    entry.async_start_reauth = MagicMock()
    generic_401 = Generic401Error("generic authentication rejection")
    client.chat.completions.create.side_effect = generic_401

    with (
        patch(
            "custom_components.extended_openai_conversation_responses.agent_test.get_exposed_entities",
            return_value=[SimpleNamespace()],
        ),
        patch(
            "custom_components.extended_openai_conversation_responses.agent_test.async_get_usage",
            AsyncMock(return_value=usage),
        ),
    ):
        result = await async_test_agent(hass, entry, subentry)

    assert result.status == "Failed"
    assert result.authentication_rejected is True
    entry.async_start_reauth.assert_called_once_with(hass)
    authentication = next(
        check for check in result.checks if check.name == "Authentication"
    )
    assert authentication.status == "Failed"
    assert any(
        check.name == "Model access" and check.message == "Authentication rejected"
        for check in result.checks
    )


async def test_reauthentication_is_requested_before_usage_recording() -> None:
    hass, entry, subentry, client, usage = _objects()
    response = MagicMock(status_code=401, request=MagicMock())
    authentication_error = AuthenticationError(
        "invalid key", response=response, body=None
    )
    client.chat.completions.create.side_effect = authentication_error
    usage.async_record_request.side_effect = RuntimeError("usage unavailable")
    reauth = MagicMock(return_value=True)

    with (
        patch(
            "custom_components.extended_openai_conversation_responses.agent_test.get_exposed_entities",
            return_value=[SimpleNamespace()],
        ),
        patch(
            "custom_components.extended_openai_conversation_responses.agent_test.async_get_usage",
            AsyncMock(return_value=usage),
        ),
        patch(
            "custom_components.extended_openai_conversation_responses.agent_test.request_reauthentication",
            reauth,
        ),
        pytest.raises(RuntimeError, match="usage unavailable"),
    ):
        await async_test_agent(hass, entry, subentry)

    reauth.assert_called_once_with(hass, entry, authentication_error)


async def test_unsupported_api_mode_stops_before_probe() -> None:
    hass, entry, subentry, client, _ = _objects({CONF_API_MODE: "unknown"})
    result = await async_test_agent(hass, entry, subentry)

    assert result.status == "Failed"
    assert result.authentication_rejected is False
    assert any(check.name == "API mode" and check.status == "Failed" for check in result.checks)
    client.chat.completions.create.assert_not_awaited()


async def test_web_search_incompatibility_is_specific_failure() -> None:
    result, _, _ = await _run({CONF_WEB_SEARCH: True})

    assert result.status == "Failed"
    web = next(check for check in result.checks if check.name == "Web Search")
    assert web.status == "Failed"
    assert "Responses API" in web.message


async def test_memory_unavailable_is_reported() -> None:
    hass, entry, subentry, _, usage = _objects({CONF_MEMORY_MODE: MEMORY_MODE_MANUAL})
    with (
        patch(
            "custom_components.extended_openai_conversation_responses.agent_test.get_exposed_entities",
            return_value=[SimpleNamespace()],
        ),
        patch(
            "custom_components.extended_openai_conversation_responses.agent_test.async_get_usage",
            AsyncMock(return_value=usage),
        ),
        patch(
            "custom_components.extended_openai_conversation_responses.agent_test.async_get_memory",
            AsyncMock(side_effect=RuntimeError("storage unavailable")),
        ),
    ):
        result = await async_test_agent(hass, entry, subentry)

    memory = next(check for check in result.checks if check.name == "Long-term memory")
    assert result.status == "Failed"
    assert memory.status == "Failed"


async def test_no_exposed_entities_produces_partial_warning() -> None:
    result, _, _ = await _run(exposed=0)

    assert result.status == "Warning"
    entities = next(
        check for check in result.checks if check.name == "Exposed entities"
    )
    assert entities.status == "Warning"
    assert entities.message == "0"


async def test_responses_failed_status_is_reported() -> None:
    hass, entry, subentry, client, usage = _objects(
        {CONF_API_MODE: API_MODE_RESPONSES, CONF_CHAT_MODEL: "gpt-5.6"}
    )
    client.responses = SimpleNamespace(
        create=AsyncMock(
            return_value=SimpleNamespace(
                id="resp_failed",
                status="failed",
                error=SimpleNamespace(
                    message="provider failed",
                    code="server_error",
                    type="server_error",
                ),
                usage=SimpleNamespace(input_tokens=7, output_tokens=2, total_tokens=9),
            )
        )
    )
    with (
        patch(
            "custom_components.extended_openai_conversation_responses.agent_test.get_exposed_entities",
            return_value=[SimpleNamespace()],
        ),
        patch(
            "custom_components.extended_openai_conversation_responses.agent_test.async_get_usage",
            AsyncMock(return_value=usage),
        ),
    ):
        result = await async_test_agent(hass, entry, subentry)
    model = next(check for check in result.checks if check.name == "Model access")
    assert result.status == "Failed"
    assert result.authentication_rejected is False
    assert model.status == "Failed"
    assert "Provider request failed" in model.message
    usage.async_record_request.assert_awaited_once_with(
        successful=False,
        usage=RequestUsage(input_tokens=7, output_tokens=2, total_tokens=9),
        **_usage_attribution(
            model="gpt-5.6",
            api_mode=API_MODE_RESPONSES,
            error_type="ProviderStreamError",
        ),
    )


@pytest.mark.parametrize("debugging", [False, True])
async def test_responses_incomplete_status_is_reported(debugging) -> None:
    hass, entry, subentry, client, usage = _objects(
        {CONF_API_MODE: API_MODE_RESPONSES, CONF_CHAT_MODEL: "gpt-5.6"}
    )
    client.responses = SimpleNamespace(
        create=AsyncMock(
            return_value=SimpleNamespace(
                id="resp_incomplete",
                status="incomplete",
                error=None,
                incomplete_details=SimpleNamespace(reason="max_output_tokens"),
                usage=SimpleNamespace(input_tokens=7, output_tokens=2, total_tokens=9),
            )
        )
    )
    hass.data = {}
    client.embeddings = SimpleNamespace()
    entry.runtime_data = DebugOpenAIClientProxy(client)
    get_debug_manager(hass, entry.entry_id, subentry.subentry_id).configure(
        enabled=debugging
    )
    owner = SimpleNamespace(hass=hass, entry=entry, subentry=subentry)
    with (
        patch(
            "custom_components.extended_openai_conversation_responses.agent_test.get_exposed_entities",
            return_value=[SimpleNamespace()],
        ),
        patch(
            "custom_components.extended_openai_conversation_responses.agent_test.async_get_usage",
            AsyncMock(return_value=usage),
        ),
        request_debug_trace(owner, {"text": "Probe"}, None) as trace,
    ):
        result = await async_test_agent(hass, entry, subentry)
    model = next(check for check in result.checks if check.name == "Model access")
    assert result.status == "Warning"
    assert result.authentication_rejected is False
    assert model.status == "Warning"
    assert "accepted" in model.message
    assert "output limit" in model.message
    assert "rejected" not in result.as_text()
    client.responses.create.assert_awaited_once()
    usage.async_record_request.assert_awaited_once_with(
        successful=True,
        usage=RequestUsage(input_tokens=7, output_tokens=2, total_tokens=9),
        **_usage_attribution(model="gpt-5.6", api_mode=API_MODE_RESPONSES),
    )
    if debugging:
        (request,) = trace.provider_requests
        assert request.purpose == "test_assistant"
        assert request.successful
        assert request.error_type is None
        assert request.usage["total_tokens"] == 9


class _CoverageUsage:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def async_record_request(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)


class _CoverageCreate:
    def __init__(self, *, result: Any = None, error: BaseException | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.result


def _coverage_entry(client: Any, **data: Any) -> SimpleNamespace:
    return SimpleNamespace(entry_id="entry-1", runtime_data=client, data=data)


def _coverage_subentry(**data: Any) -> SimpleNamespace:
    return SimpleNamespace(subentry_id="agent-1", data=data)


def _coverage_patch_common(monkeypatch: pytest.MonkeyPatch, usage: _CoverageUsage | None = None) -> _CoverageUsage:
    usage = usage or _CoverageUsage()
    monkeypatch.setattr(
        agent_test,
        "get_api_mode",
        lambda *_args: agent_test.API_MODE_RESPONSES,
    )
    monkeypatch.setattr(agent_test, "_validate_function_schema", lambda _subentry: 2)
    monkeypatch.setattr(agent_test, "get_loaded_guest_mode", lambda *args: None)
    monkeypatch.setattr(
        agent_test,
        "resolve_guest_policy",
        lambda *args: SimpleNamespace(
            guest_active=False,
            as_diagnostics=lambda: {
                "readable_entity_count": 0,
                "configured_tool_count": 0,
            },
        ),
    )
    monkeypatch.setattr(agent_test, "configured_function_tools_from_data", lambda _data: [])
    monkeypatch.setattr(agent_test, "get_exposed_entities", lambda _hass: [{"entity_id": "light.kitchen"}])
    monkeypatch.setattr(agent_test, "memory_enabled", lambda _data: False)
    monkeypatch.setattr(agent_test, "is_native_openai_connection", lambda *_args, **_kwargs: False)

    async def get_usage(*_args: Any) -> _CoverageUsage:
        return usage

    monkeypatch.setattr(agent_test, "async_get_usage", get_usage)
    return usage


def _coverage_checks(result: agent_test.AgentTestResult) -> dict[str, agent_test.TestCheck]:
    return {check.name: check for check in result.checks}


def test_result_helpers_cover_warning_failure_and_rendering() -> None:
    checks = [
        agent_test.TestCheck("One", "Passed", "ok"),
        agent_test.TestCheck("Two", "Warning", "careful"),
    ]
    result = agent_test.AgentTestResult(agent_test._overall(checks), checks)

    assert result.status == "Warning"
    assert result.as_dict() == {
        "status": "Warning",
        "checks": [
            {"name": "One", "status": "Passed", "message": "ok"},
            {"name": "Two", "status": "Warning", "message": "careful"},
        ],
        "authentication_rejected": False,
    }
    assert "Overall: Warning" in result.as_text()
    assert "Two: Warning — careful" in result.as_text()
    assert agent_test._overall([agent_test._check("x", "Failed", "bad")]) == "Failed"
    assert agent_test._overall([agent_test._check("x", "Passed", "ok")]) == "Passed"


@pytest.mark.asyncio
async def test_agent_test_fails_fast_without_client(monkeypatch: pytest.MonkeyPatch) -> None:
    result = await agent_test.async_test_agent(
        cast(Any, SimpleNamespace()),
        cast(Any, _coverage_entry(None)),
        cast(Any, _coverage_subentry()),
    )

    assert result.status == "Failed"
    assert _coverage_checks(result)["Authentication"].message == "API client is unavailable"


@pytest.mark.asyncio
async def test_agent_test_rejects_unknown_api_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    result = await agent_test.async_test_agent(
        cast(Any, SimpleNamespace()),
        cast(Any, _coverage_entry(SimpleNamespace())),
        cast(Any, _coverage_subentry(api_mode="future_mode")),
    )

    assert result.status == "Failed"
    assert _coverage_checks(result)["API mode"].message == "Unsupported mode: future_mode"


async def test_diagnostics_report_malformed_config_and_unavailable_routing(monkeypatch):
    subentry = _coverage_subentry()
    subentry.data.update(api_mode=[], max_function_calls_per_conversation={}, skills=42)
    monkeypatch.setattr(
        agent_test, "async_get_request_rules",
        AsyncMock(return_value=SimpleNamespace(routing_available=False)),
    )
    result = await agent_test.async_test_agent(
        SimpleNamespace(), _coverage_entry(SimpleNamespace()), subentry
    )
    checks = _coverage_checks(result)
    for name in ("API mode", "Function call budget", "Skills", "Request Rules"):
        assert checks[name].status == "Failed"
    assert checks["Authentication"].status == "Passed"
    assert "Guest Mode" in checks
    assert "Model access" not in checks


@pytest.mark.parametrize(
    ("options", "failed_check", "probe_runs"),
    [
        ({"api_mode": []}, "API mode", False),
        ({"max_function_calls_per_conversation": {}}, "Function call budget", False),
        ({"skills": 42}, "Skills", True),
        ({"reasoning_effort": []}, "Saved request settings", False),
    ],
)
async def test_individually_malformed_settings_leave_other_checks_available(
    monkeypatch, options, failed_check, probe_runs
):
    monkeypatch.setattr(agent_test, "get_loaded_guest_mode", lambda *_: None)
    # The real Chat Completions readiness check would consult this manager.
    monkeypatch.setattr(
        agent_test.SkillManager,
        "get_loaded_instance",
        lambda: SimpleNamespace(get_all_skills=lambda: [SimpleNamespace(name="manual")]),
    )

    result, client, _ = await _run(options)

    checks = _coverage_checks(result)
    assert checks[failed_check].status == "Failed"
    for check in ("Authentication", "Request Rules", "Guest Mode", "Exposed entities"):
        assert checks[check].status == "Passed"
    assert ("Model access" in checks) is probe_runs
    assert client.chat.completions.create.await_count == int(probe_runs)


async def test_tolerant_diagnostic_guest_count_uses_saved_group_membership(monkeypatch):
    from custom_components.extended_openai_conversation_responses.management_function_quarantine import (
        _tolerant_agent_test,
    )

    def history_tool(name):
        return {
            "spec": {"name": name, "description": "Read history", "parameters": {"type": "object", "properties": {}}},
            "function": {"type": "native", "name": "get_history"},
            "guest_allowed": True,
        }

    hass, entry, subentry, _, usage = _objects({
        "functions": [history_tool("blocked_history"), history_tool("available_history")],
        "function_groups": [{"id": "malformed ID", "functions": ["blocked_history"]}],
    })
    monkeypatch.setattr(agent_test, "async_get_usage", AsyncMock(return_value=usage))
    monkeypatch.setattr(agent_test, "get_exposed_entities", lambda *_: [])
    monkeypatch.setattr(
        agent_test, "get_loaded_guest_mode",
        lambda *_: SimpleNamespace(status=lambda: {"state": "active"}, is_active=lambda: True),
    )

    result = await _tolerant_agent_test(hass, entry, subentry)

    guest = _coverage_checks(result)["Guest Mode"]
    assert guest.status == "Passed"
    assert guest.message == "Active; 0 visible entities; 1 custom tools"
    assert subentry.data["function_groups"][0]["functions"] == ["blocked_history"]


@pytest.mark.asyncio
async def test_agent_test_reports_configuration_validation_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        agent_test,
        "_validate_function_schema",
        lambda _subentry: (_ for _ in ()).throw(ValueError("bad tool schema")),
    )

    result = await agent_test.async_test_agent(
        cast(Any, SimpleNamespace()),
        cast(Any, _coverage_entry(SimpleNamespace())),
        cast(Any, _coverage_subentry()),
    )

    assert result.status == "Failed"
    assert _coverage_checks(result)["Configuration"].message == "bad tool schema"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("loader", "installed", "expected_status", "expected_text"),
    [
        (SimpleNamespace(available=False, reason="loader disabled"), None, "Failed", "loader disabled"),
        (
            SimpleNamespace(available=True, on_demand=False, group_id=None),
            ["other"],
            "Failed",
            "Selected but not installed: weather",
        ),
        (
            SimpleNamespace(available=True, on_demand=True, group_id="skills"),
            ["weather"],
            "Passed",
            "1 enabled and loadable through on-demand group `skills`",
        ),
    ],
)
async def test_agent_test_skill_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    loader: Any,
    installed: list[str] | None,
    expected_status: str,
    expected_text: str,
) -> None:
    _coverage_patch_common(monkeypatch)
    monkeypatch.setattr(agent_test, "validate_function_groups", lambda *_args: {})
    monkeypatch.setattr(agent_test, "skill_loader_status", lambda *_args, **_kwargs: loader)

    if installed is not None:
        manager = SimpleNamespace(
            get_all_skills=lambda: [SimpleNamespace(name=name) for name in installed]
        )

        async def get_instance(_hass: Any) -> Any:
            return manager

        monkeypatch.setattr(agent_test.SkillManager, "async_get_instance", get_instance)

    create = _CoverageCreate(result=SimpleNamespace(usage=None))
    client = SimpleNamespace(
        responses=SimpleNamespace(create=create.create),
        chat=SimpleNamespace(completions=SimpleNamespace(create=create.create)),
    )
    result = await agent_test.async_test_agent(
        cast(Any, SimpleNamespace()),
        cast(Any, _coverage_entry(client)),
        cast(Any, _coverage_subentry(skills=["weather"])),
    )

    check = _coverage_checks(result)["Skills"]
    assert check.status == expected_status
    assert check.message == expected_text


@pytest.mark.asyncio
async def test_agent_test_reports_skill_and_memory_exceptions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _coverage_patch_common(monkeypatch)
    monkeypatch.setattr(
        agent_test,
        "validate_function_groups",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("groups broken")),
    )
    monkeypatch.setattr(agent_test, "memory_enabled", lambda _data: True)

    async def fail_memory(*_args: Any) -> Any:
        raise RuntimeError("memory broken")

    monkeypatch.setattr(agent_test, "async_get_memory", fail_memory)
    create = _CoverageCreate(result=SimpleNamespace(usage=None))
    client = SimpleNamespace(responses=SimpleNamespace(create=create.create))

    result = await agent_test.async_test_agent(
        cast(Any, SimpleNamespace()),
        cast(Any, _coverage_entry(client)),
        cast(Any, _coverage_subentry(skills=["weather"])),
    )

    checks = _coverage_checks(result)
    assert checks["Skills"].message == "groups broken"
    assert checks["Long-term memory"].status == "Failed"
    assert checks["Long-term memory"].message == "RuntimeError"


@pytest.mark.asyncio
async def test_agent_test_flags_incompatible_web_search_without_probe_support(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _coverage_patch_common(monkeypatch)
    create = _CoverageCreate(result=SimpleNamespace(usage=None))
    client = SimpleNamespace(responses=SimpleNamespace(create=create.create))

    result = await agent_test.async_test_agent(
        cast(Any, SimpleNamespace()),
        cast(Any, _coverage_entry(client, api_provider="other")),
        cast(Any, _coverage_subentry(web_search=True)),
    )

    check = _coverage_checks(result)["Web Search"]
    assert check.status == "Failed"
    assert "does not support" in check.message


@pytest.mark.asyncio
async def test_agent_test_authentication_failure_requests_reauth_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usage = _coverage_patch_common(monkeypatch)
    error = OpenAIError("bad auth")
    create = _CoverageCreate(error=error)
    client = SimpleNamespace(responses=SimpleNamespace(create=create.create))
    calls: list[str] = []

    monkeypatch.setattr(agent_test, "classify_config_provider_error", lambda _err: "invalid_auth")
    monkeypatch.setattr(agent_test, "provider_user_message", lambda _err: "Authentication failed")
    monkeypatch.setattr(agent_test, "request_reauthentication", lambda *_args: calls.append("reauth"))

    result = await agent_test.async_test_agent(
        cast(Any, SimpleNamespace()),
        cast(Any, _coverage_entry(client)),
        cast(Any, _coverage_subentry()),
    )

    checks = _coverage_checks(result)
    assert calls == ["reauth"]
    assert result.authentication_rejected is True
    assert checks["Authentication"].status == "Failed"
    assert checks["Authentication"].message == "Authentication failed"
    assert checks["Model access"].message == "Authentication rejected"
    assert usage.calls == [
        {
            "successful": False,
            "usage": None,
            **_usage_attribution(
                model=agent_test.DEFAULT_CHAT_MODEL,
                api_mode=agent_test.API_MODE_RESPONSES,
                error_type="OpenAIError",
            ),
        }
    ]


@pytest.mark.asyncio
async def test_agent_test_non_auth_provider_error_and_web_search_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usage = _coverage_patch_common(monkeypatch)
    monkeypatch.setattr(agent_test, "is_native_openai_connection", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(agent_test, "classify_config_provider_error", lambda _err: "rate_limit")
    monkeypatch.setattr(agent_test, "provider_user_message", lambda _err: "Rate limited")
    error = OpenAIError("slow down")
    create = _CoverageCreate(error=error)
    client = SimpleNamespace(responses=SimpleNamespace(create=create.create))

    result = await agent_test.async_test_agent(
        cast(Any, SimpleNamespace()),
        cast(Any, _coverage_entry(client)),
        cast(Any, _coverage_subentry(web_search=True, reasoning_effort="low")),
    )

    checks = _coverage_checks(result)
    assert result.authentication_rejected is False
    assert checks["Model access"].message == "Rate limited"
    assert checks["Function calling"].message == "Probe was rejected"
    assert checks["Web Search"].message == "Rate limited"
    assert usage.calls == [
        {
            "successful": False,
            "usage": None,
            **_usage_attribution(
                model=agent_test.DEFAULT_CHAT_MODEL,
                api_mode=agent_test.API_MODE_RESPONSES,
                error_type="OpenAIError",
            ),
        }
    ]


@pytest.mark.asyncio
async def test_agent_test_unexpected_probe_error_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usage = _coverage_patch_common(monkeypatch)
    create = _CoverageCreate(error=RuntimeError("transport exploded"))
    client = SimpleNamespace(responses=SimpleNamespace(create=create.create))

    result = await agent_test.async_test_agent(
        cast(Any, SimpleNamespace()),
        cast(Any, _coverage_entry(client)),
        cast(Any, _coverage_subentry()),
    )

    checks = _coverage_checks(result)
    assert checks["Model access"].message == "transport exploded"
    assert checks["Function calling"].status == "Failed"
    assert usage.calls == [
        {
            "successful": False,
            "usage": None,
            **_usage_attribution(
                model=agent_test.DEFAULT_CHAT_MODEL,
                api_mode=agent_test.API_MODE_RESPONSES,
                error_type="RuntimeError",
            ),
        }
    ]


@pytest.mark.asyncio
async def test_agent_test_successful_responses_probe_records_usage_and_web_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usage = _coverage_patch_common(monkeypatch)
    monkeypatch.setattr(agent_test, "is_native_openai_connection", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(agent_test, "ensure_successful_responses_result", lambda response: None)
    create = _CoverageCreate(result=_responses_reply({"input_tokens": 3}))
    client = SimpleNamespace(responses=SimpleNamespace(create=create.create))

    result = await agent_test.async_test_agent(
        cast(Any, SimpleNamespace()),
        cast(Any, _coverage_entry(client)),
        cast(Any, _coverage_subentry(web_search=True, reasoning_effort="low")),
    )

    checks = _coverage_checks(result)
    assert checks["Model access"].status == "Passed"
    assert checks["Function calling"].status == "Passed"
    assert checks["Web Search"].status == "Passed"
    assert create.calls[0]["tools"][0]["type"] == "web_search"
    assert create.calls[0]["tool_choice"] == "none"
    assert usage.calls == [
        {
            "successful": True,
            "usage": RequestUsage(input_tokens=3, total_tokens=3),
            **_usage_attribution(
                model=agent_test.DEFAULT_CHAT_MODEL,
                api_mode=agent_test.API_MODE_RESPONSES,
            ),
        }
    ]


@pytest.mark.asyncio
async def test_agent_test_usage_attribution_uses_configured_provider_model_and_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usage = _coverage_patch_common(monkeypatch)
    monkeypatch.setattr(
        agent_test,
        "get_api_mode",
        lambda *_args: agent_test.API_MODE_CHAT_COMPLETIONS,
    )
    create = _CoverageCreate(result=_chat_reply())
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create.create))
    )

    result = await agent_test.async_test_agent(
        cast(Any, SimpleNamespace()),
        cast(Any, _coverage_entry(client, api_provider="azure")),
        cast(
            Any,
            _coverage_subentry(
                api_mode=agent_test.API_MODE_CHAT_COMPLETIONS,
                chat_model="diagnostic-model",
                azure_model="gpt-4.1",
            ),
        ),
    )

    assert result.status == "Passed", result.as_text()
    assert usage.calls == [
        {
            "successful": True,
            "usage": RequestUsage(),
            **_usage_attribution(
                provider="azure",
                model="diagnostic-model",
                api_mode=API_MODE_CHAT_COMPLETIONS,
            ),
        }
    ]


@pytest.mark.asyncio
async def test_agent_test_chat_completions_probe_uses_wrapped_function_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _coverage_patch_common(monkeypatch)
    monkeypatch.setattr(agent_test, "get_api_mode", lambda *_args: agent_test.API_MODE_CHAT_COMPLETIONS)
    create = _CoverageCreate(result=_chat_reply())
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create.create)))

    result = await agent_test.async_test_agent(
        cast(Any, SimpleNamespace()),
        cast(Any, _coverage_entry(client)),
        # This probe tests the Chat Completions schema. An inherited model
        # can independently warn that the saved API mode blocks migration.
        cast(Any, _coverage_subentry(
            chat_model="gpt-4.1-mini", api_mode=agent_test.API_MODE_CHAT_COMPLETIONS
        )),
    )

    assert result.status == "Passed", result.as_text()
    kwargs = create.calls[0]
    assert kwargs["stream"] is False
    assert kwargs["tools"][0]["type"] == "function"
    assert kwargs["tools"][0]["function"]["name"] == "configuration_test_noop"
    assert "type" not in kwargs["tools"][0]["function"]


class _ResidualUsage:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def async_record_request(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)


class _ResidualCreate:
    def __init__(self, *, result: Any = None, error: BaseException | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.result


def _residual_subentry_with_tools(tools: list[dict[str, Any]]) -> Any:
    return SimpleNamespace(data={CONF_FUNCTION_TOOLS: yaml.safe_dump(tools)})


def test_validate_function_schema_rejects_missing_function_mapping() -> None:
    subentry = SimpleNamespace(
        data={CONF_FUNCTION_TOOLS: yaml.safe_dump([{"type": "function"}])}
    )

    with pytest.raises(ValueError, match="function mapping"):
        agent_test._validate_function_schema(cast(Any, subentry))


def test_validate_function_schema_dispatches_ha_tool_to_reference_validator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    function_config = {"name": "ha_tool", "type": "native"}
    subentry = _residual_subentry_with_tools([{"type": "function", "function": function_config}])
    validate = MagicMock()

    monkeypatch.setattr(agent_test, "is_ha_tool", lambda _tool: True)
    monkeypatch.setattr(agent_test, "validate_reference", validate)
    monkeypatch.setattr(
        agent_test,
        "get_function",
        lambda _kind: pytest.fail("HA tools must not use custom function validation"),
    )

    assert agent_test._validate_function_schema(cast(Any, subentry)) == 1
    validate.assert_called_once_with(function_config)


def test_validate_function_schema_dispatches_custom_tool_by_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    function_config = {"name": "custom", "type": "template"}
    subentry = _residual_subentry_with_tools([{"type": "function", "function": function_config}])
    validate = MagicMock()
    get_function = MagicMock(return_value=SimpleNamespace(validate_schema=validate))

    monkeypatch.setattr(agent_test, "is_ha_tool", lambda _tool: False)
    monkeypatch.setattr(agent_test, "get_function", get_function)

    assert agent_test._validate_function_schema(cast(Any, subentry)) == 1
    get_function.assert_called_once_with("template")
    validate.assert_called_once_with(function_config)


async def _residual_run_agent(
    monkeypatch: pytest.MonkeyPatch,
    *,
    web_search: bool = False,
    probe_error: BaseException | None = None,
    memory_is_enabled: bool = False,
    memory_needs_repair: bool = False,
) -> tuple[agent_test.AgentTestResult, _ResidualUsage]:
    usage = _ResidualUsage()
    create = _ResidualCreate(result=_responses_reply(), error=probe_error)
    client = SimpleNamespace(responses=SimpleNamespace(create=create.create))
    entry = SimpleNamespace(entry_id="entry-1", runtime_data=client, data={})
    subentry = SimpleNamespace(
        subentry_id="agent-1",
        data={
            agent_test.CONF_API_MODE: agent_test.API_MODE_RESPONSES,
            agent_test.CONF_CHAT_MODEL: "gpt-5.6",
            CONF_FUNCTION_TOOLS: "[]",
            agent_test.CONF_WEB_SEARCH: web_search,
        },
    )

    monkeypatch.setattr(agent_test, "_validate_function_schema", lambda _subentry: 0)
    monkeypatch.setattr(
        agent_test, "get_api_mode", lambda *_args: agent_test.API_MODE_RESPONSES
    )
    monkeypatch.setattr(
        agent_test,
        "get_loaded_guest_mode",
        lambda *_args: SimpleNamespace(status=lambda: {"state": "active"}),
    )
    monkeypatch.setattr(
        agent_test, "configured_function_tools_from_data", lambda _data: []
    )
    monkeypatch.setattr(
        agent_test,
        "resolve_guest_policy",
        lambda *_args: SimpleNamespace(
            guest_active=True,
            as_diagnostics=lambda: {
                "readable_entity_count": 3,
                "configured_tool_count": 2,
            },
        ),
    )
    monkeypatch.setattr(
        agent_test,
        "get_exposed_entities",
        lambda _hass: (_ for _ in ()).throw(RuntimeError("registry unavailable")),
    )
    monkeypatch.setattr(agent_test, "memory_enabled", lambda _data: memory_is_enabled)
    monkeypatch.setattr(
        agent_test, "is_native_openai_connection", lambda *_args, **_kwargs: True
    )
    monkeypatch.setattr(
        agent_test, "ensure_successful_responses_result", lambda _response: None
    )

    if memory_is_enabled:

        async def get_memory(*_args: Any) -> Any:
            return SimpleNamespace(
                stats=lambda: {
                    "memory_count": 4,
                    "memory_storage_repair_required": memory_needs_repair,
                }
            )

        monkeypatch.setattr(agent_test, "async_get_memory", get_memory)

    async def get_usage(*_args: Any) -> _ResidualUsage:
        return usage

    monkeypatch.setattr(agent_test, "async_get_usage", get_usage)

    result = await agent_test.async_test_agent(
        cast(Any, SimpleNamespace()), cast(Any, entry), cast(Any, subentry)
    )
    return result, usage


@pytest.mark.asyncio
async def test_guest_active_message_and_exposed_entity_lookup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, _usage = await _residual_run_agent(monkeypatch)
    checks = {check.name: check for check in result.checks}

    assert checks["Guest Mode"].status == "Passed"
    assert checks["Guest Mode"].message == "Active; 3 visible entities; 2 custom tools"
    assert checks["Exposed entities"].status == "Warning"
    assert "Could not read Assist exposure" in checks["Exposed entities"].message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("repair", "status", "message"),
    [
        (False, "Passed", "Available (4 stored)"),
        (True, "Warning", "Read-only pending storage repair (4 readable)"),
    ],
)
async def test_successful_memory_check_reports_stored_count(
    monkeypatch: pytest.MonkeyPatch,
    repair: bool,
    status: str,
    message: str,
) -> None:
    result, _usage = await _residual_run_agent(
        monkeypatch, memory_is_enabled=True, memory_needs_repair=repair
    )
    memory = next(check for check in result.checks if check.name == "Long-term memory")

    assert memory.status == status
    assert memory.message == message


@pytest.mark.asyncio
async def test_unexpected_probe_error_marks_compatible_web_search_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, usage = await _residual_run_agent(
        monkeypatch,
        web_search=True,
        probe_error=RuntimeError("probe transport failed"),
    )
    checks = {check.name: check for check in result.checks}

    assert checks["Model access"].status == "Failed"
    assert checks["Web Search"].status == "Failed"
    assert checks["Web Search"].message == "probe transport failed"
    assert usage.calls == [
        {
            "successful": False,
            "usage": None,
            **_usage_attribution(
                model="gpt-5.6",
                api_mode=agent_test.API_MODE_RESPONSES,
                error_type="RuntimeError",
            ),
        }
    ]


@pytest.mark.parametrize("api_mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
async def test_text_only_unknown_provider_is_probed_without_function_schema(api_mode):
    hass, entry, subentry, client, usage = _objects({
        CONF_CHAT_MODEL: "private-text-model",
        CONF_API_MODE: api_mode,
        "max_function_calls_per_conversation": 0,
    })
    async def text_only(**kwargs):
        assert "tools" not in kwargs
        assert "tool_choice" not in kwargs
        return (
            _responses_reply()
            if api_mode == API_MODE_RESPONSES
            else _chat_reply()
        )
    client.chat.completions.create = AsyncMock(side_effect=text_only)
    client.responses = SimpleNamespace(create=AsyncMock(side_effect=text_only))
    with patch.object(agent_test, "get_exposed_entities", return_value=[{}]), patch.object(agent_test, "async_get_usage", AsyncMock(return_value=usage)):
        result = await async_test_agent(hass, entry, subentry)
    assert result.status == "Passed"
    checks = {check.name: check for check in result.checks}
    assert checks["Model access"].status == "Passed"
    assert checks["Function calling"].status == "Skipped"
    create = client.responses.create if api_mode == API_MODE_RESPONSES else client.chat.completions.create
    create.assert_awaited_once()


async def test_text_only_probe_failure_does_not_claim_function_failure():
    hass, entry, subentry, client, usage = _objects({"max_function_calls_per_conversation": 0})
    client.chat.completions.create.side_effect = OpenAIError("Text request failed")
    with patch.object(agent_test, "get_exposed_entities", return_value=[{}]), patch.object(agent_test, "async_get_usage", AsyncMock(return_value=usage)):
        result = await async_test_agent(hass, entry, subentry)
    assert result.status == "Failed"
    checks = {check.name: check for check in result.checks}
    assert checks["Model access"].status == "Failed"
    assert checks["Function calling"].status == "Skipped"


@pytest.mark.parametrize("as_yaml", [False, True])
@pytest.mark.parametrize("surface", ["direct", "management"])
async def test_agent_diagnostic_accepts_supported_functions_representations(as_yaml, surface):
    tools = [{"spec": {"name": "probe", "description": "Probe", "parameters": {"type": "object", "properties": {}}},
              "function": {"type": "native", "name": "get_user_from_user_id"}}]
    options = {CONF_FUNCTION_TOOLS: yaml.safe_dump(tools) if as_yaml else tools}
    if surface == "direct":
        result, client, _usage = await _run(options)
        assert result.status == "Passed", result.as_text()
    else:
        from custom_components.extended_openai_conversation_responses import management_ui
        hass, entry, subentry, client, usage = _objects(options)
        with patch.object(agent_test, "get_exposed_entities", return_value=[{}]), patch.object(agent_test, "async_get_usage", AsyncMock(return_value=usage)):
            result = await management_ui.async_diagnostics_command(SimpleNamespace(hass=hass, entry=entry, subentry=subentry, message={"action": "test_agent"}))
        assert result["status"] == "Passed", result
    client.chat.completions.create.assert_awaited_once()


@pytest.mark.parametrize("value", [None, "", [], "[]"])
def test_diagnostic_parser_retains_runtime_empty_and_default_semantics(value):
    from custom_components.extended_openai_conversation_responses.agent_config import parse_configured_function_tools
    from custom_components.extended_openai_conversation_responses.const import DEFAULT_CONF_FUNCTION_TOOLS
    assert parse_configured_function_tools({CONF_FUNCTION_TOOLS: value}) == ([] if value == "[]" else DEFAULT_CONF_FUNCTION_TOOLS)
    assert parse_configured_function_tools({}) == DEFAULT_CONF_FUNCTION_TOOLS


async def test_guest_storage_failure_is_reported_and_model_probe_still_runs(monkeypatch):
    hass, entry, subentry, client, usage = _objects()
    monkeypatch.setattr(agent_test, "get_loaded_guest_mode", lambda *_: None)
    monkeypatch.setattr(
        agent_test, "async_get_guest_mode", AsyncMock(side_effect=OSError("unreadable"))
    )
    monkeypatch.setattr(agent_test, "async_get_usage", AsyncMock(return_value=usage))
    result = await async_test_agent(hass, entry, subentry)
    checks = {check.name: check for check in result.checks}
    assert checks["Guest Mode"].status == "Failed"
    assert checks["Model access"].status == "Passed"
    client.chat.completions.create.assert_awaited()


async def test_provider_probe_accepts_a_non_strict_compatible_endpoint(monkeypatch):
    _coverage_patch_common(monkeypatch)
    monkeypatch.setattr(agent_test, "is_native_openai_connection", lambda *_a, **_kw: False)
    monkeypatch.setattr(agent_test, "get_api_mode", lambda *_: API_MODE_CHAT_COMPLETIONS)
    create = _CoverageCreate(result=_chat_reply())
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create.create)))
    entry = _coverage_entry(client)
    entry.data["base_url"] = "https://provider.example/v1"

    result = await async_test_agent(
        cast(Any, SimpleNamespace()), cast(Any, entry),
        cast(Any, _coverage_subentry(api_mode=API_MODE_CHAT_COMPLETIONS)),
    )

    assert result.status == "Passed", result.as_text()
    assert "strict" not in create.calls[0]["tools"][0]["function"]


async def test_guest_diagnostic_reports_pending_activation(monkeypatch):
    hass, entry, subentry, _, usage = _objects()
    monkeypatch.setattr(agent_test, "async_get_usage", AsyncMock(return_value=usage))
    activation = "2026-11-29T10:00:00+00:00"
    monkeypatch.setattr(
        agent_test, "get_loaded_guest_mode",
        lambda *_: SimpleNamespace(
            status=lambda: {"state": "scheduled", "active_from": activation},
            is_active=lambda: False,
        ),
    )
    result = await async_test_agent(hass, entry, subentry)
    guest = next(check for check in result.checks if check.name == "Guest Mode")
    assert guest.status == "Passed"
    assert guest.message == f"Scheduled for {activation}"


@pytest.mark.parametrize("successful", [True, False])
async def test_diagnostics_discards_the_probes_of_a_replaced_connection(
    monkeypatch, successful
):
    """Do not show a stale pass or offer to replace a newly installed key."""
    hass, entry, subentry, client, usage = _objects()
    entry.async_start_reauth = MagicMock()
    monkeypatch.setattr(agent_test, "async_get_usage", AsyncMock(return_value=usage))
    monkeypatch.setattr(agent_test, "get_exposed_entities", lambda *_: [object()])

    async def probe(**kwargs):
        entry.data = {"api_key": "replacement"}
        if successful:
            return _chat_reply()
        raise AuthenticationError("old key", response=MagicMock(status_code=401), body=None)

    client.chat.completions.create.side_effect = probe
    result = await async_test_agent(hass, entry, subentry)

    assert result.status == "Failed" and not result.authentication_rejected
    assert "connection changed" in result.as_text()
    entry.async_start_reauth.assert_not_called()
    usage.async_record_request.assert_awaited_once()


async def test_probe_transport_failure_is_safe_and_does_not_request_a_key(monkeypatch):
    hass, entry, subentry, client, usage = _objects()
    entry.async_start_reauth = MagicMock()
    monkeypatch.setattr(agent_test, "async_get_usage", AsyncMock(return_value=usage))
    monkeypatch.setattr(agent_test, "get_exposed_entities", lambda *_: [object()])
    create = client.chat.completions.create
    create.side_effect = [ConnectionError("private URL"), _chat_reply()]

    result = await async_test_agent(hass, entry, subentry)

    assert result.status == "Failed" and not result.authentication_rejected
    assert "cannot_connect" in result.as_text()
    assert "private URL" not in result.as_text()
    entry.async_start_reauth.assert_not_called()
    create.assert_awaited_once()
    assert (await async_test_agent(hass, entry, subentry)).status == "Passed"
    assert create.await_count == 2


async def test_chat_probe_cannot_accept_content_alongside_a_provider_error(monkeypatch):
    hass, entry, subentry, client, usage = _objects()
    entry.async_start_reauth = MagicMock()
    monkeypatch.setattr(agent_test, "async_get_usage", AsyncMock(return_value=usage))
    monkeypatch.setattr(agent_test, "get_exposed_entities", lambda *_: [object()])
    reply = _chat_reply()
    reply.error = {"code": "insufficient_quota", "message": "private provider text"}
    client.chat.completions.create.return_value = reply

    result = await async_test_agent(hass, entry, subentry)

    assert result.status == "Failed" and not result.authentication_rejected
    assert "billing" in result.as_text() and "private provider text" not in result.as_text()
    assert usage.async_record_request.await_args.kwargs["successful"] is False
    entry.async_start_reauth.assert_not_called()


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({CONF_FUNCTION_TOOLS: "["}, "Function Tool configuration is invalid"),
        (
            {"max_function_calls_per_conversation": {}},
            "Function call budget is invalid",
        ),
    ],
)
async def test_selected_skills_report_invalid_prerequisites(
    monkeypatch, settings, expected
):
    load = AsyncMock()
    monkeypatch.setattr(agent_test.SkillManager, "async_get_instance", load)
    result, client, _ = await _run({"skills": ["weather"], **settings})
    checks = _coverage_checks(result)
    assert checks["Skills"].status == "Failed"
    assert checks["Skills"].message == expected
    assert checks["Authentication"].status == "Passed"
    load.assert_not_awaited()
    client.chat.completions.create.assert_not_awaited()


async def test_skill_discovery_failure_does_not_hide_unrelated_diagnostics(monkeypatch):
    monkeypatch.setattr(
        agent_test,
        "skill_loader_status",
        lambda *_a, **_kw: SimpleNamespace(available=True),
    )
    load = AsyncMock(side_effect=OSError("skill directory unavailable"))
    monkeypatch.setattr(agent_test.SkillManager, "async_get_instance", load)
    result, _, _ = await _run({"skills": ["weather"]})
    checks = _coverage_checks(result)
    load.assert_awaited_once()
    assert checks["Skills"].status == "Failed"
    assert checks["Skills"].message == "skill directory unavailable"
    assert checks["Request Rules"].status == "Passed"


async def test_provider_change_while_loading_usage_aborts_probe_before_sending(
    monkeypatch,
):
    hass, entry, subentry, client, usage = _objects()

    async def reconfigured(*_args):
        entry.data = {"api_key": "synthetic-rotated-key"}
        return usage

    monkeypatch.setattr(agent_test, "async_get_usage", reconfigured)
    monkeypatch.setattr(agent_test, "get_exposed_entities", lambda _: [])
    result = await async_test_agent(hass, entry, subentry)
    checks = _coverage_checks(result)
    assert set(checks) == {"Model access"}
    assert checks["Model access"].status == "Failed"
    assert "connection changed" in checks["Model access"].message
    client.chat.completions.create.assert_not_awaited()
    usage.async_record_request.assert_not_awaited()
