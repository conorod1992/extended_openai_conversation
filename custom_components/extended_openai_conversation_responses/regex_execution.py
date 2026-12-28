"""Bound administrator-configured regex work outside the Home Assistant process."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import suppress
from functools import partial
from itertools import pairwise
import json
import logging
import os
import re
import selectors
import subprocess
import sys
from typing import Any
from weakref import WeakValueDictionary

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import (
    CONF_SPEECH_PROCESSING_ENABLED,
    CONF_SPEECH_REGEX_REPLACEMENTS,
    CONF_SPEECH_SKIP_STRUCK,
    CONF_SPEECH_STRIP_MARKDOWN,
    CONF_SPEECH_STRIP_URLS,
    DEFAULT_SPEECH_PROCESSING_ENABLED,
    DEFAULT_SPEECH_REGEX_REPLACEMENTS,
    DEFAULT_SPEECH_SKIP_STRUCK,
    DEFAULT_SPEECH_STRIP_MARKDOWN,
    DEFAULT_SPEECH_STRIP_URLS,
    MAX_SPEECH_REGEX_PATTERN_LENGTH,
    MAX_SPEECH_REGEX_REPLACEMENT_LENGTH,
    MAX_SPEECH_REGEX_RULES,
)
from .operation_settlement import async_wait_owned_cleanup
from .speech import (
    _built_in_cleanup,
    _final_whitespace_cleanup,
    _LiteralSpan,
    _SpeechText,
)
from .strict_json import has_surrogate

_LOGGER = logging.getLogger(__name__)
_CONFIGURED_REGEX_TIMEOUT_SECONDS = 1.0
_SCHEMA_STARTUP_TIMEOUT_SECONDS = 2.0
_SELECTABLE_PIPES = os.name == "posix"
_SCHEMA_STARTUP = """\
import jsonschema, sys
sys.stdout.write("!")
sys.stdout.flush()
"""
_SPEECH_REGEX_WORKERS = 4
_SPEECH_REGEX_SLOT_TIMEOUT_SECONDS = 0.1
_SPEECH_REGEX_SLOTS: WeakValueDictionary[
    asyncio.AbstractEventLoop, asyncio.BoundedSemaphore
] = WeakValueDictionary()
# This exact integration-owned revision expression has bounded work: the start
# anchor and fixed 64-character class cannot backtrack catastrophically. Never
# compile caller-supplied expressions in the parent. Matching the exact spelling
# and flags also preserves stdlib `$` semantics (including a final newline).
_FIXED_REVISION_PATTERN = re.compile(r"^[0-9a-f]{64}$")
MAX_SPEECH_REPLACEMENT_INPUT_CHARS = 32_768
MAX_SPEECH_REPLACEMENT_OUTPUT_CHARS = 65_536
MAX_SPEECH_REPLACEMENT_EXPANSION = 4
MIN_SPEECH_REPLACEMENT_OUTPUT_ALLOWANCE = 4_096


class _SpeechRegexWorkerBusy(HomeAssistantError):
    """Speech replacement capacity was unavailable within its wait budget."""


# Only the two schema operations need jsonschema. Input arrives over stdin.
# A slow pattern can hold only the child's GIL, and the parent can terminate
# the child at the deadline.
_REGEX_WORKER = r"""
from bisect import bisect_right
import json
import re
import sys

class OutputLimitError(Exception):
    pass


