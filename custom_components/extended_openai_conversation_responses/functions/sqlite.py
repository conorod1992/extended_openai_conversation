"""SQLite tool for database queries."""

from __future__ import annotations

import base64
from collections.abc import Callable
from datetime import datetime
from functools import partial
import logging
import math
from pathlib import Path
import sqlite3
import time
from typing import TYPE_CHECKING, Any
from urllib import parse

import orjson
from sqlalchemy.dialects.sqlite import dialect as sqlite_dialect
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
import voluptuous as vol

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv, recorder
from homeassistant.helpers.template import Template

from ..exceptions import (
    SQLiteDeadlineExceeded,
    SQLiteResultLimitExceeded,
    SQLiteResultValueError,
)
from ..execution_outcomes import owns_read_only_execution_receipts
from .base import Function
from .exact_text import ExactTextTemplate, render_exact_text

if TYPE_CHECKING:
    from ..delayed_tools import FunctionExecutionContext

_LOGGER = logging.getLogger(__name__)
_DEFAULT_MAX_ROWS = 1000
_MAX_MAX_ROWS = 10000
_DEFAULT_QUERY_TIMEOUT_SECONDS = 5.0
_MAX_QUERY_TIMEOUT_SECONDS = 30.0
_DEFAULT_MAX_RESULT_BYTES = 1024 * 1024
_MAX_MAX_RESULT_BYTES = 4 * 1024 * 1024
_PROGRESS_HANDLER_STEPS = 1000
_SQLITE_MIN_INTEGER = -(2**63)
_SQLITE_MAX_INTEGER = 2**63 - 1

# mode=ro protects the primary database file, but SQLite statements such as ATTACH
# and VACUUM INTO can still have filesystem side effects. Reject every authorizer
# opcode capable of changing database or schema state as a second, statement-level
# boundary. PRAGMA is denied too because some pragmas mutate connection/database state.
_DENIED_SQLITE_ACTIONS = frozenset(
    action
    for action in (
        sqlite3.SQLITE_INSERT,
        sqlite3.SQLITE_UPDATE,
        sqlite3.SQLITE_DELETE,
        sqlite3.SQLITE_CREATE_INDEX,
        sqlite3.SQLITE_CREATE_TABLE,
        sqlite3.SQLITE_CREATE_TEMP_INDEX,
        sqlite3.SQLITE_CREATE_TEMP_TABLE,
        sqlite3.SQLITE_CREATE_TEMP_TRIGGER,
        sqlite3.SQLITE_CREATE_TEMP_VIEW,
        sqlite3.SQLITE_CREATE_TRIGGER,
        sqlite3.SQLITE_CREATE_VIEW,
        sqlite3.SQLITE_CREATE_VTABLE,
        sqlite3.SQLITE_DROP_INDEX,
        sqlite3.SQLITE_DROP_TABLE,
        sqlite3.SQLITE_DROP_TEMP_INDEX,
        sqlite3.SQLITE_DROP_TEMP_TABLE,
        sqlite3.SQLITE_DROP_TEMP_TRIGGER,
        sqlite3.SQLITE_DROP_TEMP_VIEW,
        sqlite3.SQLITE_DROP_TRIGGER,
        sqlite3.SQLITE_DROP_VIEW,
        sqlite3.SQLITE_DROP_VTABLE,
        sqlite3.SQLITE_ALTER_TABLE,
        sqlite3.SQLITE_REINDEX,
        sqlite3.SQLITE_ANALYZE,
        sqlite3.SQLITE_ATTACH,
        sqlite3.SQLITE_DETACH,
        sqlite3.SQLITE_PRAGMA,
        sqlite3.SQLITE_TRANSACTION,
        sqlite3.SQLITE_SAVEPOINT,
    )
)


