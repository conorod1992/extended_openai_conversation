"""Private custom backups and import/restore planning, including older exports."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import datetime
import json
import math
from pathlib import Path
from typing import Any

import yaml

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from . import backup
from .agent_config import (
    configured_function_tools_from_data,
    effective_usage_retention,
    normalized_agent_integer,
    preserve_unselected_archive_retention,
    shortened_usage_retention,
    validate_agent_title,
)
from .backup_input import BackupInputLimit, check_json_structure
from .bounded_json import JSONBudgetExceeded, check_utf8_budget
from .const import (
    AGENT_CONFIG_EXPORT_VERSION,
    CONF_ARCHIVE_RETENTION_DAYS,
    CONF_CAMERA_INSPECTION,
    CONF_SHORTCUT_CREATORS,
    CONF_VOICE_DEFAULT_USER_ID,
    CONF_VOICE_DEVICE_MAPPINGS,
    DEFAULT_ARCHIVE_RETENTION_DAYS,
    LEGACY_SHARING_EXPORT_VERSION,
)
from .conversation_archive import (
    ArchiveSession,
    ArchiveTurn,
    archive_sessions_past_retention,
    async_get_archive,
)
from .function_configuration_repair import FunctionConfigurationRepairState
from .function_dependency_integrity import async_validate_request_rule_functions
from .function_yaml import decoded_function_fields
from .guest_mode import GuestModeManager, GuestModeSchedule, async_get_guest_mode
from .knowledge import KnowledgeSource, async_get_knowledge
from .memory import ANONYMOUS_USER_ID, MemoryRecord, PersistentMemory, async_get_memory
from .mutation_outcomes import after_confirmed_mutation
from .private_backup import (
    PRIVATE_BACKUP_VERSION,
    PRIVATE_TRANSFER_VERSION,
    DecodedPrivateDocument,
    decode_document,
    is_private_document,
)
from .read_only import read_only_enabled, require_read_only_restore
from .record_timestamps import parse_datetime
from .request_rules import (
    DEFAULT_MATCHING,
    DEFAULT_WORDING_GROUPS,
    RequestRules,
    async_get_request_rules,
)
from .restore_references import (
    CONFIRM_DESTINATION_REFERENCES,
    async_restore_destination_references,
)
from .scope import (
    normalized_voice_user_id,
    recipient_labels,
    valid_voice_identifier,
    valid_voice_user_id,
    voice_mapping_user_id,
)
from .secret_redaction import (
    LITERAL_TEXT_KEY,
    REDACTED_SECRET_SENTINEL,
    is_literal_text,
    is_redacted_secret,
    is_redacted_url,
    redact_http_url,
    redact_secrets,
    restore_redacted_secrets,
)
from .shortcut_policy import saved_shortcut_creator_ids, shortcut_grant_summary
from .strict_json import finite_json_loads
from .temporary_memory import (
    TemporaryMemoryRecord,
    async_get_temporary_memory,
    temporary_memory_record_counts,
)
from .usage import (
    UsageRequest,
    UsageRun,
    UsageTotals,
    async_get_usage,
    retained_usage_details,
    usage_retention_policy,
)
from .voice_identity_runtime import (
    eligible_configured_voice_owner,
    validate_voice_device_assignment_changes,
)

TRANSFER_FORMAT = "extended_openai_conversation_transfer"
TRANSFER_VERSION = 1
LEGACY_AGENT_SCHEMA = "extended_openai_conversation.agent"

SECTION_CONFIGURATION = "configuration"
SECTION_REQUEST_RULES = "request_rules"
SECTION_PERSISTENT_MEMORY = "persistent_memory"
SECTION_TEMPORARY_MEMORY = "temporary_memory"
SECTION_KNOWLEDGE = "knowledge"
SECTION_CONVERSATION_ARCHIVE = "conversation_archive"
SECTION_USAGE = "usage"
SECTION_GUEST_MODE = "guest_mode"

CONFIRM_SHORTER_USAGE_RETENTION = (
    "Confirm applying shorter Usage detail retention before restoring configuration"
)

SETUP_SECTIONS = frozenset({SECTION_CONFIGURATION, SECTION_REQUEST_RULES})
ALL_SECTIONS = frozenset(
    {
        SECTION_CONFIGURATION,
        SECTION_REQUEST_RULES,
        SECTION_PERSISTENT_MEMORY,
        SECTION_TEMPORARY_MEMORY,
        SECTION_KNOWLEDGE,
        SECTION_CONVERSATION_ARCHIVE,
        SECTION_USAGE,
        SECTION_GUEST_MODE,
    }
)
SECTION_ORDER = (
    SECTION_CONFIGURATION,
    SECTION_REQUEST_RULES,
    SECTION_PERSISTENT_MEMORY,
    SECTION_TEMPORARY_MEMORY,
    SECTION_KNOWLEDGE,
    SECTION_CONVERSATION_ARCHIVE,
    SECTION_USAGE,
    SECTION_GUEST_MODE,
)
SECTION_LABELS = {
    SECTION_CONFIGURATION: "Agent configuration and Function Tools",
    SECTION_REQUEST_RULES: "Request Rules",
    SECTION_PERSISTENT_MEMORY: "Persistent memories",
    SECTION_TEMPORARY_MEMORY: "Active temporary memories",
    SECTION_KNOWLEDGE: "Knowledge sources",
    SECTION_CONVERSATION_ARCHIVE: "Conversation archive",
    SECTION_USAGE: "Usage history",
    SECTION_GUEST_MODE: "Guest Mode schedule",
}

_ABSENT = object()
_DROP = object()


@dataclass(slots=True)
class PreparedTransfer:
    """Validated import payload before a target-specific restore plan is applied."""

    source_kind: str
    mode: str
    title: str
    available_sections: frozenset[str]
    created_at: str | None
    integration_version: str | None
    config: dict[str, Any] | None = None
    request_rules: dict[str, Any] | None = None
    memories: list[MemoryRecord] | None = None
    temporary_memories: list[TemporaryMemoryRecord] | None = None
    knowledge: list[KnowledgeSource] | None = None
    archive_sessions: list[ArchiveSession] | None = None
    archive_turns: list[ArchiveTurn] | None = None
    usage_totals: UsageTotals | None = None
    usage_daily: dict[str, dict[str, Any]] | None = None
    usage_requests: list[UsageRequest] | None = None
    usage_runs: list[UsageRun] | None = None
    guest_mode_schedule: GuestModeSchedule | None = None
    raw_configuration: Any = None
    raw_request_rules: Any = None
    redacted_sensitive_fields: tuple[str, ...] = ()
    security: dict[str, Any] | None = None
    private: bool = False
    provider_connection: dict[str, Any] | None = None
    excluded_header_connection: bool = False
    # Keep explicit assignments distinct from same-home retained owners.
    reassigned_user_ids: frozenset[str] = frozenset()

    def summary(self) -> dict[str, Any]:
        """Return a bounded, frontend-friendly description of available content."""
        sections = [
            section for section in SECTION_ORDER if section in self.available_sections
        ]
        active_temporary, unassigned_temporary = temporary_memory_record_counts(
            self.temporary_memories or ()
        )
        return {
            "source_kind": self.source_kind,
            "mode": self.mode,
            "sections": sections,
            "section_labels": {
                section: SECTION_LABELS[section] for section in sections
            },
            "configuration": SECTION_CONFIGURATION in self.available_sections,
            "request_rules": (
                len(self.request_rules.get("rules", []))
                if self.request_rules is not None
                else 0
            ),
            "persistent_memories": len(self.memories or []),
            "temporary_memories": active_temporary,
            "unassigned_legacy_temporary_memories": unassigned_temporary,
            "knowledge_sources": len(self.knowledge or []),
            "archive_sessions": len(self.archive_sessions or []),
            "archive_turns": len(self.archive_turns or []),
            "usage_requests": len(self.usage_requests or []),
            "usage_runs": len(self.usage_runs or []),
            "guest_mode_scheduled": (
                SECTION_GUEST_MODE in self.available_sections
                and self.guest_mode_schedule is not None
            ),
            "created_at": self.created_at,
            "integration_version": self.integration_version,
            "redacted_sensitive_fields": list(self.redacted_sensitive_fields[:50]),
            "redacted_sensitive_field_count": len(self.redacted_sensitive_fields),
            "security": self.security,
            "private_backup": self.private,
            "provider_connection_available": bool(self.provider_connection),
            "excluded_header_connection": self.excluded_header_connection,
        }


def _integration_version() -> str:
    manifest = json.loads((Path(__file__).parent / "manifest.json").read_text("utf-8"))
    return str(manifest["version"])


def validate_section_selection(
    sections: Iterable[str] | None,
    *,
    allowed: Iterable[str] = ALL_SECTIONS,
    default: Iterable[str] | None = None,
) -> frozenset[str]:
    """Validate a non-empty bounded section selection."""
    allowed_set = frozenset(allowed)
    if sections is None:
        selected = frozenset(default if default is not None else allowed_set)
    else:
        if isinstance(sections, (str, bytes)):
            raise backup.BackupError("Transfer sections must be a list")
        try:
            values = tuple(sections)
        except TypeError as err:
            raise backup.BackupError("Transfer sections must be a list") from err
        if not all(isinstance(item, str) for item in values):
            raise backup.BackupError("Transfer sections must contain names only")
        selected = frozenset(values)
    if not selected:
        raise backup.BackupError("Select at least one section")
    unknown = selected - allowed_set
    if unknown:
        raise backup.BackupError(
            "Unknown transfer section: " + ", ".join(sorted(unknown))
        )
    return selected


def _portable_user_id(value: Any, *, prefixed_only: bool = False) -> str | None:
    """Return one user ID carried by portable retained-data ownership."""
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    prefixed = candidate.startswith("user:")
    if prefixed:
        candidate = candidate.removeprefix("user:")
    elif prefixed_only:
        return None
    if not candidate or value in {
        ANONYMOUS_USER_ID,
        "shared:household",
        "shared",
        "unretained",
    }:
        return None
    return candidate


def _configured_voice_owner_ids(config: Mapping[str, Any]) -> set[str]:
    """Identify the transferred owners that must be eligible for Voice Identity."""
    mappings = config.get(CONF_VOICE_DEVICE_MAPPINGS, {})
    owners = [normalized_voice_user_id(config.get(CONF_VOICE_DEFAULT_USER_ID))]
    if isinstance(mappings, Mapping):
        owners.extend(
            voice_mapping_user_id(owner)
            for device, owner in mappings.items()
            if isinstance(device, str) and valid_voice_identifier(device)
        )
    return {
        user_id
        for user_id in owners
        if user_id is not None and valid_voice_user_id(user_id)
    }


def transfer_user_scope_ids(
    prepared: PreparedTransfer,
    selected: Iterable[str],
    *,
    expired_archive_sessions: frozenset[str] = frozenset(),
) -> frozenset[str]:
    """Return source-installation HA users referenced by selected portable sections."""
    selected_set = frozenset(selected)
    user_ids = _personal_data_owner_ids(
        prepared, selected_set, expired_archive_sessions
    )
    if SECTION_CONFIGURATION in selected_set and prepared.config is not None:
        user_ids.update(_configured_voice_owner_ids(prepared.config))
        user_ids.update(saved_shortcut_creator_ids(prepared.config))
    return frozenset(user_ids)


def _personal_data_owner_ids(
    prepared: PreparedTransfer,
    selected_set: frozenset[str],
    expired_archive_sessions: frozenset[str],
) -> set[str]:
    """Find owners of content that will survive the selected restore."""
    user_ids: set[str] = set()

    if SECTION_PERSISTENT_MEMORY in selected_set:
        for record in prepared.memories or ():
            if user_id := _portable_user_id(record.user_id):
                user_ids.add(user_id)

    if SECTION_TEMPORARY_MEMORY in selected_set:
        for temporary_record in prepared.temporary_memories or ():
            if user_id := _portable_user_id(
                temporary_record.owner_scope_id, prefixed_only=True
            ):
                user_ids.add(user_id)

    if SECTION_CONVERSATION_ARCHIVE in selected_set:
        for session in prepared.archive_sessions or ():
            if (
                expired_archive_sessions
                and session.session_id in expired_archive_sessions
            ):
                continue
            if user_id := _portable_user_id(session.scope_id, prefixed_only=True):
                user_ids.add(user_id)

    return user_ids


async def async_user_scope_mapping_plan(
    hass: HomeAssistant,
    prepared: PreparedTransfer,
    selected: Iterable[str],
    supplied: Any = None,
    *,
    archive_config: Mapping[str, Any] | None = None,
    archive_retention_at: datetime | None = None,
) -> dict[str, Any]:
    """Resolve portable source-user ownership against destination HA users."""
    selected = frozenset(selected)
    expired: frozenset[str] = frozenset()
    if archive_config is not None and SECTION_CONVERSATION_ARCHIVE in selected:
        expired = frozenset(
            await asyncio.to_thread(
                archive_sessions_past_retention,
                prepared.archive_sessions or (),
                prepared.archive_turns or (),
                _archive_retention_days(archive_config),
                now=archive_retention_at,
            )
        )
    personal_sources = await asyncio.to_thread(
        _personal_data_owner_ids, prepared, selected, expired
    )
    users = await hass.auth.async_get_users()
    destinations = {
        str(user.id): str(user.name or user.id)
        for user in users
        if getattr(user, "id", None) is not None
    }
    voice_sources = (
        _configured_voice_owner_ids(prepared.config)
        if SECTION_CONFIGURATION in selected and prepared.config is not None
        else set()
    )
    shortcut_sources = (
        saved_shortcut_creator_ids(prepared.config)
        if SECTION_CONFIGURATION in selected and prepared.config is not None
        else frozenset()
    )
    source_ids = personal_sources | voice_sources | shortcut_sources
    ineligible_destinations = {
        str(user.id)
        for user in users
        if getattr(user, "id", None) is not None
        and not eligible_configured_voice_owner(user)
    }
    supplied = {} if supplied is None else supplied
    if not isinstance(supplied, Mapping) or any(
        not isinstance(key, str) or not isinstance(value, str)
        for key, value in supplied.items()
    ):
        raise backup.BackupError("User ownership mappings must be an object")

    required = sorted(
        (source_ids - destinations.keys())
        | ((voice_sources | shortcut_sources) & ineligible_destinations)
    )
    required_set = set(required)
    resolved = {user_id: user_id for user_id in source_ids - required_set}
    for source_id, destination_id in supplied.items():
        if source_id not in required_set:
            continue
        if destination_id not in destinations:
            raise backup.BackupError(
                f"Mapped Home Assistant user does not exist: {destination_id}"
            )
        if destination_id in ineligible_destinations:
            purpose = (
                "Request Rule creation"
                if source_id in shortcut_sources
                else "Voice Identity"
                if source_id in voice_sources
                else "personal data ownership"
            )
            raise backup.BackupError(
                f"Mapped Home Assistant user is unavailable for {purpose}: {destination_id}"
            )
        resolved[source_id] = destination_id

    missing = [source_id for source_id in required if source_id not in resolved]
    personal_owner_counts: dict[str, int] = {}
    for source_id in personal_sources:
        if destination_id := resolved.get(source_id):
            personal_owner_counts[destination_id] = (
                personal_owner_counts.get(destination_id, 0) + 1
            )
    merged_destinations = sum(count > 1 for count in personal_owner_counts.values())
    labels = recipient_labels(
        {
            user_id: name
            for user_id, name in destinations.items()
            if user_id not in ineligible_destinations
        }
    )
    # Repeat the exact preview assignment at confirmation, including the ID
    # even when the displayed name was unique at preview time.
    assignments = [
        f"Source user {source} → {destinations[resolved[source]]} "
        f"(HA user ID {resolved[source]})."
        for source in required
        if source in resolved
    ]
    return {
        "required_source_user_ids": required,
        "missing_source_user_ids": missing,
        "destination_users": [
            {"user_id": user_id, "name": labels[user_id]}
            for user_id, name in sorted(
                destinations.items(), key=lambda item: (item[1].casefold(), item[0])
            )
            if user_id not in ineligible_destinations
        ],
        **({"assignment_summary": " ".join(assignments)} if assignments else {}),
        "resolved": {source_id: resolved[source_id] for source_id in sorted(resolved)},
        **(
            {"shortcut_source_user_ids": sorted(shortcut_sources)}
            if shortcut_sources
            else {}
        ),
        **(
            {"merged_personal_data_destinations": merged_destinations}
            if merged_destinations
            else {}
        ),
        **(
            {
                "voice_source_user_ids": sorted(voice_sources),
                "ineligible_voice_destination_user_ids": sorted(
                    ineligible_destinations
                ),
            }
            if voice_sources and ineligible_destinations
            else {}
        ),
    }


def _map_owner_value(value: Any, mapping: Mapping[str, str]) -> Any:
    """Map one retained owner while preserving its stored prefix convention."""
    source_id = _portable_user_id(value)
    if source_id is None or source_id not in mapping:
        return value
    destination = mapping[source_id]
    return (
        f"user:{destination}"
        if isinstance(value, str) and value.startswith("user:")
        else destination
    )


def _map_configuration_users(value: Any, mapping: Mapping[str, str]) -> Any:
    if not isinstance(value, Mapping):
        return value
    result = deepcopy(dict(value))
    if CONF_SHORTCUT_CREATORS in result:
        result[CONF_SHORTCUT_CREATORS] = sorted(
            {
                mapping[user_id]
                for user_id in saved_shortcut_creator_ids(result)
                if user_id in mapping
            }
        )

    def remap(owner: Any, user_id: str | None, *, assignment: bool = False) -> Any:
        if user_id is None or not valid_voice_user_id(user_id):
            return owner
        destination = mapping.get(user_id, user_id)
        if destination == user_id:
            return owner
        if not valid_voice_user_id(destination):
            raise backup.BackupError(
                "Mapped Voice Identity owner has an invalid user ID"
            )
        # A raw assignment equal to a reserved scope would change the scope type.
        if owner.startswith("user:") or (
            assignment and voice_mapping_user_id(destination) is None
        ):
            return f"user:{destination}"
        return destination

    default_user = result.get(CONF_VOICE_DEFAULT_USER_ID)
    if default_user is not None:
        result[CONF_VOICE_DEFAULT_USER_ID] = remap(
            default_user, normalized_voice_user_id(default_user)
        )
    device_mappings = result.get(CONF_VOICE_DEVICE_MAPPINGS)
    if isinstance(device_mappings, Mapping):
        result[CONF_VOICE_DEVICE_MAPPINGS] = {
            device_id: remap(owner, voice_mapping_user_id(owner), assignment=True)
            if isinstance(device_id, str) and valid_voice_identifier(device_id)
            else owner
            for device_id, owner in device_mappings.items()
        }
    return result


def apply_user_scope_mappings(
    prepared: PreparedTransfer,
    selected: Iterable[str],
    mapping: Mapping[str, str],
    *,
    copy_categories: bool = True,
) -> PreparedTransfer:
    """Apply explicit cross-install user ownership mappings to selected sections."""
    selected_set = frozenset(selected)
    mapped = (
        deepcopy(prepared)
        if copy_categories
        else replace(
            prepared,
            config=deepcopy(prepared.config),
            request_rules=deepcopy(prepared.request_rules),
            raw_configuration=deepcopy(prepared.raw_configuration),
            raw_request_rules=deepcopy(prepared.raw_request_rules),
        )
    )

    if SECTION_CONFIGURATION in selected_set:
        mapped.config = _map_configuration_users(mapped.config, mapping)
        mapped.raw_configuration = _map_configuration_users(
            mapped.raw_configuration, mapping
        )

    mapped.reassigned_user_ids = frozenset(
        destination for source, destination in mapping.items() if source != destination
    )
    return _map_transfer_data_owners(mapped, selected_set, mapping)


def _map_transfer_data_owners(
    mapped: PreparedTransfer, selected_set: frozenset[str], mapping: Mapping[str, str]
) -> PreparedTransfer:
    """Remap detached data and check owner collisions without HA objects."""
    if SECTION_PERSISTENT_MEMORY in selected_set and mapped.memories is not None:
        mapped.memories = [
            replace(record, user_id=str(_map_owner_value(record.user_id, mapping)))
            for record in mapped.memories
        ]
        try:
            PersistentMemory.validate_backup_data(
                {"memories": [asdict(record) for record in mapped.memories]}
            )
        except ValueError as err:
            raise backup.BackupError(
                f"User ownership mapping is invalid: {err}"
            ) from err

    if (
        SECTION_TEMPORARY_MEMORY in selected_set
        and mapped.temporary_memories is not None
    ):
        records: list[TemporaryMemoryRecord] = []
        for record in mapped.temporary_memories:
            owner = _map_owner_value(record.owner_scope_id, mapping)
            scope_id = record.scope_id
            if isinstance(scope_id, str) and scope_id.startswith("user:"):
                scope_id = str(_map_owner_value(scope_id, mapping))
            records.append(
                replace(
                    record,
                    owner_scope_id=str(owner) if owner is not None else None,
                    scope_id=scope_id,
                )
            )
        mapped.temporary_memories = records

    if (
        SECTION_CONVERSATION_ARCHIVE in selected_set
        and mapped.archive_sessions is not None
    ):
        mapped.archive_sessions = [
            replace(
                session,
                scope_id=str(_map_owner_value(session.scope_id, mapping)),
            )
            for session in mapped.archive_sessions
        ]

    return mapped


async def async_apply_user_scope_mappings(
    prepared: PreparedTransfer, selected: Iterable[str], mapping: Mapping[str, str]
) -> PreparedTransfer:
    """Remap/validate bulk data off-loop; copy HA-aware configuration on-loop."""
    selected_set = frozenset(selected)
    detached = await asyncio.to_thread(
        _copy_and_map_transfer_data, prepared, selected_set, dict(mapping)
    )
    # The worker already mapped data-only categories. This pass copies HA-aware
    # fields and applies only the configuration selection, without revalidation.
    return apply_user_scope_mappings(
        detached,
        selected_set & {SECTION_CONFIGURATION},
        mapping,
        copy_categories=False,
    )


def _copy_and_map_transfer_data(
    prepared: PreparedTransfer, selected: frozenset[str], mapping: Mapping[str, str]
) -> PreparedTransfer:
    return _map_transfer_data_owners(
        _copy_transfer_categories(prepared), selected, mapping
    )


def _new_transfer_document(entry: Any, subentry: Any) -> DecodedPrivateDocument:
    return DecodedPrivateDocument(
        {
            "format": TRANSFER_FORMAT,
            "version": PRIVATE_TRANSFER_VERSION,
            "mode": "custom",
            "created_at": dt_util.utcnow().isoformat(),
            "integration_version": _integration_version(),
            "agent": {
                "title": subentry.title,
                "source_entry_id": entry.entry_id,
                "source_subentry_id": subentry.subentry_id,
            },
            "sections": {},
            "provider_connection": deepcopy(dict(getattr(entry, "data", {}))),
        }
    )


async def async_collect_transfer_snapshot(
    hass: HomeAssistant,
    entry: Any,
    subentry: Any,
    *,
    sections: Iterable[str] | None = None,
) -> DecodedPrivateDocument:
    """Collect only the sections requested for a private custom backup."""
    from .agent_maintenance import get_agent_maintenance_gate

    get_agent_maintenance_gate(
        hass, entry.entry_id, subentry.subentry_id
    ).require_available()

    selected = validate_section_selection(sections)
    document = await hass.async_add_executor_job(
        _new_transfer_document, entry, subentry
    )
    if SECTION_CONFIGURATION not in selected:
        document.pop("provider_connection", None)

    payload = document["sections"]
    if SECTION_CONFIGURATION in selected:
        payload[SECTION_CONFIGURATION] = deepcopy(dict(subentry.data))
    if SECTION_REQUEST_RULES in selected:
        request_rules_manager = await async_get_request_rules(
            hass, entry.entry_id, subentry.subentry_id
        )
        payload[SECTION_REQUEST_RULES] = await request_rules_manager.async_backup_data()
    if SECTION_PERSISTENT_MEMORY in selected:
        memory_manager = await async_get_memory(
            hass, entry.entry_id, subentry.subentry_id
        )
        payload[SECTION_PERSISTENT_MEMORY] = await memory_manager.async_backup_data()
    if SECTION_TEMPORARY_MEMORY in selected:
        temporary_memory_manager = await async_get_temporary_memory(
            hass, entry.entry_id, subentry.subentry_id
        )
        payload[
            SECTION_TEMPORARY_MEMORY
        ] = await temporary_memory_manager.async_backup_data()
    if SECTION_KNOWLEDGE in selected:
        knowledge_manager = await async_get_knowledge(
            hass, entry.entry_id, subentry.subentry_id
        )
        payload[SECTION_KNOWLEDGE] = await knowledge_manager.async_backup_data()
    if SECTION_CONVERSATION_ARCHIVE in selected:
        archive_manager = await async_get_archive(
            hass, entry.entry_id, subentry.subentry_id
        )
        payload[
            SECTION_CONVERSATION_ARCHIVE
        ] = await archive_manager.async_backup_data()
    if SECTION_USAGE in selected:
        usage_manager = await async_get_usage(
            hass, entry.entry_id, subentry.subentry_id
        )
        payload[SECTION_USAGE] = await usage_manager.async_backup_data()
    if SECTION_GUEST_MODE in selected:
        guest_mode_manager = await async_get_guest_mode(
            hass, entry.entry_id, subentry.subentry_id
        )
        payload[SECTION_GUEST_MODE] = await guest_mode_manager.async_backup_data()
    return document


def _is_redacted_placeholder(value: Any) -> bool:
    """Return whether a value is one of our explicit redaction placeholders."""
    return is_redacted_secret(value)


def _normalize_redaction_placeholders(value: Any) -> Any:
    """Use one explicit placeholder in newly created transfer documents."""
    if is_literal_text(value) or is_redacted_url(value):
        return deepcopy(value)
    if _is_redacted_placeholder(value):
        return dict(REDACTED_SECRET_SENTINEL)
    if isinstance(value, list):
        return [_normalize_redaction_placeholders(item) for item in value]
    if isinstance(value, dict):
        return {
            key: _normalize_redaction_placeholders(item) for key, item in value.items()
        }
    return value


def redact_transfer_document(document: dict[str, Any]) -> dict[str, Any]:
    """Redact secret-bearing setup sections without altering private state content."""
    result = deepcopy(document)
    sections = result.get("sections")
    if isinstance(sections, dict):
        if SECTION_CONFIGURATION in sections:
            sections[SECTION_CONFIGURATION] = _normalize_redaction_placeholders(
                redact_secrets(sections[SECTION_CONFIGURATION])
            )
        if SECTION_REQUEST_RULES in sections:
            sections[SECTION_REQUEST_RULES] = _normalize_redaction_placeholders(
                redact_secrets(sections[SECTION_REQUEST_RULES])
            )
    return result


def _secret_path(path: tuple[Any, ...]) -> str:
    if not path:
        return "value"
    text = ""
    for item in path:
        if isinstance(item, int):
            text += f"[{item}]"
        else:
            text += ("." if text else "") + str(item)
    return text


def _collect_secret_paths(value: Any, path: tuple[Any, ...] = ()) -> list[str]:
    if not path:
        value = decoded_function_fields(value)
    if is_literal_text(value):
        return []
    if _is_redacted_placeholder(value):
        return [_secret_path(path)]
    if isinstance(value, list):
        result: list[str] = []
        for index, item in enumerate(value):
            result.extend(_collect_secret_paths(item, (*path, index)))
        return result
    if isinstance(value, dict):
        result = []
        for key, item in value.items():
            result.extend(_collect_secret_paths(item, (*path, key)))
        return result
    return []


def _list_item_identity(item: Any) -> Any:
    """Use explicit IDs, or the stable spec name of a Function Tool."""
    if isinstance(item, Mapping):
        if "id" in item:
            return ("id", item["id"])
        spec = item.get("spec")
        if isinstance(spec, Mapping) and "name" in spec:
            return ("spec.name", spec["name"])
    return None


def _compatible_secret_context(
    value: Any, fallback: Any, *, ordered: bool = False
) -> bool:
    """Require identical visible structure; only secret scalar leaves may differ.

    A marker cannot hide a container (and therefore a destination). Identical
    public lists can contain duplicates; lists with secrets may reorder only
    when their items have unique, one-to-one safe matches.
    """
    if is_literal_text(value):
        return bool(value[LITERAL_TEXT_KEY] == fallback)
    if is_redacted_url(value):
        return (
            isinstance(fallback, str)
            and None not in value.values()
            and redact_http_url(fallback) == value
        )
    if _is_redacted_placeholder(value):
        return (
            fallback is not _ABSENT
            and not isinstance(fallback, (Mapping, list))
            and not _is_redacted_placeholder(fallback)
        )
    if isinstance(value, dict):
        return (
            isinstance(fallback, Mapping)
            and value.keys() == fallback.keys()
            and all(
                _compatible_secret_context(
                    item, fallback[key], ordered=key == "sequence"
                )
                for key, item in value.items()
            )
        )
    if isinstance(value, list):
        if not isinstance(fallback, list) or len(value) != len(fallback):
            return False
        same_order = all(
            _compatible_secret_context(item, candidate)
            for item, candidate in zip(value, fallback, strict=True)
        )
        if ordered:
            return same_order
        # Public values are compared in full, so repeated entries introduce no
        # uncertainty about which local credential a marker can recover.
        if same_order and not _collect_secret_paths(value):
            return True
        matches = [_fallback_list_index(item, fallback) for item in value]
        return None not in matches and len(set(matches)) == len(matches)
    if type(value) is not type(fallback):
        return False
    # YAML's .nan is a typed scalar whose IEEE equality is false even against
    # itself. Treat matching NaN scalars as equivalent without weakening the
    # structural checks used to recover redacted credentials.
    if isinstance(value, float) and math.isnan(value):
        return math.isnan(fallback)
    return bool(value == fallback)


def _fallback_list_index(item: Any, fallback: list[Any]) -> int | None:
    """Select a unique compatible item, never infer authority from its position."""
    identity = _list_item_identity(item)
    if identity is not None and (not isinstance(identity[1], str) or not identity[1]):
        return None
    candidates = [
        index
        for index, candidate in enumerate(fallback)
        if _list_item_identity(candidate) == identity
    ]
    # Duplicate stable identities are invalid even if their public fields differ.
    if identity is not None and len(candidates) != 1:
        return None
    matches = [
        index
        for index in candidates
        if _compatible_secret_context(item, fallback[index])
    ]
    return matches[0] if len(matches) == 1 else None


def _restore_with_fallback(
    value: Any,
    fallback: Any,
    *,
    path: tuple[Any, ...] = (),
    preserved: list[str],
    missing: list[str],
) -> Any:
    if is_literal_text(value):
        return value[LITERAL_TEXT_KEY]
    if _is_redacted_placeholder(value):
        label = _secret_path(path)
        if _compatible_secret_context(value, fallback):
            preserved.append(label)
            return deepcopy(fallback)
        missing.append(label)
        return _DROP
    if isinstance(value, list):
        restored: list[Any] = []
        local_items = fallback if isinstance(fallback, list) else []
        matches = [_fallback_list_index(item, local_items) for item in value]
        if path and path[-1] == "sequence":
            matches = (
                list(range(len(value)))
                if _compatible_secret_context(value, local_items, ordered=True)
                else [None] * len(value)
            )
        for index, item in enumerate(value):
            match = matches[index]
            candidate = (
                local_items[match]
                if match is not None and matches.count(match) == 1
                else _ABSENT
            )
            child = _restore_with_fallback(
                item,
                candidate,
                path=(*path, index),
                preserved=preserved,
                missing=missing,
            )
            if child is not _DROP:
                restored.append(child)
        return restored
    if isinstance(value, dict):
        restored_mapping: dict[Any, Any] = {}
        fallback_mapping = fallback if isinstance(fallback, Mapping) else {}
        for key, item in value.items():
            candidate = fallback_mapping.get(key, _ABSENT)
            child = _restore_with_fallback(
                item,
                candidate,
                path=(*path, key),
                preserved=preserved,
                missing=missing,
            )
            if child is not _DROP:
                restored_mapping[key] = child
        return restored_mapping
    return deepcopy(value)


def _request_rule_secret_context(value: Any) -> Any:
    """Exclude recomputed action metadata from credential-context matching."""
    if not isinstance(value, Mapping) or not isinstance(value.get("rules"), list):
        return value
    rules = []
    for rule in value["rules"]:
        if (
            isinstance(rule, Mapping)
            and rule.get("action_type") == "local_action"
            and isinstance(rule.get("action"), Mapping)
        ):
            rule = {
                **rule,
                "action": {
                    key: item
                    for key, item in rule["action"].items()
                    if key != "canonical_signature"
                },
            }
        rules.append(rule)
    return {**value, "rules": rules}


def _restore_section_secrets(
    value: Any, fallback: Any
) -> tuple[Any, tuple[str, ...], tuple[str, ...]]:
    preserved: list[str] = []
    missing: list[str] = []
    restored = _restore_with_fallback(
        decoded_function_fields(value),
        decoded_function_fields(fallback),
        preserved=preserved,
        missing=missing,
    )
    return restored, tuple(preserved), tuple(missing)


def _validate_metadata(value: Mapping[str, Any]) -> tuple[str, str, str]:
    created_at = value.get("created_at")
    integration_version = value.get("integration_version")
    if (
        not isinstance(created_at, str)
        or parse_datetime(created_at) is None
        or not isinstance(integration_version, str)
        or not integration_version
    ):
        raise backup.BackupError("The transfer metadata is invalid")
    agent = value.get("agent")
    if not isinstance(agent, Mapping) or set(agent) != {
        "title",
        "source_entry_id",
        "source_subentry_id",
    }:
        raise backup.BackupError("The transfer agent metadata is invalid")
    try:
        title = validate_agent_title(agent.get("title"))
    except HomeAssistantError as err:
        raise backup.BackupError("The transferred agent name is invalid") from err
    if not isinstance(agent.get("source_entry_id"), str) or not isinstance(
        agent.get("source_subentry_id"), str
    ):
        raise backup.BackupError("The transfer agent identity is invalid")
    return title, created_at, integration_version


def _validate_transfer_document(
    value: Mapping[str, Any],
    target_agent_id: str,
    selected: Iterable[str] | None = None,
    *,
    validated_categories: dict[str, Any] | None = None,
) -> PreparedTransfer:
    version = value.get("version")
    if type(version) is not int:
        raise backup.BackupError("This transfer uses an unsupported format version")
    mode = value.get("mode")
    if not isinstance(mode, str) or mode not in {"setup", "custom"}:
        raise backup.BackupError("The transfer mode is invalid")
    expected = {
        "format",
        "version",
        "mode",
        "created_at",
        "integration_version",
        "agent",
        "sections",
    }
    private = version == PRIVATE_TRANSFER_VERSION
    if (private and mode != "custom") or (
        version == LEGACY_SHARING_EXPORT_VERSION and mode != "setup"
    ):
        raise backup.BackupError("This transfer uses an unsupported format version")
    if private and "provider_connection" in value:
        expected.add("provider_connection")
    if version == LEGACY_SHARING_EXPORT_VERSION:
        expected.add("security")
    if set(value) != expected:
        raise backup.BackupError("The transfer file is incomplete or corrupted")
    if version not in {
        TRANSFER_VERSION,
        LEGACY_SHARING_EXPORT_VERSION,
        PRIVATE_TRANSFER_VERSION,
    }:
        if version > TRANSFER_VERSION:
            raise backup.BackupError(
                "This transfer was created using a newer unsupported format"
            )
        raise backup.BackupError("This transfer uses an unsupported format version")
    title, created_at, integration_version = _validate_metadata(value)
    raw_sections = value.get("sections")
    if not isinstance(raw_sections, Mapping):
        raise backup.BackupError("The transfer sections are invalid")
    available = validate_section_selection(raw_sections.keys())
    if mode == "setup" and available != SETUP_SECTIONS:
        raise backup.BackupError("The shareable setup sections are incomplete")
    validating = (
        validate_section_selection(selected, allowed=available, default=available)
        if selected != frozenset()
        else frozenset()
    )

    prepared = PreparedTransfer(
        source_kind="portable_transfer" if mode == "setup" else "custom_backup",
        mode=mode,
        title=title,
        available_sections=available,
        created_at=created_at,
        integration_version=integration_version,
        security=value.get("security"),
        private=private,
        excluded_header_connection=getattr(value, "excluded_header_connection", False),
        provider_connection=deepcopy(value.get("provider_connection"))
        if private
        else None,
    )
    redacted: list[str] = []
    try:
        if SECTION_CONFIGURATION in validating:
            raw = raw_sections[SECTION_CONFIGURATION]
            prepared.raw_configuration = None if private else deepcopy(raw)
            if not private:
                redacted.extend(
                    f"configuration.{path}" for path in _collect_secret_paths(raw)
                )
            restored = deepcopy(raw) if private else restore_redacted_secrets(raw)
            if not isinstance(restored, dict):
                raise ValueError("configuration must be an object")
            if private:
                backup.private_configuration_snapshot(
                    restored, provider=backup.source_api_provider(value)
                )
            prepared.config = (
                restored
                if private or _collect_secret_paths(raw)
                else backup.recoverable_configuration_snapshot(restored)
            )
        if SECTION_REQUEST_RULES in validating:
            raw = raw_sections[SECTION_REQUEST_RULES]
            prepared.raw_request_rules = None if private else deepcopy(raw)
            if not private:
                redacted.extend(
                    f"request_rules.{path}" for path in _collect_secret_paths(raw)
                )
            prepared.request_rules = (
                None
                if not private and _collect_secret_paths(raw)
                else RequestRules.validate_backup_data(
                    raw if private else restore_redacted_secrets(raw)
                )
            )
        categories = validated_categories
        if categories is None:
            categories = backup._validate_data_categories(
                _data_categories(raw_sections, validating), target_agent_id
            )
        if SECTION_PERSISTENT_MEMORY in validating:
            prepared.memories = categories["memories"]
        if SECTION_TEMPORARY_MEMORY in validating:
            prepared.temporary_memories = categories["temporary_memories"]
        if SECTION_KNOWLEDGE in validating:
            prepared.knowledge = categories["knowledge"]
        if SECTION_CONVERSATION_ARCHIVE in validating:
            prepared.archive_sessions, prepared.archive_turns, _ = categories["archive"]
        if SECTION_USAGE in validating:
            (
                prepared.usage_totals,
                prepared.usage_daily,
                prepared.usage_requests,
                prepared.usage_runs,
            ) = categories["usage"]
        if SECTION_GUEST_MODE in validating:
            prepared.guest_mode_schedule = GuestModeManager.validate_backup_data(
                raw_sections[SECTION_GUEST_MODE]
            )
    except (HomeAssistantError, TypeError, ValueError) as err:
        raise backup.BackupError(
            f"The transfer is incomplete or corrupted: {err}"
        ) from err
    prepared.redacted_sensitive_fields = tuple(redacted)
    return prepared


def _inspect_legacy_setup(
    value: Mapping[str, Any], *, inspect_only: bool = False
) -> PreparedTransfer:
    version = value.get("version")
    if type(version) is not int or version not in {
        AGENT_CONFIG_EXPORT_VERSION,
        LEGACY_SHARING_EXPORT_VERSION,
    }:
        raise backup.BackupError("This setup export uses an unsupported version")
    unknown = set(value) - {"schema", "version", "title", "config", "security"}
    if unknown:
        raise backup.BackupError(
            "The setup export contains unknown fields: " + ", ".join(sorted(unknown))
        )
    raw_config = value.get("config")
    redacted = tuple(
        f"configuration.{path}" for path in _collect_secret_paths(raw_config)
    )
    try:
        restored = restore_redacted_secrets(raw_config)
        if not isinstance(restored, dict):
            raise ValueError("configuration must be an object")
        config = (
            restored
            if inspect_only or redacted
            else backup.recoverable_configuration_snapshot(restored)
        )
        title = validate_agent_title(
            value.get("title"), default="Imported conversation agent"
        )
    except (HomeAssistantError, TypeError, ValueError) as err:
        raise backup.BackupError(f"The setup export is invalid: {err}") from err
    return PreparedTransfer(
        source_kind="legacy_setup",
        mode="setup",
        title=title,
        available_sections=frozenset({SECTION_CONFIGURATION}),
        created_at=None,
        integration_version=None,
        config=config,
        raw_configuration=deepcopy(raw_config),
        redacted_sensitive_fields=redacted,
        security=value.get("security"),
    )


def _inspect_full_backup(
    value: Mapping[str, Any],
    target_agent_id: str,
    selected: Iterable[str] | None = None,
    *,
    validated_categories: dict[str, Any] | None = None,
) -> PreparedTransfer:
    header = backup._inspect_decoded_backup(
        dict(value), target_agent_id, header_only=True
    )
    private = value.get("version") == PRIVATE_BACKUP_VERSION
    if private:
        value = decode_document(value)
    sections = {
        SECTION_CONFIGURATION: value["agent"]["config"],
        SECTION_PERSISTENT_MEMORY: value["memories"],
        SECTION_TEMPORARY_MEMORY: value["temporary_memories"],
        SECTION_KNOWLEDGE: value["knowledge"],
        SECTION_CONVERSATION_ARCHIVE: value["archive"],
        SECTION_USAGE: value["usage"],
    }
    for key in (SECTION_REQUEST_RULES, SECTION_GUEST_MODE):
        if key in value:
            sections[key] = value[key]
    portable = {
        "format": TRANSFER_FORMAT,
        "version": PRIVATE_TRANSFER_VERSION if private else TRANSFER_VERSION,
        "mode": "custom",
        "created_at": header.created_at,
        "integration_version": header.integration_version,
        "agent": {key: item for key, item in value["agent"].items() if key != "config"},
        "sections": sections,
        **(
            {"provider_connection": value["provider_connection"]}
            if "provider_connection" in value
            else {}
        ),
    }
    prepared = _validate_transfer_document(
        portable, target_agent_id, selected, validated_categories=validated_categories
    )
    prepared.excluded_header_connection = getattr(
        value, "excluded_header_connection", False
    )
    prepared.source_kind, prepared.mode = "full_backup", "full"
    return prepared


def inspect_transfer(
    value: Any,
    target_agent_id: str,
    *,
    sections: Iterable[str] | None = None,
    inspect_only: bool = False,
) -> PreparedTransfer:
    """Classify and fully validate portable, custom, legacy, or full backup input."""
    if isinstance(value, PreparedTransfer):
        return value
    value = _decode_transfer_input(value)
    return _inspect_decoded_transfer(
        value, target_agent_id, sections=sections, inspect_only=inspect_only
    )


def _decode_transfer_input(value: Any) -> Mapping[str, Any]:
    """Bound and decode an external document without HA schema validation."""
    if isinstance(value, str):
        try:
            check_utf8_budget(value, backup.MAX_BACKUP_BYTES)
        except JSONBudgetExceeded as err:
            raise backup.BackupError(
                "The transfer exceeds the uncompressed safety limit"
            ) from err
        except UnicodeError as err:
            raise backup.BackupError("The transfer contains malformed Unicode") from err
        try:
            check_json_structure(value)
            value = finite_json_loads(value, reject_duplicate_keys=True)
        except BackupInputLimit as err:
            raise backup.BackupError(str(err)) from None
        except ValueError, RecursionError:
            raise backup.BackupError("The transfer is not valid JSON") from None
    if not isinstance(value, Mapping):
        raise backup.BackupError(
            "This file is not an Extended OpenAI Conversation transfer"
        )
    if value.get("format") == backup.BACKUP_FORMAT:
        return backup._decode_backup_document(value, backup.MAX_BACKUP_BYTES)
    return _validate_decoded_transfer_input(value)


def _validate_decoded_transfer_input(value: Mapping[str, Any]) -> Mapping[str, Any]:
    """Bound and validate a decoded transfer before HA schema checks."""
    backup._validate_import_structure(value)
    backup._validate_import_unicode(value)
    if is_private_document(value):
        try:
            decoded = decode_document(value)
        except ValueError, TypeError, KeyError, yaml.YAMLError:
            raise backup.BackupError("The private backup encoding is invalid") from None
        if decoded is not value:
            backup._validate_import_structure(decoded)
        value = decoded
    elif not isinstance(value, dict):
        value = dict(value)
    _validate_transfer_configuration_unicode(value)
    return value


def _validate_transfer_configuration_unicode(value: Mapping[str, Any]) -> None:
    if value.get("format") == backup.BACKUP_FORMAT:
        backup._validate_backup_configuration_unicode(value)
    else:
        sections = value.get("sections")
        config = (
            sections.get(SECTION_CONFIGURATION)
            if isinstance(sections, Mapping)
            else value.get("config")
        )
        backup._validate_configuration_unicode(config)


async def async_inspect_transfer(
    value: Any, target_agent_id: str, *, sections: Iterable[str] | None = None
) -> PreparedTransfer:
    """Inspect external transfers without running bulk category work on HA's loop."""
    if isinstance(value, PreparedTransfer):
        return value
    document = await asyncio.to_thread(_decode_transfer_input, value)
    return await _async_inspect_validated_transfer(
        document, target_agent_id, sections=sections, inspect_only=False
    )