def bounded_sub(pattern, replacement, text, max_chars, spans):
    compiled = re.compile(pattern)
    # Validate backreferences even when the pattern finds no matches.
    compiled.sub(replacement, "", count=-1)
    # CPython 3.14 exposes literal/group pieces here. Account for each group
    # before joining it: even one expanded match can otherwise exceed the budget.
    template = re._parser.parse_template(replacement, compiled)
    if not isinstance(template, list) or not all(
        isinstance(part, (str, int)) for part in template
    ):
        raise re.error("Unsupported replacement template format")
    pieces = []
    size = 0
    end = 0
    copied_spans = []
    span_ends = [span[1] for span in spans]

    def append_span(start, end, kind):
        if start < end:
            if copied_spans and copied_spans[-1][1:] == [start, kind]:
                copied_spans[-1][1] = end
            else:
                copied_spans.append([start, end, kind])

    def copy_spans(start, end, output_start):
        for index in range(bisect_right(span_ends, start), len(spans)):
            left, right, kind = spans[index]
            if left >= end:
                break
            append_span(
                output_start + max(left, start) - start,
                output_start + min(right, end) - start,
                kind,
            )

    for match in compiled.finditer(text):
        gap = match.start() - end
        size += gap
        if max_chars > 0 and size > max_chars:
            raise OutputLimitError
        if gap:
            pieces.append(text[end:match.start()])
            copy_spans(end, match.start(), size - gap)
        replacement_start = size
        containing = bisect_right(span_ends, match.start())
        in_code = (
            containing < len(spans) and spans[containing][2] in {"code", "block_code"}
            and spans[containing][0] <= match.start()
            and match.end() <= spans[containing][1]
        )
        for part in template:
            expanded = (match.group(part) or "") if isinstance(part, int) else part
            size += len(expanded)
            if max_chars > 0 and size > max_chars:
                raise OutputLimitError
            if expanded:
                pieces.append(expanded)
                if isinstance(part, int) and not in_code:
                    copy_spans(match.start(part), match.end(part), size - len(expanded))
        if in_code:
            append_span(replacement_start, size, spans[containing][2])
        end = match.end()
    copy_spans(end, len(text), size)
    size += len(text) - end
    if max_chars > 0 and size > max_chars:
        raise OutputLimitError
    pieces.append(text[end:])
    return "".join(pieces), copied_spans


payload = json.load(sys.stdin)
op = payload.get("op")
if op == "search_many":
    results = []
    invalid = []
    for index, item in enumerate(payload.get("items", [])):
        try:
            results.append(
                re.search(item["pattern"], item["text"], int(item.get("flags", 0)))
                is not None
            )
        except re.error as err:
            results.append(False)
            invalid.append([index, str(err)])
    output = {"results": results, "invalid": invalid}
elif op == "match_keys":
    keys = payload.get("keys", [])
    try:
        patterns = [re.compile(pattern) for pattern in payload.get("patterns", [])]
        output = {"results": [any(pattern.search(key) is not None for pattern in patterns)
                              for key in keys], "invalid": []}
    except re.error as err:
        output = {"results": [False] * len(keys), "invalid": [[0, str(err)]]}
elif op == "schema_keys":
    from jsonschema import Draft202012Validator
    from jsonschema._utils import find_evaluated_property_keys_by_schema
    from referencing import Registry

    def explicit_contract(schema):
        if not isinstance(schema, dict):
            return schema
        projected = dict(schema)
        # A permissive default does not establish that the tool consumes a key.
        for key in ("additionalProperties", "unevaluatedProperties"):
            if projected.get(key) is True:
                del projected[key]
        for key in ("properties", "patternProperties", "dependentSchemas", "$defs", "definitions"):
            if isinstance(projected.get(key), dict):
                projected[key] = {name: explicit_contract(child) for name, child in projected[key].items()}
        for key in ("allOf", "anyOf", "oneOf", "prefixItems"):
            if isinstance(projected.get(key), list):
                projected[key] = [explicit_contract(child) for child in projected[key]]
        for key in ("if", "then", "else", "not", "items", "contains", "additionalProperties", "unevaluatedProperties"):
            if isinstance(projected.get(key), dict):
                projected[key] = explicit_contract(projected[key])
        return projected

    schema, instance, keys = payload["schema"], payload["instance"], payload["keys"]
    registry = Registry()  # No network retrieval for authored references.
    evaluated = set()
    if Draft202012Validator(schema, registry=registry).is_valid(instance):
        explicit = explicit_contract(schema)
        evaluated.update(find_evaluated_property_keys_by_schema(
            Draft202012Validator(explicit, registry=registry), instance, explicit
        ))
    output = {"results": [key in evaluated for key in keys], "invalid": []}
