"""Guard catalogue publication with the real consumers and no Home Assistant.

The fingerprint records schema-defining key shapes and enum literals from the
validator. Formatting and unrelated code changes do not affect it. A new
contract requires a new schema version and a corresponding supported validator.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from contextlib import contextmanager
import hashlib
from importlib import import_module
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import ModuleType

from packaging.version import Version

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "extended_openai_conversation_responses"
CATALOG = COMPONENT / "model_catalog.json"
SOURCE = COMPONENT / "model_catalog.py"
FINGERPRINTS = ROOT / "ci" / "catalog_schema_contracts.json"
MIGRATIONS = ROOT / "ci" / "catalog_capability_migrations.json"
# Published schema 7 and revision 16 schema 8 consumers on the Responses feed.
OLDER_CONSUMERS = (
    "f3243c6b105a737f0077714fe7031c62b41dd76f",
    "c0663c26823892f79939f88df11704e2b50d0f33",
)
CONTRACT_FUNCTIONS = {
    "_validate_sampling",
    "_validate_tool_rule",
    "_validate_metadata",
    "validate_catalog",
}
CONTRACT_CONSTANTS = {
    "_EFFORTS",
    "_SUPPORT",
    "_SEND_POLICIES",
    "_STATUSES",
    "_APIS",
    "_METADATA_REQUIRED",
    "_MODEL_WRAPPER_KEYS",
    "_METADATA_OPTIONAL",
}


def _canonical(node: ast.AST) -> object:
    """Normalize schema literals; ignore positions, order of sets and style."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, (ast.Set, ast.List, ast.Tuple)):
        values = [_canonical(item) for item in node.elts]
        if isinstance(node, ast.Set):
            values.sort(key=lambda value: json.dumps(value, sort_keys=True))
        return values
    if isinstance(node, ast.Dict):
        return sorted(
            [
                (_canonical(key), _canonical(value))
                for key, value in zip(node.keys, node.values, strict=True)
            ],
            key=lambda item: json.dumps(item[0], sort_keys=True),
        )
    if isinstance(node, ast.Name):
        return {"name": node.id}
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return {"union": [_canonical(node.left), _canonical(node.right)]}
    return {"expression": ast.dump(node, include_attributes=False)}


def contract() -> dict[str, object]:
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    constants: dict[str, object] = {}
    functions: dict[str, object] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in CONTRACT_CONSTANTS:
                    constants[target.id] = _canonical(node.value)
        if isinstance(node, ast.FunctionDef) and node.name in CONTRACT_FUNCTIONS:
            key_shapes = []
            enum_literals = []
            for child in ast.walk(node):
                if (
                    isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Name)
                    and child.func.id == "_keys"
                ):
                    key_shapes.append([_canonical(arg) for arg in child.args[1:]])
                if isinstance(child, ast.Compare) and any(
                    isinstance(op, (ast.In, ast.NotIn)) for op in child.ops
                ):
                    for comparator in child.comparators:
                        if isinstance(comparator, (ast.Set, ast.Dict)):
                            enum_literals.append(_canonical(comparator))
                if isinstance(child, ast.Assign) and isinstance(child.value, ast.Set):
                    enum_literals.append(_canonical(child.value))
            functions[node.name] = {
                "key_shapes": sorted(
                    key_shapes, key=lambda item: json.dumps(item, sort_keys=True)
                ),
                "enums": sorted(
                    enum_literals, key=lambda item: json.dumps(item, sort_keys=True)
                ),
            }
    if set(constants) != CONTRACT_CONSTANTS or set(functions) != CONTRACT_FUNCTIONS:
        raise SystemExit(
            "Catalogue contract guard cannot find all validator declarations"
        )
    return {"constants": constants, "functions": functions}