async def async_inspect_decoded_transfer(
    value: Mapping[str, Any],
    target_agent_id: str,
    *,
    sections: Iterable[str] | None = None,
    inspect_only: bool = False,
) -> PreparedTransfer:
    """Validate HA schemas on-loop, but bulk data categories in a worker."""
    document = await asyncio.to_thread(_validate_decoded_transfer_input, value)
    return await _async_inspect_validated_transfer(
        document, target_agent_id, sections=sections, inspect_only=inspect_only
    )


async def async_validate_export_snapshot(
    snapshot: Mapping[str, Any], target_agent_id: str
) -> None:
    """Apply import schemas to the detached private snapshot before publication."""
    if isinstance(snapshot, DecodedPrivateDocument):
        await asyncio.to_thread(_validate_decoded_transfer_input, snapshot)
        await _async_inspect_validated_transfer(
            snapshot, target_agent_id, sections=None, inspect_only=False
        )


async def async_inspect_legacy_management_backup(
    value: Any, target_agent_id: str
) -> PreparedTransfer:
    """Use full-document admission with the legacy one-message byte ceiling."""
    document = await asyncio.to_thread(
        backup._decode_backup_document, value, backup.MAX_LEGACY_EXPORT_BYTES
    )
    if document.get("format") != backup.BACKUP_FORMAT:
        raise backup.BackupError(
            "This file is not an Extended OpenAI Conversation backup"
        )
    return await _async_inspect_validated_transfer(
        document, target_agent_id, sections=None, inspect_only=False
    )