elif op == "native_schema_keys":
    from jsonschema import Draft202012Validator
    from referencing import Registry
    from referencing.jsonschema import DRAFT202012

    queries = {tuple(path): set(keys) for path, keys in payload["queries"]}
    children = {}
    for path in queries:
        for index, key in enumerate(path):
            children.setdefault(path[:index], set()).add(key)
    declared = {path: set() for path in queries}
    seen = set()

    def subschema(validator, schema):
        return validator.evolve(
            schema=schema,
            _resolver=validator._resolver.in_subresource(DRAFT202012.create_resource(schema)),
        )

    def visit(validator, value, path):
        schema = validator.schema
        if not isinstance(schema, dict) or (id(schema), path) in seen:
            return
        seen.add((id(schema), path))
        if "$ref" in schema:
            resolved = validator._resolver.lookup(schema["$ref"])
            visit(validator.evolve(schema=resolved.contents, _resolver=resolved.resolver), value, path)
        for keyword in ("allOf", "anyOf", "oneOf"):
            for branch in schema.get(keyword, ()):
                child = subschema(validator, branch)
                if child.is_valid(value):
                    visit(child, value, path)
        if "if" in schema:
            condition = subschema(validator, schema["if"])
            matches = condition.is_valid(value)
            if matches:
                visit(condition, value, path)
            selected = schema.get("then" if matches else "else")
            if selected is not None:
                visit(subschema(validator, selected), value, path)
        if isinstance(value, dict):
            properties = schema.get("properties", {})
            patterns = schema.get("patternProperties", {})
            if path in queries:
                declared[path].update(set(properties) & queries[path])
                declared[path].update(set(schema.get("required", ())) & queries[path])
                declared[path].update(
                    key for key in queries[path] if any(re.search(pattern, key) for pattern in patterns)
                )
            for key, branch in schema.get("dependentSchemas", {}).items():
                if key in value:
                    visit(subschema(validator, branch), value, path)
            for key in children.get(path, ()):
                if key in properties:
                    visit(subschema(validator, properties[key]), value[key], (*path, key))
                for pattern, branch in patterns.items():
                    if re.search(pattern, key):
                        visit(subschema(validator, branch), value[key], (*path, key))
        elif isinstance(value, list):
            prefix = schema.get("prefixItems", ())
            for index in children.get(path, ()):
                branch = prefix[index] if index < len(prefix) else schema.get("items")
                if branch is not None:
                    visit(subschema(validator, branch), value[index], (*path, index))

    schema, instance = payload["schema"], payload["instance"]
    validator = Draft202012Validator(schema, registry=Registry())
    valid = validator.is_valid(instance)
    if valid and queries:
        visit(validator, instance, ())
    # Wildcard additionalProperties alone does not declare any business fields.
    output = {"valid": valid, "results": [
        key in declared[tuple(path)] for path, keys in payload["queries"] for key in keys
    ], "invalid": []}
elif op == "sub_many":
    original = payload.get("text", "")
    text = original
    original_spans = payload.get("literal_spans", [])
    spans = original_spans
    invalid = []
    overflow = False
    max_output_chars = int(payload.get("max_output_chars", 0))
    for item in payload.get("items", []):
        try:
            candidate, candidate_spans = bounded_sub(
                item["pattern"], item["replacement"], text, max_output_chars, spans
            )
        except OutputLimitError:
            overflow = True
            break
        except (re.error, IndexError) as err:
            invalid.append([item["index"], str(err)])
            if payload.get("continue_invalid"):
                continue
            break
        if max_output_chars > 0 and len(candidate) > max_output_chars:
            overflow = True
            break
        text = candidate
        spans = candidate_spans
    output = {
        "text": original if overflow or (invalid and not payload.get("continue_invalid")) else text,
        "invalid": invalid,
        "overflow": overflow,
    }
    if "literal_spans" in payload:
        output["literal_spans"] = (
            original_spans if overflow or (invalid and not payload.get("continue_invalid"))
            else spans
        )
else:
    raise SystemExit("unsupported regex worker operation")
