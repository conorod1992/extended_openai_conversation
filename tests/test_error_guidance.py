"""Regression contracts for the distinct Assist, HA log and debug audiences."""

import errno
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from custom_components.extended_openai_conversation_responses import (
    operational_errors as operations,
    provider_errors as provider,
    provider_loop,
    runtime_failure_hardening as runtime,
)
from custom_components.extended_openai_conversation_responses.exceptions import (
    FunctionNotFound,
    FunctionValidationInfrastructureError,
    ParseArgumentsFailed,
)
from custom_components.extended_openai_conversation_responses.public_errors import (
    RepeatProblem,
    RepeatRefusal,
    SanitizedBackendError,
    SanitizedTemplateError,
)
from homeassistant.exceptions import HomeAssistantError

LOGGER = logging.getLogger(
    "custom_components.extended_openai_conversation_responses.test"
)
PRIVATE = "PRIVATE_PAYLOAD"


@pytest.mark.parametrize(
    ("status", "code", "guidance"),
    [
        (400, "context_length_exceeded", "context limit"),
        (400, "invalid_json_schema", "output schema"),
        (400, "unsupported_parameter", "Response creativity"),
        (401, "invalid_api_key", "reauthenticate"),
        (403, "", "permissions"),
        (404, "model_not_found", "Azure deployment"),
        (404, "", "API path"),
        (405, "", "proxy methods"),
        (408, "", "proxy timeouts"),
        (413, "", "attachments"),
        (422, "", "Function Tool definitions"),
        (429, "insufficient_quota", "billing"),
        (429, "rate_limit_exceeded", "rate limits"),
        (503, "", "provider status"),
        (504, "", "gateway timed out"),
    ],
)
def test_provider_channels(caplog, status, code, guidance):
    error = provider.ProviderStreamError(PRIVATE, status_code=status, code=code)
    if code == "unsupported_parameter":
        error.param = "temperature"
    provider.annotate_provider_request(
        error, "model-x", "responses", "initial", PRIVATE
    )
    caplog.set_level(logging.DEBUG, logger=LOGGER.name)
    provider.log_provider_failure(LOGGER, "Assistant request failed", error)
    spoken = provider.provider_assist_message(error)
    assert PRIVATE not in spoken + caplog.text
    warning, debug = [r for r in caplog.records if r.name == LOGGER.name]
    assert guidance in warning.getMessage()
    assert debug.levelno == logging.DEBUG
    assert "model-x" in debug.getMessage() and "operation" in debug.getMessage()
    for marker in ("HTTP", "model-x", "status_code", "provider_error", "{", "entry="):
        assert marker not in spoken + warning.getMessage()
    assert "rate limits" not in spoken and "reauthenticate" not in spoken


@pytest.mark.parametrize("satellite", [False, True])
async def test_reply_budget_has_distinct_recovery_and_elapsed_time(
    monkeypatch, caplog, satellite
):
    monkeypatch.setattr(provider_loop, "get_request_satellite", lambda: satellite)
    monkeypatch.setattr(provider_loop, "reply_timeout", lambda *_: 0)
    deadline = provider_loop.ProviderDeadline({}, "conversation")
    with pytest.raises(provider.ProviderDeadlineExceeded) as caught:
        deadline.remaining()
    caplog.set_level(logging.DEBUG, logger=LOGGER.name)
    provider.log_provider_failure(LOGGER, "Assistant request failed", caught.value)
    assert (
        "Satellite reply limit" if satellite else "Model reply limit"
    ) in caplog.text
    assert "Base URL" not in caplog.text
    assert "elapsed_ms" in caplog.text and "reply_deadline" in caplog.text
    assert (
        provider.provider_assist_message(caught.value) == "The model reply timed out."
    )