def _read_only_authorizer(
    action: int,
    _arg1: str | None,
    _arg2: str | None,
    _database: str | None,
    _trigger: str | None,
) -> int:
    """Reject SQLite operations outside the tool's read-only contract."""
    return (
        sqlite3.SQLITE_DENY if action in _DENIED_SQLITE_ACTIONS else sqlite3.SQLITE_OK
    )


def _read_only_sqlite_uri(db_url: str) -> str:
    """Normalize a SQLite path or file URI and force mode=ro."""
    if not isinstance(db_url, str) or not db_url.strip():
        raise HomeAssistantError("SQLite db_url must be a nonempty path or file: URI")
    if db_url == ":memory:":
        raise HomeAssistantError("SQLite in-memory databases are not supported")

    # SQLAlchemy/remote URLs are not filesystem overrides. Allow Windows drive
    # paths as well as ordinary relative/absolute paths, without echoing a URL.
    if "://" in db_url and not db_url.startswith("file:"):
        raise HomeAssistantError("SQLite db_url must be a filesystem path or file: URI")

    if db_url.startswith("file:"):
        uri = db_url
    else:
        uri = Path(db_url).expanduser().resolve().as_uri()

    scheme, netloc, path, query_string, fragment = parse.urlsplit(uri)
    if scheme != "file":
        raise HomeAssistantError("SQLite db_url must be a filesystem path or file: URI")
    if "@" in netloc:
        raise HomeAssistantError("SQLite file: URI must not contain credentials")
    query_params = parse.parse_qs(query_string, keep_blank_values=True)
    if (
        not path
        or parse.unquote(path) == ":memory:"
        or "memory" in query_params.get("mode", [])
    ):
        raise HomeAssistantError(
            "SQLite in-memory or unnamed databases are not supported"
        )
    query_params["mode"] = ["ro"]
    new_query_string = parse.urlencode(query_params, doseq=True)
    return parse.urlunsplit((scheme, netloc, path, new_query_string, fragment))


def _recorder_sqlite_uri(db_url: str) -> str:
    """Use SQLAlchemy's SQLite filename semantics without creating an engine."""
    try:
        url = make_url(db_url)
        if url.drivername not in {"sqlite", "sqlite+pysqlite"}:
            raise HomeAssistantError(
                "SQLite default requires a SQLite Recorder; configure an explicit db_url path or file: URI"
            )
        if not url.database or url.database == ":memory:":
            raise HomeAssistantError(
                "SQLite Recorder must use a named on-disk database"
            )
        args, options = sqlite_dialect().create_connect_args(url)
    except ArgumentError, TypeError, ValueError:
        # SQLAlchemy parse errors can contain the original credential-bearing URL.
        raise HomeAssistantError(
            "SQLite Recorder database URL is unsupported"
        ) from None
    filename = args[0]
    # Without uri=true, even a name starting with 'file:' is a literal filename.
    # Convert that path to an escaped file URI before the common read-only guard.
    return _read_only_sqlite_uri(
        filename if options.get("uri") else Path(filename).resolve().as_uri()
    )


def _unique_column_names(names: list[str]) -> list[str]:
    """Keep every result column, reserving explicit aliases before suffixing duplicates."""
    reserved = set(names)
    used: set[str] = set()
    result = []
    for name in names:
        candidate = name
        if candidate in used:
            suffix = 2
            while f"{name}_{suffix}" in reserved or f"{name}_{suffix}" in used:
                suffix += 1
            candidate = f"{name}_{suffix}"
        used.add(candidate)
        result.append(candidate)
    return result


def _json_safe_sqlite_value(value: Any) -> Any:
    """Convert BLOBs and reject numbers the JSON encoder would turn into null."""
    if isinstance(value, float) and not math.isfinite(value):
        raise SQLiteResultValueError()
    if isinstance(value, bytes):
        return {"type": "base64", "data": base64.b64encode(value).decode("ascii")}
    return value


def _serialized_row_bytes(row: dict[str, Any]) -> int:
    """Measure a row with the compact UTF-8 encoder used for tool results."""
    return len(orjson.dumps(row))


