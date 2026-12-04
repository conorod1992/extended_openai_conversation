"""Verify Azure Responses moderation on completed auxiliary SDK requests."""

import json

from openai.types.responses import Response
import pytest

from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_RESPONSES,
    SERVICE_QUERY_IMAGE,
)
from custom_components.extended_openai_conversation_responses.helpers import (
    CONF_EXPLICIT_OPENAI_APIM,
)
from homeassistant.components import conversation
from homeassistant.exceptions import HomeAssistantError
from tests_real_ha.chat_sessions import async_get_chat_session
from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry
from tests_real_ha.test_cross_feature_acceptance import _say
from tests_real_ha.test_provider_input_history import _owned_chat_session
from tests_real_ha.test_provider_wire_e2e import (
    _install_wire,
    _response_object,
    _response_text_item,
    _responses_sse_text,
    _speech,
)
from tests_real_ha.test_service_registry_acceptance import _response_service_call

_CASES = [
    pytest.param("saved", "blocked", id="saved-blocked"),
    pytest.param("inherited", "filter-error", id="inherited-filter-error"),
    pytest.param("inherited", "informational", id="inherited-informational"),
    pytest.param("openai", "blocked", id="openai-extension"),
    pytest.param("gateway", "blocked", id="explicit-gateway-extension"),
]
_AZURE_V1 = "https://resource.openai.azure.com/openai/v1/"


async def _agent_with_route(hass, monkeypatch, route):
    base_url = None
    data = {}
    if route == "inherited":
        monkeypatch.setenv("OPENAI_BASE_URL", _AZURE_V1)
    else:
        monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    if route == "saved":
        base_url = _AZURE_V1
        data = {"api_provider": "azure"}
    elif route == "gateway":
        base_url = "https://resource.azure-api.net/custom/v1/"
        data = {"api_provider": "openai", CONF_EXPLICIT_OPENAI_APIM: True}
    entry = _make_entry(
        include_ai_task=False,
        base_url=base_url,
        data=data,
        conversation_options={
            "api_mode": API_MODE_RESPONSES,
            "chat_model": "gpt-4.1",
            "prompt": "System",
            "current_datetime_template": "",
            "context_threshold": 3000,
            "context_truncate_strategy": "summarize",
            "memory_mode": "off",
            "temporary_memory": "off",
        },
    )
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    if route == "inherited":
        assert not entry.data.get("base_url")
    expected_path = {
        "saved": "/openai/v1/responses",
        "inherited": "/openai/v1/responses",
        "gateway": "/custom/v1/responses",
        "openai": "/v1/responses",
    }[route]
    return agent, expected_path


def _is_rejected(route, decision):
    return route in {"saved", "inherited"} and decision != "informational"


def _filtered_response(text, decision):
    response = _response_object("resp-auxiliary", [_response_text_item(text)])
    annotation = {
        "violence": {"filtered": False, "severity": "high"},
        "jailbreak": {"filtered": False, "detected": True},
    }
    if decision == "filter-error":
        annotation["error"] = {"code": 500, "message": "Test evaluation failure"}
    response["content_filters"] = [
        {
            "source_type": "completion",
            "blocked": decision.startswith("blocked"),
            "content_filter_offsets": {
                "start_offset": 0,
                "end_offset": len(text),
                "check_offset": len(text),
            },
            "content_filter_results": annotation,
        }
    ]
    response["usage"] = {
        "input_tokens": 101,
        "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
        "output_tokens": 7,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 108,
    }
    if decision == "blocked-length":
        response["status"] = "incomplete"
        response["incomplete_details"] = {"reason": "max_output_tokens"}
    return response