@pytest.mark.parametrize("status", [408, 429, 503])
def test_burst_is_scoped_bounded_and_recovers(monkeypatch, caplog, status):
    clock = Mock(return_value=100)
    monkeypatch.setattr(provider, "monotonic", clock)
    caplog.set_level(logging.INFO, logger=LOGGER.name)
    first, second = SimpleNamespace(), SimpleNamespace()
    error = provider.ProviderStreamError(PRIVATE, status_code=status)

    def report(owner):
        provider.log_provider_failure(
            LOGGER, "Assistant request failed", error, owner=owner
        )

    for _ in range(6):
        report(first)
    assert len(caplog.records) == 1
    report(second)
    assert len(caplog.records) == 2
    clock.return_value += 300
    report(first)
    assert "Repeated 5" in caplog.messages[-1]
    report(first)
    provider.provider_request_recovered(first, LOGGER)
    assert "received a provider reply" in caplog.messages[-1]
    report(first)
    assert caplog.records[-1].levelno == logging.WARNING
    assert "last received a provider reply" in caplog.messages[-1]
    assert PRIVATE not in caplog.text


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            HomeAssistantError("Provider repeated a completed tool call id"),
            "avoid running it twice",
        ),
        (
            HomeAssistantError(f"Provider returned duplicate tool call id `{PRIVATE}`"),
            "safely match",
        ),
        (
            HomeAssistantError("Provider returned an invalid tool call id"),
            "safely match",
        ),
        (
            HomeAssistantError(
                "Provider tool loop exceeded the safety limit of 8 requests with 2 unresolved tool result(s)"
            ),
            "safety limit",
        ),
        (runtime.FunctionCallLimitReached(PRIVATE), "action limit"),
        (HomeAssistantError(f"Tool `{PRIVATE}` was not advertised"), "isn't available"),
        (
            HomeAssistantError(f"Tool `{PRIVATE}` was not advertised for finalization"),
            "isn't available",
        ),
        (
            HomeAssistantError("Agent configuration changed during this request"),
            "settings changed",
        ),
        (
            HomeAssistantError("History access changed during this request"),
            "Access changed",
        ),
        (
            HomeAssistantError("Scheduled Action could not be saved"),
            "Check the schedule",
        ),
        (
            HomeAssistantError("OpenAI could not complete the camera inspection"),
            "checking the camera",
        ),
        (runtime.EffectOutcomeUnknown(PRIVATE), "may have taken effect"),
        (
            runtime.EffectOutcomeUnknown(PRIVATE, lookup_failed=True),
            "Check for earlier changes",
        ),
        (runtime.EffectResultUnavailable(PRIVATE), "acknowledged the request"),
        (runtime.FunctionResponseParseError(PRIVATE), "read the result"),
        (HomeAssistantError(runtime.NO_BROADCAST_TARGETS), "available speaker"),
        (
            HomeAssistantError(
                "Home Assistant tool arguments do not match the requested schema"
            ),
            "use those details",
        ),
        (
            HomeAssistantError(
                f"{PRIVATE} does not support function/tool calling through the test API"
            ),
            "can't use actions",
        ),
        (RepeatRefusal(RepeatProblem.CHANGED), "wait one minute"),
        (runtime.AgentConfigError(PRIVATE, PRIVATE), "assistant settings"),
        (runtime.BasicProviderSettingError(PRIVATE), "model settings"),
        (FunctionValidationInfrastructureError(PRIVATE), "finish checking"),
        (FunctionNotFound(PRIVATE), "isn't available"),
        (ParseArgumentsFailed(PRIVATE), "understand the details"),
        (HomeAssistantError("query must not be blank"), "search for"),
        (HomeAssistantError("Missing required function input: query"), "search for"),
        (HomeAssistantError("Missing required function input: list"), "actions"),
        (
            HomeAssistantError("Function input `limit` must be at most 100"),
            "100 results",
        ),
        (
            HomeAssistantError("Function input `limit` must be integer or null"),
            "whole number",
        ),
        (
            HomeAssistantError("Function input `offset` must be at least 0"),
            "zero or higher",
        ),
        (HomeAssistantError("Unknown function input: " + PRIVATE), "those details"),
        (
            HomeAssistantError("Use an exact scheduled action ID for cancellation"),
            "cancel",
        ),
        (HomeAssistantError("OpenAI response incomplete: content_filter"), "blocked"),
        (
            HomeAssistantError(
                "OpenAI response was blocked by the provider content filter"
            ),
            "blocked",
        ),
        (
            HomeAssistantError(
                "Provider content filtering failed; response cannot be trusted"
            ),
            "withheld",
        ),
        (HomeAssistantError("OpenAI response incomplete: " + PRIVATE), "stopped"),
        (
            HomeAssistantError(
                "Function Tool configuration changed during the provider request; the pending tool call was stopped"
            ),
            "settings changed",
        ),
        (runtime.TimingClarificationRequired(), "when"),
        (SanitizedBackendError(), "Check the result"),
        (SanitizedTemplateError(), "administrator"),
        (provider.IncompleteProviderStream(PRIVATE, empty=False), "interrupted"),
        (provider.IncompleteProviderStream(PRIVATE, empty=True), "didn't receive"),
    ],
)
def test_known_tool_and_stream_errors_preserve_receipt(error, expected, caplog):
    entity = SimpleNamespace(_fire_conversation_finished=Mock())
    result = runtime._conversation_error_result(
        entity,
        SimpleNamespace(language="en", conversation_id="c"),
        SimpleNamespace(),
        error,
        clarification_continues=True,
        action_receipt="Home Assistant accepted the command.",
    )
    speech = result.response.speech["plain"]["speech"]
    assert not result.continue_conversation
    assert speech.startswith("Home Assistant accepted the command.")
    assert expected in speech
    assert PRIVATE not in speech + caplog.text
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert all(
        term not in speech + warnings[0]
        for term in ("arguments", "query must", "error_type=", "terminal event")
    )


