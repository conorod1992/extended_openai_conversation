"""Versioned model capabilities and conservative compatibility helpers."""

from __future__ import annotations

from copy import deepcopy
from datetime import date
import hashlib
from itertools import product
import json
from pathlib import Path
import re
from typing import Any, cast

from packaging.version import InvalidVersion, Version

from .backup_input import check_decoded_structure
from .strict_json import check_document_unicode, strict_json_loads

EOAI_VERSION = Version(
    json.loads((Path(__file__).parent / "manifest.json").read_text("utf-8"))["version"]
)

MAX_CATALOG_BYTES = 256 * 1024
SUPPORTED_SCHEMA_VERSIONS = frozenset({5, 6, 7, 8})
CURRENT_SCHEMA_VERSION = 8
COMPATIBILITY_MESSAGE = (
    "A newer model catalogue is available, but it requires a newer version "
    "of Extended OpenAI Conversation."
)


class IncompatibleCatalogError(ValueError):
    """A well-formed catalogue envelope requires newer consumer code."""

    def __init__(
        self,
        *,
        schema_version: int,
        catalog_version: int,
        minimum_eoai_version: str | None = None,
    ) -> None:
        super().__init__(COMPATIBILITY_MESSAGE)
        self.schema_version = schema_version
        self.catalog_version = catalog_version
        self.minimum_eoai_version = minimum_eoai_version


_ID = re.compile(r"[a-z0-9][a-z0-9._:-]{0,127}\Z")
_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
REASONING_EFFORT_VALUES = frozenset(_EFFORTS)
_SUPPORT = {"always", "conditional", "never", "undocumented"}
_SEND_POLICIES = {"omit", "omit_unless_configured"}
_STATUSES = {"current", "deprecated", "unknown"}
_APIS = {"responses", "chat_completions"}
_O3_PRO_SNAPSHOT = "o3-pro-2025-06-10"
_O3_PRO_IDS = ("o3-pro", _O3_PRO_SNAPSHOT)
_METADATA_REQUIRED = {
    "status",
    "api",
    "function_calling",
    "reasoning",
    "temperature",
    "top_p",
    "limits",
    "streaming",
    "output_tokens",
    "recommended_profile",
    "service_tiers",
    "explicit_prompt_cache",
    "structured_outputs",
    "responses_web_search",
    "tools",
}
_MODEL_WRAPPER_KEYS = {"id", "display_name", "kind"}
_METADATA_OPTIONAL = {
    "alias_of",
    "lifecycle_note",
    "auto_api",
    "deprecated_at",
    "shutdown_at",
}


class _PreparedCatalog(dict[str, Any]):
    """Raw catalogue document with resolved records kept out of persistence."""

    def __init__(
        self, raw: dict[str, Any], resolved: dict[str, dict[str, Any]]
    ) -> None:
        super().__init__(raw)
        self.resolved = resolved
        self.merged: dict[str, Any] | None = None

    def __deepcopy__(self, memo: dict[int, Any]) -> dict[str, Any]:
        # Copies are editable candidate documents and must be validated again.
        return deepcopy(dict(self), memo)


def _keys(value: Any, required: set[str], optional: set[str] | None = None) -> None:
    if (
        not isinstance(value, dict)
        or not required <= value.keys()
        or value.keys() - required - (optional or set())
    ):
        raise ValueError("Unexpected or missing catalogue fields")


def _bool_map(value: Any, keys: set[str], label: str) -> None:
    _keys(value, keys)
    if any(type(value[key]) is not bool for key in keys):
        raise ValueError(f"{label} values must be boolean")


def _validate_sampling(value: Any, efforts: list[str], label: str) -> None:
    _keys(value, {"support", "allowed_reasoning_efforts", "send_policy"})
    support = value["support"]
    allowed = value["allowed_reasoning_efforts"]
    if (
        not isinstance(support, str)
        or support not in _SUPPORT
        or not isinstance(value["send_policy"], str)
        or value["send_policy"] not in _SEND_POLICIES
    ):
        raise ValueError(f"Invalid {label} capability")
    if support == "conditional":
        if (
            not isinstance(allowed, list)
            or not allowed
            or any(not isinstance(item, str) for item in allowed)
            or len(set(allowed)) != len(allowed)
            or any(item not in efforts for item in allowed)
        ):
            raise ValueError(f"Invalid conditional {label} reasoning efforts")
    elif allowed is not None:
        raise ValueError(f"{label} allowed_reasoning_efforts must be null")
    if support in {"never", "undocumented"} and value["send_policy"] != "omit":
        raise ValueError(f"{label} must be omitted when unsupported or undocumented")


def _validate_tool_rule(rule: Any, efforts: list[str]) -> None:
    _keys(rule, {"support"}, {"requires", "excludes"})
    if not isinstance(rule["support"], str) or rule["support"] not in {
        "always",
        "conditional",
        "never",
    }:
        raise ValueError("Invalid tool support")
    conditions = 0
    for operator in ("requires", "excludes"):
        if operator not in rule:
            continue
        conditions += 1
        dimensions = rule[operator]
        if (
            not isinstance(dimensions, dict)
            or not dimensions
            or dimensions.keys() - {"reasoning_effort"}
        ):
            raise ValueError("Invalid tool condition")
        for allowed in dimensions.values():
            domain = set(efforts)
            if (
                not isinstance(allowed, list)
                or not allowed
                or any(
                    not isinstance(item, str) or item not in domain for item in allowed
                )
                or len(set(allowed)) != len(allowed)
            ):
                raise ValueError("Invalid tool condition values")
    if (rule["support"] == "conditional") != bool(conditions):
        raise ValueError("Conditional tool support requires conditions")


