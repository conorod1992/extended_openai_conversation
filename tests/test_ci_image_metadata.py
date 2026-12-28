"""Guard the CI image selection rules that affect PR test coverage and setup time."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from importlib.metadata import PackageNotFoundError
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from ci import (
    check_ha_dev_environment,
    check_ha_dev_image,
    install_ha_dependencies,
    run_ha_dev_pytest,
    typecheck_image_key,
)


def test_ha_dev_image_requires_recent_snapshot(monkeypatch):
    current_sha = "current"

    def inspect(created: datetime, snapshot_sha: str, fixture: str | None = "native"):
        labels = {
            "org.opencontainers.image.created": created.isoformat(),
            "org.opencontainers.image.revision": snapshot_sha,
        }
        if fixture is not None:
            labels["io.eoai.dev-fixtures"] = fixture
        monkeypatch.setattr(
            check_ha_dev_image.subprocess,
            "run",
            lambda *args, **kwargs: SimpleNamespace(stdout=json.dumps(labels)),
        )

    now = datetime.now(UTC)
    inspect(now, current_sha, None)
    assert check_ha_dev_image.main("image", current_sha) == 1

    inspect(now - timedelta(hours=23), "recent")
    assert check_ha_dev_image.main("image", current_sha) == 0

    inspect(now - timedelta(hours=25), "stale")
    assert check_ha_dev_image.main("image", current_sha) == 1

    inspect(now - timedelta(hours=25), current_sha)
    assert check_ha_dev_image.main("image", current_sha) == 0


@pytest.mark.parametrize(
    ("packages", "require_native", "expected"),
    [
        ({}, False, 0),
        ({}, True, 1),
        ({"pytest-homeassistant": "0.0.0"}, True, 0),
        ({"pytest-home-assistant": "0.0.0"}, True, 0),
        ({"pytest-homeassistant-custom-component": "0.13.375"}, False, 1),
        ({"pytest-homeassistant": "0", "pytest-home-assistant": "0"}, True, 1),
        (
            {"pytest-homeassistant": "0", "pytest-homeassistant-custom-component": "0"},
            True,
            1,
        ),
    ],
)
def test_dev_environment_requires_an_unmixed_fixture_source(
    monkeypatch, packages, require_native, expected
):
    def version(name):
        if name not in packages:
            raise PackageNotFoundError(name)
        return packages[name]

    calls = []

    def pip_check(args, **kwargs):
        calls.append(args[1:])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(check_ha_dev_environment, "version", version)
    monkeypatch.setattr(check_ha_dev_environment.subprocess, "run", pip_check)
    assert check_ha_dev_environment.main(require_native=require_native) == expected
    assert calls == ([["-m", "pip", "check"]] if not expected else [])


def test_dev_dependency_failure_cannot_be_waived_or_start_pytest(monkeypatch, tmp_path):
    def version(name):
        if name == "pytest-homeassistant":
            return "0"
        raise PackageNotFoundError(name)

    monkeypatch.setattr(check_ha_dev_environment, "version", version)
    monkeypatch.setattr(
        check_ha_dev_environment.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=2, stdout="Some package has a conflicting pin.", stderr=""
        ),
    )
    monkeypatch.setattr(sys, "argv", ["runner", "--core-root", str(tmp_path)])
    monkeypatch.setattr(run_ha_dev_pytest, "run_pytest", lambda *_: pytest.fail("tests started"))
    assert run_ha_dev_pytest.main() == 2


def test_native_fixture_install_preserves_project_tools_and_core_ownership(tmp_path):
    requirements = tmp_path / "requirements.txt"
    requirements.write_text(
        "# Released fixture and forced versions do not own Core.\n"
        "  PyTest_HomeAssistant_Custom_Component>=0.12.0\n"
        "gazetteer-matcher==1.0.0\n"
        "Brotli==1.2.0\n"
        "pytest-timeout>=2.2.0  # keep tool and lower bound\n"
        "pytest>=8.0.0\n"
    )
    assert install_ha_dependencies.dev_test_requirements(requirements) == {
        "brotli", "pytest-timeout>=2.2.0", "pytest>=8.0.0"
    }


def test_native_development_jobs_use_the_same_resolver():
    root = Path(__file__).resolve().parents[1]
    command = "bash ci/reconcile_ha_dev_environment.sh"
    for filename, count in (
        ("ci.yml", 1),
        ("real-ha.yml", 2),
        ("ha-browser-compatibility.yml", 1),
        ("enhanced-stress.yml", 1),
    ):
        workflow = (root / ".github/workflows" / filename).read_text(encoding="utf-8")
        assert workflow.count(command) == count
        assert 'if [[ "$HA_POINT" != dev ]]; then python -m pip check' not in workflow
    dockerfile = (root / "ci/Dockerfile.dev").read_text(encoding="utf-8")
    assert 'io.eoai.dev-fixtures="native"' in dockerfile
    assert command in dockerfile
    assert command in (root / "ci/run_prebuilt_ha_dev.sh").read_text(encoding="utf-8")


def test_typecheck_image_key_tracks_dependencies_not_core_commit(monkeypatch, capsys):
    for name in typecheck_image_key.BUILD_INPUTS:
        monkeypatch.setenv(name, "1.0")
    monkeypatch.setenv("HA_CORE_SHA", "first")
    typecheck_image_key.main()
    first = capsys.readouterr().out.strip()

    monkeypatch.setenv("HA_CORE_SHA", "second")
    typecheck_image_key.main()
    assert capsys.readouterr().out.strip() == first

    monkeypatch.setenv("OPENAI_VERSION", "2.0")
    typecheck_image_key.main()
    assert capsys.readouterr().out.strip() != first
