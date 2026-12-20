"""File functions for read, write, and edit operations."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from decimal import Decimal, InvalidOperation
from functools import partial
import logging
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import TYPE_CHECKING, Any
from weakref import WeakValueDictionary

import voluptuous as vol

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.template import Template

from ..const import (
    DEFAULT_ALLOWED_DIRS,
    DEFAULT_WORKING_DIRECTORY,
    DOMAIN,
    FILE_READ_SIZE_LIMIT,
)
from ..delayed_authorization import async_recheck_delayed_origin
from ..exceptions import InvalidFunction
from ..execution_outcomes import (
    execution_completed,
    execution_started,
    owns_execution_receipts,
    owns_read_only_execution_receipts,
)
from ..function_execution import backend_failure
from ..model_tool_results import bounded_text_page
from ..operation_settlement import (
    async_settle_owned_operation as _async_settle_native_edit,
)
from ..operational_errors import log_handled_failure
from ..skill_availability import CANONICAL_SKILL_LOADER_PATH
from ..skills import SkillManager
from .base import Function
from .exact_text import exact_text_template, render_exact_text
from .workspace import async_ensure_workspace

if TYPE_CHECKING:
    from ..delayed_tools import FunctionExecutionContext

_LOGGER = logging.getLogger(__name__)
_FILE_EDIT_LOCKS = f"{DOMAIN}.file_edit_locks"
type _FileFingerprint = tuple[int, int, int, int, int]


def _fingerprint(stat_result: os.stat_result) -> _FileFingerprint:
    """Return a cheap identity/version fingerprint for conflict detection."""
    return (
        stat_result.st_dev,
        stat_result.st_ino,
        stat_result.st_size,
        stat_result.st_mtime_ns,
        stat_result.st_ctime_ns,
    )


def _read_text_bounded(path: Path, display_path: str | None = None) -> tuple[str, int]:
    """Read UTF-8 text without allowing a size-check/read race to grow memory."""
    file_size = _checked_file_size(
        path, str(path) if display_path is None else display_path
    )
    if file_size > FILE_READ_SIZE_LIMIT:
        raise ValueError(
            f"File too large: {file_size} bytes (limit: {FILE_READ_SIZE_LIMIT})"
        )
    with path.open("rb") as handle:
        content = handle.read(FILE_READ_SIZE_LIMIT + 1)
    if len(content) > FILE_READ_SIZE_LIMIT:
        raise ValueError(
            "File grew beyond the read limit while it was being read "
            f"(limit: {FILE_READ_SIZE_LIMIT} bytes)"
        )
    # The file may have changed since the initial size check.
    return content.decode("utf-8"), len(content)


def _checked_file_size(path: Path, display_path: str) -> int:
    try:
        metadata = path.stat()
    except FileNotFoundError:
        raise FileNotFoundError(f"File not found: {display_path}") from None
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError(f"Not a file: {display_path}")
    return metadata.st_size


def _read_text_bounded_snapshot(
    path: Path, display_path: str | None = None
) -> tuple[str, _FileFingerprint]:
    """Read bounded text and capture the exact file version that was read."""
    if display_path is not None:
        _checked_file_size(path, display_path)
    with path.open("rb") as handle:
        before = os.fstat(handle.fileno())
        if before.st_size > FILE_READ_SIZE_LIMIT:
            raise ValueError(
                f"File too large: {before.st_size} bytes "
                f"(limit: {FILE_READ_SIZE_LIMIT})"
            )
        content = handle.read(FILE_READ_SIZE_LIMIT + 1)
        after = os.fstat(handle.fileno())

    if len(content) > FILE_READ_SIZE_LIMIT:
        raise ValueError(
            "File grew beyond the read limit while it was being read "
            f"(limit: {FILE_READ_SIZE_LIMIT} bytes)"
        )
    if _fingerprint(before) != _fingerprint(after):
        raise RuntimeError("File changed while it was being read; retry the edit")
    return content.decode("utf-8"), _fingerprint(after)


def _atomic_replace_text(
    path: Path,
    content: str,
    *,
    expected: _FileFingerprint | None = None,
    create_parents: bool = False,
) -> int:
    """Atomically write text, preserving an existing file's mode when present."""
    encoded = content.encode("utf-8")
    if len(encoded) > FILE_READ_SIZE_LIMIT:
        raise ValueError(
            "File would exceed the size limit: "
            f"{len(encoded)} bytes (limit: {FILE_READ_SIZE_LIMIT})"
        )

    current_mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
    # Only write_file opts in. Validate the byte budget first, then create the
    # parent beside the atomic temporary file inside the owned executor job.
    # edit_file must never create paths when its expected file is missing.
    if create_parents:
        path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, current_mode)
        if expected is not None:
            _check_file_fingerprint(path, expected)
        os.replace(temp_path, path)
    finally:
        with suppress(FileNotFoundError):
            temp_path.unlink()
    return len(encoded)