def test_storage_debug_does_not_read_source_or_format_exception(caplog, monkeypatch):
    caplog.set_level(logging.DEBUG, logger=LOGGER.name)
    monkeypatch.setattr(
        operations.traceback, "extract_tb", Mock(side_effect=AssertionError)
    )
    try:
        raise OSError(errno.EIO, PRIVATE, "/path/" + PRIVATE)
    except OSError as error:
        operations.log_recovery(
            LOGGER, "Usage save failed", error, advice="Check storage."
        )
    assert "storage device" in caplog.messages[0]
    assert "test_error_guidance.py" in caplog.messages[-1]
    assert PRIVATE not in caplog.text


def test_transport_speech_and_rejected_setting_are_safe():
    connection = provider.ProviderTransportError(PRIVATE)
    connection.__cause__ = httpx.ReadTimeout(PRIVATE)
    assert "timed out" in provider.provider_assist_message(connection)
    connection.__cause__ = httpx.ReadError(PRIVATE)
    assert "connection closed" in provider.provider_assist_message(connection)
    error = provider.ProviderStreamError(PRIVATE, status_code=422)
    error.param = "temperature"
    assert "Response creativity" in provider.provider_log_remediation(error)
    error.param = PRIVATE
    assert PRIVATE not in provider.provider_log_remediation(error)


def test_malformed_records_are_summarized_per_store(caplog):
    from custom_components.extended_openai_conversation_responses import (
        knowledge,
        memory,
    )

    records = [{"invalid": PRIVATE} for _ in range(20)]
    with caplog.at_level(logging.WARNING):
        assert not knowledge._load_index(records)[0]
        assert not memory._prepare_stored_memories({"memories": records})[0]
    assert len(caplog.messages) == 2
    assert all("20 malformed" in message for message in caplog.messages)
    assert PRIVATE not in caplog.text


def test_recovery_without_debug_keeps_only_operator_message(caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER.name)
    operations.log_recovery(
        LOGGER, "Usage save failed", ValueError(PRIVATE), advice="Check storage."
    )
    assert caplog.messages == ["Usage save failed. Check storage."]


def test_deadline_grouping_preserves_the_affected_setting(caplog):
    owner = SimpleNamespace()
    caplog.set_level(logging.WARNING, logger=LOGGER.name)
    for satellite in (False, False, True, True):
        error = provider.ProviderDeadlineExceeded(PRIVATE, satellite=satellite)
        provider.log_provider_failure(LOGGER, "Request failed", error, owner=owner)
    assert len(caplog.messages) == 2
    assert "Model reply limit" in caplog.messages[0]
    assert "Satellite reply limit" in caplog.messages[1]


@pytest.mark.parametrize("kind", ["incomplete", "provider_error"])
def test_filter_code_is_not_spoken(kind):
    error = provider.ProviderStreamError(
        PRIVATE, code="content_filter", error_type=kind
    )
    assert provider.provider_assist_message(error) == provider.FILTERED_REPLY


