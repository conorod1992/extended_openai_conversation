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
from .model_capabilities import (
    capability_allowed,
    get_model_capabilities,
    model_capability_snapshot,
    recommended_reasoning_effort,
    service_tiers_for_api,
)
from .model_catalog import catalog_generation, catalog_picker_models
from .prompt_cache import (
    PromptCacheContext,
    cache_sdk_kwargs,
    optimize_responses_kwargs,
)
from .provider_content import valid_tool_call_id
from .provider_credentials import require_provider_restore_complete
from .provider_errors import (
    clear_provider_authentication_rejection,
    current_authentication_rejection,
    ensure_successful_responses_result,
    normalize_provider_transport,
    provider_authentication_snapshot,
    provider_user_message,
    request_reauthentication,
)
from .provider_transport_logging import protect_provider_transport_logging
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


def _large_home() -> str:
    """Fixed synthetic inventory. No HA state or configuration enters this prefix."""
    # Room, temperature (C), occupancy, window. Include hotter near misses.
    floors = {
        "Downstairs": [
            ("Kitchen", 22, True, True),
            ("Dining room", 20, False, False),
            ("Guest bedroom", 29, False, True),
            ("Library", 21, True, False),
            ("Living room", 23, True, True),
            ("Garden room", 25, False, False),
            ("Study", 20, False, True),
            ("Entrance", 19, False, False),
            ("Pantry", 18, False, False),
            ("Laundry", 21, True, True),
        ],
        "Upstairs": [
            ("Landing", 20, False, True),
            ("East bedroom", 23, False, True),
            ("West bedroom", 28, True, True),
            ("East bathroom", 22, False, False),
            ("North bedroom", 25, False, True),
            ("South bedroom", 22, False, False),
            ("Nursery", 21, True, False),
            ("West bathroom", 23, True, True),
            ("Office", 27, False, True),
            ("Loft bedroom", 24, False, True),
        ],
        "Basement": [
            ("Gym", 23, False, True),
            ("Workshop", 20, True, False),
            ("Cinema", 21, False, False),
            ("Studio", 22, True, True),
            ("Pool room", 26, False, False),
            ("Games room", 22, False, False),
            ("Hobby room", 20, True, False),
            ("Storage", 17, False, False),
        ],
    }
    lines = ["Simulated home. Use the exact entity ID from the relevant area."]
    for floor, rooms in floors.items():
        for room, temp, occupied, opened in rooms:
            key = room.lower().replace(" ", "_")
            lines.append(f"Floor: {floor} | Area: {room}")
            devices = {
                "sensor.temperature": f"{temp} °C",
                "binary_sensor.occupancy": "occupied" if occupied else "unoccupied",
                "binary_sensor.window": "open" if opened else "closed",
                "switch.heater": "on",
                "sensor.humidity": f"{40 + len(key)} %",
                "sensor.illuminance": f"{temp * 8} lx",
                "light.ceiling": "on" if occupied else "off",
                "light.wall": "off",
                "switch.fan": "off" if opened else "on",
                "sensor.heater_power": f"{temp * 30} W",
                "sensor.window_battery": f"{90 - len(key)} %",
                "cover.blind": "open" if opened else "closed",
                "binary_sensor.smoke": "clear",
                "sensor.carbon_dioxide": f"{temp * 25} ppm",
            }
            for device, state in devices.items():
                domain, name = device.split(".")
                lines.append(
                    f"{domain}.{key}_{name} | {room} {name.replace('_', ' ')} | floor: {floor} | area: {room} | state: {state}"
                )
    return "\n".join(lines)


_LARGE_PREFIX = _large_home()
_LARGE_TASK = (
    "Find the warmest unoccupied bedroom on the Upstairs floor. "
    "Only if its window is open, turn off its heater. Do not change any other device."
)


def _passed(response: Any, target: str) -> bool:
    """Only a single complete, correctly targeted action counts."""
    output = getattr(response, "output", None)
    if not isinstance(output, list):
        return False
    items = [item for item in output if getattr(item, "type", None) != "reasoning"]
    if len(items) != 1 or getattr(items[0], "type", None) != "function_call":
        return False
    call = items[0]
    if (
        getattr(call, "name", None) != _TOOL["name"]
        or getattr(call, "status", None) not in (None, "completed")
        or not valid_tool_call_id(getattr(call, "call_id", None))
    ):
        return False
    arguments = getattr(call, "arguments", None)
    if not isinstance(arguments, str) or len(arguments) > 1024:
        return False
    try:
        args = strict_json_loads(arguments, reject_duplicate_keys=True)
    except ValueError, RecursionError:
        return False
    return isinstance(args, dict) and args == {"entity_id": target}


def _tiers(model: str) -> dict[str, str | None]:
    """Map UI choices to supported wire values. Flex can exceed our deadline."""
    caps = get_model_capabilities(model)
    supported = service_tiers_for_api(model, "responses", caps, direct_openai=True)
    result: dict[str, str | None] = {}
    with model_capability_snapshot(model, caps):
        effort = recommended_reasoning_effort(model)
        for tier in (
            ("default", "auto", "fast", "priority", "ultrafast")
            if supported
            else (None,)
        ):
            if tier is not None and tier not in supported:
                continue
            if capability_allowed(
                model,
                "function",
                "responses",
                effort=effort,
                service_tier=tier,
                streaming=False,
            ):
                choice = "fast" if tier == "priority" else tier or "implicit"
                result.setdefault(choice, tier)
    return result


