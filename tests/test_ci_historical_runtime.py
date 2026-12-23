import json
from pathlib import Path
import zipfile

import pytest

from ci.historical_runtime_identity import identity
from ci.install_ha_test_plugin import verify_wheel
from ci.resolve_ha_test_plugin import GENERATED_FIXTURES, resolve_ha_test_plugin


@pytest.mark.parametrize(
    "workflow",
    [
        "frontend-backend-version-skew.yml",
        "hacs-install-update-acceptance.yml",
        "ipv6-only-networking-acceptance.yml",
        "release-smoke.yml",
    ],
)
def test_stable_specialist_setup_keeps_runtime_and_fixture_versions_paired(workflow):
    source = (Path(__file__).parents[1] / ".github/workflows" / workflow).read_text(
        encoding="utf-8"
    )
    assert "pip install --upgrade homeassistant" not in source
    reconcile = source.index("bash ci/reconcile_stable_environment.sh")
    resolution = source.index('python ci/resolve_ha_test_plugin.py "$VERSION"')
    assert resolution < reconcile
    assert 'export EOAI_EXPECTED_HA_VERSION="$VERSION"' in source[resolution:reconcile]
    assert (
        'export EOAI_EXPECTED_HA_TEST_PLUGIN_VERSION="$PLUGIN_VERSION"'
        in source[resolution:reconcile]
    )


@pytest.mark.parametrize("ha_version", list(GENERATED_FIXTURES))
def test_release_day_bridge_yields_to_exact_published_fixtures(ha_version):
    fixture = GENERATED_FIXTURES[ha_version]
    project = {"releases": {"0.13.371": [{"yanked": False}]}}
    assert (
        resolve_ha_test_plugin(
            ha_version,
            project,
            lambda _: {"info": {"requires_dist": [f"homeassistant=={ha_version}"]}},
        )
        == "0.13.371"
    )
    assert (
        resolve_ha_test_plugin(
            ha_version,
            project,
            lambda _: {"info": {"requires_dist": ["homeassistant==2026.10.0b4"]}},
        )
        == fixture.plugin_version
    )


@pytest.mark.parametrize("ha_version", list(GENERATED_FIXTURES))
@pytest.mark.parametrize(
    "drift", [None, "metadata", "fixtures", "provenance", "generator", "plugin"]
)
def test_generated_fixtures_reject_beta_relabeling_or_wrong_source(
    tmp_path, drift, ha_version
):
    fixture = GENERATED_FIXTURES[ha_version]
    wheel = tmp_path / "fixtures.whl"
    ha_pin = "2026.10.0b4" if drift == "metadata" else ha_version
    major, minor, released_patch = ha_version.split(".")
    patch = "0b4" if drift == "fixtures" else released_patch
    provenance = {
        "generator_sha": "b" * 40 if drift == "generator" else fixture.generator_sha,
        "core_sha": "a" * 40 if drift == "provenance" else fixture.core_sha,
        "homeassistant": ha_version,
    }
    with zipfile.ZipFile(wheel, "w") as package:
        package.writestr(
            "fixtures.dist-info/METADATA",
            f"Version: {'0.0.0' if drift == 'plugin' else fixture.plugin_version}\nRequires-Dist: homeassistant=={ha_pin}\n",
        )
        package.writestr(
            "pytest_homeassistant_custom_component/const.py",
            f'MAJOR_VERSION: Final = {major}\nMINOR_VERSION: Final = {minor}\nPATCH_VERSION: Final = "{patch}"\n',
        )
        package.writestr(
            "pytest_homeassistant_custom_component/eoai_source_identity.json",
            json.dumps(provenance),
        )
    if drift:
        with pytest.raises(RuntimeError):
            verify_wheel(wheel, fixture)
    else:
        verify_wheel(wheel, fixture)


def test_ha_test_plugin_resolver_uses_newest_exact_ha_compatibility():
    project = {
        "releases": {
            "0.13.368": [{"yanked": False}],
            "0.13.367": [{"yanked": False}],
        }
    }
    metadata = {
        "0.13.368": ["homeassistant==2026.10.0b0"],
        "0.13.367": ["homeassistant==2026.9.4"],
    }

    selected = resolve_ha_test_plugin(
        "2026.9.4",
        project,
        lambda url: {
            "info": {
                "requires_dist": metadata[url.rsplit("/", 2)[-2]],
            }
        },
    )

    assert selected == "0.13.367"


