"""Versioned lossless private fields; never interpret user data as redaction."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any

import yaml

from .backup_input import check_decoded_structure
from .bounded_json import check_redaction_budget
from .const import CONF_CONVERSATION_HEADER, CONF_CUSTOM_HTTP_HEADERS
from .strict_json import check_document_unicode
from .yaml_serialization import YamlLimits, load_unicode_yaml

PRIVATE_BACKUP_VERSION = 6
PRIVATE_TRANSFER_VERSION = 3
_ENCODING = "yaml-safe-v1"
_LIMIT = 128 * 1024 * 1024
# These fields can contain a complete Request Rules collection. They get a
# separate composition budget; the archive and other sections keep their limits.
_FIELD_LIMITS = YamlLimits(
    max_source_bytes=8 * 1024 * 1024,
    max_nodes=125_000,
    max_expanded_nodes=250_000,
)


class DecodedPrivateDocument(dict[str, Any]):
    """Internal provenance, never a user-controlled wire marker."""

    excluded_header_connection = False


def encode_field(value: Any) -> dict[str, Any]:
    check_redaction_budget(value, _LIMIT)
    # Escape Unicode line separators: YAML otherwise folds NEL into spaces.
    content = yaml.safe_dump(value, sort_keys=False, allow_unicode=False)
    field = {"encoding": _ENCODING, "content": content}
    # Validate only this encoded field using the same constructor as import.
    # Bulk stores use JSON and never need to be parsed to verify this codec.
    decode_field(field)
    return field


def decode_field(value: Any) -> Any:
    if not isinstance(value, dict) or set(value) != {"encoding", "content"}:
        raise ValueError("Invalid private field encoding")
    if value["encoding"] != _ENCODING or not isinstance(value["content"], str):
        raise ValueError("Unsupported private field encoding")
    decoded = load_unicode_yaml(value["content"], limits=_FIELD_LIMITS)
    check_redaction_budget(decoded, _LIMIT)
    check_document_unicode(decoded)
    return decoded


def is_private_document(value: Any) -> bool:
    if not isinstance(value, dict) or type(value.get("version")) is not int:
        return False
    return (
        value.get("format") == "extended_openai_conversation_backup"
        and value.get("version") == PRIVATE_BACKUP_VERSION
    ) or (
        value.get("format") == "extended_openai_conversation_transfer"
        and value.get("version") == PRIVATE_TRANSFER_VERSION
        and value.get("mode") == "custom"
    )


def encode_document(snapshot: dict[str, Any]) -> dict[str, Any]:
    # Wire documents must never retain the internal already-decoded subtype.
    result = dict(snapshot)
    if result["format"] == "extended_openai_conversation_backup":
        agent = result["agent"]
        result["agent"] = {**agent, "config": encode_field(agent["config"])}
        result["request_rules"] = encode_field(result["request_rules"])
    else:
        sections = result["sections"]
        result["sections"] = {
            key: encode_field(value)
            if key in {"configuration", "request_rules"}
            else value
            for key, value in sections.items()
        }
    if "provider_connection" in result:
        # A partial restore could silently swap an authenticated route for
        # the fallback API key. Keep the whole connection local in this case.
        connection = result["provider_connection"]
        if isinstance(connection, Mapping) and CONF_CUSTOM_HTTP_HEADERS in connection:
            result.pop("provider_connection")
        else:
            # Portable backups cannot grant a gateway permission to link turns.
            if isinstance(connection, Mapping):
                connection = dict(connection)
                connection.pop(CONF_CONVERSATION_HEADER, None)
            result["provider_connection"] = encode_field(connection)
    return result


def decode_document(document: Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(document, DecodedPrivateDocument):
        return document
    result = DecodedPrivateDocument(deepcopy(dict(document)))
    if result["format"] == "extended_openai_conversation_backup":
        result["agent"]["config"] = decode_field(result["agent"]["config"])
        result["request_rules"] = decode_field(result["request_rules"])
    else:
        for key in {"configuration", "request_rules"} & result["sections"].keys():
            result["sections"][key] = decode_field(result["sections"][key])
    if "provider_connection" in result:
        result["provider_connection"] = decode_field(result["provider_connection"])
        if not isinstance(result["provider_connection"], dict):
            raise ValueError("Invalid private provider connection")
        result["provider_connection"].pop(CONF_CONVERSATION_HEADER, None)
        if CONF_CUSTOM_HTTP_HEADERS in result["provider_connection"]:
            # Never restore a fallback key or route without its original headers.
            check_decoded_structure(result)
            del result["provider_connection"]
            result.excluded_header_connection = True
    return result
