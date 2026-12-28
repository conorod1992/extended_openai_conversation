"""The HA monitor distinguishes upstream drift from a failing EOAI call."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from warnings import WarningMessage

from ci import ha_surface, pytest_ha_compatibility as monitor
import pytest


def test_upstream_source_changes_are_explained_without_importing_modules(
    tmp_path, capsys
):
    component = tmp_path / "integration"
    component.mkdir()
    (component / "example.py").write_text(
        "from homeassistant.helpers import llm as tools\n"
        "import homeassistant.core as core, os\n"
        "import homeassistant_like\n",
        encoding="utf-8",
    )
    module = tmp_path / "core/helpers/storage"
    module.mkdir(parents=True)
    file = module / "__init__.py"
    file.write_text(
        "raise RuntimeError('must not execute')\n"
        "class Store:\n    async def _async_handle_write_data(self): ...",
        encoding="utf-8",
    )
    core = tmp_path / "core"
    before = ha_surface.source_inventory(core, component)
    file.write_text(
        "class Store:\n    async def _async_handle_write_data(self, data=None): ...",
        encoding="utf-8",
    )
    (module.parent / "llm.py").write_text(
        "class ToolResult(dict):\n    error: bool = False\n", encoding="utf-8"
    )
    after = ha_surface.source_inventory(core, component)
    assert before["imports"] == {
        "homeassistant.helpers.llm": ["example.py:1"],
        "homeassistant.core": ["example.py:2"],
    }
    assert ha_surface.changes(before, before) == []
    assert ha_surface.changes(before, after) == [
        "helpers.llm.ToolResult -> tests_real_ha/test_ha_llm_tool_acceptance.py",
        "helpers.storage.Store._async_handle_write_data -> tests_real_ha/test_fixture_store_isolation.py",
    ]
    assert after["watch"]["helpers.llm.ToolResult"]["shape"]["fields"] == ["error"]
    paths = []
    for index, inventory in enumerate([before, after]):
        path = tmp_path / f"{index}.json"
        path.write_text(
            json.dumps(
                {
                    **inventory,
                    "homeassistant": str(index),
                    "frontend": "1",
                    "sdk": {"installed": "3"},
                }
            ),
            encoding="utf-8",
        )
        paths.append(str(path))
    ha_surface.compare(paths)
    assert "2 Core changes for review" in capsys.readouterr().out
    for target in after["watch"].values():
        assert Path(target["check"]).is_file()


def test_registry_layout_and_return_contract_changes_are_reported(tmp_path):
    module = tmp_path / "core.py"
    module.write_text(
        'class ServiceRegistry:\n    __slots__ = ("_services",)\n'
        "    async def async_call(self) -> dict: ...\n",
        encoding="utf-8",
    )
    before = ha_surface.source_inventory(tmp_path, tmp_path)
    module.write_text(
        'class ServiceRegistry:\n    __slots__ = ("_other",)\n'
        "    async def async_call(self) -> list: ...\n",
        encoding="utf-8",
    )
    after = ha_surface.source_inventory(tmp_path, tmp_path)
    assert ha_surface.changes(before, after) == [
        "core.ServiceRegistry -> tests_real_ha/test_service_receipt_compatibility.py",
        "core.ServiceRegistry.async_call -> tests_real_ha/test_service_receipt_compatibility.py",
    ]


def test_rest_constructor_changes_and_factory_moves_link_to_the_adapter(tmp_path):
    module = tmp_path / "components/rest"
    module.mkdir(parents=True)
    factory = "def create_rest_data_from_config(hass, config): ...\n"
    (module / "__init__.py").write_text(factory, encoding="utf-8")
    data = module / "data.py"
    data.write_text(
        "class RestData:\n    def __init__(self, auth: BasicAuth): ...\n",
        encoding="utf-8",
    )
    before = ha_surface.source_inventory(tmp_path, tmp_path)
    (module / "__init__.py").write_text(
        "from .util import create_rest_data_from_config\n", encoding="utf-8"
    )
    (module / "util.py").write_text(factory, encoding="utf-8")
    data.write_text(
        "class RestData:\n    def __init__(self, auth: tuple[str, str]): ...\n",
        encoding="utf-8",
    )
    after = ha_surface.source_inventory(tmp_path, tmp_path)
    adapter = "tests/test_legacy_web_transport_adapters.py"
    assert ha_surface.changes(before, after) == [
        f"components.rest.create_rest_data_from_config -> {adapter}",
        f"components.rest.data.RestData.__init__ -> {adapter}",
        f"components.rest.util.create_rest_data_from_config -> {adapter}",
    ]


def test_runtime_sdk_is_compared_to_all_three_sources(tmp_path):
    component = tmp_path / "integration"
    core = tmp_path / "core"
    for folder, spec in [
        (component, "openai>=2.21.0,<=3.60.0"),
        (core / "components/openai_conversation", "openai==3.60.0"),
    ]:
        folder.mkdir(parents=True)
        (folder / "manifest.json").write_text(
            json.dumps(
                {
                    "requirements": [
                        spec,
                        "openai-agents",
                        "openai==1; python_version < '3'",
                    ]
                }
            ),
            encoding="utf-8",
        )
    (core / "package_constraints.txt").write_text(
        "# unrelated\nOTHER==1\nOpenAI==3.60.0  # pin\n", encoding="utf-8"
    )
    report = ha_surface.sdk_compatibility(core, component, "3.60.0")
    assert report["at_upper_bound"] and not report["conflicts"]
    assert not report["unconstrained"]
    assert report["requirements"]["core"] == ["==3.60.0"]
    for installed, conflicts in [
        ("3.61.0", ["integration", "core", "built_in"]),
        ("3.26.0", ["core", "built_in"]),
    ]:
        result = ha_surface.sdk_compatibility(core, component, installed)
        assert not result["at_upper_bound"]
        assert result["conflicts"] == conflicts
    (core / "package_constraints.txt").write_text("openai-agents\n", encoding="utf-8")
    (component / "manifest.json").write_text(
        json.dumps({"requirements": ["openai"]}), encoding="utf-8"
    )
    result = ha_surface.sdk_compatibility(core, component, "3.60.0")
    assert result["unconstrained"] == ["integration", "core"]
    assert not result["conflicts"]


@pytest.mark.parametrize(
    ("source", "owner"),
    [
        (
            r"C:\local\private\custom_components\extended_openai_conversation_responses\functions\native.py",
            "eoai",
        ),
        ("/private/homeassistant/components/automation/config.py", "homeassistant"),
        ("/private/site-packages/acme/crypto_util.py", "dependency"),
        ("/private/tests_real_ha/test_automation.py", "tests_real_ha"),
        (
            "/private/custom_components/extended_openai_conversation_responses_other/a.py",
            "other",
        ),
    ],
)
def test_deprecations_record_only_origin_category_count_and_removal(source, owner):
    report = monitor.CompatibilityReport()
    for _ in range(20):
        report.pytest_warning_recorded(
            WarningMessage(
                DeprecationWarning(
                    "private example will be removed in Home Assistant 2027.11"
                ),
                DeprecationWarning,
                source,
                27,
            )
        )
    report.pytest_warning_recorded(
        WarningMessage(UserWarning("private"), UserWarning, source, 31)
    )
    [row] = report.rows()
    assert row["owner"] == owner
    assert row["target"] == "2027.11" and row["count"] == 20
    assert "private" not in json.dumps(row)
    assert row["line"] == 27 and row["category"] == "DeprecationWarning"


@pytest.mark.parametrize(
    "owned, conflict, failed",
    [(True, False, True), (False, True, True), (False, False, False)],
)
def test_only_eoai_sites_and_sdk_conflicts_block_success(
    tmp_path, monkeypatch, owned, conflict, failed
):
    report = monitor.CompatibilityReport()
    source = (
        ha_surface.COMPONENT / "entity.py" if owned else Path("/homeassistant/core.py")
    )
    report.pytest_warning_recorded(
        WarningMessage(
            FutureWarning("do not publish"),
            FutureWarning,
            str(source),
            10,
        )
    )
    monkeypatch.setattr(
        monitor,
        "installed_snapshot",
        lambda: {
            "homeassistant": "2027.1.0.dev0",
            "frontend": "1",
            "imports": {},
            "watch": {},
            "translations": {},
            "sdk": {
                "installed": "3.60.0",
                "at_upper_bound": True,
                "conflicts": ["core"] if conflict else [],
            },
        },
    )
    path = tmp_path / "surface.json"
    monkeypatch.setenv("EOAI_HA_REPORT", str(path))
    monkeypatch.setenv("EXPECTED_HA_CORE_SHA", "a" * 40)
    monkeypatch.setenv("GITHUB_SHA", "b" * 40)
    manager = SimpleNamespace(getplugin=lambda key: None)
    session = SimpleNamespace(
        exitstatus=pytest.ExitCode.OK, config=SimpleNamespace(pluginmanager=manager)
    )
    report.pytest_sessionfinish(session)
    assert session.exitstatus == (
        pytest.ExitCode.TESTS_FAILED if failed else pytest.ExitCode.OK
    )
    data = path.read_text(encoding="utf-8")
    assert "do not publish" not in data
    assert json.loads(data)["core_sha"] == "a" * 40
    assert json.loads(data)["candidate"] == "b" * 40
    session.exitstatus = pytest.ExitCode.INTERRUPTED
    report.pytest_sessionfinish(session)
    assert session.exitstatus == pytest.ExitCode.INTERRUPTED