@pytest.mark.parametrize("continue_mode", [True, False, None])
def test_clarification_history_respects_action_safety_and_listening(continue_mode):
    entity = SimpleNamespace(
        entity_id="conversation.test", _fire_conversation_finished=Mock()
    )
    chat_log = SimpleNamespace(conversation_id="generated", content=[])
    result = runtime._conversation_error_result(
        entity,
        SimpleNamespace(language="en", conversation_id=None),
        chat_log,
        HomeAssistantError("Missing required function input: list"),
        clarification_continues=continue_mode,
    )
    assert result.continue_conversation is (continue_mode is True)
    if continue_mode is None:
        assert result.conversation_id is None
        assert not chat_log.content
    else:
        assert result.conversation_id == "generated"
        assert [item.content for item in chat_log.content] == [
            "Which actions should I perform?"
        ]


def test_native_refusal_guidance_distinguishes_uncertain_actions():
    refusal = SanitizedBackendError()
    refusal.native_action_refused = True
    assert "availability and access" in runtime._resident_guidance(refusal)[0]
    assert "Check the result" in runtime._resident_guidance(SanitizedBackendError())[0]


def test_unrecognized_failure_keeps_diagnostics_out_of_speech_and_logs(caplog):
    error = HomeAssistantError(f"SDK schema from /config/{PRIVATE}")
    entity = SimpleNamespace(_fire_conversation_finished=Mock())
    result = runtime._conversation_error_result(
        entity,
        SimpleNamespace(language="en", conversation_id="c"),
        SimpleNamespace(),
        error,
        clarification_continues=True,
    )
    assert result.response.error_code
    assert not result.continue_conversation
    speech = result.response.speech["plain"]["speech"]
    assert (
        speech
        == "I couldn't complete that request. Check the Home Assistant logs for details."
    )
    assert "Conversation failed" in caplog.text
    assert PRIVATE not in speech + caplog.text


def test_unavailable_result_without_receipt_still_warns_against_repeating():
    result = runtime._conversation_error_result(
        SimpleNamespace(_fire_conversation_finished=Mock()),
        SimpleNamespace(language="en", conversation_id="c"),
        SimpleNamespace(),
        runtime.EffectResultUnavailable(PRIVATE),
    )
    speech = result.response.speech["plain"]["speech"]
    assert "acknowledged the request" in speech and PRIVATE not in speech
    assert speech.count("Check the result before repeating") == 1


def test_fixed_action_reasons_are_exact_and_private(caplog):
    caplog.set_level(logging.DEBUG)
    message = "Targetless lookups must run alone and immediately"
    assert (
        "separately and immediately"
        in runtime._resident_guidance(HomeAssistantError(message))[0]
    )
    for _ in range(2):
        operations.log_handled_failure(LOGGER, "Lookup", HomeAssistantError(message))
    assert caplog.text.count("cannot be scheduled or batched") == 2
    caplog.clear()
    for error in (
        HomeAssistantError(message + PRIVATE),
        HomeAssistantError(message, PRIVATE),
        HomeAssistantError(object()),
    ):
        operations.log_handled_failure(LOGGER, "Lookup", error)
    assert "cannot be scheduled" not in caplog.text
    assert PRIVATE not in caplog.text
    error = HomeAssistantError("Unable to read attachment")
    assert "file availability" in runtime._resident_guidance(error)[1]


def test_local_handoff_does_not_ask_for_an_answer(monkeypatch):
    monkeypatch.setattr(
        runtime, "current_rule_handoff", lambda _: SimpleNamespace(power_key="light")
    )
    result = runtime._conversation_error_result(
        SimpleNamespace(_fire_conversation_finished=Mock()),
        SimpleNamespace(language="en", conversation_id="c"),
        SimpleNamespace(),
        HomeAssistantError("Missing required function input: action_id"),
        clarification_continues=True,
    )
    speech = result.response.speech["plain"]["speech"]
    assert speech.startswith("Home Assistant accepted the command in the local rule.")
    assert "before repeating" in speech and "cancel" in speech
    assert "?" not in speech and not result.continue_conversation


