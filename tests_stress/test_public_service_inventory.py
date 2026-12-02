"""Reviewed acceptance evidence for every EOAI-owned HA service."""

import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components/extended_openai_conversation_responses"
SOURCES = ("services.py", "intercom_services.py", "quiet_hours.py")
INVENTORY = Path(__file__).with_name("public_service_inventory.json")


def _literal_name(node: ast.expr, values: dict[str, str]) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and node.id in values:
        return values[node.id]
    raise AssertionError(f"Unclassified service name {ast.unparse(node)}")


def _registration_names(
    name: ast.expr, values: dict[str, str], parents: dict[ast.AST, ast.AST]
) -> set[str]:
    if isinstance(name, ast.Name) and name.id not in values:
        # Admin services can be registered in a loop over literal name/value pairs.
        node = name
        while (parent := parents.get(node)) is not None:
            node = parent
            if not isinstance(parent, ast.For) or not isinstance(
                parent.target, ast.Tuple
            ):
                continue
            for index, target in enumerate(parent.target.elts):
                if isinstance(target, ast.Name) and target.id == name.id:
                    assert isinstance(parent.iter, (ast.List, ast.Tuple))
                    names = set()
                    for row in parent.iter.elts:
                        assert isinstance(row, ast.Tuple)
                        assert len(row.elts) == len(parent.target.elts)
                        names.add(_literal_name(row.elts[index], values))
                    return names
    return {_literal_name(name, values)}


def registered_services() -> set[str]:
    values = {}
    for filename in ("const.py", *SOURCES):
        tree = ast.parse((COMPONENT / filename).read_text(encoding="utf-8"))
        for node in tree.body:
            if (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                values.update(
                    {
                        target.id: node.value.value
                        for target in node.targets
                        if isinstance(target, ast.Name)
                    }
                )
    services = set()
    for filename in SOURCES:
        tree = ast.parse((COMPONENT / filename).read_text(encoding="utf-8"))
        parents = {
            child: parent
            for parent in ast.walk(tree)
            for child in ast.iter_child_nodes(parent)
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "async_register"
            ):
                domain_index = 0
            elif (
                isinstance(node.func, ast.Name)
                and node.func.id == "async_register_admin_service"
            ):
                domain_index = 1
            else:
                continue
            domain, name = node.args[domain_index : domain_index + 2]
            if not isinstance(domain, ast.Name) or domain.id != "DOMAIN":
                continue
            services.update(_registration_names(name, values, parents))
    return services


def test_all_public_services_have_acceptance_evidence() -> None:
    inventory = json.loads(INVENTORY.read_text(encoding="utf-8"))
    assert inventory["schema_version"] == 1
    actual = registered_services()
    assert set(inventory["services"]) == actual, (
        f"Public services changed: new={sorted(actual - set(inventory['services']))}, "
        f"removed={sorted(set(inventory['services']) - actual)}"
    )
    for name, paths in inventory["services"].items():
        assert paths, name
        for path in paths:
            assert (ROOT / path).is_file(), (name, path)


def test_new_public_service_fails_inventory_contract() -> None:
    assert "nightly_dummy" not in registered_services()
    assert (
        "nightly_dummy"
        not in json.loads(INVENTORY.read_text(encoding="utf-8"))["services"]
    )