json.dump(output, sys.stdout)
"""


def _decode_regex_worker_result(
    stdout: str, stderr: str, returncode: int
) -> dict[str, Any]:
    """Validate one child-process result without trusting worker output."""
    if returncode != 0:
        detail = stderr.strip() or "regex worker failed"
        raise HomeAssistantError(f"Configured regular expression failed: {detail}")
    try:
        result = json.loads(stdout)
    except (TypeError, ValueError) as err:
        raise HomeAssistantError(
            "Configured regular expression returned invalid data"
        ) from err
    if not isinstance(result, dict):
        raise HomeAssistantError("Configured regular expression returned invalid data")
    return result


def _run_schema_worker(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep trusted imports separate from the deadline for untrusted schemas."""
    encoded = json.dumps(payload).encode()
    with subprocess.Popen(
        [sys.executable, "-I", "-c", _SCHEMA_STARTUP + _REGEX_WORKER],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    ) as process:
        try:
            assert process.stdout is not None
            with selectors.DefaultSelector() as ready:
                ready.register(process.stdout, selectors.EVENT_READ)
                if not ready.select(_SCHEMA_STARTUP_TIMEOUT_SECONDS):
                    raise HomeAssistantError("Schema worker did not start in time")
            if process.stdout.read(1) != b"!":
                raise HomeAssistantError("Schema worker could not start")
            # The worker has no schema, pattern or instance before this call.
            stdout, stderr = process.communicate(
                encoded, timeout=_CONFIGURED_REGEX_TIMEOUT_SECONDS
            )
        except BaseException:
            # The context manager closes the pipes and waits for termination.
            process.kill()
            raise
    return _decode_regex_worker_result(
        stdout.decode(errors="replace"),
        stderr.decode(errors="replace"),
        process.returncode,
    )


