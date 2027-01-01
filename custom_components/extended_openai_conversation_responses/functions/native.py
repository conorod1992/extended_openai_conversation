"""Native tool for Home Assistant operations."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Iterator, Mapping
from contextlib import contextmanager
from copy import deepcopy
from io import StringIO
import logging
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile
from textwrap import indent
from typing import TYPE_CHECKING, Any, Protocol, cast
from uuid import uuid4

from sqlalchemy.exc import SQLAlchemyError
import voluptuous as vol
import yaml

from homeassistant.components import automation, energy, recorder
from homeassistant.config import AUTOMATION_CONFIG_PATH
from homeassistant.const import SERVICE_RELOAD
from homeassistant.core import Context, HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound
from homeassistant.helpers import target as target_helpers
from homeassistant.util.yaml import Secrets, parse_yaml

from ..broadcast_input import validate_native_broadcast
from ..const import DOMAIN, EVENT_AUTOMATION_REGISTERED
from ..exceptions import CallServiceError, InvalidFunction, NativeNotFound
from ..execution_arguments import SERVICE_TARGET_KEYS, prepare_service_target
from ..execution_outcomes import owns_execution_receipts
from ..function_execution import backend_failure
from ..ha_actions import (
    ActionTargetCheck,
    _async_call_ha_action_unchecked,
    _service_participants,
    action_requires_available_entities,
    async_authorize_ha_action,
    async_call_ha_action,
    resolve_action_entity_ids,
)
from ..ha_permissions import (
    bind_active_ha_context,
    entity_access_error,
    get_active_ha_context,
)
from ..ha_service_compat import validate_scheduled_service_data
from ..helpers import get_exposed_entities
from ..indirect_targets import validate_indirect_targets
from ..intercom import async_get_intercom
from ..native_action_plan import (
    NativeActionInputError,
    NativePreparationRefusal,
    PreparedNativeAction,
    PreparedNativePlan,
    async_authorize_prepared_action,
    prepared_dispatch_plan,
)
from ..native_read_scope import current_native_read_entities, record_history_read
from ..operational_errors import log_recovery
from ..public_errors import (
    AutomationValidationError,
    RecorderProblem,
    RecorderReadError,
    RepeatProblem,
    RepeatRefusal,
)
from ..recorder_budget import bounded_history, bounded_statistics
from ..recorder_state_history import async_state_history
from ..request_origin import get_request_satellite
from ..safety_hardening import (
    _async_require_admin,
    _normalized_statistics_arguments,
    _validate_execute_service_request,
    _validate_history_request,
)
from ..state_history_contract import STATE_HISTORY_TOOLS, state_history_request
from ..statistics_report import bounded_measurements, statistics_request
from ..yaml_serialization import SecretReference, dump_yaml, validate_yaml_structure
from .base import Function

if TYPE_CHECKING:
    from ..delayed_tools import FunctionExecutionContext

_LOGGER = logging.getLogger(__name__)

_AUTOMATION_WRITE_LOCK_KEY = f"{DOMAIN}.automation_write_lock"
_UNCONDITIONAL_WRITE = object()
_MAX_STATISTIC_IDS = 100


async def _async_settle_automation_update(operation: Awaitable[str]) -> str:
    """Retain transaction ownership until native work and reload have settled."""

    async def observe() -> tuple[str | None, BaseException | None]:
        # HA's shield reports exceptions from an abandoned await as uncaught.
        # This owner deliberately observes them after settling cancellation.
        try:
            return await operation, None
        except BaseException as err:
            return None, err

    task = asyncio.ensure_future(observe())
    cancellation: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as err:
            if task.cancelled():
                raise
            if cancellation is None:
                cancellation = err
        except Exception:
            break
    result, failure = task.result()
    if failure is not None:
        raise failure
    if cancellation is not None:
        raise cancellation
    assert result is not None
    return result


def _exposed_entity_ids(exposed_entities: list[dict[str, Any]]) -> set[str]:
    """Return the entity IDs available to the current Assist/HA user scope."""
    return {
        str(entity["entity_id"])
        for entity in exposed_entities
        if isinstance(entity.get("entity_id"), str)
    }


def _energy_entity_ids(value: Any) -> set[str]:
    """Collect entity/unverifiable references, retaining the external-stat contract."""
    result: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, str) and (
                key.startswith("entity_")
                or key.startswith("stat_")
                or key == "included_in_stat"
            ):
                # Match get_statistics: valid integration-owned statistics are
                # supported without entity exposure. Entity price fields still
                # require Assist/HA READ authority, regardless of their spelling.
                if (
                    key.startswith("stat_") or key == "included_in_stat"
                ) and recorder.statistics.valid_statistic_id(item):
                    continue
                result.add(item)
            elif isinstance(item, (dict, list, tuple)):
                result.update(_energy_entity_ids(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            result.update(_energy_entity_ids(item))
    return result


_ENERGY_SOURCE_TYPES = {"grid", "solar", "battery", "home", "gas", "water"}
_DEVICE_KEYS = {
    "electricity": "device_consumption",
    "water": "device_consumption_water",
    "gas": "device_consumption_gas",
}
_ENERGY_UNSUPPORTED = "This Home Assistant Energy preferences format is not supported."


def _filtered_energy_preferences(data: Any, allowed: set[str]) -> dict[str, Any]:
    """Project complete, authorized entries into the existing Energy tool format.

    HA storage v2 groups devices by resource in one list. Validate the original
    entry and check every reference before translating it. Never pass through
    the raw manager, fixed costs, or a resource outside this tool's contract.
    """
    if not isinstance(data, dict):
        return {}
    unified = "sources" in data or "devices" in data
    legacy = "energy_sources" in data or any(
        key in data for key in _DEVICE_KEYS.values()
    )
    if unified == legacy:
        raise HomeAssistantError(_ENERGY_UNSUPPORTED)

    # HA loads the resource schemas with Energy's websocket API on v2.
    resources = getattr(energy, "resources", None)
    if unified:
        convert = getattr(energy.data, "source_to_legacy", None)
        if not callable(convert):
            raise HomeAssistantError(_ENERGY_UNSUPPORTED)
        source_schema = getattr(resources, "ENERGY_SOURCE_SCHEMA", None)
        device_schema = getattr(resources, "DEVICE_CONSUMPTION_SCHEMA", None)
        source_key = "sources"
        device_keys = ["devices"]
    else:
        convert = None
        source_schema = getattr(energy.data, "ENERGY_SOURCE_SCHEMA", None)
        device_schema = getattr(energy.data, "DEVICE_CONSUMPTION_SCHEMA", None)
        if source_schema is None:
            source_schema = getattr(resources, "LEGACY_ENERGY_SOURCE_SCHEMA", None)
            device_schema = getattr(
                energy.data, "LEGACY_DEVICE_CONSUMPTION_SCHEMA", None
            )
        source_key = "energy_sources"
        device_keys = [key for key in _DEVICE_KEYS.values() if key in data]
    if not callable(source_schema) or not callable(device_schema):
        raise HomeAssistantError(_ENERGY_UNSUPPORTED)

    result: dict[str, Any] = {"energy_sources": [], "device_consumption": []}
    for key in [source_key, *device_keys]:
        entries = data.get(key, [])
        if not unified:
            result.setdefault(key, [])
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            # Core's legacy validator converts to v2 and can overwrite these
            # keys before checking them. Never disclose a mixed-format entry.
            if not unified and ("resource" in entry or "rate_config" in entry):
                continue
            candidate = deepcopy(entry)
            try:
                if key == source_key:
                    source_schema([candidate])
                else:
                    device_schema(candidate)
            except Exception:
                # Validation errors can contain private values. Omit the
                # entire malformed entry, never just the offending field.
                continue
            if not _energy_entity_ids(candidate) <= allowed:
                continue
            if key == source_key:
                if convert is not None:
                    candidate = convert(candidate)
                if candidate is not None and candidate["type"] in _ENERGY_SOURCE_TYPES:
                    result["energy_sources"].append(candidate)
            elif unified:
                if output_key := _DEVICE_KEYS.get(candidate.pop("resource")):
                    result.setdefault(output_key, []).append(candidate)
            else:
                result[key].append(candidate)

    # Keep parent chains within the same resource. A parent may itself
    # disappear when an ancestor's power sensor is inaccessible.
    for key in _DEVICE_KEYS.values():
        while key in result:
            parents = {item["stat_consumption"] for item in result[key]}
            retained = [
                item
                for item in result[key]
                if "included_in_stat" not in item or item["included_in_stat"] in parents
            ]
            if len(retained) == len(result[key]):
                break
            result[key] = retained
    return result


class _AutomationLoader(yaml.SafeLoader):
    """Accept HA's !secret references without expanding YAML capabilities."""

    has_secrets = False


