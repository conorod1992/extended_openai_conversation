"""Cross-check the receipt views with the scheduler, speech and recovery paths."""

from __future__ import annotations

import asyncio
from dataclasses import FrozenInstanceError, replace
from itertools import product
from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses.delayed_tools import (
    _execution_outcome,
)
from custom_components.extended_openai_conversation_responses.effect_summary import (
    native_action_summary,
    spoken_effects,
    summarize_effects,
)
from custom_components.extended_openai_conversation_responses.execution_outcomes import (
    EffectReceipt,
    ExecutionAttempt,
)
from custom_components.extended_openai_conversation_responses.tool_exchange import (
    _native_dispatch_outcome,
)

PRIVATE = "private-call-identity"


def _receipt(index, outcome, **options):
    return EffectReceipt(
        PRIVATE, index, (index,), "ha_service", PRIVATE, outcome, **options
    )


def test_absent_rejected_completed_and_unknown_are_distinct():
    for length in range(5):
        for states in product(["rejected", "completed", "uncertain"], repeat=length):
            receipts = [_receipt(index, state) for index, state in enumerate(states)]
            summary = summarize_effects(iter(receipts))
            assert summary.completed == states.count("completed")
            assert summary.uncertain == states.count("uncertain")
            assert summary.rejected == states.count("rejected")
            assert PRIVATE not in repr(summary)
            attempt = ExecutionAttempt(None, None, {}, receipts=receipts)
            assert summary.outcome == (attempt.outcome if states else None)
            expected = (
                "indeterminate"
                if "uncertain" in states
                else (
                    "partial"
                    if "rejected" in states and "completed" in states
                    else "rejected"
                    if "rejected" in states
                    else "successful"
                )
            )
            assert _execution_outcome(attempt, None, None) == expected
            assert (
                _execution_outcome(attempt, None, asyncio.CancelledError())
                == "indeterminate"
            )
            attempt.producer_failed = True
            assert _execution_outcome(attempt, None, None) == (
                "indeterminate"
                if "uncertain" in states
                else "partial"
                if "completed" in states
                else "rejected"
            )


def test_description_is_an_immutable_snapshot_without_replay_authority():
    item = _receipt(0, "uncertain")
    before = summarize_effects([item])
    item.outcome = "completed"
    assert before.outcome == "uncertain"
    assert summarize_effects([item]).outcome == "completed"
    with pytest.raises(FrozenInstanceError):
        before.uncertain = 0


def test_speech_counts_identities_and_never_promises_a_custom_effect():
    command = _receipt(0, "completed")
    effects = [
        command,
        replace(command),
        _receipt(1, "rejected"),
        _receipt(2, "completed", lookup=True),
        _receipt(3, "uncertain"),
        replace(_receipt(4, "completed"), kind="script"),
    ]
    assert (
        spoken_effects(effects, uncertainty_reported=True)
        == "Home Assistant accepted one command."
    )
    assert spoken_effects(effects, uncertainty_reported=False) == (
        "Home Assistant accepted one command. I couldn't confirm whether another command ran. "
        "Another action may have run. Check the result before repeating the request."
    )
    assert (
        spoken_effects([effects[3]], uncertainty_reported=False)
        == "Home Assistant completed a lookup."
    )
    assert spoken_effects([], uncertainty_reported=False) == ""


@pytest.mark.parametrize(
    ("states", "expected"),
    [
        (["rejected", "rejected"], None),
        (["completed", "completed"], "completed"),
        (["completed", "rejected"], "partial"),
        (["completed", "uncertain"], "uncertain"),
    ],
)
def test_native_summary_uses_one_based_plan_positions(states, expected):
    receipts = [_receipt(i, state) for i, state in enumerate(states)]
    receipts.append(replace(_receipt(2, "uncertain"), kind="script"))
    plan = SimpleNamespace(actions=("one", "two"))
    call = object()
    entity = SimpleNamespace(_execution_effect_receipts={id(call): receipts})
    summary = native_action_summary(receipts, plan)
    assert summary == _native_dispatch_outcome(entity, call, plan)
    if expected is None:
        assert summary is None
    else:
        assert summary == {
            "effect_outcome": expected,
            "completed_actions": [
                i for i, item in enumerate(states, 1) if item == "completed"
            ],
            "uncertain_actions": [
                i for i, item in enumerate(states, 1) if item == "uncertain"
            ],
        }