def _run_regex_worker(payload: dict[str, Any]) -> dict[str, Any]:
    """Run one bounded operation in an isolated child interpreter."""
    try:
        if _SELECTABLE_PIPES and payload.get("op") in {
            "native_schema_keys",
            "schema_keys",
        }:
            return _run_schema_worker(payload)
        completed = subprocess.run(
            [sys.executable, "-I", "-c", _REGEX_WORKER],
            # ASCII JSON preserves Unicode across an isolated worker's locale.
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=_CONFIGURED_REGEX_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as err:
        raise HomeAssistantError(
            "Configured regular expression exceeded the 1 second execution limit"
        ) from err
    return _decode_regex_worker_result(
        completed.stdout, completed.stderr, completed.returncode
    )


async def _async_stop_regex_worker(process: asyncio.subprocess.Process) -> None:
    """Kill and reap one worker without masking the triggering failure."""
    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.kill()
    await process.wait()


async def _async_run_regex_worker(payload: dict[str, Any]) -> dict[str, Any]:
    """Bound concurrent speech replacements without delaying unconfigured speech."""
    loop = asyncio.get_running_loop()
    slots = _SPEECH_REGEX_SLOTS.get(loop)
    if slots is None:
        slots = _SPEECH_REGEX_SLOTS[loop] = asyncio.BoundedSemaphore(
            _SPEECH_REGEX_WORKERS
        )
    try:
        async with asyncio.timeout(_SPEECH_REGEX_SLOT_TIMEOUT_SECONDS):
            await slots.acquire()
    except TimeoutError as err:
        raise _SpeechRegexWorkerBusy("No speech regex worker became available") from err
    try:
        return await _async_communicate_with_regex_worker(payload)
    finally:
        slots.release()


async def _async_communicate_with_regex_worker(
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Run a killable regex worker whose lifetime follows async cancellation."""
    encoded = json.dumps(payload).encode()
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        _REGEX_WORKER,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    communication = asyncio.create_task(process.communicate(encoded))

    async def stop_and_drain() -> None:
        try:
            # Keep the pipe readers alive until the killed process is reaped.
            # Waiting after cancelling communicate can leave a paused pipe full.
            await _async_stop_regex_worker(process)
        finally:
            communication.cancel()
            await asyncio.gather(communication, return_exceptions=True)

    try:
        async with asyncio.timeout(_CONFIGURED_REGEX_TIMEOUT_SECONDS):
            stdout, stderr = await asyncio.shield(communication)
    except BaseException as err:
        cleanup = asyncio.create_task(stop_and_drain())
        cancellation = await async_wait_owned_cleanup(cleanup)
        with suppress(Exception, asyncio.CancelledError):
            cleanup.result()
        if cancellation is not None:
            raise cancellation from None
        if isinstance(err, TimeoutError):
            raise HomeAssistantError(
                "Configured regular expression exceeded the 1 second execution limit"
            ) from err
        raise
    return _decode_regex_worker_result(
        stdout.decode(errors="replace"),
        stderr.decode(errors="replace"),
        process.returncode or 0,
    )


async def async_search_configured_patterns(
    hass: HomeAssistant,
    checks: list[tuple[str, str, int]],
) -> list[bool]:
    """Isolate configured searches, except the audited fixed revision expression."""
    if not checks:
        return []
    results = [False] * len(checks)
    isolated: list[tuple[int, str, str, int]] = []
    for index, (pattern, text, flags) in enumerate(checks):
        if pattern == _FIXED_REVISION_PATTERN.pattern and flags == 0:
            results[index] = _FIXED_REVISION_PATTERN.search(text) is not None
        else:
            isolated.append((index, pattern, text, flags))
    if not isolated:
        return results
    payload = {
        "op": "search_many",
        "items": [
            {"pattern": pattern, "text": text, "flags": flags}
            for _, pattern, text, flags in isolated
        ],
    }
    result = await hass.async_add_executor_job(_run_regex_worker, payload)
    matches = _checked_search_results(result, len(isolated))
    for (index, _, _, _), matched in zip(isolated, matches, strict=True):
        results[index] = matched
    return results


def match_configured_property_keys(keys: list[str], patterns: list[str]) -> list[bool]:
    """Classify object keys in one bounded worker without a Cartesian payload."""
    if not keys:
        return []
    result = _run_regex_worker({"op": "match_keys", "keys": keys, "patterns": patterns})
    return _checked_search_results(result, len(keys))


def match_authored_schema_keys(
    schema: Mapping[str, Any], instance: Mapping[str, Any], keys: list[str]
) -> set[str]:
    """Use JSON Schema in the killable worker for active property declarations."""
    result = _run_regex_worker(
        {"op": "schema_keys", "schema": schema, "instance": instance, "keys": keys}
    )
    return {
        key
        for key, matched in zip(
            keys, _checked_search_results(result, len(keys)), strict=True
        )
        if matched
    }


def match_native_schema_keys(
    schema: Mapping[str, Any],
    instance: Mapping[str, Any],
    queries: dict[tuple[str | int, ...], set[str]],
) -> dict[tuple[str | int, ...], set[str]] | None:
    """Validate the call and find declarations for fields outside the native wrapper."""
    ordered = [(path, sorted(keys)) for path, keys in queries.items()]
    result = _run_regex_worker(
        {
            "op": "native_schema_keys",
            "schema": schema,
            "instance": instance,
            "queries": ordered,
        }
    )
    matches = _checked_search_results(result, sum(len(keys) for _, keys in ordered))
    if (valid := result.get("valid")) is False:
        return None
    if valid is not True:
        raise HomeAssistantError(
            "Native Function Tool schema worker returned invalid data"
        )
    projected = iter(matches)
    return {path: {key for key in keys if next(projected)} for path, keys in ordered}


def _checked_search_results(result: dict[str, Any], count: int) -> list[bool]:
    """Apply the same fail-closed worker contract to sync and async callers."""
    invalid = result.get("invalid")
    if isinstance(invalid, list) and invalid:
        first = invalid[0]
        detail = (
            first[1]
            if isinstance(first, list) and len(first) > 1
            else "invalid pattern"
        )
        raise HomeAssistantError(f"Invalid configured regular expression: {detail}")
    matches = result.get("results")
    if not isinstance(matches, list) or not all(
        isinstance(item, bool) for item in matches
    ):
        raise HomeAssistantError("Configured regular expression returned invalid data")
    if len(matches) != count:
        raise HomeAssistantError(
            "Configured regular expression returned incomplete data"
        )
    return matches


def _speech_replacement_items(rules: object) -> list[dict[str, Any]] | None:
    """Return a bounded runtime rule payload, or None for malformed stored data."""
    if not isinstance(rules, list):
        return None
    if not rules:
        return []
    if len(rules) > MAX_SPEECH_REGEX_RULES:
        return None
    items: list[dict[str, Any]] = []
    for index, rule in enumerate(rules):
        if not isinstance(rule, Mapping):
            return None
        pattern = rule.get("pattern")
        replacement = rule.get("replacement")
        if not isinstance(pattern, str) or not pattern:
            return None
        if not isinstance(replacement, str):
            return None
        if len(pattern) > MAX_SPEECH_REGEX_PATTERN_LENGTH:
            return None
        if len(replacement) > MAX_SPEECH_REGEX_REPLACEMENT_LENGTH:
            return None
        items.append(
            {
                "index": index,
                "pattern": pattern,
                "replacement": replacement,
            }
        )
    return items


def _speech_output_limit(input_chars: int) -> int:
    """Bound replacement expansion while allowing useful short-text substitutions."""
    return min(
        MAX_SPEECH_REPLACEMENT_OUTPUT_CHARS,
        max(
            MIN_SPEECH_REPLACEMENT_OUTPUT_ALLOWANCE,
            input_chars * MAX_SPEECH_REPLACEMENT_EXPANSION,
        ),
    )


async def _async_apply_speech_replacements(
    text: str,
    rules: object,
    *,
    warnings: list[str] | None = None,
    assistant: str | None = None,
) -> str:
    """Apply all custom substitutions atomically or fail open to the input text."""

    def report(reason: str) -> None:
        message = f"{reason}, preserving spoken text. Use Speech Preview to review the replacements."
        if warnings is not None:
            warnings.append(message)
        _LOGGER.warning("%s%s", f"assistant={assistant} " if assistant else "", message)

    items = _speech_replacement_items(rules)
    if items == []:
        return text
    if items is None:
        report("Speech regex replacements have invalid settings")
        return text
    if len(text) > MAX_SPEECH_REPLACEMENT_INPUT_CHARS:
        report(
            f"Speech regex input exceeds {MAX_SPEECH_REPLACEMENT_INPUT_CHARS} characters"
        )
        return text
    try:
        result = await _async_run_regex_worker(
            {
                "op": "sub_many",
                "text": text,
                "literal_spans": _speech_span_payload(text),
                "items": items,
                "max_output_chars": _speech_output_limit(len(text)),
            }
        )
    except _SpeechRegexWorkerBusy:
        report("Speech regex workers are busy")
        return text
    except HomeAssistantError as err:
        report(
            "Speech regex replacements exceeded the execution time limit"
            if isinstance(err.__cause__, TimeoutError)
            else "Speech regex worker failed"
        )
        return text
    except Exception:
        # Cancellation is a BaseException in supported Python versions and therefore
        # still propagates. Ordinary worker/serialization failures remain fail-open.
        report("Speech regex worker failed")
        return text

    invalid = result.get("invalid")
    if not isinstance(invalid, list):
        report("Speech regex worker returned invalid diagnostics")
        return text
    if invalid:
        first = invalid[0]
        index = first[0] if isinstance(first, list) and first else None
        report(
            f"Speech regex replacement {index + 1} is invalid"
            if type(index) is int and 0 <= index < len(items)
            else "A speech regex replacement is invalid"
        )
        return text
    if result.get("overflow") is True:
        report("Speech regex replacements exceeded the output growth limit")
        return text
    value = result.get("text")
    if not isinstance(value, str) or has_surrogate(value):
        report("Speech regex worker returned invalid text")
        return text
    if len(value) > _speech_output_limit(len(text)):
        report("Speech regex worker exceeded the output limit")
        return text
    return _speech_replacement_text(text, value, result, report=report)


def _speech_span_payload(text: str) -> list[tuple[int, int, str]]:
    return (
        [(span.start, span.end, span.kind) for span in text.spans]
        if isinstance(text, _SpeechText)
        else []
    )


def _speech_replacement_text(
    original: str,
    value: str,
    result: dict[str, Any],
    *,
    report: Callable[[str], None] | None = None,
) -> str:
    """Validate the worker's mapping of literal speech ranges to the new text."""
    if not isinstance(original, _SpeechText):
        return value
    spans = result.get("literal_spans")
    if (
        isinstance(spans, list)
        and len(spans) <= len(value)
        and all(
            isinstance(span, list)
            and len(span) == 3
            and type(span[0]) is int
            and type(span[1]) is int
            and 0 <= span[0] < span[1] <= len(value)
            and (
                span[2] in ("code", "block_code")
                or (
                    span[2] == "escaped"
                    and all(c in ",.;:!?" for c in value[span[0] : span[1]])
                )
            )
            for span in spans
        )
        and all(left[1] <= right[0] for left, right in pairwise(spans))
    ):
        return _SpeechText(value, tuple(_LiteralSpan(*span) for span in spans))
    if report is not None:
        report("Speech regex worker lost literal spans")
    else:
        _LOGGER.warning(
            "Speech regex worker lost literal spans; preserving spoken text"
        )
    return original


async def async_process_speech_text(
    hass: HomeAssistant,
    original_text: str,
    agent_config: Mapping[str, Any],
    *,
    warnings: list[str] | None = None,
    assistant: str | None = None,
) -> str:
    """Run the bounded completed-response speech pipeline used by live and Preview."""
    if not agent_config.get(
        CONF_SPEECH_PROCESSING_ENABLED, DEFAULT_SPEECH_PROCESSING_ENABLED
    ):
        return original_text
    try:
        text = await hass.async_add_executor_job(
            partial(
                _built_in_cleanup,
                original_text,
                skip_struck=agent_config.get(
                    CONF_SPEECH_SKIP_STRUCK, DEFAULT_SPEECH_SKIP_STRUCK
                ),
                markdown=agent_config.get(
                    CONF_SPEECH_STRIP_MARKDOWN, DEFAULT_SPEECH_STRIP_MARKDOWN
                ),
                urls=agent_config.get(
                    CONF_SPEECH_STRIP_URLS, DEFAULT_SPEECH_STRIP_URLS
                ),
            ),
        )
        text = await _async_apply_speech_replacements(
            text,
            agent_config.get(
                CONF_SPEECH_REGEX_REPLACEMENTS, DEFAULT_SPEECH_REGEX_REPLACEMENTS
            ),
            warnings=warnings,
            assistant=assistant,
        )
        return await hass.async_add_executor_job(_final_whitespace_cleanup, text)
    except Exception as err:
        message = "Speech cleanup failed, preserving the original reply."
        if warnings is not None:
            warnings.append(message)
        _LOGGER.warning("%s (%s)", message, type(err).__name__)
        return original_text


def apply_speech_replacements(text: str, rules: object) -> str:
    """Bound the synchronous helper using the same killable worker as live TTS."""
    if not isinstance(rules, list) or not rules:
        return text
    if (
        len(rules) > MAX_SPEECH_REGEX_RULES
        or len(text) > MAX_SPEECH_REPLACEMENT_INPUT_CHARS
    ):
        _LOGGER.warning(
            "Skipping speech regex replacements because safety limits were exceeded"
        )
        return text
    items = []
    for index, rule in enumerate(rules):
        validated = _speech_replacement_items([rule])
        if not validated:
            _LOGGER.warning("Skipping invalid speech regex replacement %s", index)
            continue
        items.append({**validated[0], "index": index})
    if not items:
        return text
    try:
        result = _run_regex_worker(
            {
                "op": "sub_many",
                "text": text,
                "literal_spans": _speech_span_payload(text),
                "items": items,
                "max_output_chars": _speech_output_limit(len(text)),
                "continue_invalid": True,
            }
        )
    except HomeAssistantError, OSError:
        _LOGGER.warning("Speech regex replacement failed; preserving spoken text")
        return text
    for invalid in result.get("invalid", []):
        _LOGGER.warning("Skipping invalid speech regex replacement %s", invalid[0])
    value = result.get("text")
    if (
        not isinstance(value, str)
        or len(value) > _speech_output_limit(len(text))
        or has_surrogate(value)
    ):
        return text
    return _speech_replacement_text(text, value, result)
