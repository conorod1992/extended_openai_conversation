"""Optional Home Assistant local-intent fallback for conversation requests."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import re
from typing import Any

from hassil.recognize import RecognizeResult

from homeassistant.components import conversation
from homeassistant.components.conversation import ChatLog, ConversationInput
from homeassistant.core import HomeAssistant, valid_entity_id
from homeassistant.helpers import entity_registry as er, intent as ha_intent

from .ha_permissions import async_local_entity_reads_allowed

CONF_LOCAL_INTENTS_ENABLED = "local_intents_enabled"
CONF_LOCAL_INTENT_EXCLUSIONS = "local_intent_exclusions"
CONF_LOCAL_INTENT_DELAYED_COMMANDS_TO_AI = "local_intent_delayed_commands_to_ai"
DEFAULT_LOCAL_INTENTS_ENABLED = False
DEFAULT_LOCAL_INTENT_EXCLUSIONS: tuple[str, ...] = ()
DEFAULT_LOCAL_INTENT_DELAYED_COMMANDS_TO_AI = False

_FRIENDLY_INTENT_NAMES = {
    "HassCancelAllTimers": "Cancel all timers",
    "HassCancelTimer": "Cancel a timer",
    "HassClimateGetTemperature": "Check temperature",
    "HassDecreaseTimer": "Reduce a timer",
    "HassGetCurrentDate": "Current date",
    "HassGetCurrentTime": "Current time",
    "HassGetState": "Check device state",
    "HassIncreaseTimer": "Add time to a timer",
    "HassNevermind": "Cancel the current request",
    "HassPauseTimer": "Pause a timer",
    "HassRespond": "Spoken response",
    "HassSetPosition": "Set device position",
    "HassStartTimer": "Start timers and delayed commands",
    "HassStopMoving": "Stop a moving device",
    "HassTimerStatus": "Check a timer",
    "HassToggle": "Toggle devices",
    "HassTurnOff": "Turn off devices",
    "HassTurnOn": "Turn on devices",
    "HassUnpauseTimer": "Resume a timer",
}


@dataclass(frozen=True, slots=True)
class LocalIntentResult:
    """One locally handled Home Assistant intent."""

    response: ha_intent.IntentResponse
    intent_name: str


def _friendly_intent_name(intent_name: str) -> str:
    """Return a readable label without making the catalog depend on a hardcoded list."""
    if label := _FRIENDLY_INTENT_NAMES.get(intent_name):
        return label
    value = intent_name.removeprefix("Hass")
    value = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", value).strip()
    return value or intent_name


def _has_conversation_command(result: RecognizeResult) -> bool:
    """Return whether a timer intent is carrying a command for later execution."""
    return "conversation_command" in result.entities


def should_handle_locally(
    result: RecognizeResult,
    excluded_intents: Sequence[str],
    delayed_commands_to_ai: bool,
) -> bool:
    """Return whether this already-recognized Home Assistant intent may run locally."""
    intent_name = result.intent.name
    if intent_name == "HassBroadcast" or intent_name in excluded_intents:
        return False
    return not (
        delayed_commands_to_ai
        and intent_name == ha_intent.INTENT_START_TIMER
        and _has_conversation_command(result)
    )


async def async_try_handle_local_intent(
    hass: HomeAssistant,
    user_input: ConversationInput,
    chat_log: ChatLog,
    options: Mapping[str, Any],
    *,
    guest_active: bool,
    on_delayed_action: Callable[[], None] | None = None,
) -> LocalIntentResult | None:
    """Try eligible HA intents, or recognise a delayed action without dispatch."""
    local_execution = not guest_active and options.get(
        CONF_LOCAL_INTENTS_ENABLED, DEFAULT_LOCAL_INTENTS_ENABLED
    )
    if not local_execution and on_delayed_action is None:
        return None

    handle_intents = getattr(conversation, "async_handle_intents", None)
    if handle_intents is None:
        return None

    excluded = tuple(options.get(CONF_LOCAL_INTENT_EXCLUSIONS, ()))
    delayed_commands_to_ai = bool(
        options.get(
            CONF_LOCAL_INTENT_DELAYED_COMMANDS_TO_AI,
            DEFAULT_LOCAL_INTENT_DELAYED_COMMANDS_TO_AI,
        )
    )
    accepted_intents: set[str] = set()
    entity_reads_allowed = local_execution and await async_local_entity_reads_allowed(
        hass, getattr(user_input, "context", None)
    )

    def intent_filter(result: RecognizeResult) -> bool:
        """Return True when Home Assistant should reject this local intent match."""
        if (
            on_delayed_action is not None
            and result.intent.name == ha_intent.INTENT_START_TIMER
            and _has_conversation_command(result)
        ):
            on_delayed_action()
            return True
        if not local_execution:
            return True
        if not entity_reads_allowed and (
            result.intent.name in {"HassGetState", "HassClimateGetTemperature"}
            or {"name", "domain", "device_class", "area", "floor"}.intersection(
                result.entities
            )
        ):
            return True
        if not should_handle_locally(result, excluded, delayed_commands_to_ai):
            return True
        accepted_intents.add(result.intent.name)
        return False

    existing_content = tuple(getattr(chat_log, "content", ()))
    existing_content_ids = {id(item) for item in existing_content}
    from .tool_exchange import append_unresolved_tool_results, retained_tool_calls_since

    try:
        response = await handle_intents(
            hass,
            user_input,
            chat_log,
            intent_filter=intent_filter,
        )
    except BaseException as err:
        # HA can complete an action before rendering its reply. Close only newly
        # retained, unanswered calls; never rerun the intent or replace results.
        append_unresolved_tool_results(
            chat_log,
            conversation.HOME_ASSISTANT_AGENT,
            retained_tool_calls_since(chat_log, existing_content_ids),
            error=err,
        )
        raise
    if response is None:
        return None
    if len(accepted_intents) > 1:
        # HA filters candidates before choosing a handler. Only newly recorded
        # external calls identify which eligible intent actually ran.
        accepted_intents = {
            call.tool_name
            for call in retained_tool_calls_since(chat_log, existing_content_ids)
            if call.external and call.tool_name in accepted_intents
        }
    return LocalIntentResult(
        response=response,
        intent_name=next(iter(accepted_intents))
        if len(accepted_intents) == 1
        else "unknown",
    )


def registered_intent_catalog(
    hass: HomeAssistant, configured_exclusions: Sequence[str] = ()
) -> list[dict[str, Any]]:
    """Return the live registered intent catalog plus saved unavailable exclusions."""
    registered = {
        str(handler.intent_type)
        for handler in ha_intent.async_get(hass)
        if isinstance(getattr(handler, "intent_type", None), str)
        and handler.intent_type != "HassBroadcast"
        and handler.intent_type
    }
    all_names = registered | {
        name for name in configured_exclusions if isinstance(name, str) and name.strip()
    }
    return [
        {
            "intent": name,
            "label": _friendly_intent_name(name),
            "available": name in registered and name != "HassBroadcast",
        }
        for name in sorted(
            all_names, key=lambda item: (_friendly_intent_name(item), item)
        )
    ]


def _conversation_entity_id(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> str | None:
    """Resolve the conversation entity belonging to one agent subentry."""
    registry = er.async_get(hass)
    try:
        entries = er.async_entries_for_config_entry(registry, entry_id)
    except AttributeError:
        return None
    for item in entries:
        if item.config_subentry_id == subentry_id and item.domain == "conversation":
            return item.entity_id
    return None


def _get_assist_pipelines(hass: HomeAssistant) -> list[Any]:
    """Load Assist pipeline state only when the diagnostics snapshot needs it."""
    from homeassistant.components import assist_pipeline

    return list(assist_pipeline.async_get_pipelines(hass))


def conflicting_assist_pipelines(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> list[dict[str, str]]:
    """Return Assist pipelines that can consume local intents before this agent."""
    return inspect_assist_pipeline_conflicts(hass, entry_id, subentry_id).conflicts


@dataclass(frozen=True, slots=True)
class AssistPipelineConflictCheck:
    """Confirmed conflicts and whether all relevant pipelines could be checked."""

    conflicts: list[dict[str, str]]
    complete: bool


def inspect_assist_pipeline_conflicts(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> AssistPipelineConflictCheck:
    """Check Assist pipeline ownership without treating missing data as clear."""
    try:
        pipelines = _get_assist_pipelines(hass)
        if not pipelines:
            return AssistPipelineConflictCheck([], complete=True)
        entity_id = _conversation_entity_id(hass, entry_id, subentry_id)
        if entity_id is None:
            return AssistPipelineConflictCheck([], complete=False)
    except ImportError, KeyError, RuntimeError, TypeError:
        return AssistPipelineConflictCheck([], complete=False)
    engines = {entity_id}
    complete = True
    if any(
        pipeline.conversation_engine == entry_id and pipeline.prefer_local_intents
        for pipeline in pipelines
    ):
        try:
            owner = conversation.async_get_agent(hass, entry_id)
        except KeyError, RuntimeError, TypeError, ValueError:
            owner = None
        owner_id = getattr(owner, "entity_id", None)
        complete = (
            isinstance(owner_id, str)
            and owner_id.startswith("conversation.")
            and valid_entity_id(owner_id)
        )
        if owner_id == entity_id:
            engines.add(entry_id)
    conflicts = [
        {"id": pipeline.id, "name": pipeline.name}
        for pipeline in pipelines
        if pipeline.conversation_engine in engines and pipeline.prefer_local_intents
    ]
    return AssistPipelineConflictCheck(conflicts, complete=complete)


def local_handling_snapshot(
    hass: HomeAssistant,
    entry_id: str,
    subentry_id: str,
    configured_exclusions: Sequence[str] = (),
) -> dict[str, Any]:
    """Return frontend-safe live information for local handling settings."""
    try:
        intents = registered_intent_catalog(hass, configured_exclusions)
        pipeline_conflicts = conflicting_assist_pipelines(hass, entry_id, subentry_id)
    except TypeError:
        # Recovery/diagnostic callers can deliberately use lightweight Home Assistant
        # stand-ins. Live registry data is advisory and must not break configuration
        # recovery merely because the stand-in cannot be used as HA's registry key.
        intents = [
            {
                "intent": name,
                "label": _friendly_intent_name(name),
                "available": False,
            }
            for name in sorted(
                {
                    name
                    for name in configured_exclusions
                    if isinstance(name, str) and name.strip()
                },
                key=lambda item: (_friendly_intent_name(item), item),
            )
        ]
        pipeline_conflicts = []
    return {
        "supported": callable(getattr(conversation, "async_handle_intents", None)),
        "intents": intents,
        "pipeline_conflicts": pipeline_conflicts,
    }
