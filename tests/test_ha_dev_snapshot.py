"""Immutable HA dev resolution, workflow wiring and cohort identity regressions."""

from copy import deepcopy
import json
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from ci import ha_dev_snapshot, run_ha_dev_pytest
from ci.validation_inventory import (
    HA_DEV_WORKFLOWS,
    OPTIONAL_RELEASE_WORKFLOWS,
    TEST_WORKFLOWS,
    WEEKLY_ONLY_WORKFLOWS,
)
from tests.test_full_validation_contract import DEV_SHA, _driver


@pytest.fixture(autouse=True)
def _no_github_token(monkeypatch):
    monkeypatch.delenv("GH_TOKEN", raising=False)


def test_pinned_workflows_do_not_resolve_a_later_dev_tip(monkeypatch):
    lookup = Mock(
        side_effect=[
            SimpleNamespace(stdout=f"{DEV_SHA}\trefs/heads/dev\n"),
            SimpleNamespace(stdout=f"{'b' * 40}\trefs/heads/dev\n"),
        ]
    )
    monkeypatch.setattr(ha_dev_snapshot.subprocess, "run", lookup)
    cohort = ha_dev_snapshot.resolve_ha_dev_sha()
    assert [ha_dev_snapshot.resolve_ha_dev_sha(cohort) for _ in HA_DEV_WORKFLOWS] == [
        DEV_SHA
    ] * len(HA_DEV_WORKFLOWS)
    lookup.assert_called_once_with(
        [
            "git",
            "ls-remote",
            "https://github.com/home-assistant/core.git",
            "refs/heads/dev",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_authenticated_ref_lookup_uses_exact_commit_and_honors_explicit_pin(
    monkeypatch,
):
    ref = {"ref": "refs/heads/dev", "object": {"type": "commit", "sha": DEV_SHA}}
    lookup = Mock(return_value=SimpleNamespace(stdout=json.dumps(ref)))
    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setattr(ha_dev_snapshot.subprocess, "run", lookup)

    assert ha_dev_snapshot.resolve_ha_dev_sha() == DEV_SHA
    assert ha_dev_snapshot.resolve_ha_dev_sha("b" * 40) == "b" * 40
    lookup.assert_called_once_with(
        ["gh", "api", "repos/home-assistant/core/git/ref/heads/dev"],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
    )


@pytest.mark.parametrize(
    "api",
    [
        subprocess.TimeoutExpired("gh", 20),
        FileNotFoundError("gh"),
        SimpleNamespace(stdout="invalid JSON"),
        SimpleNamespace(stdout='{"ref":"refs/heads/dev","object":{"sha":"dev"}}'),
    ],
)
def test_unavailable_or_invalid_api_ref_falls_back_to_git(monkeypatch, api):
    lookup = Mock(
        side_effect=[api, SimpleNamespace(stdout=f"{DEV_SHA}\trefs/heads/dev")]
    )
    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setattr(ha_dev_snapshot.subprocess, "run", lookup)

    assert ha_dev_snapshot.resolve_ha_dev_sha() == DEV_SHA
    assert [call.args[0][0] for call in lookup.call_args_list] == ["gh", "git"]


@pytest.mark.parametrize("checkout_matches", [True, False])
def test_native_fixture_run_verifies_and_reuses_retained_core_checkout(
    monkeypatch, tmp_path, checkout_matches
):
    plugin = tmp_path / "packages/pytest-homeassistant"
    plugin.mkdir(parents=True)
    (plugin / "pyproject.toml").touch()
    checkout = Mock(return_value=(DEV_SHA if checkout_matches else "b" * 40) + "\n")
    commands = Mock(return_value=SimpleNamespace(returncode=7))
    download = Mock()
    monkeypatch.setenv("EOAI_HA_CORE_SOURCE", str(tmp_path))
    monkeypatch.setattr(
        sys, "argv", ["runner", "--core-sha", DEV_SHA, "--collect-only"]
    )
    monkeypatch.setattr(run_ha_dev_pytest.subprocess, "check_output", checkout)
    monkeypatch.setattr(run_ha_dev_pytest.subprocess, "run", commands)
    monkeypatch.setattr(run_ha_dev_pytest, "extract_source", download)
    monkeypatch.setattr(run_ha_dev_pytest, "version", lambda _: "2027.1.0.dev0")

    if checkout_matches:
        assert run_ha_dev_pytest.main() == 7
        install, run = [call.args[0] for call in commands.call_args_list]
        assert install[-2:] == [str(plugin), "homeassistant==2027.1.0.dev0"]
        assert run[-3:] == ["--core-root", str(tmp_path), "--collect-only"]
    else:
        with pytest.raises(RuntimeError, match=DEV_SHA):
            run_ha_dev_pytest.main()
        commands.assert_not_called()
    checkout.assert_called_once_with(
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True
    )
    download.assert_not_called()


@pytest.mark.parametrize(
    "pin", ["dev", "a" * 39, "a" * 41, "A" * 40, "a" * 40 + "\n", "abc; echo injected"]
)
def test_invalid_pin_fails_without_resolving_a_different_source(monkeypatch, pin):
    lookup = Mock()
    monkeypatch.setattr(ha_dev_snapshot.subprocess, "run", lookup)
    with pytest.raises(ValueError, match="full lowercase"):
        ha_dev_snapshot.resolve_ha_dev_sha(pin)
    lookup.assert_not_called()


@pytest.mark.parametrize(
    "output",
    [
        "",
        "bad refs/heads/dev",
        f"{DEV_SHA} refs/heads/stable",
        f"{DEV_SHA} refs/heads/dev\n{'b' * 40} refs/heads/dev",
    ],
)
def test_standalone_resolution_rejects_ambiguous_or_invalid_identity(
    monkeypatch, output
):
    monkeypatch.setattr(
        ha_dev_snapshot.subprocess,
        "run",
        Mock(return_value=SimpleNamespace(stdout=output)),
    )
    with pytest.raises(ValueError):
        ha_dev_snapshot.resolve_ha_dev_sha()


@pytest.mark.parametrize(
    "error",
    [subprocess.TimeoutExpired("git", 30), subprocess.CalledProcessError(1, "git")],
)
@pytest.mark.parametrize("recovers", [False, True])
def test_standalone_resolution_failure_is_not_silently_ignored(
    monkeypatch, error, recovers
):
    results = [error, error, SimpleNamespace(stdout=f"{DEV_SHA}\trefs/heads/dev\n")]
    lookup = Mock(side_effect=results if recovers else error)
    waits = Mock()
    monkeypatch.setattr(ha_dev_snapshot.subprocess, "run", lookup)
    monkeypatch.setattr(ha_dev_snapshot, "sleep", waits)
    if recovers:
        assert ha_dev_snapshot.resolve_ha_dev_sha() == DEV_SHA
    else:
        with pytest.raises(type(error)):
            ha_dev_snapshot.resolve_ha_dev_sha()
    assert lookup.call_count == 3
    assert [call.args[0] for call in waits.call_args_list] == [5, 10]


def test_full_cohort_dispatches_one_pin_to_every_dev_consumer(monkeypatch, tmp_path):
    driver = _driver(monkeypatch, tmp_path)
    inventory = deepcopy(TEST_WORKFLOWS)
    dispatched = {}
    monkeypatch.setattr(driver, "api", Mock())

    def dispatch(workflow, inputs):
        dispatched[workflow] = deepcopy(inputs)
        return {
            "workflow": workflow,
            "run_id": len(dispatched),
            "run_attempt": 1,
            "url": "https://example.test/run",
        }

    monkeypatch.setattr(driver, "dispatch", dispatch)
    monkeypatch.setattr(
        driver,
        "wait_for_workflows",
        lambda rows: [(row, {"conclusion": "success"}) for row in rows],
    )
    monkeypatch.setattr(
        driver, "programme_inputs", lambda rows, pin: {"ha_dev_sha": pin}
    )
    monkeypatch.chdir(tmp_path)
    assert driver.main() == 0
    driver.resolve_ha_dev_sha.assert_called_once_with("")
    assert dispatched.keys() >= HA_DEV_WORKFLOWS
    for name, original in TEST_WORKFLOWS:
        if name in OPTIONAL_RELEASE_WORKFLOWS | WEEKLY_ONLY_WORKFLOWS:
            assert name not in dispatched
            continue
        expected = dict(original)
        if name in HA_DEV_WORKFLOWS:
            expected["ha_dev_sha"] = DEV_SHA
        if name == "openai-sdk-compatibility.yml":
            expected["sdk_history"] = False
        if name == "enhanced-stress.yml":
            expected.update(external_recorder=False, full_process_recovery=False)
        if name == "ha-browser-compatibility.yml":
            expected["cross_engine_handoff"] = False
        if name == "real-ha.yml":
            expected["upcoming_profile"] = "smoke"
        assert dispatched[name] == expected
    assert dispatched[driver.CERTIFICATION_WORKFLOW]["ha_dev_sha"] == DEV_SHA
    assert inventory == TEST_WORKFLOWS


@pytest.mark.parametrize("workflow", sorted(HA_DEV_WORKFLOWS))
def test_all_full_validation_dev_consumers_honor_the_same_optional_input(workflow):
    root = Path(__file__).resolve().parents[1]
    text = (root / ".github/workflows" / workflow).read_text(encoding="utf-8")
    data = yaml.load(text, Loader=yaml.BaseLoader)
    for event in ("workflow_dispatch", "workflow_call"):
        if event in data["on"]:
            spec = data["on"][event]["inputs"]["ha_dev_sha"]
            assert spec["type"] == "string" and spec["required"] == "false"
    resolvers = [
        (name, job["steps"], step)
        for name, job in data["jobs"].items()
        for step in job.get("steps", [])
        if "ci/ha_dev_snapshot.py" in step.get("run", "")
    ]
    if workflow == "openai-sdk-compatibility.yml":
        assert sorted(name for name, _, _ in resolvers) == [
            "ha-dev-sdk-contract",
            "ha-manifest-constraints",
        ]
    else:
        assert len(resolvers) == 1
    for name, steps, resolver in resolvers:
        assert resolver["env"]["REQUESTED_HA_DEV_SHA"] == "${{ inputs.ha_dev_sha }}"
        if name == "ha-dev-sdk-contract":
            assert 'ref="$REQUESTED_HA_DEV_SHA"' in resolver["run"]
            assert '--sha "$ref"' in resolver["run"]
        else:
            assert '--sha "$REQUESTED_HA_DEV_SHA"' in resolver["run"]
        assert any(
            step.get("uses", "").startswith("actions/checkout@")
            for step in steps[: steps.index(resolver)]
        )
    assert "git ls-remote" not in text


def test_final_certification_receives_the_cohort_pin():
    root = Path(__file__).resolve().parents[1]
    data = yaml.load(
        (root / ".github/workflows/nightly-programme.yml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )
    step = next(
        step
        for step in data["jobs"]["certify"]["steps"]
        if "ci.nightly_programme" in step.get("run", "")
    )
    assert data["on"]["workflow_dispatch"]["inputs"]["ha_dev_sha"]["type"] == "string"
    assert step["env"]["HA_DEV_SHA"] == "${{ inputs.ha_dev_sha }}"
    assert '--ha-dev-sha "$HA_DEV_SHA"' in step["run"]


def test_full_validation_inventory_cannot_omit_a_new_dev_resolver():
    root = Path(__file__).resolve().parents[1]
    consumers = set()
    for name, _ in TEST_WORKFLOWS:
        text = (root / ".github/workflows" / name).read_text(encoding="utf-8")
        if (
            "ha_dev_snapshot.py" in text
            or "HA_CORE_BRANCH:" in text
            or re.search(r"refs/heads/dev\b", text)
        ):
            consumers.add(name)
    assert consumers == HA_DEV_WORKFLOWS
