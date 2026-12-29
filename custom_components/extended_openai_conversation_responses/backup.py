"""Versioned, per-agent disaster-recovery backups."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass
import json
import logging
from pathlib import Path
import re
from typing import Any, cast

import yaml

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .agent_config import (
    agent_config_snapshot,
    normalize_agent_config,
    normalize_persisted_agent_config,
    project_agent_config_transfer,
    validate_agent_title,
    validate_serialized_configuration_unicode,
)
from .agent_maintenance import (
    _async_run_exclusive_operation,
    get_agent_maintenance_gate,
)
from .backup_input import (
    BackupInputLimit,
    check_decoded_structure,
    check_json_structure,
)
from .bounded_json import (
    JSONBudgetExceeded,
    bounded_json_dumps,
    check_redaction_budget,
    check_utf8_budget,
    iter_bounded_json,
)
from .const import CONF_FUNCTION_GROUPS, CONF_FUNCTION_TOOLS, DOMAIN
from .conversation_archive import (
    ArchiveSession,
    ArchiveTurn,
    ConversationArchive as ConversationArchive,
    async_get_archive,
)
from .function_yaml import json_safe_function_fields
from .guest_mode import GuestModeManager, GuestModeSchedule, async_get_guest_mode
from .knowledge import KnowledgeLibrary, KnowledgeSource, async_get_knowledge
from .memory import MemoryRecord, PersistentMemory, async_get_memory
from .private_backup import (
    PRIVATE_BACKUP_VERSION,
    DecodedPrivateDocument,
    decode_document,
    encode_document,
)
from .record_timestamps import parse_datetime
from .request_rules import RequestRules, async_get_request_rules
from .secret_redaction import redact_secrets, restore_redacted_secrets
from .strict_json import check_document_unicode, finite_json_loads
from .temporary_memory import (
    TemporaryMemory,
    TemporaryMemoryRecord,
    async_get_temporary_memory,
    temporary_memory_record_counts,
)
from .usage import (
    UsageManager,
    UsageRequest,
    UsageRun,
    UsageTotals as UsageTotals,
    async_get_usage,
)
from .yaml_serialization import (
    InvalidSerializedUnicode,
    SerializedDocumentLimit,
    load_authored_config,
)

type ValidatedUsage = tuple[
    UsageTotals, dict[str, dict[str, Any]], list[UsageRequest], list[UsageRun]
]

BACKUP_FORMAT = "extended_openai_conversation_backup"
BACKUP_VERSION = 5
# The management UI uses the chunked transfer path for large files. Keep validation
# bounded even when a document was reconstructed from many small WebSocket frames.
# A whole Knowledge Library can use up to 500 * 100,000 characters. JSON
# can use six bytes per character for escaped control characters, plus metadata.
MAX_BACKUP_BYTES = 320 * 1024 * 1024
# The old one-message JSON transport remains for API compatibility only. It must
# never grow into a WebSocket frame large enough to destabilize Home Assistant.
MAX_LEGACY_EXPORT_BYTES = 16 * 1024 * 1024
_BACKUP_LOCKS = f"{DOMAIN}.backup_locks"
_IMPORT_ADMISSION = f"{DOMAIN}.backup_import_admission"
_MAX_ACTIVE_IMPORTS = 1
_LOGGER = logging.getLogger(__name__)


class BackupError(HomeAssistantError):
    """A safe, user-facing backup validation or restore error."""


class BackupImportPermit:
    """Keep a permit until both the caller and its detached worker settle."""

    def __init__(self, semaphore: asyncio.BoundedSemaphore) -> None:
        self._semaphore = semaphore
        self._owners = 1

    def retain_until(self, task: asyncio.Future[Any]) -> None:
        self._owners += 1
        task.add_done_callback(self.release)

    def release(self, _task: asyncio.Future[Any] | None = None) -> None:
        self._owners -= 1
        if not self._owners:
            self._semaphore.release()


@asynccontextmanager
async def async_backup_import_admission(
    hass: HomeAssistant,
) -> AsyncIterator[BackupImportPermit]:
    """Bound overlapping import decoding and materialization for this HA."""
    semaphore = hass.data.setdefault(
        _IMPORT_ADMISSION, asyncio.BoundedSemaphore(_MAX_ACTIVE_IMPORTS)
    )
    if semaphore.locked():
        raise BackupError("Other backup imports are in progress; retry shortly")
    await semaphore.acquire()
    permit = BackupImportPermit(semaphore)
    try:
        yield permit
    finally:
        permit.release()


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentDataParticipants:
    """Named agent data sources or targets, selected by their acquisition path.

    Backup uses the effective Usage manager. Restore loads the durable manager
    when its transaction includes Usage.
    """

    memory: PersistentMemory | None = None
    temporary: TemporaryMemory | None = None
    knowledge: KnowledgeLibrary | None = None
    archive: ConversationArchive | None = None
    usage: UsageManager | None = None
    guest_mode: GuestModeManager | None = None
    request_rules: RequestRules | None = None


@dataclass(slots=True)
class PreparedRestore:
    """Fully validated replacement data."""

    title: str
    config: dict[str, Any]
    memories: list[MemoryRecord]
    temporary_memories: list[TemporaryMemoryRecord]
    knowledge: list[KnowledgeSource]
    archive_sessions: list[ArchiveSession]
    archive_turns: list[ArchiveTurn]
    usage_totals: UsageTotals
    usage_daily: dict[str, dict[str, Any]]
    usage_requests: list[UsageRequest]
    usage_runs: list[UsageRun]
    guest_mode_schedule: GuestModeSchedule | None
    request_rules: dict[str, Any]
    created_at: str
    integration_version: str
    # Same-agent recovery only; portable archive imports deliberately have none.
    archive_active: dict[str, str] | None = None
    # Internal provenance, never accepted as an import-document switch.
    authoritative_config: bool = False
    retains_configuration: bool = False
    # Live transfer precondition only. Recovery must honor the journal decision.
    reassigned_user_ids: frozenset[str] = frozenset()
    # Live Knowledge and Usage restores may retain untouched conversation state.
    # Deliberately absent from journal/portable documents: recovery resets safely.
    preserve_retained_continuity: bool = False
    # A retention-only rewrite of durable Usage does not replace live accounting.
    replaces_usage: bool = True
    # None preserves the full-replacement semantics of legacy journals.
    journaled_sections: frozenset[str] | None = None
    # Selective planning may omit Usage until configuration changes require it.
    usage_snapshotted: bool = True
    # Destination preview only, captured before export retention filtering.
    usage_revision: str | None = None
    # Runtime admission is a dependency only when the restore changes routing inputs.
    validates_provider_routes: bool = True
    # The verified outer journal is authoritative for partition writes during
    # this restore. Never accepted from a portable document.
    archive_disk_backed: bool = False

    def restores(self, section: str) -> bool:
        return self.journaled_sections is None or section in self.journaled_sections

    def summary(self) -> dict[str, Any]:
        active_temporary, unassigned_temporary = temporary_memory_record_counts(
            self.temporary_memories
        )
        return {
            "configuration": True,
            "persistent_memories": len(self.memories),
            "temporary_memories": active_temporary,
            "unassigned_legacy_temporary_memories": unassigned_temporary,
            "knowledge_sources": len(self.knowledge),
            "archive_sessions": len(self.archive_sessions),
            "archive_turns": len(self.archive_turns),
            "usage_requests": len(self.usage_requests),
            "usage_runs": len(self.usage_runs),
            "guest_mode_scheduled": self.guest_mode_schedule is not None,
            "request_rules": len(self.request_rules["rules"]),
            "created_at": self.created_at,
            "integration_version": self.integration_version,
        }


def _integration_version() -> str:
    manifest = json.loads((Path(__file__).parent / "manifest.json").read_text("utf-8"))
    return str(manifest["version"])


def _safe_configuration(value: Any, *, schema: bool = False) -> Any:
    """Redact credential values while preserving the exported object shape."""
    return redact_secrets(value, schema=schema)


def _configuration_snapshot_preserving_quarantine(
    data: Any,
    *,
    frontend_shape: bool,
    persisted_source: bool = True,
    provider: str | None = None,
) -> dict[str, Any]:
    """Normalize known config without discarding opaque later-version fields."""
    raw = dict(data)
    from .agent_config import AGENT_CONFIG_FIELDS

    known = {key: value for key, value in raw.items() if key in AGENT_CONFIG_FIELDS}

    def normalize(value: dict[str, Any], *, decoded: bool = False) -> dict[str, Any]:
        if frontend_shape:
            return agent_config_snapshot(
                value, preparsed_function_tools=decoded, provider=provider
            )
        if persisted_source and not decoded:
            return normalize_persisted_agent_config(value, provider=provider)
        # A backup is also a repair path for older inactive Skill selections.
        # All other scalar, Function and permission validation remains strict.
        return normalize_agent_config(
            value,
            allow_unavailable_skills=True,
            allow_legacy_usage_retention=persisted_source,
            previous_voice_config=value,
            provider=provider,
        )

    try:
        snapshot = normalize(known)
    except HomeAssistantError, yaml.YAMLError, TypeError, ValueError:
        # Backup/import is a recovery boundary: tolerate only a Function Tool/Group
        # validation failure. Normalize every unrelated field strictly using a
        # safe Function projection, then put the original persisted Function
        # Tool/Group values back so the user can repair them after restore.
        from .function_configuration_repair import function_configuration_repair_state

        state = function_configuration_repair_state(raw)
        if state is None:
            raise
        safe = {
            **known,
            CONF_FUNCTION_TOOLS: state.valid,
            CONF_FUNCTION_GROUPS: state.groups,
        }
        snapshot = normalize(safe, decoded=True)
        for key in (CONF_FUNCTION_TOOLS, CONF_FUNCTION_GROUPS):
            if key in raw:
                snapshot[key] = deepcopy(raw[key])
                if frontend_shape and isinstance(snapshot[key], str):
                    # Redaction must see mappings, including quarantined siblings.
                    try:
                        snapshot[key] = load_authored_config(snapshot[key])
                    except yaml.YAMLError as err:
                        raise BackupError(
                            "Repair malformed Function YAML before exporting configuration"
                        ) from err
            else:
                snapshot.pop(key, None)
    projected = project_agent_config_transfer(raw, snapshot, preserve_unknown=True)
    return json_safe_function_fields(projected) if frontend_shape else projected


def export_configuration_snapshot(
    data: Any, *, provider: str | None = None
) -> dict[str, Any]:
    """Return the backup/export projection, preserving quarantined Function fields."""
    return _configuration_snapshot_preserving_quarantine(
        data, frontend_shape=True, provider=provider
    )


def recoverable_configuration_snapshot(
    data: Any, *, provider: str | None = None
) -> dict[str, Any]:
    """Return persistence-shaped validated config that retains quarantined Functions."""
    return _configuration_snapshot_preserving_quarantine(
        data, frontend_shape=False, persisted_source=False, provider=provider
    )


def private_configuration_snapshot(
    data: Any, *, provider: str | None = None
) -> dict[str, Any]:
    """Return directly persistable recovery config, retaining opaque malformed YAML."""
    return _configuration_snapshot_preserving_quarantine(
        data, frontend_shape=False, provider=provider
    )


def source_api_provider(document: Mapping[str, Any]) -> str | None:
    """Use a known private source connection; providerless exports stay unknown."""
    connection = document.get("provider_connection")
    if not isinstance(connection, Mapping) or not connection:
        return None
    from .helpers import api_provider_from_data

    return api_provider_from_data(connection)


def _backup_lock(hass: HomeAssistant, entry_id: str, subentry_id: str) -> asyncio.Lock:
    locks = cast(
        dict[tuple[str, str], asyncio.Lock], hass.data.setdefault(_BACKUP_LOCKS, {})
    )
    return locks.setdefault((entry_id, subentry_id), asyncio.Lock())


async def async_collect_backup_snapshot(
    hass: HomeAssistant, entry: Any, subentry: Any
) -> dict[str, Any]:
    """Collect mutable agent state into one local snapshot."""
    get_agent_maintenance_gate(
        hass, entry.entry_id, subentry.subentry_id
    ).require_available()

    participants = await _managers(hass, entry.entry_id, subentry.subentry_id)
    assert participants.usage is not None
    assert participants.memory is not None
    assert participants.temporary is not None
    assert participants.knowledge is not None
    assert participants.archive is not None
    assert participants.guest_mode is not None
    assert participants.request_rules is not None
    config_snapshot = deepcopy(dict(subentry.data))
    return DecodedPrivateDocument(
        {
            "format": BACKUP_FORMAT,
            "version": PRIVATE_BACKUP_VERSION,
            "created_at": dt_util.utcnow().isoformat(),
            "integration_version": await asyncio.to_thread(_integration_version),
            "provider_connection": deepcopy(dict(getattr(entry, "data", {}))),
            "agent": {
                "title": subentry.title,
                "source_entry_id": entry.entry_id,
                "source_subentry_id": subentry.subentry_id,
                "config": config_snapshot,
            },
            "memories": await participants.memory.async_backup_data(),
            "temporary_memories": await participants.temporary.async_backup_data(),
            "knowledge": await participants.knowledge.async_backup_data(),
            "archive": await participants.archive.async_backup_data(),
            "usage": await participants.usage.async_backup_data(),
            "guest_mode": await participants.guest_mode.async_backup_data(),
            "request_rules": await participants.request_rules.async_backup_data(),
        }
    )


def finalize_backup_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Serialize private v6 data; retain the redacted semantics of legacy versions."""
    try:
        check_redaction_budget(snapshot, MAX_LEGACY_EXPORT_BYTES)
    except JSONBudgetExceeded as err:
        raise BackupError(
            "This backup is too large for the legacy one-message JSON export; "
            "use the full backup transfer interface"
        ) from err
    document = (
        _encode_private_export(snapshot)
        if snapshot.get("version") == PRIVATE_BACKUP_VERSION
        else {
            **snapshot,
            "agent": {
                **snapshot["agent"],
                "config": _safe_configuration(snapshot["agent"]["config"]),
            },
            "request_rules": _safe_configuration(snapshot["request_rules"]),
        }
    )
    try:
        _validate_export_wire(document)
        if snapshot.get("version") != PRIVATE_BACKUP_VERSION:
            _validate_backup_configuration_unicode(document)
        serialized = bounded_json_dumps(document, MAX_LEGACY_EXPORT_BYTES)
        check_json_structure(serialized)
    except BackupInputLimit as err:
        raise BackupError(str(err)) from None
    except JSONBudgetExceeded as err:
        raise BackupError(
            "This backup is too large for the legacy one-message JSON export; "
            "use the full backup transfer interface"
        ) from err
    title = str(document["agent"]["title"])
    safe_title = re.sub(r"[^a-z0-9]+", "-", title.casefold()).strip("-")
    created_at = str(document["created_at"])
    date = created_at[:10]
    return {
        "document": document,
        "json": serialized,
        "filename": f"{safe_title or 'conversation-agent'}-full-backup-{date}.json",
    }