def _validate_metadata(value: dict[str, Any], *, model_entry: bool = False) -> None:
    optional = set(_METADATA_OPTIONAL)
    if model_entry:
        optional |= _MODEL_WRAPPER_KEYS
    _keys(value, _METADATA_REQUIRED, optional)
    if not isinstance(value["status"], str) or value["status"] not in _STATUSES:
        raise ValueError("Invalid model lifecycle status")

    _bool_map(
        value["api"],
        {"responses", "chat_completions", "completions_legacy"},
        "API capability",
    )
    auto_api = value.get("auto_api")
    if auto_api is not None and (
        not isinstance(auto_api, str)
        or auto_api not in _APIS
        or not value["api"][auto_api]
    ):
        raise ValueError("Invalid Auto API preference")

    functions = value["function_calling"]
    _keys(functions, {"responses", "chat_completions", "preferred_api"})
    if (
        not isinstance(functions["preferred_api"], str)
        or functions["preferred_api"] not in _APIS
        or not value["api"][functions["preferred_api"]]
    ):
        raise ValueError("Invalid preferred function-calling API")

    reasoning = value["reasoning"]
    _keys(reasoning, {"supported", "efforts", "by_api", "openai_default"})
    efforts = reasoning["efforts"]
    if type(reasoning["supported"]) is not bool or not isinstance(efforts, list):
        raise ValueError("Invalid reasoning capability")
    if (
        len(efforts) > len(_EFFORTS)
        or any(not isinstance(item, str) or item not in _EFFORTS for item in efforts)
        or len(set(efforts)) != len(efforts)
        or reasoning["supported"] != bool(efforts)
    ):
        raise ValueError("Invalid reasoning efforts")
    if (
        reasoning["openai_default"] is not None
        and reasoning["openai_default"] not in efforts
    ):
        raise ValueError("Invalid OpenAI reasoning default")
    _keys(reasoning["by_api"], _APIS)
    for api in _APIS:
        _keys(reasoning["by_api"][api], {"efforts"})
        api_efforts = reasoning["by_api"][api]["efforts"]
        if (
            not isinstance(api_efforts, list)
            or any(not isinstance(item, str) for item in api_efforts)
            or len(set(api_efforts)) != len(api_efforts)
            or any(item not in efforts for item in api_efforts)
            or (api_efforts and not value["api"][api])
        ):
            raise ValueError("Invalid API-specific reasoning efforts")
    if set(efforts) != set().union(
        *(set(reasoning["by_api"][api]["efforts"]) for api in _APIS)
    ):
        raise ValueError("Model-wide reasoning efforts must equal the API union")
    _keys(value["tools"], {"function", "web_search"})
    for name in ("function", "web_search"):
        _keys(value["tools"][name], _APIS)
        for api in _APIS:
            _validate_tool_rule(
                value["tools"][name][api], reasoning["by_api"][api]["efforts"]
            )
            if (
                not value["api"][api]
                and value["tools"][name][api]["support"] != "never"
            ):
                raise ValueError("Tool support requires an available API")
            if (
                name == "web_search"
                and api == "chat_completions"
                and value["tools"][name][api]["support"] != "never"
            ):
                raise ValueError("Hosted web search requires the Responses API")
    for api in _APIS:
        support = functions[api]
        if type(support) is bool:
            continue
        _keys(support, {"support", "allowed_reasoning_efforts"})
        if support["support"] != "conditional":
            raise ValueError("Invalid function-calling support")
        allowed = support["allowed_reasoning_efforts"]
        if (
            not isinstance(allowed, list)
            or not allowed
            or any(not isinstance(item, str) for item in allowed)
            or len(set(allowed)) != len(allowed)
            or any(item not in efforts for item in allowed)
        ):
            raise ValueError("Invalid conditional function-calling efforts")

    _validate_sampling(value["temperature"], efforts, "temperature")
    _validate_sampling(value["top_p"], efforts, "top_p")

    limits = value["limits"]
    _keys(limits, {"context_tokens", "max_output_tokens"})
    if any(type(limits[key]) is not int or limits[key] <= 0 for key in limits):
        raise ValueError("Model token limits must be positive integers")
    if type(value["streaming"]) is not bool:
        raise ValueError("Streaming capability must be boolean")

    output_tokens = value["output_tokens"]
    _keys(output_tokens, {"responses", "chat_completions", "legacy_max_tokens"})
    chat_field = output_tokens["chat_completions"]
    if (
        output_tokens["responses"] != "max_output_tokens"
        or not isinstance(chat_field, str)
        or chat_field not in {"max_tokens", "max_completion_tokens"}
        or output_tokens["legacy_max_tokens"]
        != ("chat_completions_only" if chat_field == "max_tokens" else "never_send")
    ):
        raise ValueError("Invalid output-token parameter mapping")

    profile = value["recommended_profile"]
    _keys(profile, {"api", "reasoning_effort", "temperature", "top_p"})
    if (
        not isinstance(profile["api"], str)
        or profile["api"] not in _APIS
        or not value["api"][profile["api"]]
    ):
        raise ValueError("Invalid recommended API")
    if (
        profile["reasoning_effort"] is not None
        and profile["reasoning_effort"] not in efforts
    ):
        raise ValueError("Invalid recommended reasoning effort")
    if (
        profile["reasoning_effort"] is not None
        and profile["reasoning_effort"]
        not in reasoning["by_api"][profile["api"]]["efforts"]
    ):
        raise ValueError("Invalid recommended reasoning effort for selected API")
    if profile["temperature"] != "omit" or profile["top_p"] != "omit":
        raise ValueError("Recommended sampling profile must omit temperature/top_p")
    service_tiers = value["service_tiers"]
    allowed_tiers = {"auto", "default", "flex", "fast", "priority", "ultrafast"}
    if (
        not isinstance(service_tiers, list)
        or any(
            not isinstance(item, str) or item not in allowed_tiers
            for item in service_tiers
        )
        or len(set(service_tiers)) != len(service_tiers)
        or type(value["explicit_prompt_cache"]) is not bool
        or type(value["structured_outputs"]) is not bool
        or type(value["responses_web_search"]) is not bool
    ):
        raise ValueError("Invalid service-tier or compatibility metadata")

    alias_of = value.get("alias_of")
    if alias_of is not None and (
        not isinstance(alias_of, str) or not _ID.fullmatch(alias_of)
    ):
        raise ValueError("Invalid alias target")
    note = value.get("lifecycle_note")
    if note is not None and (not isinstance(note, str) or len(note) > 512):
        raise ValueError("Invalid lifecycle note")
    lifecycle_dates: dict[str, date] = {}
    for field in ("deprecated_at", "shutdown_at"):
        raw_date = value.get(field)
        if raw_date is None:
            continue
        if not isinstance(raw_date, str):
            raise ValueError(f"Invalid {field} date")
        try:
            lifecycle_dates[field] = date.fromisoformat(raw_date)
        except ValueError as exc:
            raise ValueError(f"Invalid {field} date") from exc
    if lifecycle_dates and value["status"] != "deprecated":
        raise ValueError("Lifecycle dates require deprecated model status")
    if (
        "deprecated_at" in lifecycle_dates
        and "shutdown_at" in lifecycle_dates
        and lifecycle_dates["shutdown_at"] < lifecycle_dates["deprecated_at"]
    ):
        raise ValueError("Model shutdown date cannot precede deprecation date")