async def _async_inspect_validated_transfer(
    value: Mapping[str, Any],
    target_agent_id: str,
    *,
    sections: Iterable[str] | None,
    inspect_only: bool,
) -> PreparedTransfer:
    header = _inspect_decoded_transfer(value, target_agent_id, inspect_only=True)
    if inspect_only:
        return header
    selected = validate_section_selection(
        sections, allowed=header.available_sections, default=header.available_sections
    )
    raw_categories = (
        {
            key: value[key]
            for section, key in _DATA_CATEGORY_KEYS.items()
            if section in selected
        }
        if value.get("format") == backup.BACKUP_FORMAT
        else _data_categories(value.get("sections", {}), selected)
    )
    try:
        categories = await asyncio.to_thread(
            backup._validate_data_categories, raw_categories, target_agent_id
        )
    except (TypeError, ValueError) as err:
        raise backup.BackupError(
            f"The transfer is incomplete or corrupted: {err}"
        ) from err
    return _inspect_decoded_transfer(
        value, target_agent_id, sections=selected, validated_categories=categories
    )


_DATA_CATEGORY_KEYS = {
    SECTION_PERSISTENT_MEMORY: "memories",
    SECTION_TEMPORARY_MEMORY: "temporary_memories",
    SECTION_KNOWLEDGE: "knowledge",
    SECTION_CONVERSATION_ARCHIVE: "archive",
    SECTION_USAGE: "usage",
}