def _atomic_replace_text_if_unchanged(
    path: Path, content: str, expected: _FileFingerprint
) -> int:
    """Atomically replace text only when the path still identifies the read version."""
    _check_file_fingerprint(path, expected)
    return _atomic_replace_text(path, content, expected=expected)


def _check_file_fingerprint(path: Path, expected: _FileFingerprint) -> None:
    """Reject a detected external edit without claiming conditional replacement."""
    try:
        current = _fingerprint(path.stat())
    except FileNotFoundError as err:
        raise RuntimeError("File changed since it was read; retry the edit") from err
    if current != expected:
        raise RuntimeError("File changed since it was read; retry the edit")


def _get_edit_lock(hass: HomeAssistant, path: Path) -> asyncio.Lock:
    """Return the integration-wide lock for one canonical target path."""
    registry = hass.data.get(_FILE_EDIT_LOCKS)
    if not isinstance(registry, WeakValueDictionary):
        registry = WeakValueDictionary(registry or {})
        hass.data[_FILE_EDIT_LOCKS] = registry
    locks: WeakValueDictionary[str, asyncio.Lock] = registry
    key = os.path.normcase(str(path))
    lock = locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        locks[key] = lock
    return lock


class FileFunction(Function):
    """Base class for file-related functions."""

    def validate_schema(self, function_config: dict[str, Any]) -> dict[str, Any]:
        validated = super().validate_schema(function_config)
        if validated.get("restrict_to_allow_dir") is True:
            directories = validated.get("allow_dir", [])
            if not directories or any(
                directory.is_static and not directory.template.strip()
                for directory in directories
            ):
                raise InvalidFunction(function_config["type"]) from vol.Invalid(
                    "restrict_to_allow_dir requires nonempty allow_dir entries"
                )
        return validated

    def get_working_dir(self, hass: HomeAssistant) -> Path:
        """Get the default working directory for file operations."""
        return Path(hass.config.config_dir) / DEFAULT_WORKING_DIRECTORY

    def to_absolute_path(
        self, hass: HomeAssistant, path: str, base_dir: Path | None = None
    ) -> Path:
        """Convert path to absolute path."""
        p = Path(path)
        if p.is_absolute():
            return p

        if base_dir is None:
            base_dir = Path(hass.config.config_dir)

        return base_dir / p

    def _resolve_path(
        self,
        hass: HomeAssistant,
        path: str,
        allow_dirs: list[str],
    ) -> Path:
        """Resolve path relative to working directory."""
        workdir = self.get_working_dir(hass)
        target = self.to_absolute_path(hass, path, workdir).resolve()

        # Resolve both sides and use a real path-component containment check.
        # String prefixes are unsafe here: /config/workspace_backup starts with
        # /config/workspace but is not inside it.
        allowed = False
        for allow_dir in allow_dirs:
            allowed_path = self.to_absolute_path(hass, allow_dir).resolve()
            if target == allowed_path or target.is_relative_to(allowed_path):
                allowed = True
                break

        if not allowed:
            raise PermissionError(
                f"Access denied: path '{path}' is not in allowed directories"
            )

        return target

    def _render_allow_dirs(
        self,
        hass: HomeAssistant,
        allow_dirs: list[Template],
        arguments: dict[str, Any],
        *,
        include_defaults: bool = True,
    ) -> list[str]:
        """Render allow_dir templates."""
        all_allow_dirs = (
            [str(self.to_absolute_path(hass, d)) for d in DEFAULT_ALLOWED_DIRS]
            if include_defaults
            else []
        )

        # Add custom allow_dir if specified.
        if allow_dirs:
            template_arguments = {
                **arguments,
                "config_dir": hass.config.config_dir,
            }
            custom_dirs = [
                template.async_render(template_arguments, parse_result=False)
                for template in allow_dirs
            ]
            all_allow_dirs.extend(
                directory
                for directory in custom_dirs
                if not include_defaults or directory.strip()
            )
        if not include_defaults and (
            not all_allow_dirs
            or any(not directory.strip() for directory in all_allow_dirs)
        ):
            raise HomeAssistantError(
                "restrict_to_allow_dir requires nonempty allow_dir entries"
            )

        return all_allow_dirs