async def async_create_backup(
    hass: HomeAssistant, entry: Any, subentry: Any
) -> dict[str, Any]:
    """Collect a private, JSON-compatible snapshot of one agent."""
    async with get_agent_maintenance_gate(
        hass, entry.entry_id, subentry.subentry_id
    ).exclusive():
        snapshot = await async_collect_backup_snapshot(hass, entry, subentry)
    from .transfer import async_validate_export_snapshot

    await async_validate_export_snapshot(snapshot, subentry.subentry_id)
    return await asyncio.to_thread(finalize_backup_snapshot, snapshot)


def inspect_backup(
    value: Any,
    target_agent_id: str,
    *,
    max_bytes: int = MAX_LEGACY_EXPORT_BYTES,
    private_journal: bool = False,
    header_only: bool = False,
    provider: str | None = None,
) -> PreparedRestore:
    """Parse and validate every category without mutating agent state."""
    if isinstance(value, PreparedRestore):
        return value
    return _inspect_decoded_backup(
        _decode_backup_document(value, max_bytes, private_journal=private_journal),
        target_agent_id,
        private_journal=private_journal,
        header_only=header_only,
        provider=provider,
    )


async def async_inspect_backup(
    value: Any,
    target_agent_id: str,
    *,
    max_bytes: int | None = None,
    private_journal: bool = False,
    provider: str | None = None,
    preserve_configuration: bool = False,
) -> PreparedRestore:
    """Process bounded JSON and bulk categories off-loop; retain HA-aware schema context."""
    if isinstance(value, PreparedRestore):
        return value
    document = await asyncio.to_thread(
        _decode_backup_document,
        value,
        MAX_LEGACY_EXPORT_BYTES if max_bytes is None else max_bytes,
        private_journal=private_journal,
    )
    # Check the envelope before accessing its potentially large Usage section.
    _inspect_decoded_backup(
        document, target_agent_id, private_journal=private_journal, header_only=True
    )
    try:
        categories = await asyncio.to_thread(
            _validate_data_categories,
            document,
            target_agent_id,
            private_journal=private_journal,
        )
    except (TypeError, ValueError) as err:
        raise BackupError(f"The backup is incomplete or corrupted: {err}") from err
    return _inspect_decoded_backup(
        document,
        target_agent_id,
        private_journal=private_journal,
        validated_categories=categories,
        provider=provider,
        preserve_configuration=preserve_configuration,
    )