def _data_categories(
    sections: Mapping[str, Any], selected: Iterable[str]
) -> dict[str, Any]:
    return {
        key: sections[section]
        for section, key in _DATA_CATEGORY_KEYS.items()
        if section in selected
    }


def _inspect_decoded_transfer(
    value: Mapping[str, Any],
    target_agent_id: str,
    *,
    sections: Iterable[str] | None = None,
    inspect_only: bool = False,
    validated_categories: dict[str, Any] | None = None,
) -> PreparedTransfer:
    """Validate HA-aware schemas after a bounded, context-free transport read.

    File readers already verify actual bytes, decompression and manifest hashes.
    Re-encoding their decoded document on HA's loop would block unrelated work.
    """
    if value.get("format") == TRANSFER_FORMAT:
        if is_private_document(value):
            value = decode_document(value)
        return _validate_transfer_document(
            value,
            target_agent_id,
            frozenset() if inspect_only else sections,
            validated_categories=validated_categories,
        )
    if value.get("format") == backup.BACKUP_FORMAT:
        return _inspect_full_backup(
            value,
            target_agent_id,
            frozenset() if inspect_only else sections,
            validated_categories=validated_categories,
        )
    if value.get("schema") == LEGACY_AGENT_SCHEMA:
        return _inspect_legacy_setup(
            value,
            inspect_only=inspect_only
            or (sections is not None and SECTION_CONFIGURATION not in sections),
        )
    raise backup.BackupError(
        "This file is not a recognised Extended OpenAI Conversation export or backup"
    )