def _set_sqlite_result_limit(conn: sqlite3.Connection, max_result_bytes: int) -> None:
    """Bound any single SQLite string/BLOB before Python can materialize it."""
    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, max_result_bytes)


def _execute_sqlite_query(
    db_url: str | Callable[[], str],
    query: str,
    single: bool,
    max_rows: int,
    timeout_seconds: float = _DEFAULT_QUERY_TIMEOUT_SECONDS,
    max_result_bytes: int = _DEFAULT_MAX_RESULT_BYTES,
    parameters: dict[str, Any] | None = None,
) -> dict[str, Any] | list[dict[str, Any]]:
    """Execute a time-, row-, and byte-bounded read-only SQLite query."""
    if callable(db_url):
        db_url = db_url()
    deadline = time.monotonic() + timeout_seconds
    timed_out = False

    def check_deadline() -> None:
        if time.monotonic() >= deadline:
            raise SQLiteDeadlineExceeded(
                "SQLite query exceeded the configured execution deadline of "
                f"{timeout_seconds:g} seconds"
            )

    def progress_handler() -> int:
        nonlocal timed_out
        if time.monotonic() >= deadline:
            timed_out = True
            return 1
        return 0

    conn = sqlite3.connect(
        db_url, uri=True, timeout=max(0, deadline - time.monotonic())
    )
    try:
        # Apply SQLite's own length ceiling before executing user SQL so oversized
        # strings/BLOBs are rejected by the engine rather than materialized first.
        _set_sqlite_result_limit(conn, max_result_bytes)
        # Set the built-in read-only guard before installing the authorizer because
        # the authorizer deliberately rejects user-issued PRAGMA statements.
        conn.execute("PRAGMA query_only = ON")
        check_deadline()
        # Progress callbacks do not run during native lock waits. Round up to
        # SQLite's milliseconds; post-operation checks reject any late success.
        busy_ms = math.ceil(max(0, deadline - time.monotonic()) * 1000)
        conn.execute(f"PRAGMA busy_timeout = {busy_ms}")
        conn.set_authorizer(_read_only_authorizer)
        conn.set_progress_handler(progress_handler, _PROGRESS_HANDLER_STEPS)
        try:
            cursor = (
                conn.execute(query)
                if parameters is None
                else conn.execute(query, parameters)
            )
            check_deadline()
            if cursor.description is None:
                raise HomeAssistantError("SQLite query did not return any columns")

            names = _unique_column_names(
                [description[0] for description in cursor.description]
            )
            if single:
                row = cursor.fetchone()
                check_deadline()
                if row is None:
                    return {}
                result = {
                    name: _json_safe_sqlite_value(val)
                    for name, val in zip(names, row, strict=False)
                }
                result_bytes = _serialized_row_bytes(result)
                if result_bytes > max_result_bytes:
                    raise SQLiteResultLimitExceeded(
                        "SQLite query result exceeded the configured result-size "
                        f"limit of {max_result_bytes} bytes"
                    )
                check_deadline()
                return result

            results: list[dict[str, Any]] = []
            result_bytes = 2  # Opening and closing brackets.
            for row_number, row in enumerate(cursor, start=1):
                check_deadline()
                if row_number > max_rows:
                    raise SQLiteResultLimitExceeded(
                        f"SQLite query returned more than {max_rows} rows; "
                        "add a LIMIT clause or increase max_rows"
                    )
                item = {
                    name: _json_safe_sqlite_value(val)
                    for name, val in zip(names, row, strict=False)
                }
                result_bytes += _serialized_row_bytes(item) + (1 if results else 0)
                if result_bytes > max_result_bytes:
                    raise SQLiteResultLimitExceeded(
                        "SQLite query result exceeded the configured result-size "
                        f"limit of {max_result_bytes} bytes"
                    )
                results.append(item)
            check_deadline()
            return results
        except sqlite3.DataError as err:
            if "too big" in str(err).lower():
                raise SQLiteResultLimitExceeded(
                    "SQLite query result exceeded the configured result-size "
                    f"limit of {max_result_bytes} bytes"
                ) from err
            raise
        except sqlite3.OperationalError as err:
            if timed_out or time.monotonic() >= deadline:
                raise SQLiteDeadlineExceeded(
                    "SQLite query exceeded the configured execution deadline of "
                    f"{timeout_seconds:g} seconds"
                ) from err
            raise
        finally:
            conn.set_progress_handler(None, 0)
    finally:
        conn.close()