_DECIMAL_FILE_OFFSET = re.compile(
    r"[+-]?(?:[0-9]+(?:[.][0-9]*)?|[.][0-9]+)(?:[eE][+-]?[0-9]+)?"
)


def _parse_file_page_offset(rendered: str) -> int:
    """Interpret an integer offset after HA's text-only template rendering.

    JSON integer values may arrive as integral floats (e.g. 1e3 -> 1000.0).
    Keep the existing integer-text behavior and accept only exact finite,
    bounded decimal integer values as a fallback.
    """
    try:
        offset = int(rendered)
    except ValueError:
        # Limit fallback parsing of untrusted template text. Decimal avoids
        # rounding, overflow, and truncation from float-based conversion.
        numeric_text = rendered.strip()
        if len(numeric_text) > 128 or not _DECIMAL_FILE_OFFSET.fullmatch(numeric_text):
            raise ValueError("File offset must be a finite integer") from None
        try:
            numeric = Decimal(numeric_text)
        except InvalidOperation as err:
            raise ValueError("File offset must be a finite integer") from err
        if not numeric.is_finite():
            raise ValueError("File offset must be a finite integer") from None
        if not 0 <= numeric <= FILE_READ_SIZE_LIMIT:
            raise ValueError(
                "File offset is outside the supported character range"
            ) from None
        if numeric != numeric.to_integral_value():
            raise ValueError("File offset must be an integer") from None
        offset = int(numeric)
    if not 0 <= offset <= FILE_READ_SIZE_LIMIT:
        raise ValueError(
            "File offset is outside the supported character range"
        ) from None
    return offset