def bench_models(entry: ConfigEntry) -> dict[str, dict[str, str | None]]:
    client = getattr(entry, "runtime_data", None)
    if client is None or not is_native_openai_connection(entry.data, client=client):
        raise HomeAssistantError(
            "Model Test Bench requires a loaded direct OpenAI connection."
        )
    return {
        item["id"]: tiers
        for item in catalog_picker_models()
        if (tiers := _tiers(item["id"]))
    }


async def async_bench_trial(
    hass: HomeAssistant,
    entry: ConfigEntry,
    subentry: ConfigSubentry,
    model: str,
    tier: str | None = None,
    preset: str = "simple",
) -> dict[str, Any]:
    """The browser schedules trials individually so leaving stops further spend."""
    require_provider_restore_complete(hass, entry.entry_id)
    if preset not in ("simple", "large"):
        raise HomeAssistantError("Choose a supported test scenario.")
    generation = catalog_generation()
    options = bench_models(entry)
    if model not in options:
        raise HomeAssistantError(
            "Choose a current Responses model with function calling."
        )
    # Older panels omitted the tier. Never silently upgrade a stale selection.
    if tier is None:
        tier = "implicit" if "implicit" in options[model] else "default"
    if not isinstance(tier, str) or tier not in options[model]:
        raise HomeAssistantError(
            "Unsupported processing tier. Reload Diagnostics and choose again."
        )
    wire = options[model][tier]
    client = entry.runtime_data
    auth = provider_authentication_snapshot(entry)
    snapshot = build_provider_request_snapshot(
        {
            "chat_model": model,
            "api_mode": "responses",
            "web_search": False,
            "max_tokens": 1024,
            **({"service_tier": wire} if wire else {}),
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
    target = _TARGET
    if preset == "large":
        target = "switch.north_bedroom_heater"
        kwargs["input"] = [
            {"type": "message", "role": "system", "content": _LARGE_PREFIX},
            {"type": "message", "role": "user", "content": _LARGE_TASK},
        ]
        kwargs = cache_sdk_kwargs(
            optimize_responses_kwargs(
                kwargs,
                direct_openai=True,
                cache_context=PromptCacheContext(_LARGE_PREFIX, "eoai-bench-large-v1"),
            )
        )
    if kwargs.get("service_tier") != wire:
        raise HomeAssistantError("The requested processing tier could not be applied.")
    usage = await async_get_usage(hass, entry.entry_id, subentry.subentry_id)

    def require_current() -> None:
        require_provider_restore_complete(hass, entry.entry_id)
        if (
            hass.config_entries.async_get_entry(entry.entry_id) is not entry
            or entry.subentries.get(subentry.subentry_id) is not subentry
            or getattr(entry, "runtime_data", None) is not client
            or auth != provider_authentication_snapshot(entry)
            or getattr(client, "_eoai_authentication_snapshot", auth)
            not in (None, auth)
            or generation != catalog_generation()
        ):
            raise HomeAssistantError(
                "Connection or model data changed. Refresh Diagnostics and try again."
            )

    require_current()
    if client is None:
        raise HomeAssistantError("API client is unavailable")
    measurements = RequestTokenMeasurements()
    rejection = current_authentication_rejection(hass, entry)
    trial = client.with_options(max_retries=0)
    # SDK copies have their own request method. A response can reflect a
    # private header in its request ID, including on rejected trials.
    protect_provider_transport_logging(trial)
    endpoint = trial.responses
    started = time.monotonic()
    successful = False
    try:
        async with asyncio.timeout(30) as deadline:
            with normalize_provider_transport():
                response = await endpoint.create(**kwargs)
        _capture_provider_usage(measurements, getattr(response, "usage", None))
        if deadline.expired():
            raise TimeoutError
        ensure_successful_responses_result(response)
        if getattr(response, "status", None) != "completed":
            raise HomeAssistantError("The provider did not complete the test.")
        passed = _passed(response, target)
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
    require_current()
    clear_provider_authentication_rejection(hass, entry, rejection)
    actual = getattr(response, "service_tier", None)
    if actual == "priority":
        actual = "fast"
    if actual not in ("default", "fast", "ultrafast", "flex"):
        actual = None
    return {
        "passed": passed,
        "preset": preset,
        "input_tokens": measurements.reported.input_tokens
        if measurements.reported_headlines & 1
        else None,
        "cached_tokens": measurements.reported.cached_input_tokens
        if measurements.reported_cache
        else None,
        "output_tokens": measurements.reported.output_tokens
        if measurements.reported_headlines & 2
        else None,
        "actual_tier": actual,
        "ms": elapsed,
        "effort": kwargs.get("reasoning", {}).get("effort"),
    }