def _validate_data_categories(
    value: Mapping[str, Any], target_agent_id: str, *, private_journal: bool = False
) -> dict[str, Any]:
    """Validate selected, context-free categories without accessing manager state."""
    result: dict[str, Any] = {}
    for key, validator in (
        ("memories", PersistentMemory.validate_backup_data),
        ("temporary_memories", TemporaryMemory.validate_backup_data),
        ("knowledge", KnowledgeLibrary.validate_backup_data),
    ):
        if key in value:
            result[key] = validator(value[key])
    if "archive" in value:
        archive_data = value["archive"]
        has_active = (
            private_journal
            and isinstance(archive_data, dict)
            and "active" in archive_data
        )
        active = None
        if has_active:
            archive_data = dict(archive_data)
            active = archive_data.pop("active")
        sessions, turns = ConversationArchive.validate_backup_data(
            archive_data, target_agent_id, local_recovery=has_active
        )
        bindings = (
            ConversationArchive.validate_recovery_bindings(active, sessions)
            if has_active
            else None
        )
        result["archive"] = sessions, turns, bindings
    if "usage" in value:
        result["usage"] = UsageManager.validate_backup_data(
            value["usage"], target_agent_id
        )
    return result


def _decode_backup_document(
    value: Any, max_bytes: int, *, private_journal: bool = False
) -> dict[str, Any]:
    """Perform only context-free JSON processing and transport size checks."""
    if isinstance(value, DecodedPrivateDocument):
        _validate_import_unicode(value)
        if not private_journal:
            _validate_import_structure(value)
            _validate_backup_configuration_unicode(value)
        return value
    if (
        isinstance(max_bytes, bool)
        or not isinstance(max_bytes, int)
        or max_bytes < 1
        or max_bytes > MAX_BACKUP_BYTES
    ):
        raise ValueError("Backup validation byte limit is invalid")
    limit_mb = max_bytes // (1024 * 1024)
    if isinstance(value, str):
        try:
            check_utf8_budget(value, max_bytes)
        except JSONBudgetExceeded as err:
            raise BackupError(
                f"The backup exceeds the {limit_mb} MB safety limit"
            ) from err
        except UnicodeError as err:
            raise BackupError("The backup contains malformed Unicode") from err
        try:
            check_json_structure(value)
            value = finite_json_loads(value, reject_duplicate_keys=True)
        except BackupInputLimit as err:
            raise BackupError(str(err)) from None
        except ValueError, RecursionError:
            raise BackupError("The backup is incomplete or corrupted") from None
        _validate_import_unicode(value)
    else:
        try:
            _validate_import_structure(value)
            for _chunk in iter_bounded_json(value, max_bytes):
                pass
        except JSONBudgetExceeded as err:
            raise BackupError(
                f"The backup exceeds the {limit_mb} MB safety limit"
            ) from err
        except UnicodeError as err:
            raise BackupError("The backup contains malformed Unicode") from err
        except (TypeError, ValueError) as err:
            raise BackupError("The backup is incomplete or corrupted") from err
    if not isinstance(value, dict):
        raise BackupError("This file is not an Extended OpenAI Conversation backup")
    version = value.get("version")
    try:
        document = (
            decode_document(value)
            if type(version) is int and version == PRIVATE_BACKUP_VERSION
            else value
        )
    except (ValueError, TypeError, KeyError, yaml.YAMLError) as err:
        raise BackupError("The private backup encoding is invalid") from err
    if document is not value:
        _validate_import_structure(document)
    if not private_journal:
        _validate_backup_configuration_unicode(document)
    return document