def _load_secret_reference(
    loader: _AutomationLoader, node: yaml.Node
) -> SecretReference:
    if not isinstance(node, yaml.ScalarNode):
        raise yaml.constructor.ConstructorError(
            problem="Expected a scalar name for !secret", problem_mark=node.start_mark
        )
    loader.has_secrets = True
    return SecretReference(loader.construct_scalar(node))


_AutomationLoader.add_constructor("!secret", _load_secret_reference)


class _AutomationYamlSource(StringIO):
    """An in-memory YAML file with the same lookup name as the disk file."""

    name: str


def _parse_automation_config(raw_config: str) -> tuple[dict[str, Any], bool]:
    """Parse exactly one automation and assign an integration-owned unique ID."""
    try:
        # Bound construction before the specialized loader resolves !secret syntax.
        validate_yaml_structure(raw_config)
        loader = _AutomationLoader(raw_config)
        try:
            parsed = loader.get_single_data()
        finally:
            loader.dispose()
    except yaml.YAMLError as err:
        raise HomeAssistantError(f"Automation YAML is invalid: {err}") from err

    if isinstance(parsed, list):
        if len(parsed) != 1 or not isinstance(parsed[0], dict):
            raise HomeAssistantError(
                "automation_config must contain exactly one automation"
            )
        config = dict(parsed[0])
    elif isinstance(parsed, dict):
        config = dict(parsed)
    else:
        raise HomeAssistantError("automation_config must contain one YAML mapping")

    # IDs are integration-owned so concurrent or model-supplied values cannot collide
    # with another automation created by this tool.
    config.pop("id", None)
    config["id"] = uuid4().hex
    return config, loader.has_secrets


def _resolve_automation_secrets(
    config: dict[str, Any], automation_path: Path, config_dir: Path
) -> dict[str, Any]:
    """Use HA's YAML semantics and the configured path's secret lookup scope."""
    with _AutomationYamlSource(dump_yaml(config)) as source:
        source.name = str(automation_path)
        resolved = parse_yaml(source, Secrets(config_dir))
    return cast(dict[str, Any], resolved)


