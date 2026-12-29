"""Home Assistant evaluation through the native OpenAI Decisions API."""

from __future__ import annotations

import base64
import json
import math
from pathlib import Path
from typing import Any

from openai import OpenAIError

from homeassistant.components import ai_task
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError

from .const import CONF_CHAT_MODEL
from .helpers import is_native_openai_connection
from .provider_credentials import require_provider_restore_complete
from .provider_errors import (
    clear_provider_authentication_rejection,
    current_authentication_rejection,
    provider_authentication_snapshot,
    provider_user_message,
    request_reauthentication,
)
from .provider_loop import ProviderDeadline
from .resource_limits import MAX_ATTACHMENT_COUNT, read_bounded_local_file

_MODEL = "gpt-6-luna"
_INVALID = "OpenAI returned an invalid or incomplete evaluation."


def supports_evaluation(entry: Any, subentry: Any) -> bool:
    """Older Core and SDK versions still support the ordinary data task."""
    if (
        not hasattr(ai_task.AITaskEntityFeature, "EVALUATE")
        or subentry.data.get(CONF_CHAT_MODEL) != _MODEL
    ):
        return False
    client = getattr(entry, "runtime_data", None)
    return is_native_openai_connection(entry.data, client=client) and callable(
        getattr(getattr(client, "decisions", None), "create", None)
    )


def _input(task: Any) -> str | list[dict[str, Any]]:
    """Read only Core-resolved image attachments, within EOAI's request budget."""
    state = task.state
    if state is None and not task.attachments:
        raise HomeAssistantError("Evaluation requires state or an image.")
    try:
        text = (
            state
            if isinstance(state, str)
            else json.dumps(
                state, ensure_ascii=False, allow_nan=False, separators=(",", ":")
            )
        )
    except TypeError, ValueError, RecursionError:
        raise HomeAssistantError("Evaluation state must be valid JSON.") from None
    if not task.attachments:
        return text
    if len(task.attachments) > MAX_ATTACHMENT_COUNT:
        raise HomeAssistantError("Too many evaluation images.")
    content = [] if state is None else [{"type": "input_text", "text": text}]
    total = 0
    for image in task.attachments:
        mime = (image.mime_type or "").partition(";")[0].strip().lower()
        if mime == "image/jpg":
            mime = "image/jpeg"
        if mime not in {"image/jpeg", "image/png", "image/webp", "image/gif"}:
            raise HomeAssistantError(
                "Evaluation accepts only JPEG, PNG, GIF or WebP images."
            )
        try:
            path = Path(image.path)
            if not path.is_file():
                raise ValueError
            raw = read_bounded_local_file(path, total)
        except OSError, ValueError, HomeAssistantError:
            raise HomeAssistantError(
                "Cannot read evaluation image within attachment limits."
            ) from None
        total += len(raw)
        encoded = base64.b64encode(raw).decode("ascii")
        content.append(
            {"type": "input_image", "image_url": f"data:{mime};base64,{encoded}"}
        )
    return [{"role": "user", "content": content}]


def _questions(questions: Any) -> list[dict[str, Any]]:
    result = []
    for name, question in questions.items():
        kind = question["type"]
        item = {"name": name, "instructions": question["instructions"], "type": kind}
        if kind == "noul":
            item["type"] = "predicate"
        elif kind == "choice":
            item["choices"] = [
                {"value": key, "description": desc}
                for key, desc in question["criteria"].items()
            ]
        elif kind == "score":
            item["levels"] = [
                {"label": str(index), "description": desc}
                for index, desc in enumerate(question["criteria"])
            ]
        else:
            raise HomeAssistantError("Unsupported evaluation question.")
        result.append(item)
    return result


def _probability(value: Any) -> float:
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise HomeAssistantError(_INVALID)
    return float(value)