def previous_file(revision: str, path: Path) -> bytes:
    result = subprocess.run(
        ["git", "show", f"{revision}:{path.relative_to(ROOT).as_posix()}"],
        cwd=ROOT,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise SystemExit(
            f"Cannot inspect {path.name} at {revision}: {result.stderr.decode(errors='replace').strip()}"
        )
    return result.stdout


@contextmanager
def catalog_consumer(directory: Path) -> Iterator[ModuleType]:
    """Import the real catalogue modules without starting the HA integration."""
    package_name = "_eoai_catalog_contract"
    package = ModuleType(package_name)
    package.__path__ = [str(directory)]
    sys.modules[package_name] = package
    try:
        yield import_module(f"{package_name}.model_catalog")
    finally:
        for name in list(sys.modules):
            if name == package_name or name.startswith(f"{package_name}."):
                del sys.modules[name]


def model_digest(model: dict) -> str:
    """Identify an exact resolved model record, independent of JSON formatting."""
    return hashlib.sha256(
        json.dumps(model, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def guard_publication(
    consumer: ModuleType,
    previous: bytes,
    *,
    previous_integration: Version | None = None,
    migrations: tuple[dict, ...] = (),
) -> None:
    """Compare previously published records before any download-time overlay."""
    old = consumer.parse_catalog(previous)
    new = consumer.BUNDLED_CATALOG
    if new["catalog_version"] < old["catalog_version"] or (
        new != old and new["catalog_version"] == old["catalog_version"]
    ):
        raise ValueError(
            "Published catalogue contents changed without increasing catalog_version"
        )
    if new["schema_version"] < old["schema_version"]:
        raise ValueError("Published catalogue schema_version cannot go backwards")
    if Version(new["compatibility"]["minimum_eoai_version"]) < Version(
        (old.get("compatibility") or {}).get("minimum_eoai_version", "0")
    ):
        raise ValueError(
            "Published catalogue cannot claim an older minimum consumer without compatibility evidence"
        )
    lost = old.resolved.keys() - new.resolved.keys()
    if lost:
        raise ValueError(
            f"Published catalogue removes distributed model IDs: {', '.join(sorted(lost))}"
        )
    reviewed_models = set()
    for migration in migrations:
        if migration["to_catalog_version"] != new["catalog_version"]:
            continue  # Historical review records only apply to their target.
        if migration["from_catalog_version"] != old["catalog_version"]:
            if old == new:
                continue  # The approved revision is already published.
            raise ValueError(
                "Reviewed catalogue migration names a different base revision"
            )
        model = migration["model"]
        before, after = old.resolved.get(model), new.resolved.get(model)
        if (
            before is None
            or after is None
            or model in reviewed_models
            or before["status"] == "unknown"
            or after["status"] == "unknown"
            or migration["before"] != model_digest(before)
            or migration["after"] != model_digest(after)
            or not migration["reason"].strip()
        ):
            raise ValueError(
                f"Reviewed catalogue migration does not match the exact effective records for {model}"
            )
        minimum = Version(new["compatibility"]["minimum_eoai_version"])
        if (
            previous_integration is None
            or not previous_integration < minimum <= consumer.EOAI_VERSION
        ):
            raise ValueError(
                "Reviewed catalogue migrations require a new integration release and minimum consumer version"
            )
        try:
            consumer._validate_model_transition(model, before, after)
        except ValueError:
            # Compare all other effective records, including dependent snapshots.
            reviewed_models.add(model)
        else:
            raise ValueError(f"Reviewed catalogue migration is unnecessary for {model}")
    consumer._validate_effective_catalog_transition(
        {**old, "models": list(old.resolved.values())},
        {**new, "models": list(new.resolved.values())},
        reviewed_models=frozenset(reviewed_models),
    )


def guard_fresh_default(consumer: ModuleType, model: str, output_limit: int) -> None:
    """Check the default used by fresh native Conversation and AI Task agents."""
    metadata = consumer.catalog_model_metadata(None, model, provider="openai")
    if (
        metadata["status"] != "current"
        or not metadata["structured_outputs"]
        or metadata["limits"]["max_output_tokens"] < output_limit
    ):
        raise ValueError(f"Unsuitable fresh-assistant default {model}")
    capabilities = import_module(f"{consumer.__package__}.model_capabilities")
    effort = metadata["recommended_profile"]["reasoning_effort"]
    try:
        with capabilities.model_capability_snapshot(model, metadata):
            for tools_required in (False, True):
                capabilities.select_api_path(model, "auto", tools_required, effort)
    except capabilities.ModelCapabilityError as err:
        raise ValueError(f"Unsuitable fresh-assistant default {model}: {err}") from err


def declared_default(file: str, name: str):
    tree = ast.parse((COMPONENT / file).read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name
            for target in node.targets
        ):
            return ast.literal_eval(node.value)
    raise ValueError(f"Cannot inspect fresh assistant setting {name}")


def guard_older_consumers(raw: bytes, catalogue: dict) -> None:
    minimum = Version(catalogue["compatibility"]["minimum_eoai_version"])
    for revision in OLDER_CONSUMERS:
        with TemporaryDirectory() as directory:
            component = Path(directory)
            for file in ("model_catalog.py", "model_catalog.json", "manifest.json"):
                (component / file).write_bytes(
                    previous_file(revision, COMPONENT / file)
                )
            with catalog_consumer(component) as consumer:
                eligible = (
                    catalogue["schema_version"] in consumer.SUPPORTED_SCHEMA_VERSIONS
                    and minimum <= consumer.EOAI_VERSION
                )
                try:
                    parsed = consumer.parse_catalog(raw)
                except consumer.IncompatibleCatalogError as err:
                    if eligible or (
                        err.schema_version,
                        err.catalog_version,
                        err.minimum_eoai_version,
                    ) != (
                        catalogue["schema_version"],
                        catalogue["catalog_version"],
                        catalogue["compatibility"]["minimum_eoai_version"],
                    ):
                        raise ValueError(
                            f"Older consumer {revision[:9]} rejected a compatible catalogue"
                        ) from err
                    print(
                        f"Older consumer {revision[:9]} reports an incompatible catalogue"
                    )
                else:
                    if not eligible or parsed != catalogue:
                        raise ValueError(
                            f"Older consumer {revision[:9]} misread the catalogue or its compatibility declaration"
                        )
                    try:
                        consumer.validate_catalog_transition(None, parsed)
                    except ValueError as err:
                        raise ValueError(
                            f"Older consumer {revision[:9]} rejected the update: {err}"
                        ) from err
                    print(
                        f"Older consumer {revision[:9]} accepted catalogue {parsed['catalog_version']}"
                    )


def main() -> None:
    raw = CATALOG.read_bytes()
    catalogue = json.loads(raw)
    schema = catalogue["schema_version"]
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    declarations = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in {
                    "CURRENT_SCHEMA_VERSION",
                    "SUPPORTED_SCHEMA_VERSIONS",
                }:
                    if (
                        isinstance(node.value, ast.Call)
                        and isinstance(node.value.func, ast.Name)
                        and node.value.func.id == "frozenset"
                    ):
                        declarations[target.id] = frozenset(
                            ast.literal_eval(node.value.args[0])
                        )
                    else:
                        declarations[target.id] = ast.literal_eval(node.value)
    if schema != declarations.get(
        "CURRENT_SCHEMA_VERSION"
    ) or schema not in declarations.get("SUPPORTED_SCHEMA_VERSIONS", ()):
        raise SystemExit(
            f"Catalogue schema {schema} has no declared current validator support"
        )
    digest = hashlib.sha256(
        json.dumps(contract(), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    registered = json.loads(FINGERPRINTS.read_text(encoding="utf-8"))
    if registered.get(str(schema)) != digest:
        raise SystemExit(
            f"Catalogue schema contract changed without a schema_version bump (schema {schema}). "
            "Increment schema_version, implement consumer support, and register its new contract fingerprint."
        )
    base_sha = os.environ.get("CATALOG_BASE_SHA", "")
    old_catalogue = None
    if base_sha:
        if not re.fullmatch(r"[0-9a-f]{40}", base_sha):
            raise SystemExit("Invalid catalogue guard base SHA")

        old_catalogue = previous_file(base_sha, CATALOG)
        old_schema = json.loads(old_catalogue)["schema_version"]
        if old_schema == schema:
            old_registry = previous_file(base_sha, FINGERPRINTS)
            old_digest = json.loads(old_registry).get(str(schema))
            if old_digest != digest:
                raise SystemExit(
                    f"Catalogue schema contract changed without a schema_version bump "
                    f"relative to the PR base (schema {schema})."
                )
    try:
        with catalog_consumer(COMPONENT) as consumer:
            guard_fresh_default(
                consumer,
                declared_default("helpers.py", "DEFAULT_OPENAI_SETUP_MODEL"),
                declared_default("const.py", "DEFAULT_MAX_TOKENS"),
            )
            if old_catalogue is not None:
                guard_publication(
                    consumer,
                    old_catalogue,
                    previous_integration=Version(
                        json.loads(
                            previous_file(base_sha, COMPONENT / "manifest.json")
                        )["version"]
                    ),
                    migrations=tuple(
                        json.loads(MIGRATIONS.read_text(encoding="utf-8"))
                    ),
                )
        guard_older_consumers(raw, catalogue)
    except ValueError as err:
        raise SystemExit(str(err)) from err
    print(f"Catalogue schema {schema} contract: {digest}")


if __name__ == "__main__":
    main()
