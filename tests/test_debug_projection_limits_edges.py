"""Verify bounded debug projection discards incomplete or unreadable capture data."""

from unittest.mock import PropertyMock

from custom_components.extended_openai_conversation_responses import (
    debug,
    debug_management_projection as projection,
    debug_stream_redaction as stream,
)
from custom_components.extended_openai_conversation_responses.secret_redaction import (
    DEBUG_REDACTED_CREDENTIAL,
)
from tests.test_debug_recorder_contracts import _begin


def test_subminimum_text_budget_returns_no_fragment():
    budget = projection._ProjectionBudget(1)
    assert projection._project_text("private", budget, "…") is None
    assert budget.truncated and budget.remaining == 0


def test_unreadable_provider_capture_does_not_prevent_later_page_items():
    trace = _begin(debug.DebugManager())
    good = trace.start_provider_request("responses", (), {"model": "visible"})

    class BrokenCapture:
        api_surface = PropertyMock(side_effect=OSError("internal failure"))

    first, second = projection._provider_page(
        [BrokenCapture(), good], projection._ProjectionBudget(4096)
    )
    assert first["diagnostics_error"] == "provider_capture_unreadable"
    assert "internal failure" not in repr(first)
    assert "visible" in repr(second)


def test_stream_without_credentials_or_without_mapping_leaves_event_alone():
    event = {"type": "response.output_text.delta", "delta": "visible"}
    assert stream.StreamCredentialRedactor(()).redact(event) == (False, 0, 0)
    assert stream.StreamCredentialRedactor(("fixture",)).redact(["wire"]) == (
        False,
        0,
        0,
    )
    assert event["delta"] == "visible"


def test_already_redacted_event_retires_pending_credential_fragment():
    redact = stream.StreamCredentialRedactor(("fixture-code",))
    kind = "response.output_text.delta"
    first = {"type": kind, "delta": "fixture-"}
    redact.redact(first)
    assert redact.redact({"type": kind, "delta": DEBUG_REDACTED_CREDENTIAL}) == (
        False,
        0,
        0,
    )
    tail = {"type": kind, "delta": "code"}
    assert redact.redact(tail) == (False, 0, 0)
    assert first["delta"] == "fixture-" and tail["delta"] == "code"