def _validate_import_unicode(value: Any) -> None:
    try:
        check_document_unicode(value)
    except ValueError as err:
        raise BackupError(str(err)) from None


def _validate_import_structure(value: Any) -> None:
    try:
        check_decoded_structure(value)
    except BackupInputLimit as err:
        raise BackupError(str(err)) from None


def _validate_export_wire(value: Any) -> None:
    """Reject values a strict JSON reader would reject or reinterpret."""
    try:
        check_decoded_structure(value, json_wire=True)
    except ValueError as err:
        raise BackupError(str(err)) from None


def _encode_private_export(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Check the same decoded structure that an import must admit."""
    _validate_import_structure(snapshot)
    sections = snapshot.get("sections")
    if isinstance(sections, Mapping):
        _validate_configuration_unicode(sections.get("configuration"))
    else:
        _validate_backup_configuration_unicode(snapshot)
    try:
        return encode_document(snapshot)
    except SerializedDocumentLimit:
        raise BackupError(
            "The backup configuration or Request Rules exceed the YAML safety limit"
        ) from None
    except InvalidSerializedUnicode as err:
        raise BackupError(str(err)) from None
    except ValueError, TypeError, KeyError, yaml.YAMLError:
        raise BackupError(
            "The private backup configuration could not be encoded"
        ) from None


def _validate_backup_configuration_unicode(document: Mapping[str, Any]) -> None:
    agent = document.get("agent")
    if isinstance(agent, Mapping):
        _validate_configuration_unicode(agent.get("config"))


def _validate_configuration_unicode(config: Any) -> None:
    try:
        validate_serialized_configuration_unicode(config)
    except InvalidSerializedUnicode as err:
        raise BackupError(str(err)) from None


def _inspect_decoded_backup(
    value: dict[str, Any],
    target_agent_id: str,
    *,
    private_journal: bool = False,
    header_only: bool = False,
    provider: str | None = None,
    validated_categories: dict[str, Any] | None = None,
    preserve_configuration: bool = False,
) -> PreparedRestore:
    """Validate the decoded envelope and categories, including HA-aware schemas."""
    if value.get("format") != BACKUP_FORMAT:
        raise BackupError("This file is not an Extended OpenAI Conversation backup")
    version = value.get("version")
    if type(version) is not int or version not in {
        1,
        2,
        3,
        4,
        BACKUP_VERSION,
        PRIVATE_BACKUP_VERSION,
    }:
        if type(version) is int and version > BACKUP_VERSION:
            raise BackupError(
                "This backup was created using a newer unsupported backup format"
            )
        raise BackupError("This backup uses an unsupported backup format version")
    expected = {
        "format",
        "version",
        "created_at",
        "integration_version",
        "agent",
        "memories",
        "temporary_memories",
        "knowledge",
        "archive",
        "usage",
    }
    required = expected | ({"request_rules"} if version >= 3 else set())
    allowed = required | ({"guest_mode"} if version >= 2 else set())
    if version == PRIVATE_BACKUP_VERSION:
        allowed.add("provider_connection")
    # Version 4 contained one retired feature section. Ignore only that legacy
    # payload while retaining strict validation for every other top-level section.
    unexpected = set(value) - allowed
    if version == 4 and unexpected == {"protected_actions"}:
        allowed |= unexpected
    if not required.issubset(value) or not set(value).issubset(allowed):
        raise BackupError("The backup is incomplete or corrupted")
    created_at = value["created_at"]
    integration_version = value["integration_version"]
    if (
        not isinstance(created_at, str)
        or parse_datetime(created_at) is None
        or not isinstance(integration_version, str)
        or not integration_version
    ):
        raise BackupError("The backup metadata is invalid")
    agent = value["agent"]
    if not isinstance(agent, dict) or set(agent) != {
        "title",
        "source_entry_id",
        "source_subentry_id",
        "config",
    }:
        raise BackupError("The agent configuration is incomplete or corrupted")
    try:
        title = validate_agent_title(agent["title"])
    except HomeAssistantError as err:
        raise BackupError("The backed-up agent name is invalid") from err
    if not isinstance(agent["source_entry_id"], str) or not isinstance(
        agent["source_subentry_id"], str
    ):
        raise BackupError("The backup agent identity is invalid")
    if header_only:
        # Transport inspection needs the envelope before a user selects sections.
        # These placeholders must never be committed as a restore target.
        return PreparedRestore(
            title,
            {},
            [],
            [],
            [],
            [],
            [],
            UsageTotals(),
            {},
            [],
            [],
            None,
            {},
            created_at,
            integration_version,
        )
    try:
        if version == PRIVATE_BACKUP_VERSION and not private_journal:
            value = decode_document(value)
            agent = value["agent"]
        raw_config = (
            deepcopy(agent["config"])
            if private_journal or version == PRIVATE_BACKUP_VERSION
            else restore_redacted_secrets(agent["config"])
        )
        if not isinstance(raw_config, dict):
            raise ValueError("agent config must be an object")
        config = (
            deepcopy(raw_config)
            if private_journal or version == PRIVATE_BACKUP_VERSION
            else recoverable_configuration_snapshot(
                raw_config,
                provider=provider
                if provider is not None
                else source_api_provider(value),
            )
        )
        if (private_journal or version == PRIVATE_BACKUP_VERSION) and not (
            private_journal and preserve_configuration
        ):
            # Validate an effective projection, never replace authoritative
            # private source with reserialized YAML or injected defaults.
            private_configuration_snapshot(
                raw_config,
                provider=provider
                if provider is not None
                else source_api_provider(value),
            )
        categories = (
            validated_categories
            if validated_categories is not None
            else _validate_data_categories(
                value, target_agent_id, private_journal=private_journal
            )
        )
        memories = categories["memories"]
        temporary_memories = categories["temporary_memories"]
        knowledge = categories["knowledge"]
        archive_sessions, archive_turns, archive_active = categories["archive"]
        usage_totals, usage_daily, usage_requests, usage_runs = categories["usage"]
        guest_mode_schedule = (
            GuestModeManager.validate_backup_data(value["guest_mode"])
            if version >= 2 and "guest_mode" in value
            else None
        )
        request_rules = RequestRules.validate_backup_data(
            deepcopy(value.get("request_rules", {"defaults": {}, "rules": []}))
            if private_journal or version == PRIVATE_BACKUP_VERSION
            else restore_redacted_secrets(
                value.get("request_rules", {"defaults": {}, "rules": []})
            )
        )
    except (HomeAssistantError, yaml.YAMLError, TypeError, ValueError) as err:
        raise BackupError(f"The backup is incomplete or corrupted: {err}") from err
    return PreparedRestore(
        title,
        config,
        memories,
        temporary_memories,
        knowledge,
        archive_sessions,
        archive_turns,
        usage_totals,
        usage_daily,
        usage_requests,
        usage_runs,
        guest_mode_schedule,
        request_rules,
        created_at,
        integration_version,
        archive_active=archive_active,
        authoritative_config=private_journal or version == PRIVATE_BACKUP_VERSION,
    )


async def async_restore_backup(
    hass: HomeAssistant,
    entry: Any,
    subentry: Any,
    value: Any,
    *,
    require_existing_owners: bool = False,
    confirm_destination_references: bool = False,
) -> dict[str, Any]:
    """Replace all durable categories, rolling back if a commit step fails."""
    from .restore_recovery import (
        async_finish_restore_reload,
        async_restore_backup_recoverably,
    )

    gate = get_agent_maintenance_gate(hass, entry.entry_id, subentry.subentry_id)
    ownership_options: dict[str, Any] = (
        {"require_existing_owners": True} if require_existing_owners else {}
    )
    if confirm_destination_references:
        ownership_options["confirm_destination_references"] = True
    return await _async_run_exclusive_operation(
        gate,
        lambda: async_restore_backup_recoverably(
            hass, entry, subentry, value, **ownership_options
        ),
        after_release=lambda: async_finish_restore_reload(hass, entry, subentry),
    )


async def _managers(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> AgentDataParticipants:
    """Read ordinary backup sources, including best-available Usage state."""
    return AgentDataParticipants(
        memory=await async_get_memory(hass, entry_id, subentry_id),
        temporary=await async_get_temporary_memory(hass, entry_id, subentry_id),
        knowledge=await async_get_knowledge(hass, entry_id, subentry_id),
        archive=await async_get_archive(hass, entry_id, subentry_id),
        usage=await async_get_usage(hass, entry_id, subentry_id),
        guest_mode=await async_get_guest_mode(hass, entry_id, subentry_id),
        request_rules=await async_get_request_rules(hass, entry_id, subentry_id),
    )


async def _snapshot_for_restore(
    participants: AgentDataParticipants,
    subentry: Any,
    *,
    provider: str | None = None,
    include_usage: bool = True,
    capture_usage_revision: bool = False,
) -> PreparedRestore:
    usage = participants.usage
    if include_usage and usage is None:
        raise RuntimeError("Usage rollback requires a durable manager")
    usage_revision = None
    if include_usage and usage is not None:
        if capture_usage_revision:
            usage_data, usage_revision = await usage.async_restore_preview_data()
        else:
            usage_data = await usage.async_backup_data()
    else:
        usage_data = {
            "totals": asdict(UsageTotals()),
            "daily": {},
            "requests": [],
            "runs": [],
        }
    raw_categories = {"usage": usage_data}
    if participants.archive is not None:
        raw_categories["archive"] = await participants.archive.async_recovery_data()
    for key, manager in (
        ("memories", participants.memory),
        ("temporary_memories", participants.temporary),
        ("knowledge", participants.knowledge),
    ):
        if manager is not None:
            raw_categories[key] = await manager.async_backup_data()
    categories = await asyncio.to_thread(
        _validate_data_categories,
        raw_categories,
        subentry.subentry_id,
        private_journal=True,
    )
    archive_sessions, archive_turns, archive_active = categories.get(
        "archive", ([], [], None)
    )
    usage_totals, usage_daily, usage_requests, usage_runs = categories["usage"]
    guest_mode_schedule = None
    if participants.guest_mode is not None:
        guest_mode_schedule = GuestModeManager.validate_backup_data(
            await participants.guest_mode.async_backup_data()
        )
    request_rule_backup = RequestRules.validate_backup_data(
        await participants.request_rules.async_backup_data()
        if participants.request_rules is not None
        else {}
    )
    return PreparedRestore(
        subentry.title,
        # Recovery applies this mapping directly, including during same-process
        # rollback. A frontend [] must not become a legacy persisted default.
        deepcopy(dict(subentry.data)),
        categories.get("memories", []),
        categories.get("temporary_memories", []),
        categories.get("knowledge", []),
        archive_sessions,
        archive_turns,
        usage_totals,
        usage_daily,
        usage_requests,
        usage_runs,
        guest_mode_schedule,
        request_rule_backup,
        dt_util.utcnow().isoformat(),
        await asyncio.to_thread(_integration_version),
        archive_active=archive_active,
        authoritative_config=True,
        usage_snapshotted=include_usage,
        usage_revision=usage_revision,
    )
