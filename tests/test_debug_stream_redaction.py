"""Check split credentials remain confined to their provider stream lanes."""

import pytest

from custom_components.extended_openai_conversation_responses.debug_stream_redaction import (
    StreamCredentialRedactor,
)


@pytest.mark.parametrize("surface", ["legacy_function", "tool", "refusal", "responses"])
def test_split_credentials_rewrite_only_the_matching_lane(surface):
    redactor = StreamCredentialRedactor(("private-token",))

    def event(text, index):
        slot = {"arguments": text}
        match surface:
            case "legacy_function":
                delta = {"function_call": slot}
            case "tool":
                delta = {"tool_calls": [None, {"index": 1, "function": slot}]}
            case "refusal":
                slot = {"refusal": text}
                delta = slot
            case "responses":
                slot = {"type": None, "delta": text, "output_index": index}
                return slot, slot, "delta"
        return (
            {"choices": [None, {"index": index, "delta": delta}]},
            slot,
            next(iter(slot)),
        )

    start, earlier, name = event("préface private-", 0)
    other, unrelated, _ = event("token", 1)
    end, later, _ = event("token", 0)
    assert redactor.redact(start) == (False, 0, 0)
    assert redactor.redact(other) == (False, 0, 0)
    masked, chars, size = redactor.redact(end)
    assert masked and size == chars + 1
    assert "private-" not in earlier[name]
    assert later[name] == "*"
    assert unrelated[name] == "token"


@pytest.mark.parametrize(
    ("choice_index", "tool_index"),
    [(0, None), (0, True), (0, -1), (0, "0"), (0, 2**31), (None, 0), (False, 0)],
)
def test_unattributable_chat_fragments_are_masked_without_lane_state(
    choice_index, tool_index
):
    redactor = StreamCredentialRedactor(("private-token",))
    function = {"name": "préface private-", "arguments": "token"}
    event = {
        "choices": [
            {
                "index": choice_index,
                "delta": {
                    "tool_calls": [
                        None,
                        {"index": tool_index, "id": "call", "function": function},
                    ]
                },
            }
        ]
    }

    masked, chars, size = redactor.redact(event)

    assert masked and size == chars + 1
    assert function == {"name": "*", "arguments": "*"}
    assert redactor._lanes == {}


def test_fragment_masks_when_active_stream_lane_budget_is_full(monkeypatch):
    from custom_components.extended_openai_conversation_responses import (
        debug_stream_redaction,
    )

    monkeypatch.setattr(debug_stream_redaction, "_MAX_LANES", 1)
    redactor = StreamCredentialRedactor(("private-token",))
    first = {"output_index": 0, "delta": "private-"}
    overflow = {"output_index": 1, "delta": "private-"}
    assert redactor.redact(first) == (False, 0, 0)
    assert redactor.redact(overflow)[0]
    assert overflow["delta"] == "*"
    assert redactor.redact({"output_index": 0, "delta": "token"})[0]
    assert first["delta"] == "*"


def test_fragment_budget_evicts_old_spans_and_masks_pending_chain(monkeypatch):
    from custom_components.extended_openai_conversation_responses import (
        debug_stream_redaction,
    )

    monkeypatch.setattr(debug_stream_redaction, "_MAX_SPANS", 3)
    redactor = StreamCredentialRedactor(("private-token",))
    expired = {"delta": "p"}
    assert redactor.redact(expired) == (False, 0, 0)
    fragments = [{"delta": part} for part in ("ignored words p", "ri", "va")]
    assert redactor.redact(fragments[0]) == (False, 0, 0)
    assert redactor.redact(fragments[1]) == (False, 0, 0)
    assert redactor.redact(fragments[2])[0]
    assert expired["delta"] == "p"
    assert [fragment["delta"] for fragment in fragments] == ["*"] * 3


def test_pre_redacted_unindexed_fragment_cannot_reset_an_indexed_tool_lane():
    """Keep the original split-secret mask active across an unattributed marker."""
    from custom_components.extended_openai_conversation_responses.secret_redaction import (
        DEBUG_REDACTED_CREDENTIAL,
    )

    redactor = StreamCredentialRedactor(("private-token",))

    def event(value, *, indexed=True):
        tool = {"function": {"arguments": value}}
        if indexed:
            tool["index"] = 0
        return {"choices": [{"index": 0, "delta": {"tool_calls": [tool]}}]}, tool[
            "function"
        ]

    first, earlier = event("private-")
    marker, unknown = event(DEBUG_REDACTED_CREDENTIAL, indexed=False)
    last, later = event("token")
    assert redactor.redact(first) == (False, 0, 0)
    assert redactor.redact(marker) == (False, 0, 0)
    assert redactor.redact(last)[0]
    assert unknown["arguments"] == DEBUG_REDACTED_CREDENTIAL
    assert earlier["arguments"] == later["arguments"] == "*"