@pytest.mark.parametrize(
    ("model", "api", "extra", "reason"),
    [
        ("gpt-5.1", "responses", {"reasoning_effort": PRIVATE}, "reasoning effort"),
        (
            "gpt-5.1",
            "chat_completions",
            {"reasoning_effort": "xhigh"},
            "reasoning effort",
        ),
        ("o1-mini", "auto", {}, "tool support"),
        ("gpt-5.1", "responses", {"service_tier": PRIVATE}, "processing tier"),
    ],
)
def test_wrapped_capability_guidance(model, api, extra, reason, caplog):
    from custom_components.extended_openai_conversation_responses.request import (
        build_provider_request_snapshot,
    )

    with pytest.raises(HomeAssistantError) as caught:
        build_provider_request_snapshot(
            {"chat_model": model, "api_mode": api, **extra}, {}, tools_required=True
        )
    # Configuration generator proofs also rely on the original exception class.
    assert type(caught.value.__cause__) is runtime.ModelCapabilityError
    caplog.set_level(logging.DEBUG)
    result = runtime._conversation_error_result(
        SimpleNamespace(_fire_conversation_finished=Mock()),
        SimpleNamespace(language="en", conversation_id="c"),
        SimpleNamespace(),
        caught.value,
        clarification_continues=True,
    )
    speech = result.response.speech["plain"]["speech"]
    assert (
        "can't use actions" if reason == "tool support" else "model settings"
    ) in speech
    assert reason in caplog.text
    assert PRIVATE not in speech + caplog.text
    assert model not in speech
    assert not result.continue_conversation


def test_unclassified_model_error_does_not_expose_details():
    from custom_components.extended_openai_conversation_responses.model_capabilities import (
        ModelCapabilityError,
    )

    error = HomeAssistantError(PRIVATE)
    error.__cause__ = ModelCapabilityError(PRIVATE)
    speech, advice = runtime._resident_guidance(error)
    assert "model settings" in speech
    assert PRIVATE not in speech + advice


@pytest.mark.parametrize(
    ("model", "api", "effort", "tools", "web_problem"),
    [
        ("gpt-5.1", "chat_completions", None, False, True),
        ("o1-mini", "responses", None, False, True),
        ("gpt-5-mini", "responses", "minimal", False, True),
        ("gpt-5-mini", "auto", "minimal", True, True),
        ("o1-mini", "auto", None, True, False),
    ],
)
def test_web_search_log_targets_the_blocking_setting(
    model, api, effort, tools, web_problem, caplog
):
    from custom_components.extended_openai_conversation_responses.request import (
        build_provider_request_snapshot,
    )

    with pytest.raises(HomeAssistantError) as caught:
        build_provider_request_snapshot(
            dict(
                chat_model=model, api_mode=api, reasoning_effort=effort, web_search=True
            ),
            {"api_provider": "openai"},
            tools_required=tools,
        )
    result = runtime._conversation_error_result(
        SimpleNamespace(_fire_conversation_finished=Mock()),
        SimpleNamespace(language="en", conversation_id="c"),
        SimpleNamespace(),
        caught.value,
        clarification_continues=True,
    )
    speech = result.response.speech["plain"]["speech"]
    assert ("Disable Web Search" in caplog.text) == web_problem
    assert ("tool support" in caplog.text) != web_problem
    assert "response length" not in caplog.text
    assert model not in speech + caplog.text
    assert "API" not in speech


@pytest.mark.parametrize(
    ("api", "entry", "model"),
    [
        ("chat_completions", {}, "gpt-5.1"),
        ("responses", {"base_url": "https://example.invalid"}, "gpt-5.1"),
        ("responses", {"api_provider": "openai"}, "unlisted-model"),
    ],
)
def test_web_search_guard_advice(api, entry, model):
    from custom_components.extended_openai_conversation_responses.request import (
        build_web_search_tool,
    )

    with pytest.raises(HomeAssistantError) as caught:
        build_web_search_tool({"web_search": True, "chat_model": model}, api, entry)
    assert "Disable Web Search" in runtime._resident_guidance(caught.value)[1]
    assert runtime._resident_guidance(HomeAssistantError("Disable Web Search")) is None