class _ParameterTemplate(Template):
    """Retain authored text before HA normalizes the template source."""

    def __init__(self, source: str, hass: HomeAssistant) -> None:
        super().__init__(source, hass)
        self.source = source


def _parameter_template(value: Any) -> Template:
    validated = cv.template(value)
    if isinstance(validated, _ParameterTemplate):
        return validated
    source = value if isinstance(value, str) else validated.template
    return _ParameterTemplate(source, validated.hass)


def _resource_limit(
    value: Any, *, minimum: int | float, maximum: int | float, integer: bool = False
) -> int | float:
    """Accept historical numeric strings and exact integral floats."""
    try:
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise ValueError
        number: int | float
        if integer:
            number = int(value)
            if isinstance(value, float) and value != number:
                raise ValueError
        else:
            number = float(value)
        if not minimum <= number <= maximum:
            raise ValueError
    except ValueError, OverflowError:
        kind = "an integer" if integer else "a finite number"
        raise vol.Invalid(
            f"must be {kind} between {minimum:g} and {maximum:g}"
        ) from None
    return number


_RESOURCE_LIMITS = {
    vol.Optional("max_rows", default=_DEFAULT_MAX_ROWS): partial(
        _resource_limit, minimum=1, maximum=_MAX_MAX_ROWS, integer=True
    ),
    vol.Optional("timeout", default=_DEFAULT_QUERY_TIMEOUT_SECONDS): partial(
        _resource_limit, minimum=0.1, maximum=_MAX_QUERY_TIMEOUT_SECONDS
    ),
    vol.Optional("max_result_bytes", default=_DEFAULT_MAX_RESULT_BYTES): partial(
        _resource_limit, minimum=1024, maximum=_MAX_MAX_RESULT_BYTES, integer=True
    ),
}
_RESOURCE_LIMIT_SCHEMA = vol.Schema(_RESOURCE_LIMITS)