def _merge_snapshot(parent: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
    """Copy inherited metadata and apply only explicitly declared overrides."""
    result = deepcopy(parent)
    for key, override in snapshot.items():
        if isinstance(override, dict) and isinstance(result.get(key), dict):
            result[key] = {**result[key], **deepcopy(override)}
        else:
            result[key] = deepcopy(override)
    return result


def validate_catalog(value: Any) -> _PreparedCatalog:
    """Validate raw catalogue data and prepare exact snapshot capabilities."""
    check_decoded_structure(value, reject_nonfinite=True)
    check_document_unicode(value)
    if not isinstance(value, dict):
        raise ValueError("Invalid model catalogue envelope")
    schema = value.get("schema_version")
    version = value.get("catalog_version")
    if type(schema) is not int or schema < 1 or type(version) is not int or version < 1:
        raise ValueError("Invalid model catalogue version")
    compatibility = value.get("compatibility")
    minimum = None
    if compatibility is not None:
        _keys(compatibility, {"minimum_eoai_version"})
        minimum = compatibility["minimum_eoai_version"]
        if not isinstance(minimum, str) or len(minimum) > 64:
            raise ValueError("Invalid minimum EOAI version")
        try:
            required_version = Version(minimum)
        except InvalidVersion as exc:
            raise ValueError("Invalid minimum EOAI version") from exc
    if schema not in SUPPORTED_SCHEMA_VERSIONS or (
        minimum is not None and required_version > EOAI_VERSION
    ):
        # Do not inspect unknown semantics or project any of their fields.
        if not isinstance(value.get("defaults"), dict) or not isinstance(
            value.get("models"), list
        ):
            raise ValueError("Invalid model catalogue envelope")
        raise IncompatibleCatalogError(
            schema_version=schema,
            catalog_version=version,
            minimum_eoai_version=minimum,
        )
    _keys(
        value,
        {"schema_version", "catalog_version", "defaults", "models"}
        | ({"compatibility"} if schema >= 6 else set()),
        {"compatibility"} if schema == 5 else set(),
    )
    if value["catalog_version"] < 7:
        raise ValueError("catalog_version must be at least 7")
    _validate_metadata(value["defaults"])
    if value["defaults"]["status"] != "unknown":
        raise ValueError("Catalogue defaults must describe unknown models")

    models = value["models"]
    if not isinstance(models, list) or not 1 <= len(models) <= 512:
        raise ValueError("Invalid model list")
    ids: set[str] = set()
    by_id: dict[str, dict[str, Any]] = {}
    for model in models:
        _keys(model, _MODEL_WRAPPER_KEYS, _METADATA_OPTIONAL | _METADATA_REQUIRED)
        model_id = model["id"]
        if (
            not isinstance(model_id, str)
            or not _ID.fullmatch(model_id)
            or model_id in ids
        ):
            raise ValueError("Invalid or duplicate model ID")
        ids.add(model_id)
        by_id[model_id] = model
        if (
            not isinstance(model["display_name"], str)
            or not 1 <= len(model["display_name"]) <= 128
        ):
            raise ValueError("Invalid display name")
        if not isinstance(model["kind"], str) or model["kind"] not in {
            "alias",
            "snapshot",
        }:
            raise ValueError("Invalid model kind")
        if model["kind"] != "snapshot" or "alias_of" not in model:
            _keys(model, _MODEL_WRAPPER_KEYS | _METADATA_REQUIRED, _METADATA_OPTIONAL)

    bundled = globals().get("BUNDLED_CATALOG")
    bundled_by_id = bundled.resolved if isinstance(bundled, _PreparedCatalog) else {}
    resolved: dict[str, dict[str, Any]] = {}
    resolving: set[str] = set()

    def resolve(model_id: str) -> dict[str, Any]:
        if model_id in resolved:
            return resolved[model_id]
        if model_id in resolving:
            raise ValueError("Snapshot inheritance cycle")
        model = by_id[model_id]
        resolving.add(model_id)
        parent_id = model.get("alias_of") if model["kind"] == "snapshot" else None
        if parent_id is not None:
            if not isinstance(parent_id, str) or not _ID.fullmatch(parent_id):
                raise ValueError("Invalid snapshot parent")
            if parent_id in by_id:
                parent = resolve(parent_id)
            elif parent_id in bundled_by_id:
                parent = bundled_by_id[parent_id]
            else:
                raise ValueError("Snapshot parent is missing")
            if (
                parent["kind"] not in {"alias", "snapshot"}
                or parent["status"] == "unknown"
            ):
                raise ValueError("Invalid snapshot parent kind or status")
            effective = _merge_snapshot(parent, model)
            if effective["status"] == "current" and parent["status"] == "deprecated":
                raise ValueError("Current snapshot cannot inherit a deprecated model")
        else:
            effective = deepcopy(model)
        _validate_metadata(effective, model_entry=True)
        if model["kind"] == "alias" and model.get("alias_of") is not None:
            alias_of = model["alias_of"]
            if alias_of == model_id or (
                alias_of not in by_id and alias_of not in bundled_by_id
            ):
                raise ValueError("Alias target must reference another catalogue model")
        resolved[model_id] = effective
        resolving.remove(model_id)
        return effective

    for model_id in by_id:
        resolve(model_id)
    return _PreparedCatalog(deepcopy(dict(value)), resolved)


def parse_catalog(raw: bytes) -> _PreparedCatalog:
    if len(raw) > MAX_CATALOG_BYTES:
        raise ValueError("Model catalogue too large")
    try:
        value = strict_json_loads(raw.decode("utf-8-sig"), reject_duplicate_keys=True)
    except RecursionError as err:
        raise ValueError("Model catalogue nesting exceeds the safety limit") from err
    return validate_catalog(value)


BUNDLED_CATALOG = parse_catalog(Path(__file__).with_suffix(".json").read_bytes())
_bundled_effective = {
    **BUNDLED_CATALOG,
    "models": list(BUNDLED_CATALOG.resolved.values()),
}
_active = _bundled_effective
_catalog_generation = 0
_active_by_id = BUNDLED_CATALOG.resolved


def migrate_catalog_v1(value: Any) -> dict[str, Any]:
    """Replace ambiguous v1 booleans with authoritative bundled metadata."""
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        raise ValueError("Not a model catalogue v1 document")
    migrated = deepcopy(BUNDLED_CATALOG)
    old_version = value.get("catalog_version")
    if type(old_version) is int:
        migrated["catalog_version"] = max(migrated["catalog_version"], old_version + 1)
    return migrated


def migrate_catalog_v2(value: Any) -> dict[str, Any]:
    """Preserve v2 metadata while replacing service-tier booleans with exact lists."""
    if not isinstance(value, dict) or value.get("schema_version") != 2:
        raise ValueError("Not a model catalogue v2 document")
    migrated = deepcopy(value)
    migrated["schema_version"] = 3
    migrated["catalog_version"] = max(3, int(migrated.get("catalog_version", 0)))
    bundled_tiers = {
        item["id"]: list(item["service_tiers"])
        for item in BUNDLED_CATALOG.resolved.values()
    }

    def migrate_metadata(metadata: dict[str, Any], model_id: str | None = None) -> None:
        supported = metadata.pop("service_tier", False)
        metadata["service_tiers"] = (
            bundled_tiers.get(model_id, ["auto", "default"]) if supported else []
        )

    migrate_metadata(migrated["defaults"])
    for model in migrated["models"]:
        migrate_metadata(model, model.get("id"))
    return migrate_catalog_v3(migrated)


def migrate_catalog_v3(value: Any) -> dict[str, Any]:
    """Retain v3 function booleans and prior hosted/structured behavior."""
    if not isinstance(value, dict) or value.get("schema_version") != 3:
        raise ValueError("Not a model catalogue v3 document")
    migrated = deepcopy(value)
    migrated["schema_version"] = 4
    migrated["catalog_version"] = max(4, migrated["catalog_version"])
    migrated["defaults"]["structured_outputs"] = False
    migrated["defaults"]["responses_web_search"] = False
    for model in migrated["models"]:
        if not isinstance(model, dict):
            raise ValueError("Invalid v3 catalogue model")
        model.setdefault("structured_outputs", True)
        model.setdefault("responses_web_search", bool(model["api"]["responses"]))
    return migrate_catalog_v4(migrated)


def migrate_catalog_v4(value: Any) -> dict[str, Any]:
    """Keep legacy booleans readable while adding explicit API/tool rules."""
    if not isinstance(value, dict) or value.get("schema_version") != 4:
        raise ValueError("Not a model catalogue v4 document")
    migrated = deepcopy(value)
    migrated["schema_version"] = 5
    migrated["catalog_version"] = max(7, migrated["catalog_version"])
    for metadata in (migrated["defaults"], *migrated["models"]):
        reasoning = metadata.get("reasoning")
        if reasoning is not None:
            reasoning["by_api"] = {
                api: {
                    "efforts": list(reasoning["efforts"])
                    if metadata["api"][api]
                    else []
                }
                for api in _APIS
            }
        if "function_calling" in metadata and "responses_web_search" in metadata:
            metadata["tools"] = {
                "function": {
                    api: _legacy_tool_rule(metadata["function_calling"][api])
                    for api in _APIS
                },
                "web_search": {
                    "responses": _legacy_tool_rule(metadata["responses_web_search"]),
                    "chat_completions": {"support": "never"},
                },
            }
    return validate_catalog(migrated)


def _legacy_tool_rule(value: Any) -> dict[str, Any]:
    if type(value) is bool:
        return {"support": "always" if value else "never"}
    return {
        "support": "conditional",
        "requires": {"reasoning_effort": list(value["allowed_reasoning_efforts"])},
    }


def validate_or_migrate_catalog(value: Any) -> tuple[dict[str, Any], bool]:
    schema = value.get("schema_version") if isinstance(value, dict) else None
    if type(schema) is int and 1 <= schema <= 4:
        check_decoded_structure(value, reject_nonfinite=True)
        check_document_unicode(value)
        migrate = (
            migrate_catalog_v1,
            migrate_catalog_v2,
            migrate_catalog_v3,
            migrate_catalog_v4,
        )
        return migrate[schema - 1](value), True
    return validate_catalog(value), False


def _effective_catalog(catalog: dict[str, Any] | None) -> dict[str, Any]:
    if catalog is None:
        return _bundled_effective
    prepared = (
        catalog if isinstance(catalog, _PreparedCatalog) else validate_catalog(catalog)
    )
    if prepared.merged is None:
        raw_models = {item["id"]: item for item in BUNDLED_CATALOG["models"]}
        raw_models.update({item["id"]: item for item in prepared["models"]})
        if raw_models.keys() == prepared.resolved.keys():
            resolved = prepared.resolved
        else:
            merged = validate_catalog({**prepared, "models": list(raw_models.values())})
            resolved = merged.resolved
        prepared.merged = {**prepared, "models": list(resolved.values())}
    return prepared.merged


def catalog_activation_fingerprint(catalog: dict[str, Any]) -> str:
    """Identify the raw document and the effective generation committed with it."""
    payload = json.dumps(
        (catalog, _effective_catalog(catalog)), sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _model_metadata_from(catalog: dict[str, Any], model: str) -> dict[str, Any]:
    model_id = str(model or "").lower()
    item = next((item for item in catalog["models"] if item["id"] == model_id), None)
    if item is None and model_id == _O3_PRO_SNAPSHOT:
        item = next(
            (item for item in catalog["models"] if item["id"] == "o3-pro"), None
        )
    if item is not None:
        return {**deepcopy(item), "id": model_id}
    result = cast(dict[str, Any], deepcopy(catalog["defaults"]))
    result.update({"id": model_id, "display_name": model_id, "kind": "custom"})
    return result


# Verified direct OpenAI Responses contracts. Require a catalogued identity
# so names supplied by a compatible or private endpoint cannot opt in.
_RESPONSES_VERBOSITY_MODELS = frozenset(
    {
        "gpt-5",
        "gpt-5-mini",
        "gpt-5-nano",
        "gpt-5.1",
        "gpt-5.2",
        "gpt-5.4",
        "gpt-5.4-mini",
        "gpt-5.4-nano",
        "gpt-5.5",
        "gpt-5.6",
        "gpt-5.6-sol",
        "gpt-5.6-terra",
        "gpt-5.6-luna",
        "gpt-6-luna",
        "gpt-6.1-terra",
        "gpt-6.2-astra",
        "gpt-6.2-sol",
    }
)


def _provider_model_metadata(
    result: dict[str, Any], model_id: str, provider: str | None
) -> dict[str, Any]:
    """Project installed provider contracts onto an isolated catalogue lookup."""
    # Adjustable effort and reasoning-token consumption are different contracts.
    # OpenAI documents o3-pro's token use without an adjustable-effort enum;
    # Azure explicitly documents the o-series low/medium/high parameter.
    o3_pro = model_id in _O3_PRO_IDS
    result["supports_response_verbosity"] = (
        provider != "azure"
        and result["kind"] in {"alias", "snapshot"}
        and (
            model_id in _RESPONSES_VERBOSITY_MODELS
            or result.get("alias_of") in _RESPONSES_VERBOSITY_MODELS
        )
    )
    result["uses_reasoning_tokens"] = bool(result["reasoning"]["supported"] or o3_pro)
    if provider == "azure" and o3_pro:
        efforts = ["low", "medium", "high"]
        result["reasoning"] = {
            "supported": True,
            "efforts": efforts,
            "openai_default": None,
            "by_api": {
                "responses": {"efforts": efforts},
                "chat_completions": {"efforts": []},
            },
        }
        result["recommended_profile"] = {
            **result["recommended_profile"],
            "api": "responses",
            "reasoning_effort": "low",
        }
    # Keep the raw legacy fields readable by older consumers. All live and
    # frontend projections follow the rules and this provider's effort domain.
    for api in _APIS:
        api_efforts = (None, *result["reasoning"]["by_api"][api]["efforts"])
        allowed = [
            effort
            for effort in api_efforts
            if result["api"][api]
            and evaluate_tool_rule(result["tools"]["function"][api], effort=effort)
        ]
        if not allowed or len(allowed) == len(api_efforts):
            result["function_calling"][api] = bool(allowed)
        else:
            result["function_calling"][api] = {
                "support": "conditional",
                "allowed_reasoning_efforts": allowed,
            }
    result["responses_web_search"] = bool(
        result["api"]["responses"]
        and any(
            evaluate_tool_rule(
                result["tools"]["web_search"]["responses"], effort=effort
            )
            for effort in (None, *result["reasoning"]["by_api"]["responses"]["efforts"])
        )
    )
    return result


def catalog_model_metadata(
    catalog: dict[str, Any] | None, model: str, *, provider: str | None = None
) -> dict[str, Any]:
    model_id = str(model or "").lower()
    return _provider_model_metadata(
        _model_metadata_from(_effective_catalog(catalog), model_id), model_id, provider
    )


def catalog_reasoning_efforts(catalog: dict[str, Any] | None) -> list[str]:
    effective = _effective_catalog(catalog)
    return list(
        dict.fromkeys(
            e for item in effective["models"] for e in item["reasoning"]["efforts"]
        )
    )


def catalog_picker_models(
    catalog: dict[str, Any] | None = None, selected_model: str | None = None
) -> list[dict[str, Any]]:
    """Return current models plus an exact selected deprecated/custom model."""
    effective = _effective_catalog(catalog)
    selected = str(selected_model or "").lower()
    result = [
        {
            "id": item["id"],
            "display_name": item["display_name"],
            "status": item["status"],
            "lifecycle_note": item.get("lifecycle_note"),
            "deprecated_at": item.get("deprecated_at"),
            "shutdown_at": item.get("shutdown_at"),
        }
        for item in effective["models"]
        if item["status"] == "current"
    ]
    if selected and selected not in {item["id"] for item in result}:
        metadata = _model_metadata_from(effective, selected)
        result.append(
            {
                "id": selected,
                "display_name": metadata.get("display_name", selected),
                "status": metadata["status"],
                "lifecycle_note": metadata.get("lifecycle_note"),
                "deprecated_at": metadata.get("deprecated_at"),
                "shutdown_at": metadata.get("shutdown_at"),
            }
        )
    return result


def _sampling_rank(capability: dict[str, Any]) -> tuple[int, frozenset[str]]:
    support = capability["support"]
    if support == "always":
        return 3, frozenset()
    if support == "conditional":
        return 2, frozenset(capability["allowed_reasoning_efforts"] or [])
    if support == "undocumented":
        return 1, frozenset()
    return 0, frozenset()


def function_calling_allowed(
    support: bool | dict[str, Any], effort: str | None
) -> bool:
    """Evaluate the small function capability shape for one resolved effort."""
    if type(support) is bool:
        return support
    return effort in support["allowed_reasoning_efforts"]


def evaluate_tool_rule(
    rule: dict[str, Any],
    *,
    effort: str | None = None,
    service_tier: str | None = None,
    streaming: bool | None = None,
) -> bool:
    if rule["support"] == "never":
        return False
    values = {
        "reasoning_effort": effort,
        "service_tier": service_tier,
        "streaming": streaming,
    }
    return all(
        values[key] in allowed for key, allowed in rule.get("requires", {}).items()
    ) and all(
        values[key] not in excluded
        for key, excluded in rule.get("excludes", {}).items()
    )


def validate_catalog_transition(
    current: dict[str, Any] | None, candidate: dict[str, Any]
) -> None:
    """Prevent downloaded metadata from silently narrowing durable capabilities."""
    before = _effective_catalog(current)
    after = _effective_catalog(candidate)
    _validate_effective_catalog_transition(
        before, after, declared_ids={model["id"] for model in candidate["models"]}
    )


def _validate_effective_catalog_transition(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    declared_ids: set[str] | None = None,
    reviewed_models: frozenset[str] = frozenset(),
) -> None:
    """Compare two resolved catalogues without sharing either one's fallback."""
    new_models = {item["id"]: item for item in after["models"]}
    _validate_model_transition(
        "custom model defaults", before["defaults"], after["defaults"]
    )
    for old in before["models"]:
        model_id = old["id"]
        new = new_models.get(model_id)
        if new is None or (old["status"] != "unknown" and new["status"] == "unknown"):
            raise ValueError(
                f"Catalogue update cannot remove model recognition for {model_id}"
            )
        if (
            declared_ids is not None
            and model_id not in declared_ids
            and old["status"] == "deprecated"
            and (
                new["status"] != "deprecated"
                or old.get("shutdown_at") != new.get("shutdown_at")
            )
        ):
            raise ValueError(
                f"Catalogue update cannot implicitly change retirement metadata for {model_id}"
            )
        if model_id not in reviewed_models and (
            old["status"] != "unknown" or new["status"] == "unknown"
        ):
            _validate_model_transition(model_id, old, new)
    # The exact historical o3-pro snapshot may be recognized through a fallback
    # instead of a distributed record. Azure also projects a different domain.
    old_snapshot = _model_metadata_from(before, _O3_PRO_SNAPSHOT)
    new_snapshot = _model_metadata_from(after, _O3_PRO_SNAPSHOT)
    if old_snapshot["status"] != "unknown":
        if new_snapshot["status"] == "unknown":
            raise ValueError(
                f"Catalogue update cannot remove model recognition for {_O3_PRO_SNAPSHOT}"
            )
        _validate_model_transition(_O3_PRO_SNAPSHOT, old_snapshot, new_snapshot)
    for model_id in _O3_PRO_IDS:
        old = _model_metadata_from(before, model_id)
        new = _model_metadata_from(after, model_id)
        if old != new and old["status"] != "unknown":
            _validate_model_transition(
                model_id,
                _provider_model_metadata(old, model_id, "azure"),
                _provider_model_metadata(new, model_id, "azure"),
            )


def _validate_model_transition(
    model: str, old: dict[str, Any], new: dict[str, Any]
) -> None:
    """Preserve previously usable wire paths for an exact effective record."""
    if old == new:
        return
    from .model_capabilities import (
        ModelCapabilityError,
        model_capability_snapshot,
        select_api_path,
    )

    for api in ("responses", "chat_completions"):
        if not old["api"][api]:
            continue
        if not new["api"][api]:
            raise ValueError(
                f"Catalogue update cannot remove an API path for {model}: {api}"
            )
        old_efforts = old["reasoning"]["by_api"][api]["efforts"]
        if not set(old_efforts).issubset(new["reasoning"]["by_api"][api]["efforts"]):
            raise ValueError(
                f"Catalogue update cannot remove reasoning effort choices for {model}: {api}"
            )
        for effort, tool in product((None, *old_efforts), ("function", "web_search")):
            if evaluate_tool_rule(
                old["tools"][tool][api], effort=effort
            ) and not evaluate_tool_rule(new["tools"][tool][api], effort=effort):
                label = (
                    "function-calling support"
                    if tool == "function"
                    else "tool support (Web Search)"
                )
                raise ValueError(
                    f"Catalogue update cannot remove {label} for {model}: {api}, effort={effort}"
                )
        if old["output_tokens"][api] != new["output_tokens"][api]:
            raise ValueError(
                f"Catalogue update cannot change the output-token parameter for {model}: {api}"
            )

    def path_for(
        metadata: dict[str, Any],
        api: str,
        effort: str | None,
        functions: bool,
        web_search: bool,
    ) -> str | None:
        with model_capability_snapshot(model, metadata):
            try:
                return select_api_path(model, api, functions, effort, web_search)
            except ModelCapabilityError:
                return None

    # Explicit effort choices keep their Auto path. Individual checks above
    # preserve combined support since both tool requirements must pass.
    for effort, functions, web_search in product(
        (None, *old["reasoning"]["efforts"]), (False, True), (False, True)
    ):
        path = path_for(old, "auto", effort, functions, web_search)
        if (
            path is not None
            and path_for(new, "auto", effort, functions, web_search) != path
        ):
            raise ValueError(
                f"Catalogue update cannot change a preferred API path for {model} at effort={effort}"
            )

    old_profile, new_profile = old["recommended_profile"], new["recommended_profile"]
    if old_profile["api"] != new_profile["api"]:
        raise ValueError(
            f"Catalogue update cannot change the recommended API for {model}"
        )
    old_effort, new_effort = (
        old_profile["reasoning_effort"],
        new_profile["reasoning_effort"],
    )
    if old_effort != new_effort:
        # Omitted settings follow the recommendation. It can evolve as long as
        # every previously usable default request keeps its route and features.
        for api, functions, web_search in product(
            ("auto", *_APIS), (False, True), (False, True)
        ):
            path = path_for(old, api, old_effort, functions, web_search)
            if (
                path is not None
                and path_for(new, api, new_effort, functions, web_search) != path
            ):
                raise ValueError(
                    f"Catalogue update cannot change the recommended reasoning effort for {model} without preserving default request paths"
                )
    for capability in ("structured_outputs", "streaming", "explicit_prompt_cache"):
        if old[capability] and not new[capability]:
            raise ValueError(
                f"Catalogue update cannot remove {capability} support for {model}"
            )
    if old["limits"]["max_output_tokens"] > new["limits"]["max_output_tokens"]:
        raise ValueError(
            f"Catalogue update cannot lower max output without migration for {model}"
        )
    if not set(old["service_tiers"]).issubset(new["service_tiers"]):
        raise ValueError(
            f"Catalogue update cannot remove service-tier choices for {model}"
        )
    for name in ("temperature", "top_p"):
        old_rank, old_allowed = _sampling_rank(old[name])
        new_rank, new_allowed = _sampling_rank(new[name])
        if (
            old_rank > new_rank
            or (
                old[name]["support"] == new[name]["support"] == "conditional"
                and not old_allowed.issubset(new_allowed)
            )
            or (
                old_effort in old_allowed
                and new_effort not in new_allowed
                and new_rank != 3
            )
        ):
            raise ValueError(
                f"Catalogue update cannot narrow {name} without migration for {model}"
            )


def activate_catalog(catalog: dict[str, Any] | None) -> None:
    global _active, _active_by_id, _catalog_generation
    # Keep a published generation independent of the prepared Store document.
    active = (
        deepcopy(_effective_catalog(catalog))
        if catalog is not None
        else _bundled_effective
    )
    by_id = {item["id"]: item for item in active["models"]}
    _active, _active_by_id = active, by_id
    _catalog_generation += 1


def catalog_generation() -> int:
    """Return the runtime generation of active capability metadata."""
    return _catalog_generation


def active_catalog_version() -> int:
    """Return the active data version, including across HA process restarts."""
    return int(_active["catalog_version"])


def all_reasoning_efforts() -> list[str]:
    return list(
        dict.fromkeys(
            e for item in _active["models"] for e in item["reasoning"]["efforts"]
        )
    )


def model_metadata(model: str, *, provider: str | None = None) -> dict[str, Any]:
    """Return exact-ID metadata; unknown IDs receive conservative capabilities."""
    model_id = str(model or "").lower()
    item = _active_by_id.get(model_id)
    if item is None and model_id == _O3_PRO_SNAPSHOT:
        item = _active_by_id.get("o3-pro")
    if item is not None:
        result = deepcopy(item)
        result["id"] = model_id
    else:
        result = cast(dict[str, Any], deepcopy(_active["defaults"]))
        result.update({"id": model_id, "display_name": model_id, "kind": "custom"})
    return _provider_model_metadata(result, model_id, provider)


def compatibility_capabilities(
    model: str,
    *,
    effort: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Expose legacy projections without making them authoritative."""
    del effort
    metadata = metadata if metadata is not None else model_metadata(model)
    evaluations: dict[str, dict[str, dict[str, bool]]] = {}
    for api in _APIS:
        api_evaluations: dict[str, dict[str, bool]] = {}
        api_efforts = metadata["reasoning"]["by_api"][api]["efforts"]
        for candidate in (None, *metadata["reasoning"]["efforts"]):
            available = bool(
                metadata["api"][api] and (candidate is None or candidate in api_efforts)
            )
            api_evaluations[candidate if candidate is not None else "null"] = {
                "reasoning": available,
                **{
                    tool: available
                    and evaluate_tool_rule(
                        metadata["tools"][tool][api], effort=candidate
                    )
                    for tool in ("function", "web_search")
                },
            }
        evaluations[api] = api_evaluations
    return {
        "supports_top_p": metadata["top_p"]["support"] in {"always", "conditional"},
        "supports_temperature": metadata["temperature"]["support"]
        in {"always", "conditional"},
        "supports_max_tokens": metadata["output_tokens"]["chat_completions"]
        == "max_tokens",
        "supports_max_completion_tokens": metadata["output_tokens"]["chat_completions"]
        == "max_completion_tokens",
        "supports_reasoning_effort": metadata["reasoning"]["supported"],
        "supports_response_verbosity": metadata.get(
            "supports_response_verbosity", False
        ),
        "uses_reasoning_tokens": metadata.get(
            "uses_reasoning_tokens", metadata["reasoning"]["supported"]
        ),
        "supports_service_tier": bool(metadata["service_tiers"]),
        "service_tier_options": list(metadata["service_tiers"]),
        "reasoning_effort_options": list(metadata["reasoning"]["efforts"]),
        "api": deepcopy(metadata["api"]),
        "auto_api": metadata.get("auto_api"),
        "function_calling": deepcopy(metadata["function_calling"]),
        "tools": deepcopy(metadata["tools"]),
        "evaluations": evaluations,
        "reasoning": deepcopy(metadata["reasoning"]),
        "temperature": deepcopy(metadata["temperature"]),
        "top_p": deepcopy(metadata["top_p"]),
        "limits": deepcopy(metadata["limits"]),
        "streaming": metadata["streaming"],
        "structured_outputs": metadata["structured_outputs"],
        "responses_web_search": metadata["responses_web_search"],
        "output_tokens": deepcopy(metadata["output_tokens"]),
        "recommended_profile": deepcopy(metadata["recommended_profile"]),
        "status": metadata["status"],
        "alias_of": metadata.get("alias_of"),
        "lifecycle_note": metadata.get("lifecycle_note"),
        "deprecated_at": metadata.get("deprecated_at"),
        "shutdown_at": metadata.get("shutdown_at"),
    }
