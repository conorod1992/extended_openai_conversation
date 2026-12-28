"""Opt-in first-run checks. Only fixed prompts and a fictional tool reach the SDK."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

import httpx
from openai import APITimeoutError, OpenAIError

from homeassistant.exceptions import HomeAssistantError

from .agent_config import agent_config_defaults
from .const import (
    API_MODE_RESPONSES,
    CONF_API_MODE,
    CONF_CHAT_MODEL,
    CONF_MAX_TOKENS,
    CONF_SETUP_CHECK,
    CONF_SETUP_MODEL,
    DEFAULT_AI_TASK_OPTIONS,
)
from .helpers import new_agent_options, uses_compatible_replies
from .model_catalog import active_catalog_version, catalog_generation
from .operational_errors import failure_causes
from .provider_content import answer_text, valid_tool_call_id
from .provider_errors import (
    classify_config_provider_error,
    ensure_successful_responses_result,
    normalize_provider_transport,
    raise_for_provider_error,
)
from .provider_output_budget import ProviderOutputBudget
from .provider_transport_logging import protect_provider_transport_logging
from .request import (
    build_provider_request_snapshot,
    canonical_json,
    request_model_capabilities,
)
from .strict_json import strict_json_loads

_TEXT = "Reply with only OK."
_QUESTION = (
    "Call sample_colour with sample set to lamp. "
    "After receiving its result, reply with only the colour."
)
_FUNCTION = {
    "name": "sample_colour",
    "description": "Get the colour of a fictional sample.",
    "parameters": {
        "type": "object",
        "properties": {"sample": {"type": "string", "enum": ["lamp"]}},
        "required": ["sample"],
        "additionalProperties": False,
    },
}
_ARGS = '{"sample":"lamp"}'
_RESULT = '{"colour":"blue"}'


def _signature(data: Mapping[str, Any], model: Mapping[str, Any]) -> str:
    """Bind the observation to public model metadata. Never store a key verifier."""
    metadata = request_model_capabilities(model, data)
    return sha256(
        canonical_json([active_catalog_version(), model, metadata]).encode()
    ).hexdigest()


def setup_observation(
    data: Mapping[str, Any], options: Mapping[str, Any]
) -> str | None:
    """A historical note only. Parent updates drop it, and it grants no capability."""
    check = data.get(CONF_SETUP_CHECK)
    model = data.get(CONF_SETUP_MODEL)
    if (
        not isinstance(check, Mapping)
        or not isinstance(model, Mapping)
        or model.get(CONF_CHAT_MODEL) != options.get(CONF_CHAT_MODEL)
        or model.get(CONF_API_MODE) != options.get(CONF_API_MODE)
        or model.get("azure_model", "") != options.get("azure_model", "")
        or check.get("signature") != _signature(data, model)
    ):
        return None
    tests = []
    if check.get("text") is True:
        tests.append("a short reply")
    if check.get("tools") is True:
        tests.append("a simulated tool exchange")
    return " and ".join(tests) or None


def _item(response: Any, responses: bool, *, tool: bool) -> Any:
    """Require one completed answer or one structured call on the chosen route."""
    if responses:
        ensure_successful_responses_result(response)
        output = getattr(response, "output", None)
        if (
            getattr(response, "status", None) != "completed"
            or not isinstance(output, list)
            or len(output) > 16
        ):
            return None
        items = [item for item in output if getattr(item, "type", None) != "reasoning"]
        if (
            len(items) != 1
            or getattr(items[0], "type", None)
            != ("function_call" if tool else "message")
            or getattr(items[0], "status", None) not in (None, "completed")
        ):
            return None
        return items[0]

    raise_for_provider_error(response)
    choices = getattr(response, "choices", None)
    if not isinstance(choices, list) or len(choices) != 1:
        return None
    choice = choices[0]
    message = getattr(choice, "message", None)
    if (
        getattr(choice, "finish_reason", None) != ("tool_calls" if tool else "stop")
        or getattr(message, "role", None) != "assistant"
        or getattr(message, "refusal", None)
    ):
        return None
    calls = getattr(message, "tool_calls", None)
    if tool:
        if (
            not isinstance(calls, list)
            or len(calls) != 1
            or getattr(calls[0], "type", None) != "function"
        ):
            return None
        return calls[0]
    return None if calls else message


def _answered(response: Any, responses: bool, expected: str) -> bool:
    item = _item(response, responses, tool=False)
    if getattr(item, "role", None) != "assistant":
        return False
    content = getattr(item, "content", None)
    if responses and (
        not isinstance(content, list)
        or len(content) != 1
        or getattr(content[0], "type", None) != "output_text"
    ):
        return False
    ProviderOutputBudget().inspect(content)
    return answer_text(content).strip().lower().removesuffix(".") == expected


def _call_id(response: Any, responses: bool) -> str | None:
    call = _item(response, responses, tool=True)
    identity = getattr(call, "call_id" if responses else "id", None)
    function = call if responses else getattr(call, "function", None)
    arguments = getattr(function, "arguments", None)
    if (
        not valid_tool_call_id(identity)
        or getattr(function, "name", None) != _FUNCTION["name"]
        or not isinstance(arguments, str)
        or len(arguments) > 1024
    ):
        return None
    try:
        values = strict_json_loads(arguments, reject_duplicate_keys=True)
    except ValueError, RecursionError:
        return None
    return identity if values == {"sample": "lamp"} else None


@dataclass(slots=True)
class SetupChecks:
    """A single draft owns the current probe and its optional second request."""

    client: Any
    generation: int
    cancelled: bool = False

    def stale(self) -> bool:
        return self.cancelled or catalog_generation() != self.generation

    async def async_check(
        self, data: dict[str, Any], *, text: bool, tools: bool
    ) -> str | None:
        """Return a public translation key for a failure. Never retry a request."""
        options = new_agent_options(agent_config_defaults(new_assistant=True), data)
        try:
            # Check both saved configurations even when the user declines paid checks.
            for settings in (new_agent_options(DEFAULT_AI_TASK_OPTIONS, data), options):
                build_provider_request_snapshot(
                    settings, data, tools_required=False, client=self.client
                )
            if not (text or tools):
                return None
            snapshot = build_provider_request_snapshot(
                {**options, CONF_MAX_TOKENS: 128},
                data,
                tools_required=False,
                client=self.client,
            )
        except HomeAssistantError:
            return "setup_unsupported"

        responses = snapshot.api_mode == API_MODE_RESPONSES
        params = {**snapshot.api_kwargs, "stream": False}
        params.pop("stream_options", None)
        field = "input" if responses else "messages"
        stage = "setup_reply_failed"

        async def send(messages: list[dict[str, Any]]) -> Any:
            client = self.client.with_options(max_retries=0)
            protect_provider_transport_logging(client)
            endpoint = client.responses if responses else client.chat.completions
            async with asyncio.timeout(20) as deadline:
                with normalize_provider_transport():
                    result = await endpoint.create(**params, **{field: messages})
            if deadline.expired():
                # Late output cannot authorize a further billable request.
                raise TimeoutError
            return result

        try:
            if text:
                reply = await send([{"role": "user", "content": _TEXT}])
                if not _answered(reply, responses, "ok"):
                    return stage
            if tools and not self.stale():
                stage = "setup_tool_failed"
                messages: list[dict[str, Any]] = [
                    {"role": "user", "content": _QUESTION}
                ]
                params["tools"] = [
                    {"type": "function", **_FUNCTION}
                    if responses
                    else {"type": "function", "function": _FUNCTION}
                ]
                identity = _call_id(await send(messages), responses)
                if identity is None:
                    return stage
                if self.stale():
                    return "config_changed"
                # Never dispatch a call or forward arbitrary provider text or arguments.
                function = {"name": _FUNCTION["name"], "arguments": _ARGS}
                if responses:
                    messages.extend(
                        [
                            {"type": "function_call", "call_id": identity, **function},
                            {
                                "type": "function_call_output",
                                "call_id": identity,
                                "output": _RESULT,
                            },
                        ]
                    )
                else:
                    messages.extend(
                        [
                            {
                                "role": "assistant",
                                **(
                                    {"content": ""}
                                    if uses_compatible_replies(data)
                                    else {}
                                ),
                                "tool_calls": [
                                    {
                                        "type": "function",
                                        "id": identity,
                                        "function": function,
                                    }
                                ],
                            },
                            {
                                "role": "tool",
                                "tool_call_id": identity,
                                "content": _RESULT,
                            },
                        ]
                    )
                stage = "setup_result_failed"
                if not _answered(await send(messages), responses, "blue"):
                    return stage
        except OpenAIError as err:
            if any(
                isinstance(
                    cause, (TimeoutError, httpx.TimeoutException, APITimeoutError)
                )
                for cause in failure_causes(err)
            ):
                return "setup_timed_out"
            reason = classify_config_provider_error(err)
            return stage if reason == "provider_error" else reason
        except TimeoutError:
            return "setup_timed_out"
        except Exception:
            # A malformed response must never echo a body or endpoint in the UI.
            return stage
        if self.stale():
            return "config_changed"
        data[CONF_SETUP_CHECK] = {
            "signature": _signature(data, data[CONF_SETUP_MODEL]),
            "text": text,
            "tools": tools,
        }
        return None