async def _async_validate_request_rule_function_dependencies(
    hass: HomeAssistant,
    request_rules: Mapping[str, Any],
    config: Mapping[str, Any],
    *,
    quarantine: FunctionConfigurationRepairState | None = None,
) -> None:
    """Apply canonical Request Rule Function validation to one combined target."""
    from .request_rules import request_rule_repair

    quarantined_names: set[str] = set()
    invalid: list[dict[str, Any]] = []
    if quarantine is not None:
        tools, invalid = quarantine.valid, quarantine.invalid
    else:
        try:
            tools = configured_function_tools_from_data(config)
        except HomeAssistantError, yaml.YAMLError, TypeError, ValueError:
            from .function_configuration_repair import (
                function_tools_issue,
                isolated_function_tools,
            )

            tools, issue = function_tools_issue(dict(config))
            if issue is None:
                raise
            _valid, invalid, _isolated_issue = isolated_function_tools(dict(config))
    if invalid:
        quarantined_names = {
            str(item["name"])
            for item in invalid
            if isinstance(item.get("name"), str) and item["name"]
        }
    for rule in request_rules.get("rules", []):
        if not isinstance(rule, Mapping) or request_rule_repair(rule):
            continue
        try:
            # Retain saved calls on disabled rules even if their schema changed.
            await async_validate_request_rule_functions(
                hass,
                rule,
                tools,
                quarantined_names=quarantined_names,
                allow_disabled=True,
                skip_disabled_actions=True,
                validate_inactive_argument_schema=False,
            )
        except (HomeAssistantError, ValueError) as err:
            label = rule.get("name", rule.get("id", "unnamed"))
            raise backup.BackupError(
                f"Request Rule `{label}` has an invalid Function Tool action: {err}"
            ) from err