def test_ha_test_plugin_resolver_fails_when_no_exact_compatibility_exists():
    with pytest.raises(RuntimeError, match="No published"):
        resolve_ha_test_plugin(
            "2026.8.0",
            {"releases": {"0.13.367": [{"yanked": False}]}},
            lambda _: {"info": {"requires_dist": ["homeassistant==2026.9.4"]}},
        )


def test_historical_runtime_identity_covers_release_dependencies_and_recipes(tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "requirements": ["openai==2.7.1"],
                "dependencies": ["conversation"],
                "after_dependencies": ["http"],
                "version": "1.0.0",
            }
        ),
        encoding="utf-8",
    )
    recipe = tmp_path / "prepare.sh"
    recipe.write_text("pip install", encoding="utf-8")

    baseline = identity(manifest, "v1.0.0", "a" * 40, "2026.9.4", "ha-stable", [recipe])
    recipe.write_text("pip install --upgrade", encoding="utf-8")
    changed_recipe = identity(
        manifest, "v1.0.0", "a" * 40, "2026.9.4", "ha-stable", [recipe]
    )
    changed_source = identity(
        manifest, "v1.0.0", "b" * 40, "2026.9.4", "ha-stable", [recipe]
    )
    manifest.write_text(
        json.dumps(
            {"requirements": ["openai==2.8.0"], "dependencies": ["conversation"]}
        ),
        encoding="utf-8",
    )
    changed_requirement = identity(
        manifest, "v1.0.0", "a" * 40, "2026.9.4", "ha-stable", [recipe]
    )

    assert baseline["inputs_sha256"] != changed_recipe["inputs_sha256"]
    assert baseline["inputs_sha256"] != changed_source["inputs_sha256"]
    assert baseline["inputs_sha256"] != changed_requirement["inputs_sha256"]
    assert baseline["installed_python_packages"]