class SqliteFunction(Function):
    def __init__(self) -> None:
        """Initialize sqlite tool."""
        super().__init__(
            vol.Schema(
                {
                    vol.Optional("query"): str,
                    vol.Optional("parameters"): {str: _parameter_template},
                    vol.Optional("string_parameters"): [str],
                    vol.Optional("db_url"): str,
                    vol.Optional("single"): bool,
                    **_RESOURCE_LIMITS,
                }
            )
        )

    def is_exposed(
        self, entity_id: str, exposed_entities: list[dict[str, Any]]
    ) -> bool:
        return any(
            exposed_entity["entity_id"] == entity_id
            for exposed_entity in exposed_entities
        )

    def is_exposed_entity_in_query(
        self, query: str, exposed_entities: list[dict[str, Any]]
    ) -> bool:
        exposed_entity_ids = list(
            map(lambda e: f"'{e['entity_id']}'", exposed_entities)
        )
        return any(
            exposed_entity_id in query for exposed_entity_id in exposed_entity_ids
        )

    def raise_error(self, msg: str = "Unexpected error occurred.") -> None:
        raise HomeAssistantError(msg)

    def get_default_db_url(self, hass: HomeAssistant) -> str:
        try:
            instance = recorder.get_instance(hass)
        except KeyError, RuntimeError:
            raise HomeAssistantError(
                "SQLite default requires an available Recorder; configure an explicit db_url path or file: URI"
            ) from None
        if not isinstance(instance.db_url, str):
            raise HomeAssistantError("SQLite Recorder database URL is unavailable")
        return _recorder_sqlite_uri(instance.db_url)

    def set_url_read_only(self, url: str) -> str:
        return _read_only_sqlite_uri(url)

    @owns_read_only_execution_receipts
    async def execute(
        self,
        hass: HomeAssistant,
        function_config: dict[str, Any],
        arguments: dict[str, Any],
        llm_context: FunctionExecutionContext | None,
        exposed_entities: list[dict[str, Any]],
    ) -> dict[str, Any] | list[dict[str, Any]]:
        # This implementation enforces read-only I/O and has no effect to receipt.
        try:
            limits = _RESOURCE_LIMIT_SCHEMA(
                {
                    field.schema: function_config[field.schema]
                    for field in _RESOURCE_LIMITS
                    if field.schema in function_config
                }
            )
        except vol.Invalid as err:
            raise HomeAssistantError(f"Invalid SQLite resource limit: {err}") from err
        query = function_config.get("query", "{{query}}")

        template_arguments = {
            **arguments,
            "is_exposed": lambda e: self.is_exposed(e, exposed_entities),
            "is_exposed_entity_in_query": lambda q: self.is_exposed_entity_in_query(
                q, exposed_entities
            ),
            "exposed_entities": exposed_entities,
            "raise": self.raise_error,
            "validate_datetime": _validate_datetime,
        }

        q = Template(query, hass).async_render(template_arguments)
        string_parameters = set(function_config.get("string_parameters", ()))
        if string_parameters - function_config.get("parameters", {}).keys():
            raise HomeAssistantError(
                "SQLite string_parameters must name configured parameters"
            )
        parameters: dict[str, str | int | float | None] = {}
        for name, raw in function_config.get("parameters", {}).items():
            rendered: object
            if name in string_parameters:
                source = (
                    raw.source
                    if isinstance(raw, _ParameterTemplate)
                    else raw.template
                    if isinstance(raw, Template)
                    else str(raw)
                )
                rendered = render_exact_text(
                    ExactTextTemplate(source, hass), template_arguments
                )
            else:
                value = raw if isinstance(raw, Template) else Template(str(raw), hass)
                rendered = value.async_render(template_arguments)
            if not isinstance(rendered, (str, int, float, type(None))) or (
                isinstance(rendered, float) and not math.isfinite(rendered)
            ):
                raise HomeAssistantError("SQLite parameters must be scalar values")
            if isinstance(rendered, int) and not (
                _SQLITE_MIN_INTEGER <= rendered <= _SQLITE_MAX_INTEGER
            ):
                raise HomeAssistantError(
                    "SQLite integer parameters must fit in the signed 64-bit range"
                )
            parameters[name] = rendered
        _LOGGER.debug("SQLite query rendered characters=%d", len(q))

        prepare_db_url = (
            partial(self.set_url_read_only, function_config["db_url"])
            if "db_url" in function_config
            else partial(self.get_default_db_url, hass)
        )
        try:
            return await hass.async_add_executor_job(
                _execute_sqlite_query,
                prepare_db_url,
                q,
                function_config.get("single") is True,
                limits["max_rows"],
                limits["timeout"],
                limits["max_result_bytes"],
                *((parameters,) if "parameters" in function_config else ()),
            )
        except sqlite3.Error as err:
            raise HomeAssistantError(f"SQLite query failed: {err}") from err


def _validate_datetime(value: Any) -> str:
    """Validate the local datetime convention used by the Recorder examples."""
    if not isinstance(value, str):
        raise HomeAssistantError("Expected a datetime in YYYY-MM-DD HH:MM:SS format")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except ValueError as err:
        raise HomeAssistantError(
            "Expected a datetime in YYYY-MM-DD HH:MM:SS format"
        ) from err
    if parsed.strftime("%Y-%m-%d %H:%M:%S") != value:
        raise HomeAssistantError("Expected a datetime in YYYY-MM-DD HH:MM:SS format")
    return value