def _copy_transfer_categories(prepared: PreparedTransfer) -> PreparedTransfer:
    """Detach data-only categories; never copy HA-aware configuration in a worker."""
    fields = (
        "memories",
        "temporary_memories",
        "knowledge",
        "archive_sessions",
        "archive_turns",
        "usage_totals",
        "usage_daily",
        "usage_requests",
        "usage_runs",
        "guest_mode_schedule",
    )
    copied = deepcopy(tuple(getattr(prepared, name) for name in fields))
    return replace(prepared, **dict(zip(fields, copied, strict=True)))


def _archive_retention_days(config: Mapping[str, Any]) -> int:
    return normalized_agent_integer(
        config, CONF_ARCHIVE_RETENTION_DAYS, DEFAULT_ARCHIVE_RETENTION_DAYS
    )


def _apply_archive_restore_retention(
    target: backup.PreparedRestore, *, now: datetime | None = None
) -> dict[str, Any]:
    """Filter only the incoming archive and count the state the restore will write."""
    days = _archive_retention_days(target.config)
    expired = archive_sessions_past_retention(
        target.archive_sessions, target.archive_turns, days, now=now
    )
    original_turns = len(target.archive_turns)
    if expired:
        target.archive_sessions = [
            session
            for session in target.archive_sessions
            if session.session_id not in expired
        ]
        target.archive_turns = [
            turn for turn in target.archive_turns if turn.session_id not in expired
        ]
        if target.archive_active is not None:
            target.archive_active = {
                key: session_id
                for key, session_id in target.archive_active.items()
                if session_id not in expired
            }
        return {
            "archive_retention": {
                "days": days,
                "expired_sessions": len(expired),
                "expired_turns": original_turns - len(target.archive_turns),
            }
        }
    return {}


def _apply_usage_restore_retention(
    target: backup.PreparedRestore, *, now: datetime | None = None
) -> dict[str, Any]:
    """Use the retained Usage lists for both review and the journaled target."""
    retention = usage_retention_policy(target.config)
    target.usage_requests, target.usage_runs, expired = retained_usage_details(
        target.usage_requests,
        target.usage_runs,
        request_days=retention["request_retention_days"],
        run_days=retention["run_retention_days"],
        now=now,
    )
    return (
        {
            "usage_retention": {
                "expired_requests": expired["deleted_requests"],
                "expired_runs": expired["deleted_runs"],
            }
        }
        if any(expired.values())
        else {}
    )


_REPLACEMENT_METRICS = {
    SECTION_REQUEST_RULES: (
        "request_rules",
        "request_rule_wording_groups",
        "request_rule_groups",
    ),
    SECTION_PERSISTENT_MEMORY: ("persistent_memories",),
    SECTION_TEMPORARY_MEMORY: (
        "temporary_memories",
        "unassigned_legacy_temporary_memories",
    ),
    SECTION_KNOWLEDGE: ("knowledge_sources",),
    SECTION_CONVERSATION_ARCHIVE: ("archive_sessions", "archive_turns"),
    SECTION_USAGE: ("usage_requests", "usage_runs"),
    SECTION_GUEST_MODE: ("guest_mode_scheduled",),
}
_USAGE_AGGREGATE_METRICS = (
    "usage_conversations",
    "usage_api_requests",
    "usage_tokens",
    "usage_days",
)


def _replacement_impact(
    current: backup.PreparedRestore,
    target: backup.PreparedRestore,
    selected: frozenset[str],
    current_usage: dict[str, int],
) -> tuple[dict[str, Any], dict[str, Any]]:
    before = {**current.summary(), **current_usage}
    after = target.summary()
    if SECTION_REQUEST_RULES in selected:
        for summary, state in ((before, current), (after, target)):
            summary["request_rule_wording_groups"] = len(
                state.request_rules.get("wording_groups", ())
            )
            summary["request_rule_groups"] = len(state.request_rules.get("groups", ()))
        after["request_rule_defaults_changed"] = current.request_rules.get(
            "defaults", DEFAULT_MATCHING
        ) != target.request_rules.get("defaults", DEFAULT_MATCHING)
    if target.replaces_usage:
        for summary, snapshot in ((before, current), (after, target)):
            totals = snapshot.usage_totals
            summary.update(
                usage_conversations=totals.conversation_count,
                usage_api_requests=totals.api_request_count,
                usage_tokens=totals.total_tokens,
                usage_days=len(snapshot.usage_daily),
            )
        before_days, after_days = current.usage_daily, target.usage_daily
        after["usage_daily_changed_days"] = sum(
            before_days.get(day) != after_days.get(day)
            for day in before_days.keys() | after_days.keys()
        )
    if SECTION_CONVERSATION_ARCHIVE in selected:
        # Local privacy markers can carry forward without a saved transcript.
        before["archive_sessions"] = sum(
            item.can_record_content for item in current.archive_sessions
        )
        after["archive_sessions"] = sum(
            item.can_record_content for item in target.archive_sessions
        )
    current_counts: dict[str, Any] = {}
    cleared: list[str] = []
    for section, metrics in _REPLACEMENT_METRICS.items():
        if section not in selected:
            continue
        current_counts.update((key, before[key]) for key in metrics)
        had_data = any(before[key] for key in metrics)
        keeps_data = any(after[key] for key in metrics)
        if section == SECTION_REQUEST_RULES:
            had_data = _has_authored_request_rules(current.request_rules)
            keeps_data = _has_authored_request_rules(target.request_rules)
        if section == SECTION_USAGE:
            if not target.replaces_usage:
                continue
            current_counts.update(
                (key, before[key]) for key in _USAGE_AGGREGATE_METRICS
            )
            # Aggregates can outlive all detail and include provider breakdowns.
            had_data |= (
                bool(current.usage_daily) or current.usage_totals != UsageTotals()
            )
            keeps_data |= (
                bool(target.usage_daily) or target.usage_totals != UsageTotals()
            )
        if had_data and not keeps_data:
            cleared.append(section)
    return after, {"current": current_counts, "cleared_sections": cleared}


def _has_authored_request_rules(state: Mapping[str, Any]) -> bool:
    wording = state.get("wording_groups")
    return bool(
        state.get("rules")
        or state.get("groups")
        or (wording and tuple(wording) != DEFAULT_WORDING_GROUPS)
        or state.get("defaults", DEFAULT_MATCHING) != DEFAULT_MATCHING
    )