@pytest.mark.parametrize(("route", "decision"), _CASES)
async def test_query_image_applies_active_azure_responses_filters(
    hass, hass_admin_user, monkeypatch, route, decision
):
    agent, path = await _agent_with_route(hass, monkeypatch, route)
    response = _filtered_response("A blue door.", decision)
    wire = _install_wire(monkeypatch, agent, [(200, response)])
    image = "https://example.test/door.png"

    async def query():
        return await _response_service_call(
            hass,
            SERVICE_QUERY_IMAGE,
            {
                "config_entry": agent.entry.entry_id,
                "api_mode": API_MODE_RESPONSES,
                "model": "gpt-4.1",
                "prompt": "Describe the image",
                "images": [{"url": image}],
            },
            user_id=hass_admin_user.id,
        )

    if _is_rejected(route, decision):
        message = (
            "Provider content filtering failed"
            if decision == "filter-error"
            else "blocked by the provider content filter"
        )
        with pytest.raises(HomeAssistantError, match=message):
            await query()
    else:
        assert await query() == Response.model_validate(response).model_dump()
    [request] = wire.requests
    assert request["path"] == path
    assert request["body"]["input"] == [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "Describe the image"},
                {"type": "input_image", "image_url": image, "detail": "auto"},
            ],
        }
    ]


@pytest.mark.parametrize(
    ("route", "decision"),
    [
        *_CASES,
        pytest.param("saved", "blocked-length", id="saved-blocked-with-token-limit"),
    ],
)
async def test_context_summary_applies_active_azure_responses_filters(
    hass, monkeypatch, route, decision
):
    agent, path = await _agent_with_route(hass, monkeypatch, route)
    with _owned_chat_session(hass, agent) as session:
        cid = session.conversation_id
        with conversation.async_get_chat_log(hass, session) as log:
            log.content.extend(
                [
                    conversation.UserContent(
                        content="Oversized older turn " + "x" * 20000
                    ),
                    conversation.AssistantContent(
                        agent_id=agent.entity_id, content="Old reply"
                    ),
                    conversation.UserContent(content="Recent device question"),
                    conversation.AssistantContent(
                        agent_id=agent.entity_id, content="Recent device answer"
                    ),
                ]
            )
    synopsis = "Generated historical synopsis"
    summary = _filtered_response(synopsis, decision)
    foreground_events = [
        json.loads(line.removeprefix(b"data: "))
        for line in _responses_sse_text("Current reply").splitlines()
        if line.startswith(b"data: ")
    ]
    foreground_events[-1]["response"]["usage"] = {
        "input_tokens": 11,
        "output_tokens": 3,
        "total_tokens": 14,
    }
    foreground_reply = "".join(
        f"data: {json.dumps(event)}\n\n" for event in foreground_events
    ).encode()
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            (200, summary),
            foreground_reply,
            # Keep the foreground request available if a regressed summary retries.
            *([foreground_reply] if decision == "blocked-length" else []),
        ],
    )
    result = await _say(hass, agent, "Current question", cid)
    assert _speech(result) == "Current reply"
    auxiliary, foreground = wire.requests
    assert auxiliary["path"] == foreground["path"] == path
    assert auxiliary["body"].get("stream", False) is False
    assert "Oversized older turn" in json.dumps(auxiliary["body"]["input"])
    messages = json.dumps(foreground["body"]["input"])
    assert "Oversized older turn" not in messages
    assert "Recent device question" in messages and "Recent device answer" in messages
    rejected = _is_rejected(route, decision)
    assert (synopsis in messages) is not rejected
    with (
        async_get_chat_session(hass, cid) as retained_session,
        conversation.async_get_chat_log(hass, retained_session) as log,
    ):
        assert any(item.content == "Recent device answer" for item in log.content)
        assert (
            any(synopsis in (item.content or "") for item in log.content)
            is not rejected
        )
    records = agent._usage.requests
    run = agent._usage.runs[-1]
    assert [record.request_stage for record in records] == [
        "context_summary",
        "initial",
    ]
    assert [record.successful for record in records] == [not rejected, True]
    assert {record.run_id for record in records} == {run.run_id}
    assert (run.input_tokens, run.output_tokens, run.total_tokens) == (112, 10, 122)
