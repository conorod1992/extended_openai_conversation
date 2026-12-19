"""Time one synthetic Responses tool call without a Home Assistant dispatcher."""

import asyncio
import time
from typing import Any

from openai import OpenAIError

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .context_usage_hardening import RequestTokenMeasurements, _capture_provider_usage
from .helpers import is_native_openai_connection
from .model_capabilities import capability_allowed, recommended_reasoning_effort
from .model_catalog import catalog_picker_models
from .provider_credentials import require_provider_restore_complete
from .provider_errors import (
    ensure_successful_responses_result,
    normalize_provider_transport,
    provider_authentication_snapshot,
    provider_user_message,
    request_reauthentication,
)
from .request import build_provider_request_snapshot
from .strict_json import strict_json_loads
from .usage import async_get_usage

_TARGET = "switch.test"
_TOOL = {
    "type": "function",
    "name": "turn_off",
    "description": "Turn off a switch by entity ID.",
    "parameters": {
        "type": "object",
        "properties": {"entity_id": {"type": "string"}},
        "required": ["entity_id"],
        "additionalProperties": False,
    },
    "strict": True,
}


def _passed(response: Any) -> bool:
    """Only a single complete, correctly targeted action counts."""
    items = [item for item in response.output if item.type != "reasoning"]
    if len(items) != 1 or items[0].type != "function_call":
        return False
    call = items[0]
    if call.name != _TOOL["name"] or getattr(call, "status", None) not in (
        None,
        "completed",
    ):
        return False
    if not isinstance(call.arguments, str) or len(call.arguments) > 1024:
        return False
    try:
        args = strict_json_loads(call.arguments, reject_duplicate_keys=True)
    except ValueError, RecursionError:
        return False
    return isinstance(args, dict) and args == {"entity_id": _TARGET}


def bench_models(entry: ConfigEntry) -> list[str]:
    client = getattr(entry, "runtime_data", None)
    if client is None or not is_native_openai_connection(entry.data, client=client):
        raise HomeAssistantError(
            "Model Test Bench requires a loaded direct OpenAI connection."
        )
    return [
        item["id"]
        for item in catalog_picker_models()
        if capability_allowed(
            item["id"],
            "function",
            "responses",
            effort=recommended_reasoning_effort(item["id"]),
            streaming=False,
        )
    ]


async def async_bench_trial(
    hass: HomeAssistant, entry: ConfigEntry, subentry: ConfigSubentry, model: str
) -> dict[str, Any]:
    """The browser schedules trials individually so leaving stops further spend."""
    require_provider_restore_complete(hass, entry.entry_id)
    if model not in bench_models(entry):
        raise HomeAssistantError(
            "Choose a current Responses model with function calling."
        )
    client = entry.runtime_data
    auth = provider_authentication_snapshot(entry)
    snapshot = build_provider_request_snapshot(
        {
            "chat_model": model,
            "api_mode": "responses",
            "web_search": False,
            "max_tokens": 1024,
        },
        entry.data,
        tools_required=True,
        client=client,
    )
    kwargs: dict[str, Any] = {
        **snapshot.api_kwargs,
        "stream": False,
        "store": False,
        "input": f"The test switch ({_TARGET}) is on. Turn off the test switch.",
        "tools": [_TOOL],
        "tool_choice": "auto",
    }
    usage = await async_get_usage(hass, entry.entry_id, subentry.subentry_id)
    require_provider_restore_complete(hass, entry.entry_id)
    if (
        hass.config_entries.async_get_entry(entry.entry_id) is not entry
        or entry.subentries.get(subentry.subentry_id) is not subentry
        or getattr(entry, "runtime_data", None) is not client
        or auth != provider_authentication_snapshot(entry)
        or getattr(client, "_eoai_authentication_snapshot", auth) not in (None, auth)
    ):
        raise HomeAssistantError(
            "Connection changed. Refresh Diagnostics and try again."
        )
    if client is None:
        raise HomeAssistantError("API client is unavailable")
    measurements = RequestTokenMeasurements()
    endpoint = client.with_options(max_retries=0).responses
    started = time.monotonic()
    successful = False
    try:
        async with asyncio.timeout(30):
            with normalize_provider_transport():
                response = await endpoint.create(**kwargs)
        _capture_provider_usage(measurements, getattr(response, "usage", None))
        ensure_successful_responses_result(response)
        if response.status != "completed":
            raise HomeAssistantError("The provider did not complete the test.")
        passed = _passed(response)
        successful = True
    except OpenAIError as err:
        if auth == provider_authentication_snapshot(entry):
            request_reauthentication(hass, entry, err)
        raise HomeAssistantError(provider_user_message(err)) from None
    except TimeoutError:
        raise HomeAssistantError(
            "The model test timed out. The request may still be billed."
        ) from None
    finally:
        elapsed = round((time.monotonic() - started) * 1000)
        await usage.async_record_request(
            successful=successful,
            usage=measurements.reported,
            provider="openai",
            model=model,
            api_mode="responses",
            duration_ms=elapsed,
            request_stage="test_assistant",
            affects_run_success=False,
        )
    return {
        "passed": passed,
        "ms": elapsed,
        "effort": kwargs.get("reasoning", {}).get("effort"),
    }