def _prepared_restore_from_selection(
    current: backup.PreparedRestore,
    imported: PreparedTransfer,
    selected: frozenset[str],
    *,
    copy_categories: bool = True,
    provider: str | None = None,
    current_provider: str | None = None,
) -> tuple[backup.PreparedRestore, tuple[str, ...], tuple[str, ...]]:
    """Overlay selected replacement sections on one complete current snapshot."""

    def copy_category[T](value: T) -> T:
        return deepcopy(value) if copy_categories else value

    preserved: list[str] = []
    missing: list[str] = []

    title = current.title
    config = current.config
    if SECTION_CONFIGURATION in selected:
        title = imported.title
        if imported.raw_configuration is not None:
            raw, kept, absent = _restore_section_secrets(
                imported.raw_configuration,
                current.config,
            )
            preserved.extend(f"configuration.{path}" for path in kept)
            missing.extend(f"configuration.{path}" for path in absent)
            if absent:
                raise backup.BackupError(
                    "Cannot safely restore unavailable secrets: "
                    + ", ".join(absent[:50])
                )
            if not isinstance(raw, dict):
                raise backup.BackupError("Transferred configuration is invalid")
            config = backup.recoverable_configuration_snapshot(raw, provider=provider)
        elif imported.config is not None:
            config = deepcopy(imported.config)
        else:
            raise backup.BackupError("Transferred configuration is unavailable")
        if SECTION_CONVERSATION_ARCHIVE not in selected:
            config = preserve_unselected_archive_retention(current.config, config)
    else:
        # Carry the destination's own saved configuration through untouched.
        config = (
            deepcopy(current.config)
            if current.authoritative_config
            else backup.private_configuration_snapshot(
                current.config, provider=current_provider
            )
        )

    rules = current.request_rules
    if SECTION_REQUEST_RULES in selected:
        if imported.raw_request_rules is not None:
            raw, kept, absent = _restore_section_secrets(
                _request_rule_secret_context(imported.raw_request_rules),
                _request_rule_secret_context(current.request_rules),
            )
            preserved.extend(f"request_rules.{path}" for path in kept)
            missing.extend(f"request_rules.{path}" for path in absent)
            if absent:
                raise backup.BackupError(
                    "Cannot safely restore unavailable secrets: "
                    + ", ".join(absent[:50])
                )
            rules = RequestRules.validate_backup_data(raw)
        elif imported.request_rules is not None:
            rules = deepcopy(imported.request_rules)
        else:
            raise backup.BackupError("Transferred Request Rules are unavailable")

    target = backup.PreparedRestore(
        title=title,
        config=config,
        memories=(
            copy_category(imported.memories)
            if SECTION_PERSISTENT_MEMORY in selected and imported.memories is not None
            else current.memories
        ),
        temporary_memories=(
            copy_category(imported.temporary_memories)
            if SECTION_TEMPORARY_MEMORY in selected
            and imported.temporary_memories is not None
            else current.temporary_memories
        ),
        knowledge=(
            copy_category(imported.knowledge)
            if SECTION_KNOWLEDGE in selected and imported.knowledge is not None
            else current.knowledge
        ),
        archive_sessions=(
            copy_category(imported.archive_sessions)
            if SECTION_CONVERSATION_ARCHIVE in selected
            and imported.archive_sessions is not None
            else current.archive_sessions
        ),
        archive_turns=(
            copy_category(imported.archive_turns)
            if SECTION_CONVERSATION_ARCHIVE in selected
            and imported.archive_turns is not None
            else current.archive_turns
        ),
        usage_totals=(
            copy_category(imported.usage_totals)
            if SECTION_USAGE in selected and imported.usage_totals is not None
            else current.usage_totals
        ),
        usage_daily=(
            copy_category(imported.usage_daily)
            if SECTION_USAGE in selected and imported.usage_daily is not None
            else current.usage_daily
        ),
        usage_requests=(
            copy_category(imported.usage_requests)
            if SECTION_USAGE in selected and imported.usage_requests is not None
            else current.usage_requests
        ),
        usage_runs=(
            copy_category(imported.usage_runs)
            if SECTION_USAGE in selected and imported.usage_runs is not None
            else current.usage_runs
        ),
        guest_mode_schedule=(
            copy_category(imported.guest_mode_schedule)
            if SECTION_GUEST_MODE in selected
            else current.guest_mode_schedule
        ),
        request_rules=rules,
        created_at=imported.created_at or current.created_at,
        integration_version=imported.integration_version or current.integration_version,
        archive_active=(
            None
            if SECTION_CONVERSATION_ARCHIVE in selected
            else deepcopy(current.archive_active)
        ),
        authoritative_config=True,
    )
    return target, tuple(preserved), tuple(missing)


def _restore_data_sections(selected: Collection[str]) -> set[str]:
    """Map selected transfer sections to their durable participants."""
    return {
        key
        for key, section in (
            ("memories", SECTION_PERSISTENT_MEMORY),
            ("temporary_memories", SECTION_TEMPORARY_MEMORY),
            ("knowledge", SECTION_KNOWLEDGE),
            ("archive", SECTION_CONVERSATION_ARCHIVE),
            ("usage", SECTION_USAGE),
            ("guest_mode", SECTION_GUEST_MODE),
            ("request_rules", SECTION_REQUEST_RULES),
        )
        if section in selected
    }


def _restore_snapshot_sections(
    selected: Collection[str], *, restore_provider: bool = False
) -> frozenset[str]:
    """Include current rules when validating setup or a provider change."""
    sections = _restore_data_sections(selected)
    if restore_provider or not SETUP_SECTIONS.isdisjoint(selected):
        sections.add("request_rules")
    return frozenset(sections)


async def _current_snapshot(
    hass: HomeAssistant,
    entry: Any,
    subentry: Any,
    *,
    include_usage: bool = True,
    capture_usage_revision: bool = False,
    sections: frozenset[str] | None = None,
) -> backup.PreparedRestore:
    """Read durable current state for selective planning without mutating it."""
    try:
        from .restore_recovery import _durable_managers

        section_options: dict[str, Any] = (
            {"sections": sections} if sections is not None else {}
        )
        managers = await _durable_managers(
            hass,
            entry.entry_id,
            subentry.subentry_id,
            include_usage=include_usage,
            **section_options,
        )
    except ImportError:
        if sections is not None:
            raise
        managers = await backup._managers(hass, entry.entry_id, subentry.subentry_id)
    from .helpers import entry_api_provider

    return await backup._snapshot_for_restore(
        managers,
        subentry,
        provider=entry_api_provider(entry),
        include_usage=include_usage,
        capture_usage_revision=capture_usage_revision,
    )