def _automation_event_config(value: Any) -> Any:
    """Represent references in the event as JSON strings, including nested refs."""
    if isinstance(value, SecretReference):
        return f"!secret {value.key}"
    if isinstance(value, dict):
        return {
            _automation_event_config(key): _automation_event_config(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_automation_event_config(item) for item in value]
    return value


async def _async_validate_automation(
    hass: HomeAssistant, config: dict[str, Any], secret_path: Path | None
) -> None:
    """Use the validator behind HA's editor without rewriting the authored YAML."""
    try:
        # Some HA versions rename keys in place. Never publish a normalized
        # object or resolved secrets to the file, event or action receipt.
        submitted = (
            await hass.async_add_executor_job(
                _resolve_automation_secrets,
                config,
                secret_path,
                Path(hass.config.config_dir),
            )
            if secret_path is not None
            else deepcopy(config)
        )
        # Bind the ID and config by name. A changed contract must stop the
        # write, even if the replacement validator accepts three arguments.
        validated = await automation.config.async_validate_config_item(
            hass, config_key=config["id"], config=submitted
        )
        if (
            validated is not None
            and validated.get("id") == config["id"]
            and validated.validation_status is automation.config.ValidationStatus.OK
        ):
            return
    except Exception:
        # HA errors may contain expanded secret values. Raise outside the
        # handler so no private exception is attached, including via __context__.
        pass
    raise AutomationValidationError()


def _read_optional_text(path: Path) -> str | None:
    """Read UTF-8 verbatim so rollback preserves the original line endings."""
    if not path.exists():
        return None
    with path.open(encoding="utf-8", newline="") as handle:
        return handle.read()


_AUTOMATION_CONFLICT = (
    "{filename} changed while it was being updated. "
    "Review the saved automations and please retry only if yours is missing."
)
_AUTOMATION_RECOVERY = (
    "An editor changed {filename} during the save. "
    "Compare the file with the hidden .eoai-recovery-* file beside it "
    "before reloading or retrying."
)


def _assert_automation_file_unchanged(path: Path, expected: str | None) -> None:
    """Compare contents, including line endings, before touching the destination."""
    if _read_optional_text(path) != expected:
        raise HomeAssistantError(_AUTOMATION_CONFLICT.format(filename=path.name))


def _link_automation_file(source: Path, destination: Path) -> None:
    """Pin one revision, or publish a new file without clobbering a creator."""
    path = source if destination.name.startswith(".eoai-recovery-") else destination
    try:
        os.link(source, destination, follow_symlinks=False)
    except (FileExistsError, FileNotFoundError) as err:
        raise HomeAssistantError(
            _AUTOMATION_CONFLICT.format(filename=path.name)
        ) from err
    except OSError as err:
        raise HomeAssistantError(
            f"Cannot protect {path.name} on this filesystem. "
            "Check write access and hard link support, or use Home Assistant's editor."
        ) from err


def _automation_revision(path: Path, *, standalone: bool = False) -> tuple[int, ...]:
    """Identify a file and changes made during the final content check."""
    try:
        info = path.lstat()
    except FileNotFoundError as err:
        raise HomeAssistantError(
            _AUTOMATION_CONFLICT.format(filename=path.name)
        ) from err
    if not stat.S_ISREG(info.st_mode) or (standalone and info.st_nlink != 1):
        raise HomeAssistantError(_AUTOMATION_CONFLICT.format(filename=path.name))
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def _guard_automation_revision(
    path: Path, expected: str, recovery: Path | None = None
) -> Iterator[None]:
    """Pin the old inode so an in-place edit at replace/unlink remains recoverable.

    HA's editor does not share our async lock. A separate atomic rename between
    the final stat and our syscall still requires coordination with that writer.
    """
    _assert_automation_file_unchanged(path, expected)
    pinned = recovery or path.with_name(f".eoai-recovery-{uuid4().hex}")
    _link_automation_file(path, pinned)
    keep = False
    try:
        revision = _automation_revision(pinned)
        if (
            _read_optional_text(pinned) != expected
            or _automation_revision(path) != revision
        ):
            raise HomeAssistantError(_AUTOMATION_CONFLICT.format(filename=path.name))
        yield
        keep = True
        if _read_optional_text(pinned) != expected:
            raise HomeAssistantError(_AUTOMATION_RECOVERY.format(filename=path.name))
        keep = recovery is not None
    finally:
        if not keep:
            pinned.unlink(missing_ok=True)


def _finish_automation_write(
    path: Path, expected: str | None, recovery: Path, previous: str | None
) -> None:
    """Release the recovery link only after the written revision is confirmed."""
    if _read_optional_text(path) != expected:
        raise HomeAssistantError(
            f"{path.name} changed during reload. Review the saved file "
            "and any .eoai-recovery-* file beside it before retrying."
        )
    if previous is not None:
        if _read_optional_text(recovery) != previous:
            raise HomeAssistantError(_AUTOMATION_RECOVERY.format(filename=path.name))
        recovery.unlink()


def _atomic_write_text(
    path: Path,
    content: str,
    *,
    expected_previous: object = _UNCONDITIONAL_WRITE,
    recovery: Path | None = None,
) -> None:
    """Stage private text and publish it only against the expected revision."""
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode if path.exists() else None
    temp_path: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w",
            dir=path.parent,
            prefix=f".{path.name}.tmp-",
            encoding="utf-8",
            newline="",
            delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(temp_path, mode)
        if expected_previous is _UNCONDITIONAL_WRITE:
            os.replace(temp_path, path)
        elif isinstance(expected_previous, str):
            with _guard_automation_revision(path, expected_previous, recovery):
                os.replace(temp_path, path)
        else:
            _assert_automation_file_unchanged(path, None)
            _link_automation_file(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _append_yaml_block(prefix: str, body: str) -> str:
    if prefix and not prefix.endswith(("\n", "\r")):
        prefix += "\n"
    return prefix + body


class _YamlMark(Protocol):
    """Source coordinates shared by the Python and C YAML scanners."""

    @property
    def index(self) -> int: ...

    @property
    def column(self) -> int: ...


def _require_yaml_mark(mark: _YamlMark | None) -> _YamlMark:
    """Refuse to splice automation YAML without an exact source position."""
    if mark is None:
        raise HomeAssistantError(
            "Cannot safely edit automation YAML without source positions"
        )
    return mark


def _preserve_yaml_eof_scalar(prefix: str, tokens: list[yaml.Token]) -> str:
    """Keep an existing block scalar's value when its EOF becomes a line break."""
    if prefix.endswith(("\n", "\r")):
        return prefix
    scalar = next(
        (token for token in reversed(tokens) if isinstance(token, yaml.ScalarToken)),
        None,
    )
    if (
        scalar is None
        or scalar.style not in {"|", ">"}
        or prefix[_require_yaml_mark(scalar.end_mark).index :].strip(" \t")
    ):
        return prefix

    start = _require_yaml_mark(scalar.start_mark).index
    terminated = next(
        token
        for token in yaml.scan(prefix + "\n", Loader=yaml.SafeLoader)
        if isinstance(token, yaml.ScalarToken)
        and _require_yaml_mark(token.start_mark).index == start
    )
    if terminated.value == scalar.value:
        return prefix

    # A quoted scalar encodes the exact line breaks, including keep chomping
    # with whitespace on the final line. Keep any comment on the original header.
    header = prefix[start:].splitlines()[0]
    comment = re.search(r"[ \t]+#.*", header)
    quoted = yaml.safe_dump(
        scalar.value,
        default_style='"',
        allow_unicode=False,
        width=max(80, len(scalar.value) * 12 + 2),
    ).rstrip()
    return prefix[:start] + quoted + (comment.group() if comment else "")


def _disambiguate_yaml_anchors(body: str, reserved: set[str]) -> str:
    """Keep aliases in the new entry from colliding with existing anchors."""
    if not reserved:
        return body
    references = [
        token
        for token in yaml.scan(body, Loader=yaml.SafeLoader)
        if isinstance(token, (yaml.AnchorToken, yaml.AliasToken))
    ]
    used = reserved | {token.value for token in references}
    renamed: dict[str, str] = {}
    for token in references:
        name = token.value
        if name not in reserved or name in renamed:
            continue
        candidate = f"eoc_{name}"
        while candidate in used:
            candidate = f"eoc_{candidate}"
        used.add(candidate)
        renamed[name] = candidate
    for token in reversed(references):
        if token.value in renamed:
            start = _require_yaml_mark(token.start_mark).index + 1
            end = _require_yaml_mark(token.end_mark).index
            body = body[:start] + renamed[token.value] + body[end:]
    return body


def _append_automation_atomic(
    path: Path,
    config: dict[str, Any],
    recovery: Path | None = None,
    managed_revision: tuple[int, ...] | None = None,
) -> tuple[str | None, str, str]:
    """Validate a staged append and protect the source through publication."""
    if managed_revision is not None:
        _check_managed_revision(path, managed_revision)
    previous = _read_optional_text(path)
    existing_text = previous or ""
    try:
        current_node = yaml.compose(existing_text, Loader=yaml.SafeLoader)
    except yaml.YAMLError as err:
        raise HomeAssistantError(
            f"Existing automations YAML is invalid: {err}"
        ) from err
    if current_node is not None and not isinstance(current_node, yaml.SequenceNode):
        raise HomeAssistantError("Existing automations YAML must contain a list")
    current = current_node.value if current_node is not None else []

    raw_config = dump_yaml([config], sort_keys=False)
    if current_node is None:
        updated = _append_yaml_block(existing_text, raw_config)
    else:
        tokens = list(yaml.scan(existing_text, Loader=yaml.SafeLoader))
        reserved_anchors = {
            token.value for token in tokens if isinstance(token, yaml.AnchorToken)
        }
        if current_node.flow_style:
            closing = next(
                index
                for index in reversed(range(len(tokens)))
                if isinstance(tokens[index], yaml.FlowSequenceEndToken)
            )
            end = _require_yaml_mark(tokens[closing].start_mark).index
            separator = (
                ","
                if current and not isinstance(tokens[closing - 1], yaml.FlowEntryToken)
                else ""
            )
            new_entry = _disambiguate_yaml_anchors(
                dump_yaml(config, flow_style=True), reserved_anchors
            ).rstrip()
            updated = (
                existing_text[:end]
                + separator
                + " "
                + new_entry
                + "\n"
                + existing_text[end:]
            )
        else:
            indentation = next(
                _require_yaml_mark(token.start_mark).column
                for token in tokens
                if isinstance(token, yaml.BlockSequenceStartToken)
            )
            end = next(
                (
                    _require_yaml_mark(token.start_mark).index
                    for token in tokens
                    if isinstance(token, yaml.DocumentEndToken)
                ),
                len(existing_text),
            )
            prefix = existing_text[:end]
            if end == len(existing_text):
                prefix = _preserve_yaml_eof_scalar(prefix, tokens)
            updated = (
                _append_yaml_block(
                    prefix,
                    indent(
                        _disambiguate_yaml_anchors(raw_config, reserved_anchors),
                        " " * indentation,
                    ),
                )
                + existing_text[end:]
            )

    try:
        combined = yaml.compose(updated, Loader=yaml.SafeLoader)
    except yaml.YAMLError as err:
        raise HomeAssistantError("Unable to append to the automations YAML") from err
    if (
        not isinstance(combined, yaml.SequenceNode)
        or len(combined.value) != len(current) + 1
    ):
        raise HomeAssistantError("Unable to append to the automations YAML")

    if managed_revision is not None:
        _check_managed_revision(path, managed_revision)
    _atomic_write_text(path, updated, expected_previous=previous, recovery=recovery)
    return previous, raw_config, updated


def _restore_automation_file(
    path: Path, previous: str | None, expected_current: str
) -> None:
    """Rollback only if no external writer changed our just-written file."""
    if previous is None:
        with _guard_automation_revision(path, expected_current):
            path.unlink()
        return
    _atomic_write_text(path, previous, expected_previous=expected_current)


def _recorder(hass: HomeAssistant) -> recorder.Recorder:
    """Distinguish a missing Recorder from an empty set of readings."""
    try:
        return recorder.get_instance(hass)
    except KeyError as err:
        raise RecorderReadError(RecorderProblem.UNAVAILABLE) from err


_MANAGED_RELOAD_CONFLICT = (
    "eoai_automations.yaml changed during the save or reload. Review the saved file "
    "and any .eoai-recovery-* file beside it before retrying."
)


def _published_managed_revision(path: Path) -> tuple[int, ...]:
    try:
        return _automation_revision(path, standalone=True)
    except OSError, HomeAssistantError:
        raise HomeAssistantError(_MANAGED_RELOAD_CONFLICT) from None


def _check_managed_revision(path: Path, expected: tuple[int, ...]) -> None:
    try:
        if _automation_revision(path, standalone=True) == expected:
            return
    except OSError, HomeAssistantError:
        pass
    raise HomeAssistantError(
        "eoai_automations.yaml changed before saving. Check the file and retry."
    )


def _require_owned_file(path: Path) -> tuple[int, ...]:
    try:
        return _automation_revision(path, standalone=True)
    except OSError, HomeAssistantError:
        pass
    raise HomeAssistantError(
        "Create eoai_automations.yaml as a separate file containing [] and include it under automation eoai in configuration.yaml. Restart Home Assistant before using managed automations."
    )


class NativeFunction(Function):
    def __init__(self) -> None:
        """Initialize native tool."""
        from ..function_tool_policy import NATIVE_FUNCTION_IMPLEMENTATIONS

        def implementation(value: Any) -> str:
            if (
                not isinstance(value, str)
                or value not in NATIVE_FUNCTION_IMPLEMENTATIONS
            ):
                raise vol.Invalid(f"unknown native implementation: {value}")
            return value

        super().__init__(
            vol.Schema(
                {
                    vol.Required("name"): implementation,
                    vol.Optional("automation_mode"): vol.In(
                        ("propose", "managed", "shared")
                    ),
                    vol.Optional("statistics_format"): vol.In(("rows", "measurements")),
                }
            )
        )

    def validate_schema(self, function_config: dict[str, Any]) -> dict[str, Any]:
        """Only the statistics implementation can select a result format."""
        result = super().validate_schema(function_config)
        if "automation_mode" in result and result["name"] != "add_automation":
            raise InvalidFunction("native") from vol.Invalid(
                "automation_mode applies only to add_automation"
            )
        if "statistics_format" in result and result["name"] != "get_statistics":
            raise InvalidFunction("native") from vol.Invalid(
                "statistics_format applies only to get_statistics"
            )
        return result

    @owns_execution_receipts
    async def execute(
        self,
        hass: HomeAssistant,
        function_config: dict[str, Any],
        arguments: dict[str, Any],
        llm_context: FunctionExecutionContext | None,
        exposed_entities: list[dict[str, Any]],
    ) -> Any:
        if not isinstance(arguments, Mapping):
            raise HomeAssistantError("Native Function Tool input must be an object")
        name = function_config["name"]
        from ..function_tool_policy import NATIVE_FUNCTION_IMPLEMENTATIONS

        if name not in NATIVE_FUNCTION_IMPLEMENTATIONS:
            raise NativeNotFound(name)
        if isinstance(
            preparation := prepared_dispatch_plan(arguments), NativePreparationRefusal
        ):
            if name != preparation.implementation:
                raise HomeAssistantError(
                    "Prepared native action implementation changed"
                )
            return self._refuse_native_plan(name, preparation.error)
        if preparation is not None:
            if name != preparation.plan.implementation:
                raise HomeAssistantError(
                    "Prepared native action implementation changed"
                )
            return await self._async_execute_native_plan(
                hass, preparation, llm_context, exposed_entities
            )
        if name == "execute_service":
            return await self.execute_service(
                hass, function_config, arguments, llm_context, exposed_entities
            )
        if name == "execute_service_single":
            return await self.execute_service_single(
                hass, function_config, arguments, llm_context, exposed_entities
            )
        if name == "send_broadcast":
            return await self.send_broadcast(
                hass, function_config, arguments, llm_context, exposed_entities
            )
        if name == "add_automation":
            return await self.add_automation(
                hass, function_config, arguments, llm_context, exposed_entities
            )
        if name == "get_history":
            return await self.get_history(
                hass, function_config, arguments, llm_context, exposed_entities
            )
        if name in STATE_HISTORY_TOOLS:
            request = state_history_request(name, arguments)

            def authorize() -> None:
                self.validate_entity_ids(
                    hass,
                    [request.entity_id],
                    current_native_read_entities(hass, exposed_entities),
                    require_available=False,
                )

            authorize()
            evidence = await async_state_history(hass, name, request, authorize)
            record_history_read(request.entity_id)
            return evidence
        if name == "get_energy":
            return await self.get_energy(
                hass, function_config, arguments, llm_context, exposed_entities
            )
        if name == "get_statistics":
            return await self.get_statistics(
                hass, function_config, arguments, llm_context, exposed_entities
            )
        if name == "get_user_from_user_id":
            return await self.get_user_from_user_id(
                hass, function_config, arguments, llm_context, exposed_entities
            )

        raise NativeNotFound(name)

    async def send_broadcast(
        self,
        hass: HomeAssistant,
        function_config: dict[str, Any],
        arguments: dict[str, Any],
        llm_context: FunctionExecutionContext | None,
        exposed_entities: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Send a targeted or whole-home Assist Satellite announcement."""
        request = validate_native_broadcast(arguments)
        manager = await async_get_intercom(hass)
        origin_device_id = (
            getattr(llm_context, "device_id", None) if llm_context is not None else None
        )
        # Use the same resolved-target CONTROL boundary as the service and
        # WebSocket Broadcast entry points. Voice/system requests without an
        # authenticated HA user retain the existing trusted behavior.
        origin_entity_id = get_request_satellite()
        context = get_active_ha_context() or getattr(llm_context, "context", None)
        from ..broadcast_command import require_broadcast_non_guest
        from ..delayed_tools import DelayedExecutionContext

        def validate_admission() -> None:
            require_broadcast_non_guest()
            if isinstance(llm_context, DelayedExecutionContext):
                llm_context.require_current_access()
                if llm_context.function_type == "native":
                    llm_context.require_due()

        result = await manager.async_send(
            request.message,
            whole_home=request.whole_home,
            destination=request.destination,
            origin_entity_id=origin_entity_id,
            origin_device_id=origin_device_id,
            source="llm_tool",
            context=context,
            _admission_started=validate_admission,
        )
        return {
            "success": True,
            "message_id": result["id"],
            "targets": result["targets"],
            "deliveries": result["deliveries"],
        }

    def validate_service_targets(
        self,
        hass: HomeAssistant,
        service_data: dict[str, Any],
        exposed_entities: list[dict[str, Any]],
        *,
        domain: str | None = None,
        service: str | None = None,
    ) -> None:
        """Resolve indirect HA targets and enforce the exposed-entity boundary."""
        validate_indirect_targets(service_data)
        selection = {}
        for key in SERVICE_TARGET_KEYS:
            value = service_data.get(key)
            values = prepare_service_target(value)
            if values is not None and any(not isinstance(item, str) for item in values):
                raise HomeAssistantError(f"{key} must be a string or list of strings")
            if values:
                # Normalization is only for presence/type checks. The unchanged
                # prepared payload must itself resolve, as HA does not trim or
                # split indirect IDs when dispatching an entity service.
                selection[key] = value if isinstance(value, list) else [value]
        if not selection:
            raise HomeAssistantError(
                "Native service execution requires a nonempty target"
            )

        # Check the positive selectors in their original shape. Only the
        # registered service can establish whether "exclude" is a target selector.
        referenced = target_helpers.async_extract_referenced_entity_ids(
            hass, target_helpers.TargetSelection(selection)
        )
        entity_ids = referenced.referenced | referenced.indirectly_referenced
        if not entity_ids:
            raise HomeAssistantError(
                "Service target does not resolve to any Home Assistant entities"
            )
        participating = entity_ids
        if domain is not None and service is not None:
            participating = resolve_action_entity_ids(
                hass, domain, service, service_data, participants=_service_participants
            )
            if not participating:
                raise HomeAssistantError(
                    "Service target does not resolve to any participating entities"
                )
        self.validate_entity_ids(
            hass,
            sorted(participating),
            exposed_entities,
            require_available=action_requires_available_entities(domain, service),
        )
        if (
            domain == "light"
            and service in {"turn_on", "toggle"}
            and service_data.keys() & {"color_temp", "kelvin"}
        ):
            raise NativeActionInputError(
                f"For light.{service}, use color_temp_kelvin alone for colour "
                "temperature, in kelvin within the light's supported range. "
                "Remove kelvin and color_temp. A color_temp value is in mireds "
                "and must be converted before use."
            )

    def _prepare_native_service(
        self,
        hass: HomeAssistant,
        service_argument: dict[str, Any],
        exposed_entities: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], str, str, dict[str, Any]]:
        from ..execution_arguments import prepare_service_arguments

        service_argument = prepare_service_arguments(service_argument)
        domain: str = service_argument["domain"]
        service: str = service_argument["service"]
        service_data: dict[str, Any] = service_argument["service_data"]
        validate_indirect_targets(service_data)
        if not any(
            prepare_service_target(service_data.get(key)) for key in SERVICE_TARGET_KEYS
        ):
            raise CallServiceError(domain, service, service_data)
        if not hass.services.has_service(domain, service):
            raise ServiceNotFound(domain, service)

        # All native selectors must resolve to exposed, participating entities.
        # Keep this presence restriction out of trusted targetless HA actions.
        self.validate_service_targets(
            hass, service_data, exposed_entities, domain=domain, service=service
        )
        return service_argument, domain, service, service_data

    async def async_authorize_scheduled_services(
        self,
        hass: HomeAssistant,
        arguments: dict[str, Any],
        context: Context | None,
        exposed_entities: list[dict[str, Any]] | None,
        *,
        admission_checks: list[ActionTargetCheck],
        single: bool = False,
    ) -> None:
        """Check native targets, HA access and schema before accepting a delayed action."""
        actions = (
            (arguments,) if single else _validate_execute_service_request(arguments)
        )
        with bind_active_ha_context(context):
            exposed = (
                get_exposed_entities(hass)
                if exposed_entities is None
                else exposed_entities
            )
            for action in actions:
                _, domain, service, data = self._prepare_native_service(
                    hass, action, exposed
                )
                await async_authorize_ha_action(
                    hass,
                    domain,
                    service,
                    data=data,
                    context=context,
                    admission_checks=admission_checks,
                )
                validate_scheduled_service_data(hass, domain, service, data)

    async def execute_service_single(
        self,
        hass: HomeAssistant,
        function_config: dict[str, Any],
        service_argument: dict[str, Any],
        llm_context: FunctionExecutionContext | None,
        exposed_entities: list[dict[str, Any]],
    ) -> dict[str, Any]:
        from ..timing_dispatch import check_materialized_native_timing

        check_materialized_native_timing(service_argument)
        service_argument, domain, service, service_data = self._prepare_native_service(
            hass, service_argument, exposed_entities
        )
        return await self._async_execute_service_record(
            hass,
            service_argument,
            domain,
            service,
            service_data,
            getattr(llm_context, "context", None),
            exposed_entities,
        )

    async def _async_execute_native_plan(
        self,
        hass: HomeAssistant,
        plan: PreparedNativePlan,
        llm_context: FunctionExecutionContext | None,
        exposed_entities: list[dict[str, Any]],
    ) -> list[dict[str, Any]] | dict[str, Any]:
        from ..execution_outcomes import execution_child

        context = getattr(llm_context, "context", None) or get_active_ha_context()
        if getattr(context, "user_id", None) != plan.user_id:
            raise HomeAssistantError("Native action caller changed after preparation")
        try:
            for item in plan.actions:
                await async_authorize_prepared_action(
                    hass, item, context, exposed_entities
                )
        except HomeAssistantError as err:
            return self._refuse_native_plan(plan.plan.implementation, err)

        async def execute(item: PreparedNativeAction) -> dict[str, Any]:
            action = item.action
            return await self._async_execute_service_record(
                hass,
                {
                    "domain": action.domain,
                    "service": action.service,
                    "service_data": action.service_data,
                },
                action.domain,
                action.service,
                action.service_data,
                context,
                exposed_entities,
                native_action=item,
            )

        if plan.plan.implementation == "execute_service_single":
            return await execute(plan.actions[0])
        results = []
        for index, item in enumerate(plan.actions):
            with execution_child(index):
                results.append(await execute(item))
        return results

    @staticmethod
    def _refuse_native_plan(
        implementation: str, err: HomeAssistantError
    ) -> list[dict[str, Any]] | dict[str, Any]:
        from ..execution_outcomes import execution_refused

        execution_refused()
        # Propagated failures are reported once at the execution boundary.
        failure = backend_failure(str(err), err)
        log_recovery(
            _LOGGER,
            "Home Assistant could not prepare the action",
            err,
            advice="Check service availability, entity exposure and permissions.",
        )
        return [failure] if implementation == "execute_service" else failure

    async def _async_execute_service_record(
        self,
        hass: HomeAssistant,
        service_argument: dict[str, Any],
        domain: str,
        service: str,
        service_data: dict[str, Any],
        context: Context | None,
        exposed_entities: list[dict[str, Any]],
        *,
        native_action: PreparedNativeAction | None = None,
    ) -> dict[str, Any]:

        from ..execution_outcomes import execution_operation, execution_refused

        with execution_operation("ha_service", service_argument) as operation:
            try:
                if native_action is None:
                    action_result = await async_call_ha_action(
                        hass,
                        domain,
                        service,
                        data=service_data,
                        blocking=True,
                        context=context,
                        include_response=True,
                    )
                else:
                    await async_authorize_prepared_action(
                        hass, native_action, context, exposed_entities
                    )
                    action_result = await _async_call_ha_action_unchecked(
                        hass,
                        domain,
                        service,
                        data=native_action.service_data.processed,
                        blocking=True,
                        context=context,
                        include_response=True,
                        native_action=native_action,
                    )
                result: dict[str, Any] = {"success": True}
                if action_result:
                    result.update(action_result)
                return result
            except HomeAssistantError as e:
                if operation.receipt is None:
                    execution_refused()
                failure = backend_failure(str(e), e)
                log_recovery(
                    _LOGGER,
                    "Home Assistant could not complete the action",
                    e,
                    advice="Check the result and the target device before retrying.",
                )
                if type(e) is RepeatRefusal and type(e.problem) is RepeatProblem:
                    # Preserve strict propagation above. For model-visible results,
                    # project only our fixed reason, never arbitrary backend prose.
                    from ..ha_tool_result_compat import ExecutionFailure

                    return ExecutionFailure(error=e.problem.value)
                return failure

    async def execute_service(
        self,
        hass: HomeAssistant,
        function_config: dict[str, Any],
        arguments: dict[str, Any],
        llm_context: FunctionExecutionContext | None,
        exposed_entities: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        actions = _validate_execute_service_request(arguments)
        from ..timing_dispatch import check_materialized_native_timing

        check_materialized_native_timing(arguments, actions)
        result = []
        from ..execution_outcomes import execution_child

        # Validate each action at its own position in the sequential batch.
        for index, service_argument in enumerate(actions):
            with execution_child(index):
                result.append(
                    await self.execute_service_single(
                        hass,
                        function_config,
                        service_argument,
                        llm_context,
                        exposed_entities,
                    )
                )
        return result

    async def add_automation(
        self,
        hass: HomeAssistant,
        function_config: dict[str, Any],
        arguments: dict[str, Any],
        llm_context: FunctionExecutionContext | None,
        exposed_entities: list[dict[str, Any]],
    ) -> str:
        await _async_require_admin(hass, llm_context)
        config, has_secrets = await hass.async_add_executor_job(
            _parse_automation_config, arguments["automation_config"]
        )
        mode = function_config.get("automation_mode", "shared")
        if mode not in ("shared", "managed", "propose"):
            raise HomeAssistantError("Choose a valid automation file mode.")
        filename = (
            "eoai_automations.yaml" if mode == "managed" else AUTOMATION_CONFIG_PATH
        )
        automation_path = Path(hass.config.config_dir, filename)
        await _async_validate_automation(
            hass, config, automation_path if has_secrets else None
        )
        if mode == "propose":
            # Never serialize HA's normalized copy or values resolved from secrets.
            return (
                "Proposal only. Nothing was saved or activated. Review this YAML in Home Assistant before applying it.\n"
                + str(arguments["automation_config"])
            )
        event_config = _automation_event_config(config) if has_secrets else config
        lock = hass.data.setdefault(_AUTOMATION_WRITE_LOCK_KEY, asyncio.Lock())

        async def update() -> str:
            recovery = automation_path.with_name(f".eoai-recovery-{uuid4().hex}")

            def publish() -> tuple[str | None, str, str, tuple[int, ...] | None]:
                previous, raw, written = _append_automation_atomic(
                    automation_path, config, recovery, managed_revision
                )
                revision = (
                    _published_managed_revision(automation_path)
                    if managed_revision is not None
                    else None
                )
                return previous, raw, written, revision

            (
                previous,
                raw_config,
                written,
                published,
            ) = await hass.async_add_executor_job(publish)

            def finish(rollback: bool) -> None:
                # A replacement can contain the very same YAML. Check the
                # published file before either rolling back or releasing recovery.
                if (
                    published is not None
                    and _published_managed_revision(automation_path) != published
                ):
                    raise HomeAssistantError(_MANAGED_RELOAD_CONFLICT)
                if rollback:
                    _restore_automation_file(automation_path, previous, written)
                _finish_automation_write(
                    automation_path,
                    previous if rollback else written,
                    recovery,
                    previous,
                )

            rollback_failed = False
            try:
                await hass.services.async_call(
                    automation.DOMAIN, SERVICE_RELOAD, blocking=True
                )
                component = hass.data.get(automation.DOMAIN)
                if component is None or not any(
                    entity.unique_id == config["id"] for entity in component.entities
                ):
                    raise HomeAssistantError(
                        "New automation was not loaded. Check the automation eoai include for eoai_automations.yaml and restart Home Assistant."
                        if mode == "managed"
                        else "New automation was not loaded. Configure "
                        "automation: !include automations.yaml in configuration.yaml "
                        "to enable automation creation, then retry."
                    )
            except Exception:
                try:
                    await hass.async_add_executor_job(finish, True)
                except Exception as rollback_err:
                    if not has_secrets:
                        if isinstance(rollback_err, HomeAssistantError):
                            raise HomeAssistantError(
                                f"Automation reload failed and {filename} changed before "
                                "rollback. Check the saved file and any .eoai-recovery-* "
                                "file beside it before retrying."
                            ) from rollback_err
                        raise
                    rollback_failed = True
                else:
                    try:
                        await hass.services.async_call(
                            automation.DOMAIN, SERVICE_RELOAD, blocking=True
                        )
                    except Exception:
                        _LOGGER.error(
                            "Unable to reload automations after rolling back add_automation",
                            exc_info=not has_secrets,
                        )
                if not has_secrets:
                    raise
            else:
                # A concurrent editor may have saved during HA's asynchronous reload.
                # Never attempt a rollback over that save or announce stale success.
                await hass.async_add_executor_job(finish, False)
                hass.bus.async_fire(
                    EVENT_AUTOMATION_REGISTERED,
                    {"automation_config": event_config, "raw_config": raw_config},
                )
                return "Success"
            if rollback_failed:
                raise HomeAssistantError(
                    "Could not reload or roll back automation YAML containing !secret references"
                )
            raise HomeAssistantError(
                "Could not reload automation YAML containing !secret references"
            )

        async with lock:
            from ..execution_outcomes import execution_completed, execution_started

            # Pin the destination once for the complete transaction. Replacing
            # the configured symlink would detach HA from its shared file;
            # resolving again during rollback could target a different file.
            if mode == "managed":
                managed_revision = await hass.async_add_executor_job(
                    _require_owned_file, automation_path
                )
            else:
                managed_revision = None
                automation_path = await hass.async_add_executor_job(
                    automation_path.resolve
                )
            from ..delayed_tools import DelayedExecutionContext

            # Validation and waiting for another writer can outlast the admin
            # grant for either an immediate or a scheduled action.
            await _async_require_admin(hass, llm_context)
            if isinstance(llm_context, DelayedExecutionContext):
                llm_context.require_current_access()
                if llm_context.function_type == "native":
                    llm_context.require_due()
            definition = {key: value for key, value in config.items() if key != "id"}
            receipt = execution_started(
                kind="automation_update",
                prepared={
                    "destination": str(automation_path),
                    "definition": dump_yaml(definition, sort_keys=True)
                    if has_secrets
                    else definition,
                },
            )
            result = await _async_settle_automation_update(update())
            execution_completed(receipt)
            return result

    async def get_history(
        self,
        hass: HomeAssistant,
        function_config: dict[str, Any],
        arguments: dict[str, Any],
        llm_context: FunctionExecutionContext | None,
        exposed_entities: list[dict[str, Any]],
    ) -> list[list[dict[str, Any]]]:
        start_time, end_time = _validate_history_request(arguments)
        entity_ids = arguments.get("entity_ids", [])
        include_start_time_state = arguments.get("include_start_time_state", True)
        significant_changes_only = arguments.get("significant_changes_only", True)
        minimal_response = arguments.get("minimal_response", True)
        no_attributes = arguments.get("no_attributes", True)

        def verify_visibility() -> None:
            self.validate_entity_ids(
                hass,
                entity_ids,
                current_native_read_entities(hass, exposed_entities),
                require_available=False,
            )

        verify_visibility()
        try:
            result = await _recorder(hass).async_add_executor_job(
                bounded_history,
                hass,
                start_time,
                end_time,
                entity_ids,
                None,
                include_start_time_state,
                significant_changes_only,
                minimal_response,
                no_attributes,
            )
        except (RuntimeError, OSError, SQLAlchemyError) as err:
            raise RecorderReadError(RecorderProblem.HISTORY_READ) from err

        verify_visibility()
        for entity_id in entity_ids:
            record_history_read(entity_id)
        return result

    async def get_energy(
        self,
        hass: HomeAssistant,
        function_config: dict[str, Any],
        arguments: dict[str, Any],
        llm_context: FunctionExecutionContext | None,
        exposed_entities: list[dict[str, Any]],
    ) -> dict[str, Any]:
        energy_manager: energy.data.EnergyManager = await energy.async_get_manager(hass)
        if energy_manager.data is None:
            return {}
        allowed = _exposed_entity_ids(
            current_native_read_entities(hass, exposed_entities)
        )
        return _filtered_energy_preferences(energy_manager.data, allowed)

    async def get_user_from_user_id(
        self,
        hass: HomeAssistant,
        function_config: dict[str, Any],
        arguments: dict[str, Any],
        llm_context: FunctionExecutionContext | None,
        exposed_entities: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if (
            llm_context is None
            or llm_context.context is None
            or llm_context.context.user_id is None
        ):
            return {"name": "Unknown"}
        user = await hass.auth.async_get_user(llm_context.context.user_id)
        user_name = (
            user.name
            if user and hasattr(user, "name") and user.name is not None
            else "Unknown"
        )
        return {"name": user_name}

    async def get_statistics(
        self,
        hass: HomeAssistant,
        function_config: dict[str, Any],
        arguments: dict[str, Any],
        llm_context: FunctionExecutionContext | None,
        exposed_entities: list[dict[str, Any]],
    ) -> dict[str, Any]:
        arguments = _normalized_statistics_arguments(arguments)
        raw_statistic_ids = arguments.get("statistic_ids")
        if (
            not isinstance(raw_statistic_ids, list)
            or not raw_statistic_ids
            or any(not isinstance(item, str) or not item for item in raw_statistic_ids)
        ):
            raise HomeAssistantError("statistic_ids must be a non-empty list of IDs")
        if len(raw_statistic_ids) > _MAX_STATISTIC_IDS:
            raise HomeAssistantError(
                f"statistic_ids may contain at most {_MAX_STATISTIC_IDS} IDs"
            )

        # Recorder uses '<domain>:<statistic>' for integration-owned/external
        # statistic IDs. All other IDs are entity-backed and must remain inside
        # the same Assist/HA READ exposure boundary as current state/history.
        statistic_ids = set(raw_statistic_ids)
        entity_ids = {
            key
            for key in statistic_ids
            if not recorder.statistics.valid_statistic_id(key)
        }

        def verify_visibility() -> None:
            allowed = _exposed_entity_ids(
                current_native_read_entities(hass, exposed_entities)
            )
            if hidden := entity_ids - allowed:
                raise entity_access_error(hass, sorted(hidden))

        verify_visibility()
        measurements = function_config.get("statistics_format") == "measurements"
        request = statistics_request(arguments, measurements=measurements)
        try:
            run = _recorder(hass).async_add_executor_job
            if measurements:
                result = await run(bounded_measurements, hass, statistic_ids, request)
            else:
                result = await run(
                    bounded_statistics,
                    hass,
                    request.start,
                    request.recorder_end,
                    statistic_ids,
                    request.period,
                    request.units,
                    set(request.types or ("change",)),
                )
        except (RuntimeError, OSError, SQLAlchemyError) as err:
            raise RecorderReadError(RecorderProblem.STATISTICS_READ) from err
        verify_visibility()
        for key in entity_ids:
            record_history_read(key)
        return result

    def as_dict(self, state: State | dict[str, Any]) -> dict[str, Any]:
        if isinstance(state, State):
            return state.as_dict()
        return state