class ReadFileFunction(FileFunction):
    """Read file contents."""

    def __init__(self) -> None:
        """Initialize read file tool."""
        schema = vol.Schema(
            {
                vol.Required("path"): cv.template,
                vol.Optional("page_offset"): cv.template,
                vol.Optional("allow_dir"): vol.All(cv.ensure_list, [cv.template]),
                vol.Optional("restrict_to_allow_dir", default=False): bool,
            }
        )
        super().__init__(schema)

    async def _async_read(
        self,
        hass: HomeAssistant,
        path_str: str,
        allow_dirs: list[str],
        *,
        page_offset: int | None = None,
    ) -> dict[str, Any]:
        """Resolve and read one bounded file through the existing security checks."""
        try:
            target_path = await hass.async_add_executor_job(
                self._resolve_path, hass, path_str, allow_dirs
            )
            await async_recheck_delayed_origin(hass)
            await async_ensure_workspace(
                hass, self.get_working_dir(hass), target=target_path
            )
            await async_recheck_delayed_origin(hass)
            content, file_size = await hass.async_add_executor_job(
                _read_text_bounded, target_path, path_str
            )
        except Exception as err:
            log_handled_failure(_LOGGER, "Function Tool file read failed", err)
            return backend_failure(str(err), err)
        result = {"content": content, "size": file_size}
        if page_offset is not None:
            try:
                return await hass.async_add_executor_job(
                    bounded_text_page, result, page_offset
                )
            except ValueError as err:
                return backend_failure(str(err), err)
        return result

    @owns_read_only_execution_receipts
    async def execute(
        self,
        hass: HomeAssistant,
        function_config: dict[str, Any],
        arguments: dict[str, Any],
        llm_context: FunctionExecutionContext | None,
        exposed_entities: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Read file contents."""
        from ..template import (
            TEMPLATE_EXTENDED_OPENAI,
            EOAITemplate,
            template_helpers,
            template_loads_other_templates,
        )

        path_template: Template = function_config["path"]
        template_source = str(getattr(path_template, "template", ""))
        helper = template_helpers(hass)
        template_arguments = {TEMPLATE_EXTENDED_OPENAI: helper, **arguments}
        may_resolve_skill = "skill_dir" in template_source or (
            template_loads_other_templates(template_source)
        )

        def bind_imports(value: Template) -> Template:
            if isinstance(value, Template) and template_loads_other_templates(
                value.template
            ):
                return EOAITemplate(value.template, hass, helper)
            return value

        path_template = bind_imports(path_template)
        # Reserve the helper in the maintained loader. Ordinary file tools
        # retain Jinja's precedence for authored arguments over globals.
        if template_source == CANONICAL_SKILL_LOADER_PATH:
            template_arguments[TEMPLATE_EXTENDED_OPENAI] = helper
        page_offset = None
        if offset_template := function_config.get("page_offset"):
            try:
                page_offset = _parse_file_page_offset(
                    bind_imports(offset_template).async_render(
                        template_arguments, parse_result=False
                    )
                )
            except (ValueError, HomeAssistantError) as err:
                return backend_failure(str(err), err)

        # Skill templates render under the publish/remove boundary. Capture the
        # actual helper lookups, rather than assuming a particular argument name.
        # Ordinary file templates retain their existing fast path.
        manager = SkillManager.get_loaded_instance() if may_resolve_skill else None
        if manager is not None:
            async with manager.async_skill_read():
                try:
                    with manager.capture_rendered_directories() as directories:
                        path_str = path_template.async_render(
                            template_arguments, parse_result=False
                        )
                except HomeAssistantError as err:
                    return backend_failure(str(err), err)
                if directories:
                    return await self._async_read(
                        hass,
                        path_str,
                        [str(path) for path in directories],
                        page_offset=page_offset,
                    )
            # A literal or comment mentioning the helper grants no Skill access.
        else:
            try:
                path_str = path_template.async_render(
                    template_arguments, parse_result=False
                )
            except HomeAssistantError as err:
                if not may_resolve_skill:
                    raise
                return backend_failure(str(err), err)

        allow_dirs = self._render_allow_dirs(
            hass,
            [
                bind_imports(directory)
                for directory in function_config.get("allow_dir") or []
            ],
            template_arguments,
            include_defaults=not function_config.get("restrict_to_allow_dir", False),
        )
        return await self._async_read(
            hass, path_str, allow_dirs, page_offset=page_offset
        )


class WriteFileFunction(FileFunction):
    """Write content to file."""

    def __init__(self) -> None:
        """Initialize write file tool."""
        schema = vol.Schema(
            {
                vol.Required("path"): cv.template,
                vol.Required("content"): exact_text_template,
                vol.Optional("allow_dir"): vol.All(cv.ensure_list, [cv.template]),
                vol.Optional("restrict_to_allow_dir", default=False): bool,
            }
        )
        super().__init__(schema)

    @owns_execution_receipts
    async def execute(
        self,
        hass: HomeAssistant,
        function_config: dict[str, Any],
        arguments: dict[str, Any],
        llm_context: FunctionExecutionContext | None,
        exposed_entities: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Write content to file."""
        path_template: Template = function_config["path"]
        path_str = path_template.async_render(arguments, parse_result=False)
        content_template: Template = function_config["content"]
        content = render_exact_text(content_template, arguments, hass=hass)

        try:
            allow_dirs = self._render_allow_dirs(
                hass,
                function_config.get("allow_dir", []),
                arguments,
                include_defaults=function_config.get("restrict_to_allow_dir")
                is not True,
            )
            target_path = await hass.async_add_executor_job(
                self._resolve_path, hass, path_str, allow_dirs
            )
            await async_recheck_delayed_origin(hass)
            await async_ensure_workspace(
                hass, self.get_working_dir(hass), target=target_path
            )
            async with _get_edit_lock(hass, target_path):
                await async_recheck_delayed_origin(hass)
                receipt = execution_started(
                    kind="file_write",
                    prepared={
                        "path": os.path.normcase(str(target_path)),
                        "content": content,
                    },
                )
                bytes_written = await _async_settle_native_edit(
                    hass.async_add_executor_job(
                        partial(
                            _atomic_replace_text,
                            target_path,
                            content,
                            create_parents=True,
                        )
                    )
                )
                execution_completed(receipt)

        except Exception as err:
            log_handled_failure(_LOGGER, "Function Tool file write failed", err)
            return backend_failure(str(err), err)

        return {
            "success": True,
            "path": str(target_path),
            "bytes_written": bytes_written,
        }


class EditFileFunction(FileFunction):
    """Edit file with find-and-replace."""

    def __init__(self) -> None:
        """Initialize edit file tool."""
        schema = vol.Schema(
            {
                vol.Required("path"): cv.template,
                vol.Required("old_text"): exact_text_template,
                vol.Required("new_text"): exact_text_template,
                vol.Optional("allow_dir"): vol.All(cv.ensure_list, [cv.template]),
                vol.Optional("restrict_to_allow_dir", default=False): bool,
            }
        )
        super().__init__(schema)

    @owns_execution_receipts
    async def execute(
        self,
        hass: HomeAssistant,
        function_config: dict[str, Any],
        arguments: dict[str, Any],
        llm_context: FunctionExecutionContext | None,
        exposed_entities: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Edit file with find-and-replace."""
        path_template: Template = function_config["path"]
        path_str = path_template.async_render(arguments, parse_result=False)
        old_text_template: Template = function_config["old_text"]
        old_text = render_exact_text(old_text_template, arguments, hass=hass)
        if not old_text:
            return backend_failure("Search text must not be empty")
        new_text_template: Template = function_config["new_text"]
        new_text = render_exact_text(new_text_template, arguments, hass=hass)

        try:
            allow_dirs = self._render_allow_dirs(
                hass,
                function_config.get("allow_dir", []),
                arguments,
                include_defaults=function_config.get("restrict_to_allow_dir")
                is not True,
            )
            target_path = await hass.async_add_executor_job(
                self._resolve_path, hass, path_str, allow_dirs
            )
            await async_recheck_delayed_origin(hass)
            await async_ensure_workspace(
                hass, self.get_working_dir(hass), target=target_path
            )
            async with _get_edit_lock(hass, target_path):
                # Another edit can hold this lock past revocation. Check both
                # before reading and before using the returned snapshot.
                await async_recheck_delayed_origin(hass)
                content, fingerprint = await hass.async_add_executor_job(
                    _read_text_bounded_snapshot, target_path, path_str
                )
                await async_recheck_delayed_origin(hass)

                first_match = content.find(old_text)
                if first_match == -1:
                    return backend_failure(
                        f"Text not found in file: {old_text[:50]}..."
                    )

                # A second match may start inside the first match's range.
                if content.find(old_text, first_match + 1) != -1:
                    return backend_failure(
                        "Text appears more than once in file. "
                        "Please provide more specific text to ensure single replacement."
                    )

                new_content = (
                    content[:first_match]
                    + new_text
                    + content[first_match + len(old_text) :]
                )
                receipt = execution_started(
                    kind="file_edit",
                    prepared={
                        "path": os.path.normcase(str(target_path)),
                        "old_text": old_text,
                        "new_text": new_text,
                    },
                )
                await _async_settle_native_edit(
                    hass.async_add_executor_job(
                        _atomic_replace_text_if_unchanged,
                        target_path,
                        new_content,
                        fingerprint,
                    )
                )
                execution_completed(receipt)

        except Exception as err:
            log_handled_failure(_LOGGER, "Function Tool file edit failed", err)
            return backend_failure(str(err), err)

        return {
            "success": True,
            "path": str(target_path),
            "replacements": 1,
        }