def _answer(question: Any, answer: Any) -> Any:
    kind = question["type"]
    if answer.type == "refusal":
        raise HomeAssistantError("OpenAI declined an evaluation question.")
    if kind == "noul" and answer.type == "predicate":
        return ai_task.NoulAnswer(noul=_probability(answer.probability))
    if kind != answer.type or kind not in ("choice", "score"):
        raise HomeAssistantError(_INVALID)
    criteria = question["criteria"]
    expected = set(criteria) if kind == "choice" else set(range(len(criteria)))
    values = {}
    for option in answer.probabilities:
        key = option.value
        if (
            type(key) is not (str if kind == "choice" else int)
            or key not in expected
            or key in values
        ):
            raise HomeAssistantError(_INVALID)
        values[key] = _probability(option.probability)
    if values.keys() != expected or not math.isclose(
        sum(values.values()), 1, abs_tol=1e-5
    ):
        raise HomeAssistantError(_INVALID)
    if kind == "choice":
        if not isinstance(answer.choice, str) or answer.choice not in values:
            raise HomeAssistantError(_INVALID)
        return ai_task.ChoiceAnswer(
            choice=answer.choice,
            probabilities={name: values[name] for name in criteria},
        )
    ordered = [values[i] for i in range(len(criteria))]
    score = answer.score
    if (
        type(score) not in (int, float)
        or not 0 <= score <= len(ordered) - 1
        or not math.isclose(
            score, sum(i * p for i, p in enumerate(ordered)), abs_tol=1e-5
        )
    ):
        raise HomeAssistantError(_INVALID)
    return ai_task.ScoreAnswer(score=score, probabilities=ordered)


def _result(questions: Any, response: Any) -> ai_task.EvaluationTaskResult:
    answers: dict[str, Any] = {}
    try:
        for answer in response.answers:
            name = answer.name
            if name not in questions or name in answers:
                raise HomeAssistantError(_INVALID)
            answers[name] = _answer(questions[name], answer)
    except AttributeError, TypeError, KeyError:
        raise HomeAssistantError(_INVALID) from None
    if answers.keys() != questions.keys():
        raise HomeAssistantError(_INVALID)
    return ai_task.EvaluationTaskResult(answers=answers)


async def async_evaluate_task(entity: Any, task: Any) -> ai_task.EvaluationTaskResult:
    """Do not forward conversation history, tools or unrelated task settings."""
    entry, hass = entity.entry, entity.hass
    client = getattr(entry, "runtime_data", None)
    if client is None:
        raise HomeAssistantError(
            "Provider connection is unavailable. Retry the evaluation."
        )
    auth = provider_authentication_snapshot(entry)
    subentry = entity.subentry

    def require_current_task() -> None:
        # Core keeps runtime_data until unload completes, including when
        # disabling the connection while an attachment or response is pending.
        if entry.disabled_by is not None or entry.state is not ConfigEntryState.LOADED:
            raise HomeAssistantError(
                "Provider connection is unavailable. Retry the evaluation."
            ) from None
        # Removing a task updates the parent immediately. Its SDK client can
        # stay live until the asynchronous reload has finished.
        if entry.subentries.get(subentry.subentry_id) is not subentry:
            raise HomeAssistantError(
                "The AI task was removed or changed. Check the selected task."
            ) from None

    def check_connection() -> None:
        require_current_task()
        require_provider_restore_complete(hass, entry.entry_id)
        if not supports_evaluation(entry, entity.subentry):
            raise HomeAssistantError(
                "Evaluation requires native OpenAI with gpt-6-luna and a Decisions-capable SDK."
            )
        if (
            client is not getattr(entry, "runtime_data", None)
            or provider_authentication_snapshot(entry) != auth
            or getattr(client, "_eoai_authentication_snapshot", auth) != auth
        ):
            raise HomeAssistantError(
                "Provider connection changed. Retry the evaluation."
            )

    check_connection()
    questions = _questions(task.questions)
    deadline = ProviderDeadline(entity.subentry.data, "ai_task")
    try:
        async with deadline.limit():
            payload = await hass.async_add_executor_job(_input, task)
            check_connection()
            rejection = current_authentication_rejection(hass, entry)
            response = await client.decisions.create(
                model=_MODEL,
                input=payload,
                questions=questions,
                timeout=deadline.remaining(),
            )
    except OpenAIError as err:
        require_current_task()
        if auth == provider_authentication_snapshot(entry) and client is getattr(
            entry, "runtime_data", None
        ):
            request_reauthentication(hass, entry, err)
        raise HomeAssistantError(
            f"AI Task evaluation failed: {provider_user_message(err)}"
        ) from None
    # A connection can be reloaded while Decisions is in flight. A stale
    # probability must not drive the next step of the calling automation.
    check_connection()
    result = _result(task.questions, response)
    clear_provider_authentication_rejection(hass, entry, rejection)
    return result
