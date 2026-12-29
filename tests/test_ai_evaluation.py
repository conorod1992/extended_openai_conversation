"""Evaluation is an isolated, typed provider exchange."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from openai import OpenAIError
import pytest

from custom_components.extended_openai_conversation_responses import (
    ai_evaluation as evaluate,
)
from custom_components.extended_openai_conversation_responses.ai_task import (
    ExtendedOpenAITaskEntity,
)
from homeassistant.components import ai_task
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.exceptions import HomeAssistantError


def entity_for(hass, *, model="gpt-6-luna", data=None):
    client = NS(decisions=NS(create=AsyncMock()), base_url="https://api.openai.com/v1")
    entry = NS(
        data=data or {},
        entry_id="test",
        runtime_data=client,
        state=ConfigEntryState.LOADED,
        disabled_by=None,
    )
    sub = NS(subentry_id="task", title="Task", data={"chat_model": model})
    entry.subentries = {sub.subentry_id: sub}
    entity = ExtendedOpenAITaskEntity(entry, sub)
    entity.hass = hass
    return entity


def task():
    return NS(
        questions={"q": {"type": "noul", "instructions": "Is it sunny?"}},
        state="yes",
        attachments=None,
    )


def test_features_require_native_decisions_and_luna(hass):
    for entity in (
        entity_for(hass, model="gpt-5-mini"),
        entity_for(hass, data={"base_url": "https://other.invalid/v1"}),
    ):
        assert (
            entity.supported_features
            == ai_task.AITaskEntityFeature.GENERATE_DATA
            | ai_task.AITaskEntityFeature.SUPPORT_ATTACHMENTS
        )
    entity = entity_for(hass)
    flag = getattr(ai_task.AITaskEntityFeature, "EVALUATE", 0)
    assert bool(entity.supported_features & flag) == bool(flag)
    entity.entry.runtime_data = object()
    assert not evaluate.supports_evaluation(entity.entry, entity.subentry)


@pytest.mark.parametrize(
    "answer",
    [
        [],
        [NS(name="q", type="refusal")],
        [NS(name="unknown")],
        [NS(name="q", type="choice")],
        [NS(name="q", type="predicate")],
    ],
)
def test_bad_predicate(answer):
    with pytest.raises(HomeAssistantError):
        evaluate._result(task().questions, NS(answers=answer))


@pytest.mark.parametrize(
    "value", [False, -1, 1.01, float("nan"), float("inf"), "0.5", None]
)
def test_bad_probability(value):
    with pytest.raises(HomeAssistantError):
        evaluate._probability(value)


@pytest.mark.parametrize(
    "kind, values, selected",
    [
        ("choice", [("a", 0.5), ("a", 0.5)], "a"),
        ("choice", [("a", 0.5), ("b", 0.2)], "a"),
        ("choice", [("a", 0.5), ("b", 0.5)], "c"),
        ("choice", [("a", 1)], "a"),
        ("choice", [("a", 0.5), (True, 0.5)], "a"),
        ("score", [(0, 0.5), (2, 0.5)], 1),
        ("score", [(0, 0.5), (1, 0.5)], 0.9),
        ("score", [(0, 0.5), (1, 0.5)], True),
    ],
)
def test_invalid_distribution(kind, values, selected):
    question = {
        "type": kind,
        "criteria": {"a": "first", "b": "second"} if kind == "choice" else ["a", "b"],
    }
    answer = NS(
        type=kind,
        probabilities=[NS(value=k, probability=p) for k, p in values],
        choice=selected,
        score=selected,
    )
    with pytest.raises(HomeAssistantError):
        evaluate._answer(question, answer)


def test_unknown_question():
    with pytest.raises(HomeAssistantError):
        evaluate._questions({"q": {"type": "other", "instructions": "Evaluate"}})


def test_evaluation_input_is_bounded_and_private(tmp_path, monkeypatch):
    item = task()
    assert evaluate._input(item) == "yes"
    item.state = float("nan")
    with pytest.raises(HomeAssistantError):
        evaluate._input(item)
    item.state = None
    with pytest.raises(HomeAssistantError):
        evaluate._input(item)
    image = NS(mime_type="application/pdf", path=tmp_path / "private.jpg")
    item.attachments = [image]
    with pytest.raises(HomeAssistantError):
        evaluate._input(item)
    image.mime_type = "image/jpg; x=y"
    with pytest.raises(HomeAssistantError) as err:
        evaluate._input(item)
    assert "private" not in str(err.value)
    image.path.write_bytes(b"123")
    item.state = False
    assert evaluate._input(item)[0]["content"] == [
        {"type": "input_text", "text": "false"},
        {"type": "input_image", "image_url": "data:image/jpeg;base64,MTIz"},
    ]
    item.attachments = [image] * (evaluate.MAX_ATTACHMENT_COUNT + 1)
    with pytest.raises(HomeAssistantError):
        evaluate._input(item)
    from custom_components.extended_openai_conversation_responses import resource_limits

    monkeypatch.setattr(resource_limits, "MAX_TOTAL_ATTACHMENT_BYTES", 5)
    item.attachments = [image, image]
    with pytest.raises(HomeAssistantError):
        evaluate._input(item)


@pytest.mark.skipif(
    not hasattr(ai_task, "EvaluationTask"), reason="Core predates evaluation"
)
@pytest.mark.parametrize(
    "case",
    [
        "changed",
        "provider",
        "stale_error",
        "stale_success",
        "unloaded",
        "unloaded_error",
        "removed_error",
        "removed_before_send",
        "disabled_before_send",
        "unloading_success",
        "timeout",
        "cancel",
        "duplicate",
        "unsupported",
    ],
)
async def test_evaluation_fails_closed(hass, monkeypatch, case):
    entity = entity_for(hass)
    create = entity._client.decisions.create

    async def execute(fn, *args):
        if case == "changed":
            entity.entry.data = {"api_key": "new"}
        result = fn(*args)
        if case == "removed_before_send":
            entity.entry.subentries.clear()
        if case == "disabled_before_send":
            entity.entry.disabled_by = ConfigEntryDisabler.USER
        return result

    hass.async_add_executor_job = execute
    if case == "provider":
        create.side_effect = OpenAIError("secret-in-provider-message")
    elif case == "unloaded":
        del entity.entry.runtime_data
    elif case in {"stale_success", "unloading_success"}:

        async def late_success(**kwargs):
            if case == "unloading_success":
                entity.entry.state = ConfigEntryState.UNLOAD_IN_PROGRESS
            else:
                entity.entry.runtime_data = entity_for(hass)._client
            return NS(answers=[NS(name="q", type="predicate", probability=1)])

        create.side_effect = late_success
    elif case in {"stale_error", "unloaded_error", "removed_error"}:

        async def stale_error(**kwargs):
            if case == "removed_error":
                entity.entry.subentries.clear()
            elif case == "unloaded_error":
                del entity.entry.runtime_data
            else:
                entity.entry.data = {"api_key": "new"}
            raise OpenAIError("secret-in-provider-message")

        def unexpected_reauth(*args):
            pytest.fail("A stale error must not trigger reauthentication")

        monkeypatch.setattr(evaluate, "request_reauthentication", unexpected_reauth)
        create.side_effect = stale_error
    elif case == "timeout":
        monkeypatch.setattr(
            "custom_components.extended_openai_conversation_responses.provider_loop.reply_timeout",
            lambda *_: 0.02,
        )

        async def stall(**kwargs):
            await asyncio.Event().wait()

        create.side_effect = stall
    elif case == "cancel":
        create.side_effect = asyncio.CancelledError
    elif case == "duplicate":
        create.return_value = NS(
            answers=[NS(name="q", type="predicate", probability=1)] * 2
        )
    elif case == "unsupported":
        entity.subentry.data["chat_model"] = "other"
    with pytest.raises(
        asyncio.CancelledError if case == "cancel" else HomeAssistantError
    ) as err:
        await entity._async_evaluate(task())
    assert "secret-in-provider-message" not in str(err.value)
    if case in {
        "changed",
        "unsupported",
        "unloaded",
        "removed_before_send",
        "disabled_before_send",
    }:
        create.assert_not_awaited()
    if case == "unloading_success":
        create.assert_awaited_once()
    if case == "removed_error":
        assert err.value.__suppress_context__
    if case == "timeout":
        assert "timed out" in str(err.value)


@pytest.mark.skipif(
    not hasattr(ai_task, "EvaluationTask"), reason="Core predates evaluation"
)
@pytest.mark.parametrize("concurrent", [False, True])
async def test_evaluation_only_retires_observed_auth_failure(hass, concurrent):
    from unittest.mock import Mock

    from custom_components.extended_openai_conversation_responses import provider_errors

    entity = entity_for(hass)
    entry = entity.entry
    entry.async_start_reauth = Mock()
    rejected = OpenAIError("denied")
    rejected.status_code = 401
    assert provider_errors.request_reauthentication(hass, entry, rejected)

    async def execute(fn, *args):
        return fn(*args)

    async def success(**kwargs):
        if concurrent:
            assert provider_errors.request_reauthentication(hass, entry, rejected)
        return NS(answers=[NS(name="q", type="predicate", probability=1)])

    hass.async_add_executor_job = execute
    entity._client.decisions.create.side_effect = success
    await entity._async_evaluate(task())
    assert provider_errors.provider_authentication_rejected(hass, entry) is concurrent