def test_historical_runtime_identity_covers_python_ha_base_and_release_tag(tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text('{"requirements": ["openai==2.7.1"]}', encoding="utf-8")
    recipe = tmp_path / "install.sh"
    recipe.write_text("install", encoding="utf-8")

    baseline = identity(
        manifest, "v1.0.0", "a" * 40, "2026.9.4", "image@sha256:one", [recipe]
    )
    changed_values = (
        identity(
            manifest, "v1.0.1", "a" * 40, "2026.9.4", "image@sha256:one", [recipe]
        ),
        identity(
            manifest, "v1.0.0", "a" * 40, "2026.9.5", "image@sha256:one", [recipe]
        ),
        identity(
            manifest, "v1.0.0", "a" * 40, "2026.9.4", "image@sha256:two", [recipe]
        ),
    )

    assert all(
        item["inputs_sha256"] != baseline["inputs_sha256"] for item in changed_values
    )


@pytest.mark.parametrize("ha_version", list(GENERATED_FIXTURES))
def test_generated_bridge_does_not_accept_another_release(monkeypatch, ha_version):
    from ci import install_ha_test_plugin as installer

    fixture = GENERATED_FIXTURES[ha_version]
    monkeypatch.setattr(
        installer.sys, "argv", ["installer", "2026.10.99", fixture.plugin_version]
    )
    with pytest.raises(SystemExit) as error:
        installer.main()
    assert error.value.code == 2


@pytest.mark.parametrize("generated", [False, True])
def test_released_plugin_uses_selected_core_bluetooth_constraints(
    monkeypatch, tmp_path, generated
):
    """Both kinds of fixture install must repair a too-new bootstrap dependency."""
    from ci import install_ha_test_plugin as installer

    ha, plugin = "2026.7.0", "0.13.344"
    if generated:
        fixture = GENERATED_FIXTURES["2026.12.3"]
        ha, plugin = fixture.ha_version, fixture.plugin_version
        monkeypatch.setattr(
            installer, "build_generated_plugin", lambda *_: tmp_path / "plugin.whl"
        )
    monkeypatch.setattr(installer.sys, "argv", ["installer", ha, plugin])
    calls = []

    def installed(name):
        from types import SimpleNamespace

        assert name == "homeassistant"
        assert len(calls) == 1 and f"homeassistant=={ha}" in calls[0]
        return SimpleNamespace(locate_file=lambda path: tmp_path / ha / path)

    def invoke(cmd, *, check):
        assert check
        calls.append(cmd)

    monkeypatch.setattr(installer, "distribution", installed)
    monkeypatch.setattr(installer.subprocess, "run", invoke)
    installer.main()
    assert len(calls) == 2
    assert calls[1][-3:] == [
        "--constraint",
        str(tmp_path / ha / "homeassistant/package_constraints.txt"),
        "habluetooth",
    ]


def test_release_day_bridge_does_not_guess_future_releases():
    with pytest.raises(RuntimeError, match="No published"):
        resolve_ha_test_plugin("2026.10.5", {"releases": {}})


@pytest.mark.parametrize("drift", [None, "metadata", "constants"])
@pytest.mark.parametrize(
    "ha_version",
    [
        version
        for version, fixture in GENERATED_FIXTURES.items()
        if fixture.official_package
    ],
)
def test_official_fixture_bridge_preserves_source_and_single_plugin(
    tmp_path, drift, ha_version
):
    import tomllib

    from ci.install_ha_test_plugin import prepare_official_fixture_bridge

    fixture = GENERATED_FIXTURES[ha_version]
    core = tmp_path / "core"
    source = core / "packages/pytest-homeassistant"
    package = source / "pytest_homeassistant"
    package.mkdir(parents=True)
    plugin = package / "bootstrap.py"
    plugin.write_text(
        'import pytest_homeassistant.common\nMARKER = "fixture body"\n',
        encoding="utf-8",
    )
    metadata = source / "pyproject.toml"
    metadata.write_text(
        '[project]\nname = "pytest-homeassistant"\nversion = "0.0.0"\n'
        'dependencies = ["homeassistant",]\n'
        '[project.entry-points.pytest11]\npytest_homeassistant = "pytest_homeassistant.bootstrap"\n'
        '[tool.setuptools.packages.find]\ninclude = ["pytest_homeassistant*"]\n',
        encoding="utf-8",
    )
    (core / "homeassistant").mkdir()
    const = core / "homeassistant/const.py"
    major_version, minor_version, patch_version = ha_version.split(".")
    const.write_text(
        f"MAJOR_VERSION: Final = {major_version}\n"
        f"MINOR_VERSION: Final = {minor_version}\n"
        f'PATCH_VERSION: Final = "{patch_version}"\n',
        encoding="utf-8",
    )
    if drift == "metadata":
        metadata.write_text(
            metadata.read_text(encoding="utf-8").replace('"0.0.0"', '"changed"'),
            encoding="utf-8",
        )
    if drift == "constants":
        const.write_text("MAJOR_VERSION: Final = 2026\n", encoding="utf-8")
    original = {
        p.relative_to(core): p.read_bytes() for p in core.rglob("*") if p.is_file()
    }
    destination = tmp_path / "bridge"
    if drift:
        with pytest.raises(RuntimeError, match="changed"):
            prepare_official_fixture_bridge(core, destination, fixture)
    else:
        prepare_official_fixture_bridge(core, destination, fixture)
        projected = tomllib.loads(
            (destination / "pyproject.toml").read_text(encoding="utf-8")
        )
        assert projected["project"]["name"] == "pytest-homeassistant-custom-component"
        assert projected["project"]["version"] == fixture.plugin_version
        assert projected["project"]["dependencies"] == [f"homeassistant=={ha_version}"]
        assert projected["project"]["entry-points"]["pytest11"] == {
            "pytest_homeassistant_custom_component": "pytest_homeassistant_custom_component.bootstrap"
        }
        relocated = destination / "pytest_homeassistant_custom_component"
        assert (
            (relocated / "bootstrap.py").read_text(encoding="utf-8")
            == 'import pytest_homeassistant_custom_component.common\nMARKER = "fixture body"\n'
        )
        assert (relocated / "const.py").read_text(
            encoding="utf-8"
        ) == "from typing import Final\n" + const.read_text(encoding="utf-8")
        assert (
            json.loads(
                (relocated / "eoai_source_identity.json").read_text(encoding="utf-8")
            )
            == fixture.provenance
        )
        assert not (destination / "pytest_homeassistant").exists()
    assert {
        p.relative_to(core): p.read_bytes() for p in core.rglob("*") if p.is_file()
    } == original


@pytest.mark.usefixtures("socket_enabled")
def test_native_coverage_does_not_import_eoai_during_dependency_initialization():
    """Avoid reentrant package imports while Cython dependencies define enums."""
    import configparser
    import subprocess
    import sys

    config = configparser.ConfigParser()
    config.read("ci/coverage-native-config-flow.ini")
    assert (
        config["run"]["include"]
        == "*/custom_components/extended_openai_conversation_responses/config_flow.py"
    )
    assert config["report"]["fail_under"] == "84"
    script = """
import coverage, sys
probe = coverage.Coverage(config_file="ci/coverage-native-config-flow.ini")
probe.start()
assert not any(name.startswith("custom_components.extended_openai_conversation_responses") for name in sys.modules)
import bleak_retry_connector
probe.stop()
"""
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=Path.cwd(), capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
