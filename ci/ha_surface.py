"""Compare installed HA source boundaries without importing individual integrations.

Use alongside the real compatibility runs. Source differences prompt review.
Only dependency conflicts and deprecations at integration call sites fail a run.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from importlib.metadata import version
from importlib.util import find_spec
import json
from pathlib import Path
import sys

COMPONENT = Path("custom_components/extended_openai_conversation_responses")
# A symbol can be absent, re-exported, assigned at runtime or version-dependent.
# Each group points to a behavioral check instead of freezing a private signature.
WATCH = {
    "tests_real_ha/test_provider_wire_e2e.py": {
        "helpers.chat_session": "async_get_chat_session",
        "components.conversation.chat_log": (
            "async_get_chat_log ToolResultContent ChatLog.async_add_delta_content_stream "
            "ChatLog.async_add_assistant_content ChatLog.async_provide_llm_data"
        ),
    },
    "tests_real_ha/test_ha_llm_tool_acceptance.py": {
        "helpers.llm": "API Tool ToolResult APIInstance.async_call_tool",
    },
    "tests_real_ha/test_service_receipt_compatibility.py": {
        "core": (
            "Service Service.__init__ ServiceRegistry ServiceRegistry.__init__ "
            "ServiceRegistry.async_call ServiceRegistry.async_services_for_domain"
        ),
        "helpers.service": "entity_service_call batched_entity_service_call",
    },
    "tests_real_ha/test_native_indirect_target_resolution.py": {
        "helpers.target": (
            "TargetSelection async_extract_referenced_entity_ids "
            "async_extract_excluded_entity_ids async_explain_target"
        ),
    },
    "tests_real_ha/test_fixture_store_isolation.py": {
        "helpers.storage": "Store._async_write_data Store._async_load_data Store._async_handle_write_data Store.async_save",
    },
    "tests_real_ha/test_native_recorder_acceptance.py": {
        "components.recorder.statistics": "_statistics_during_period_with_session statistics_during_period",
        "components.recorder.core": "Recorder.async_add_executor_job Recorder.queue_task",
        "components.recorder.tasks": "SynchronizeTask",
        "components.energy.data": "source_to_legacy",
    },
    "tests/test_legacy_web_transport_adapters.py": {
        "components.rest": "create_rest_data_from_config",
        "components.rest.util": "create_rest_data_from_config",
        "components.rest.data": "RestData.__init__ RestData.async_update",
    },
    "tests_real_ha/test_native_automation_acceptance.py": {
        "components.automation.config": "async_validate_config_item AutomationConfig",
        "helpers.script": "async_validate_actions_config Script.async_run",
    },
    "tests_real_ha/test_ai_task_provider_wire.py": {
        "components.ai_task.entity": "AITaskEntity AITaskEntity._async_generate_data",
    },
    "tests_real_ha/test_acceptance_lifecycle.py": {
        "components.conversation": "async_set_agent",
        "config_entries": (
            "ConfigEntry.async_on_unload ConfigEntries.async_update_subentry "
            "ConfigEntries.async_remove_subentry ConfigSubentry"
        ),
    },
}


def _module(core: Path, dotted: str) -> Path | None:
    base = core.joinpath(*dotted.split("."))
    return next(
        (
            file
            for file in (base / "__init__.py", base.with_suffix(".py"))
            if file.is_file()
        ),
        None,
    )


def _member(tree: ast.Module, name: str) -> dict | None:
    current = tree
    for part in name.split("."):
        if not isinstance(current, (ast.Module, ast.ClassDef)):
            return None
        current = next(
            (node for node in current.body if getattr(node, "name", None) == part),
            None,
        )
        if current is None:
            return None
    if isinstance(current, ast.ClassDef):
        return {
            "bases": [ast.unparse(base) for base in current.bases],
            "slots": [
                ast.unparse(node.value)
                for node in current.body
                if isinstance(node, ast.Assign)
                and any(
                    isinstance(target, ast.Name) and target.id == "__slots__"
                    for target in node.targets
                )
            ],
            "fields": [
                node.target.id
                for node in current.body
                if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
            ],
        }
    if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return {
            "async": isinstance(current, ast.AsyncFunctionDef),
            "parameters": ast.unparse(current.args),
            "returns": ast.unparse(current.returns) if current.returns else None,
        }
    return None


def source_inventory(core: Path, component: Path) -> dict:
    imports = defaultdict(list)
    for file in sorted(component.rglob("*.py")):
        tree = ast.parse(file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            prefix = f"{node.module}." if isinstance(node, ast.ImportFrom) else ""
            for alias in node.names:
                key = prefix + alias.name
                if key == "homeassistant" or key.startswith("homeassistant."):
                    imports[key].append(
                        f"{file.relative_to(component).as_posix()}:{node.lineno}"
                    )

    watch = {}
    for test, modules in WATCH.items():
        for module, names in modules.items():
            source = _module(core, module)
            tree = ast.parse(source.read_text(encoding="utf-8")) if source else None
            for name in names.split():
                watch[f"{module}.{name}"] = {
                    "shape": _member(tree, name) if tree else None,
                    "check": test,
                }
    return {"imports": dict(imports), "watch": watch}


def _sdk_specs(lines: list[str]) -> list[str]:
    from packaging.requirements import Requirement

    result = []
    for line in lines:
        if not (spec := line.partition("#")[0].strip()) or not spec.lower().startswith(
            "openai"
        ):
            continue
        requirement = Requirement(spec)
        if requirement.name.lower() == "openai" and (
            not requirement.marker or requirement.marker.evaluate()
        ):
            result.append(str(requirement.specifier))
    return result


def sdk_compatibility(core: Path, component: Path, installed: str) -> dict:
    from packaging.specifiers import SpecifierSet
    from packaging.version import Version

    def manifest(path: Path) -> list[str]:
        return _sdk_specs(
            json.loads((path / "manifest.json").read_text(encoding="utf-8")).get(
                "requirements", []
            )
        )

    specs = {
        "integration": manifest(component),
        "core": _sdk_specs(
            (core / "package_constraints.txt").read_text(encoding="utf-8").splitlines()
        ),
        "built_in": manifest(core / "components/openai_conversation"),
    }
    active = Version(installed)
    return {
        "installed": installed,
        "requirements": specs,
        "unconstrained": [
            owner for owner, constraints in specs.items() if not any(constraints)
        ],
        "conflicts": [
            owner
            for owner, constraints in specs.items()
            if any(active not in SpecifierSet(item) for item in constraints)
        ],
        "at_upper_bound": any(
            spec.operator == "<=" and active == Version(spec.version)
            for item in specs["integration"]
            for spec in SpecifierSet(item)
        ),
    }


def translation_resources() -> dict[str, dict[str, bool]]:
    """Check the compiled files used by the native exposed-state tests."""
    core = Path(find_spec("homeassistant").origin).parent
    return {
        language: {
            name: (core / f"components/{name}/translations/{language}.json").is_file()
            for name in ("sensor", "binary_sensor", "lock")
        }
        for language in ("en", "de")
    }


def installed_snapshot() -> dict:
    core = Path(find_spec("homeassistant").origin).parent
    return {
        "homeassistant": version("homeassistant"),
        "frontend": version("home-assistant-frontend"),
        "sdk": sdk_compatibility(core, COMPONENT, version("openai")),
        "translations": translation_resources(),
        **source_inventory(core, COMPONENT),
    }


def changes(before: dict, after: dict) -> list[str]:
    """Describe drift once per member and point to a relevant real HA check."""
    lines = []
    for name in sorted(before["watch"].keys() | after["watch"].keys()):
        first = before["watch"].get(name, {})
        second = after["watch"].get(name, {})
        if first.get("shape") != second.get("shape"):
            lines.append(f"{name} -> {(second or first)['check']}")
    return lines


def compare(paths: list[str]) -> None:
    if len(paths) < 2:
        raise SystemExit("Pass at least two HA compatibility JSON reports")
    reports = [json.loads(Path(path).read_text(encoding="utf-8")) for path in paths]
    for report in reports:
        print(
            f"HA {report['homeassistant']}, frontend {report['frontend']}, SDK {report['sdk']['installed']}"
        )
    for before, after in zip(reports, reports[1:]):
        if before["imports"] != after["imports"]:
            print("Integration imports or their source locations also changed.")
        if before["sdk"].get("requirements") != after["sdk"].get("requirements"):
            print("SDK requirements changed. Review the installed pin and wire tests.")
        if before.get("translations") != after.get("translations"):
            print("Compiled translation resources differ. Review localized output.")
        differences = changes(before, after)
        print(
            f"{before['homeassistant']} to {after['homeassistant']}: {len(differences)} Core changes for review"
        )
        for difference in differences:
            print(f"  {difference}")


if __name__ == "__main__":
    compare(sys.argv[1:])