async def async_materialize_restore(
    hass: HomeAssistant,
    entry: Any,
    subentry: Any,
    imported: PreparedTransfer | Any,
    *,
    sections: Iterable[str] | None = None,
    current_snapshot: backup.PreparedRestore | None = None,
    provider_connection: Mapping[str, Any] | None = None,
    archive_retention_at: datetime | None = None,
    require_existing_owners: bool = False,
    include_compatibility_warnings: bool = True,
) -> tuple[backup.PreparedRestore, dict[str, Any]]:
    """Build and validate a complete restore target from a selective transfer."""
    prepared = await async_inspect_transfer(
        imported, subentry.subentry_id, sections=sections
    )
    selected = validate_section_selection(
        sections,
        allowed=prepared.available_sections,
        default=prepared.available_sections,
    )
    from .provider_credentials import (
        async_validate_agent_provider_request,
        incompatible_provider_agent,
        validate_provider_connection,
    )

    if provider_connection is not None:
        try:
            validate_provider_connection(provider_connection)
        except HomeAssistantError as err:
            raise backup.BackupError(str(err)) from err

    data_sections = _restore_data_sections(selected)
    snapshot_sections = _restore_snapshot_sections(
        selected, restore_provider=provider_connection is not None
    )
    validates_routes = "request_rules" in snapshot_sections
    current = (
        current_snapshot
        if current_snapshot is not None
        else await _current_snapshot(
            hass,
            entry,
            subentry,
            include_usage=SECTION_USAGE in selected,
            sections=snapshot_sections,
        )
    )
    prepared = await asyncio.to_thread(_copy_transfer_categories, prepared)
    from .helpers import api_provider_from_data, entry_api_provider

    target, preserved, missing = _prepared_restore_from_selection(
        current,
        prepared,
        selected,
        copy_categories=False,
        current_provider=entry_api_provider(entry),
        provider=(
            api_provider_from_data(provider_connection)
            if provider_connection is not None
            else entry_api_provider(entry)
        ),
    )
    if missing:
        raise backup.BackupError(
            "Cannot safely restore unavailable secrets: " + ", ".join(missing[:50])
        )
    target.reassigned_user_ids = prepared.reassigned_user_ids
    target.retains_configuration = SECTION_CONFIGURATION not in selected
    if not target.retains_configuration:
        validate_voice_device_assignment_changes(hass, current.config, target.config)
    if require_existing_owners and transfer_user_scope_ids(prepared, selected):
        ownership = await async_user_scope_mapping_plan(
            hass,
            prepared,
            selected,
            archive_config=target.config,
            archive_retention_at=archive_retention_at,
        )
        if ownership["missing_source_user_ids"]:
            raise backup.BackupError(
                "This backup requires Home Assistant user ownership mapping. "
                "Use the Backup and Restore import workflow to choose owners."
            )
    from .request_rules import async_read_committed_request_rules

    provider_data = (
        provider_connection
        if provider_connection is not None
        else getattr(entry, "data", {})
    )
    from .ha_permissions import get_active_ha_context

    context = get_active_ha_context()
    user_id = context.user_id if context is not None else None
    previous_provider_data = (
        getattr(entry, "data", {}) if provider_connection is not None else None
    )
    if validates_routes:
        try:
            await async_validate_agent_provider_request(
                hass,
                "conversation",
                target.config,
                provider_data,
                rules=target.request_rules.get("rules", []),
                user_id=user_id,
                discover_ha_tools=bool(selected & SETUP_SECTIONS)
                or provider_connection is not None,
                previous_provider_data=previous_provider_data,
            )
        except HomeAssistantError as err:
            raise backup.BackupError(
                f"Restored request is incompatible with the destination provider: {str(err)[:400]}"
            ) from err
    if provider_connection is not None:
        for child_id, child in tuple(entry.subentries.items()):
            if child_id == subentry.subentry_id or child.subentry_type not in {
                "conversation",
                "ai_task_data",
            }:
                continue
            try:
                rules = (
                    await async_read_committed_request_rules(
                        hass, entry.entry_id, child_id
                    )
                    if child.subentry_type == "conversation"
                    else ()
                )
                await async_validate_agent_provider_request(
                    hass,
                    child.subentry_type,
                    child.data,
                    provider_data,
                    rules=rules,
                    user_id=user_id,
                    previous_provider_data=previous_provider_data,
                )
            except HomeAssistantError as err:
                raise backup.BackupError(
                    str(incompatible_provider_agent(child.title, err))
                ) from err
    if validates_routes:
        from .function_dependency_integrity import (
            async_validate_disappearing_identifiers,
        )

        await async_validate_disappearing_identifiers(
            hass,
            entry,
            subentry,
            current.config,
            target.config,
            get_rules=async_get_request_rules,
            retained_document=target.request_rules,
        )
        await _async_validate_request_rule_function_dependencies(
            hass, target.request_rules, target.config
        )
    preview = prepared.summary()
    if SECTION_CONFIGURATION in selected and (
        references := await async_restore_destination_references(hass, target.config)
    ):
        preview["destination_references"] = references
    if include_compatibility_warnings and not SETUP_SECTIONS.isdisjoint(selected):
        from .restore_references import async_restore_compatibility_warnings

        warnings = await async_restore_compatibility_warnings(
            hass,
            target.config if SECTION_CONFIGURATION in selected else None,
            target.request_rules if SECTION_REQUEST_RULES in selected else None,
            user_id=user_id,
            subentry_id=subentry.subentry_id,
        )
        if warnings:
            preview["compatibility_warnings"] = warnings
    preview.update(
        {
            "selected_sections": [
                section for section in SECTION_ORDER if section in selected
            ],
            "preserved_sensitive_fields": list(preserved[:50]),
            "preserved_sensitive_field_count": len(preserved),
            "missing_sensitive_fields": list(missing[:50]),
            "missing_sensitive_field_count": len(missing),
            "target_title": target.title,
        }
    )
    if SECTION_CONVERSATION_ARCHIVE in selected:
        preview.update(
            await asyncio.to_thread(
                _apply_archive_restore_retention, target, now=archive_retention_at
            )
        )
    target.preserve_retained_continuity = (
        bool(selected)
        and selected <= {SECTION_KNOWLEDGE, SECTION_USAGE}
        and provider_connection is None
    )
    target.replaces_usage = SECTION_USAGE in selected
    # Applying different retention settings can prune stored Usage details.
    if SECTION_CONFIGURATION in selected and effective_usage_retention(
        target.config
    ) != effective_usage_retention(current.config):
        data_sections.add("usage")
    if SECTION_CONFIGURATION in selected and SECTION_USAGE not in selected:
        shortened = shortened_usage_retention(current.config, target.config)
        if shortened:
            preview["shortened_usage_retention"] = shortened
    current_usage: dict[str, int] = {}
    impact_sections = selected
    if "usage" in data_sections:
        if not current.usage_snapshotted:
            # A configuration-only restore can still change Usage retention.
            # At that point it needs the same intact rollback data as an import.
            from .usage import UsageManager, async_get_durable_usage

            usage = await async_get_durable_usage(
                hass, entry.entry_id, subentry.subentry_id
            )
            usage_data = await usage.async_backup_data()
            if SECTION_USAGE not in selected:
                (
                    target.usage_totals,
                    target.usage_daily,
                    target.usage_requests,
                    target.usage_runs,
                ) = await asyncio.to_thread(
                    UsageManager.validate_backup_data, usage_data, subentry.subentry_id
                )
                current_usage = {
                    "usage_requests": len(target.usage_requests),
                    "usage_runs": len(target.usage_runs),
                }
        usage_preview = await asyncio.to_thread(
            _apply_usage_restore_retention, target, now=archive_retention_at
        )
        preview.update(usage_preview)
        if usage_preview:
            impact_sections = selected | {SECTION_USAGE}
    counts, impact = await asyncio.to_thread(
        _replacement_impact, current, target, impact_sections, current_usage
    )
    for metrics in _REPLACEMENT_METRICS.values():
        for key in metrics:
            if key in impact["current"]:
                preview[key] = counts[key]
            else:
                preview.pop(key, None)
    preview["configuration"] = SECTION_CONFIGURATION in selected
    if preview["configuration"]:
        require_read_only_restore(hass, entry, subentry, target.config)
        if read_only_enabled(target.config):
            preview["read_only"] = True
        if (
            target.config.get(CONF_CAMERA_INSPECTION) is True
            and subentry.data.get(CONF_CAMERA_INSPECTION) is not True
        ):
            preview["enables_camera_inspection"] = True
        preview["shortcut_creation"] = {
            "current": shortcut_grant_summary(subentry.data),
            "restored": shortcut_grant_summary(target.config),
        }
    for key in _USAGE_AGGREGATE_METRICS:
        if key in impact["current"]:
            preview[key] = counts[key]
    if target.replaces_usage:
        preview["usage_daily_changed_days"] = counts["usage_daily_changed_days"]
    if SECTION_REQUEST_RULES in selected:
        preview["request_rule_defaults_changed"] = counts[
            "request_rule_defaults_changed"
        ]
    preview["replacement_impact"] = impact
    target.journaled_sections = frozenset(data_sections)
    target.validates_provider_routes = validates_routes
    return target, preview


async def async_restore_transfer(
    hass: HomeAssistant,
    entry: Any,
    subentry: Any,
    imported: PreparedTransfer | Any,
    *,
    sections: Iterable[str] | None = None,
    precondition: Callable[[], Awaitable[None]] | None = None,
    provider_connection: dict[str, Any] | None = None,
    expected_provider_data: dict[str, Any] | None = None,
    confirm_retention: bool = False,
    confirm_destination_references: bool = False,
    expected_destination_reference_revision: str | None = None,
    require_existing_owners: bool = False,
    archive_retention_at: datetime | None = None,
) -> dict[str, Any]:
    """Preserve unselected state and commit under one shielded exclusive lease."""
    from homeassistant.config_entries import ConfigEntryState

    from .agent_maintenance import (
        _async_run_exclusive_operation,
        get_agent_maintenance_gate,
    )
    from .provider_credentials import request_provider_reload_after_update
    from .restore_recovery import (
        async_finish_restore_reload,
        async_restore_backup_recoverably,
        require_new_restore_ready,
    )

    async def restore_exclusively_owned() -> dict[str, Any]:
        # Check admission before the upload precondition can consume its session.
        require_new_restore_ready(hass, entry.entry_id)
        if precondition is not None:
            await precondition()
        if (
            provider_connection is not None
            and dict(entry.data) != expected_provider_data
        ):
            raise backup.BackupError(
                "The provider connection changed after preview; preview again"
            )
        provider_options: dict[str, Any] = (
            {"provider_connection": provider_connection}
            if provider_connection is not None
            else {}
        )
        target, preview = await async_materialize_restore(
            hass,
            entry,
            subentry,
            imported,
            sections=sections,
            archive_retention_at=archive_retention_at,
            require_existing_owners=require_existing_owners,
            include_compatibility_warnings=False,
            **provider_options,
        )
        references = preview.get("destination_references", {})
        if (
            expected_destination_reference_revision is not None
            and references.get("revision", "")
            != expected_destination_reference_revision
        ):
            raise backup.BackupError(
                "Destination references changed after preview; preview again"
            )
        if (
            references.get("requires_acknowledgement")
            and not confirm_destination_references
        ):
            raise backup.BackupError(CONFIRM_DESTINATION_REFERENCES)
        if preview.get("shortened_usage_retention") and not confirm_retention:
            raise backup.BackupError(CONFIRM_SHORTER_USAGE_RETENTION)
        # Exclusivity already covers the destination snapshot. Call the journaled
        # inner restore directly: the public backup wrapper would reacquire this
        # non-reentrant gate. Lock order remains maintenance gate -> backup lock.
        restore_options: dict[str, Any] = (
            {"provider_data": provider_connection}
            if provider_connection is not None
            else {}
        )
        result = await async_restore_backup_recoverably(
            hass,
            entry,
            subentry,
            target,
            **restore_options,
        )
        if provider_connection is not None:
            from .provider_errors import forget_superseded_rejection

            forget_superseded_rejection(hass, entry)
            result["provider_connection_restored"] = True
        return {**result, "transfer": preview}

    async def finish_restore() -> None:
        await async_finish_restore_reload(hass, entry, subentry)
        if (
            provider_connection is not None
            and entry.state is not ConfigEntryState.LOADED
        ):
            with after_confirmed_mutation(
                "The provider connection was restored, but Home Assistant could not "
                "schedule a reload. Reload the integration before using it."
            ):
                request_provider_reload_after_update(
                    hass, entry, entry.state, changed=True, retry_unchanged=True
                )

    gate = get_agent_maintenance_gate(hass, entry.entry_id, subentry.subentry_id)
    return await _async_run_exclusive_operation(
        gate, restore_exclusively_owned, after_release=finish_restore
    )


def inspection_for_frontend(prepared: PreparedTransfer) -> dict[str, Any]:
    """Return stable inspection metadata before a target-specific preview."""
    return {
        "valid": True,
        "title": prepared.title,
        "source_kind": prepared.source_kind,
        "mode": prepared.mode,
        "available_sections": [
            section
            for section in SECTION_ORDER
            if section in prepared.available_sections
        ],
        "summary": prepared.summary(),
        "can_create_new_agent": prepared.available_sections.issubset(SETUP_SECTIONS)
        and SECTION_CONFIGURATION in prepared.available_sections,
    }
