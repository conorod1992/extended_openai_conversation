"""Keep required validation lanes complete and isolated from optional diagnostics."""

import ast
from copy import deepcopy
from datetime import UTC, datetime
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

DEV_SHA = "a" * 40


def test_documented_validation_scope_tracks_the_workflow_and_scan_inventories():
    from ci.frontend_latency.review import expected_scans, routes
    from ci.release_certification import SUPPORTED_SDK_LANES
    from ci.upgrade_policy import UPGRADE_EPOCHS
    from ci.validation_inventory import (
        OPTIONAL_RELEASE_CHECKS,
        TEST_WORKFLOWS,
        release_workflow_names,
    )

    docs = Path("docs/development")
    full = (docs / "full-validation.md").read_text(encoding="utf-8")
    workflows = dict(TEST_WORKFLOWS)
    least = len(release_workflow_names(workflows, ()))
    most = len(release_workflow_names(workflows, OPTIONAL_RELEASE_CHECKS))
    assert f"{least} to {most} test workflows" in full

    release = (docs / "release-certification.md").read_text(encoding="utf-8")
    for version in (*UPGRADE_EPOCHS[1:], *SUPPORTED_SDK_LANES):
        assert f"`{version}`" in release

    stress = (docs / "enhanced-stress.md").read_text(encoding="utf-8")
    scans = expected_scans()
    narrow = {route for route, _, _, width in scans if width == 390}
    assert f"{len(scans)} required scans" in stress
    assert f"{len(routes())} desktop routes and {len(narrow)} narrow routes" in stress
    assert f"total to {len(expected_scans(diagnostic_picker=True))} scans" in stress


def test_release_enhanced_drops_only_the_two_reviewed_planner_cases():
    from ci.actions_schedule import enhanced_plan, python_matrix
    from ci.execution_contract import CONTRACT, expected_cases

    plan = enhanced_plan("workflow_dispatch", campaign="release", intensity="heavy")
    assert {"large-installation", "long-lifetime"}.isdisjoint(plan["campaigns"])
    weekly = enhanced_plan("schedule", "15 3 * * 0")
    assert {"large-installation", "long-lifetime"} <= set(weekly["campaigns"])
    heavy = python_matrix(plan, scheduled=False)
    release = python_matrix(plan, scheduled=False, release=True)
    assert [row["partition"] for row in heavy if row not in release] == [
        "planner-seed", "planner-coverage",
    ]
    contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
    all_cases = expected_cases(contract, "feature-crossroads")
    release_cases = expected_cases(contract, "feature-crossroads", release=True)
    assert len(all_cases - release_cases) == 2
    assert len(release_cases) == 335
    assert (
        "tests/test_skill_availability.py::test_loader_pattern_budget_excludes_descheduled_time"
        in release_cases
    )
    assert {
        "tests_real_ha/test_assist_streaming_speech_processing.py"
        f"::test_tts_preserves_conditions_and_never_acts_on_text[{case}]"
        for case in (
            "after", "amount", "condition", "correction", "fence", "mixed", "text", "time"
        )
    } <= release_cases
    for campaign in ("minimum-ha-features", "public-version-journeys"):
        moved = expected_cases(contract, "lifecycle-matrix") - {
            node for node in contract["pytest"] if "/test_public_version_journeys.py::" in node
        }
        assert len(moved) == 3
        assert moved <= expected_cases(contract, campaign)
        historical = {
            node for node in contract["pytest"]
            if "/test_historical_state_compatibility.py::" in node
        }
        assert len(historical) >= 9
        assert historical <= expected_cases(contract, campaign)


def test_focused_process_recovery_keeps_atomic_restore_and_inflight_effects():
    from ci.execution_contract import (
        CONTRACT,
        RELEASE_PROCESS_RECOVERY_CASES,
        RELEASE_PROCESS_RECOVERY_MINIMUMS,
        check_execution,
        expected_cases,
    )

    contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
    full = expected_cases(contract, "process-chaos", release=True)
    focused = expected_cases(
        contract, "process-chaos", release=True, full_process_recovery=False
    )
    restore = {node for node in full if node.startswith(
        "tests_real_ha/test_restore_transaction_process_crash.py::"
    )}
    assert restore
    assert focused == set(RELEASE_PROCESS_RECOVERY_CASES) | restore
    assert focused < full
    assert expected_cases(contract, "process-chaos", full_process_recovery=False) == full
    item = {
        "campaign": "process-chaos",
        "execution_cases": [
            {"nodeid": node, "collected": True, "executed": True, "outcome": "passed"}
            for node in focused
        ],
        "measured_totals": dict(RELEASE_PROCESS_RECOVERY_MINIMUMS),
    }
    assert check_execution(item, contract, release=True, full_process_recovery=False) == []
    assert check_execution(item, contract, release=True)
    item["measured_totals"].pop("process_terminations")
    assert check_execution(item, contract, release=True, full_process_recovery=False)


def test_parent_waits_for_test_results_instead_of_succeeding_after_dispatch():
    import yaml

    data = yaml.safe_load(Path(".github/workflows/full-validation.yml").read_text(encoding="utf-8"))
    job = data["jobs"]["dispatch"]
    assert job["name"] == "Full validation result"
    assert job["timeout-minutes"] == 360
    step = next(step for step in job["steps"] if step.get("run") == "python3 ci/full_validation.py")
    assert step["env"].get("FULL_VALIDATION_ASYNC") != "1"
    assert not step.get("continue-on-error", False)


@pytest.mark.parametrize("damage", [None, "head_sha", "head_branch", "event", "run_attempt"])
def test_waiting_parent_rejects_replaced_child_attempt(monkeypatch, tmp_path, damage):
    driver = _driver(monkeypatch, tmp_path)
    item = {"run_id": 100, "run_attempt": 1}
    run = {"head_sha": driver.TARGET_SHA, "head_branch": driver.REF_NAME,
           "event": "workflow_dispatch", "run_attempt": 1}
    if damage:
        run[damage] = "replaced"
    monkeypatch.setattr(driver, "api", Mock(return_value=run))
    if damage:
        with pytest.raises(RuntimeError, match="differs from dispatch"):
            driver.run_status(item)
    else:
        assert driver.run_status(item) == (item, run)


def _driver(monkeypatch, tmp_path):
    monkeypatch.delenv("FULL_VALIDATION_EXPLICIT_SEED", raising=False)
    monkeypatch.delenv("FULL_VALIDATION_ASYNC", raising=False)
    for key, value in {
        "GH_API_URL": "https://api.github.com",
        "GH_REPOSITORY": "owner/repository",
        "GH_TOKEN": "test-token",
        "GH_SHA": "candidate-sha",
        "GH_REF": "candidate-branch",
        "GH_RUN_ID": "123",
        "GH_RUN_ATTEMPT": "1",
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
    }.items():
        monkeypatch.setenv(key, value)
    path = Path(__file__).resolve().parents[1] / "ci/full_validation.py"
    spec = importlib.util.spec_from_file_location("full_validation_driver", path)
    driver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(driver)
    monkeypatch.setattr(driver, "resolve_ha_dev_sha", Mock(return_value=DEV_SHA))
    monkeypatch.setattr(driver, "release_upgrade_policy", Mock(return_value=(("latest",), "c" * 40)))
    monkeypatch.setattr(driver, "release_optional_checks", Mock(return_value=(frozenset(), False)))
    return driver


@pytest.mark.parametrize("mode", ["full", "quick"])
@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("specialist_changes", [False, True])
def test_validation_mode_dispatches_expected_inventory(
    monkeypatch, tmp_path, mode, failed, specialist_changes
):
    from ci.validation_inventory import (
        OPTIONAL_RELEASE_CHECKS,
        OPTIONAL_RELEASE_WORKFLOWS,
        WEEKLY_ONLY_WORKFLOWS,
    )

    monkeypatch.setenv("FULL_VALIDATION_MODE", mode)
    driver = _driver(monkeypatch, tmp_path)
    if specialist_changes:
        driver.release_upgrade_policy.return_value = (("latest", "6.2.0"), "c" * 40)
    if specialist_changes:
        driver.release_optional_checks.return_value = (OPTIONAL_RELEASE_CHECKS, True)
    original = deepcopy(driver.TEST_WORKFLOWS)
    monkeypatch.setattr(driver, "api", Mock())
    dispatch = Mock(
        side_effect=lambda workflow, inputs: {
            "workflow": workflow,
            "run_id": dispatch.call_count,
            "run_attempt": 1,
            "url": "https://example.test/run",
        }
    )
    monkeypatch.setattr(driver, "dispatch", dispatch)
    monkeypatch.setattr(
        driver,
        "wait_for_workflows",
        lambda items: [
            (
                item,
                {
                    "conclusion": "failure"
                    if failed and item["workflow"] == "ci.yml"
                    else "success"
                },
            )
            for item in items
        ],
    )
    programme = Mock(return_value={"candidate_sha": driver.TARGET_SHA})
    monkeypatch.setattr(driver, "programme_inputs", programme)
    monkeypatch.chdir(tmp_path)
    assert driver.main() == int(failed)
    launched = [call.args[0] for call in dispatch.call_args_list]
    assert len(launched) == len(set(launched))
    assert launched[0] == "enhanced-stress.yml"
    assert {"ios-companion-app.yml", "ios-fast-avrea.yml"}.isdisjoint(launched)
    calls = {call.args[0]: call.args[1] for call in dispatch.call_args_list}
    expected = {name for name, _ in original} - WEEKLY_ONLY_WORKFLOWS
    if not specialist_changes:
        expected -= OPTIONAL_RELEASE_WORKFLOWS
    if mode == "full" and not failed:
        expected.add(driver.CERTIFICATION_WORKFLOW)
    assert set(calls) == expected
    for name, inputs in original:
        if name not in expected:
            continue
        actual = dict(calls[name])
        if name in driver.HA_DEV_WORKFLOWS:
            assert actual.pop("ha_dev_sha") == DEV_SHA
        expected_inputs = dict(inputs)
        if specialist_changes and name == "upgrade-acceptance.yml":
            expected_inputs["from_version"] = "all"
        if name == "openai-sdk-compatibility.yml":
            expected_inputs["sdk_history"] = specialist_changes
        if name == "enhanced-stress.yml":
            expected_inputs.update(external_recorder=specialist_changes, full_process_recovery=specialist_changes)
        if name == "ha-browser-compatibility.yml":
            expected_inputs["cross_engine_handoff"] = specialist_changes
        if name == "real-ha.yml":
            expected_inputs["upcoming_profile"] = "full" if specialist_changes else "smoke"
        assert actual == expected_inputs
    assert programme.call_count == int(mode == "full" and not failed)
    assert original == driver.TEST_WORKFLOWS
    cohort = json.loads(Path("full-validation-cohort.json").read_text())
    assert cohort["stress_seed"] == driver.STRESS_SEED
    assert cohort["mode"] == mode
    assert cohort["passed"] is (not failed)
    assert {row["workflow"] for row in cohort["runs"]} == expected
    summary = driver.SUMMARY_PATH.read_text()
    assert f"Mode: **{mode}**" in summary
    assert ("and intermediate versions" in summary) is specialist_changes
    assert ("from `latest`, `6.2.0`" in summary) is specialist_changes
    assert f"latest at `{'c' * 40}`" in summary
    assert "Long-lifetime soaks" in summary
    selected, excluded = [
        set(line.split(" — ")[1].replace("`", "").split(", ")) - {"none"}
        for line in summary.splitlines()
        if line.startswith("- Conditional checks")
    ]
    assert selected == (OPTIONAL_RELEASE_CHECKS if specialist_changes else set())
    assert excluded == OPTIONAL_RELEASE_CHECKS - selected
    if mode == "quick":
        assert "`nightly-programme.yml` | skipped | quick mode" in summary


def test_unknown_validation_mode_fails_before_dispatch(monkeypatch, tmp_path):
    monkeypatch.setenv("FULL_VALIDATION_MODE", "quik")
    with pytest.raises(SystemExit, match="mode must be full or quick"):
        _driver(monkeypatch, tmp_path)


@pytest.mark.parametrize(
    ("workflow", "expected_ref"),
    [
        ("android-companion-app.yml", "full-validation-123-1"),
        ("ci.yml", "full-validation-123-1"),
    ],
)
def test_dispatch_and_discovery_use_same_ref_and_exact_candidate(
    monkeypatch, tmp_path, workflow, expected_ref
):
    driver = _driver(monkeypatch, tmp_path)
    run = {
        "id": 42,
        "run_attempt": 1,
        "html_url": "https://github.com/owner/repository/actions/runs/42",
        "head_sha": "candidate-sha",
        "created_at": datetime.now(UTC).isoformat(),
    }
    api = Mock(side_effect=[{}, {"workflow_runs": [run]}])
    monkeypatch.setattr(driver, "api", api)
    assert driver.dispatch(workflow, {})["run_id"] == 42
    assert api.call_args_list[0].args[2]["ref"] == expected_ref
    assert api.call_args_list[0].args[2]["return_run_details"] is True
    assert f"branch={expected_ref}" in api.call_args_list[1].args[1]


def test_dispatch_uses_returned_run_id_without_waiting_for_workflow_list(
    monkeypatch, tmp_path
):
    driver = _driver(monkeypatch, tmp_path)
    workflow = "side-by-side-isolation.yml"
    url = "https://github.com/owner/repository/actions/runs/42"
    api = Mock(return_value={"workflow_run_id": 42, "html_url": url})
    monkeypatch.setattr(driver, "api", api)

    assert driver.dispatch(workflow, {}) == {
        "workflow": workflow,
        "run_id": 42,
        "run_attempt": 1,
        "url": url,
    }
    api.assert_called_once_with(
        "POST",
        f"actions/workflows/{workflow}/dispatches",
        {"ref": driver.REF_NAME, "inputs": {}, "return_run_details": True},
    )


def test_run_discovery_rejects_an_unexpected_candidate(monkeypatch, tmp_path):
    driver = _driver(monkeypatch, tmp_path)
    api = Mock(
        return_value={
            "workflow_runs": [
                {
                    "head_sha": "different-sha",
                    "created_at": datetime.now(UTC).isoformat(),
                }
            ]
        }
    )
    monkeypatch.setattr(driver, "api", api)
    clock = iter([0, 0, 181])
    monkeypatch.setattr(
        driver,
        "time",
        SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda _: None),
    )
    with pytest.raises(RuntimeError, match="did not create the dispatched run"):
        driver.wait_for_run("ci.yml", datetime.now(UTC))


def test_workflow_wait_does_not_finish_on_an_in_progress_run(monkeypatch, tmp_path):
    driver = _driver(monkeypatch, tmp_path)
    item = {"workflow": "ci.yml", "run_id": 42, "url": "https://example.test/run"}
    final = {"status": "completed", "conclusion": "success"}
    statuses = Mock(side_effect=[(item, {"status": "in_progress"}), (item, final)])
    sleep = Mock()
    monkeypatch.setattr(driver, "run_status", statuses)
    monkeypatch.setattr(driver.time, "sleep", sleep)
    assert driver.wait_for_workflows([item]) == [(item, final)]
    assert statuses.call_count == 2
    sleep.assert_called_once_with(30)


@pytest.mark.parametrize("children,delay", [(2, 30), (3, 30)])
def test_test_workflow_polling_preserves_the_original_cadence(
    monkeypatch, tmp_path, children, delay
):
    driver = _driver(monkeypatch, tmp_path)
    items = [{"workflow": f"ci-{n}.yml", "run_id": n, "url": "test"} for n in range(children)]
    calls = dict.fromkeys(range(children), 0)

    def status(item):
        calls[item["run_id"]] += 1
        return item, {
            "status": "in_progress" if calls[item["run_id"]] == 1 else "completed",
            "conclusion": "success",
        }

    sleeping = Mock()
    monkeypatch.setattr(driver, "run_status", status)
    monkeypatch.setattr(driver.time, "sleep", sleeping)
    assert len(driver.wait_for_workflows(items)) == children
    sleeping.assert_called_once_with(delay)


def test_only_final_programme_certification_uses_fast_polling(monkeypatch, tmp_path):
    driver = _driver(monkeypatch, tmp_path)
    item = {"workflow": "nightly-programme.yml", "run_id": 42, "url": "test"}
    final = {"status": "completed", "conclusion": "success"}
    monkeypatch.setattr(
        driver, "run_status",
        Mock(side_effect=[(item, {"status": "in_progress"}), (item, final)]),
    )
    sleeping = Mock()
    monkeypatch.setattr(driver.time, "sleep", sleeping)
    assert driver.wait_for_workflows([item]) == [(item, final)]
    sleeping.assert_called_once_with(5)


def test_accelerated_polling_preserves_status_error_backoff(monkeypatch, tmp_path):
    driver = _driver(monkeypatch, tmp_path)
    item = {"workflow": "nightly-programme.yml", "run_id": 42, "url": "test"}
    final = {"status": "completed", "conclusion": "success"}
    monkeypatch.setattr(
        driver, "run_status",
        Mock(side_effect=[RuntimeError("temporary API failure"), (item, final)]),
    )
    sleeping = Mock()
    monkeypatch.setattr(driver.time, "sleep", sleeping)
    assert driver.wait_for_workflows([item]) == [(item, final)]
    sleeping.assert_called_once_with(30)


def test_full_validation_includes_specialists_and_accounts_for_all_workflows():
    root = Path(__file__).resolve().parents[1]
    tree = ast.parse((root / "ci/validation_inventory.py").read_text(encoding="utf-8"))
    assignment = next(
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "TEST_WORKFLOWS"
            for target in node.targets
        )
    )
    workflows = [name for name, _ in ast.literal_eval(assignment.value)]
    assert len(workflows) == len(set(workflows))
    assert dict(ast.literal_eval(assignment.value))["mutation.yml"] == {
        "campaign": "contract-sensitivity"
    }
    assert {
        "android-companion-app.yml",
        "haos-supervisor-vm-acceptance.yml",
        "ha-version-upgrade-acceptance.yml",
        "enhanced-stress.yml",
        "hacs.yaml",
    } <= set(workflows)
    assert all((root / ".github" / "workflows" / name).is_file() for name in workflows)
    excluded = {
        # Tests the published tag independently of the candidate being certified.
        "released-ha-dev.yml",
        "generator-proofs.yml",
        "frontend-latency-diagnostics.yml",
        "post-merge-smoke.yml",
        "full-validation.yml",
        "ios-companion-app.yml",
        "ios-fast-avrea.yml",
        "full-validation-collect.yml",
        "full-validation-cleanup.yml",
        "pr-validation.yml",
        "release.yml",
        "ci-image-stable.yml",
        "ci-image-dev.yml",
        "cleanup-orphan-actions-history.yml",
        "race-amplification.yml",
        "live-openai-acceptance.yml",
        "live-openai-catalog-conformance.yml",
        "live-openai-canary.yml",
        "live-openai-full-e2e.yml",
        "live-openai-release-models.yml",
    }
    assert set(workflows) | {"nightly-programme.yml"} | excluded == {
        path.name for path in (root / ".github/workflows").iterdir()
    }


@pytest.mark.parametrize(
    "failure", [None, "test", "dispatch", "certification", "evidence"]
)
def test_final_certification_waits_for_successful_prerequisites(
    monkeypatch, tmp_path, failure
):
    driver = _driver(monkeypatch, tmp_path)
    monkeypatch.setattr(
        driver, "TEST_WORKFLOWS", (("ci.yml", {}), ("enhanced-stress.yml", {}))
    )
    monkeypatch.setattr(driver, "api", Mock())
    completed = []
    launched = []

    def dispatch(workflow, inputs):
        if workflow == driver.CERTIFICATION_WORKFLOW:
            assert completed == ["ci.yml", "enhanced-stress.yml"]
            assert inputs["candidate_sha"] == driver.TARGET_SHA
        if failure == "dispatch" and workflow == "ci.yml":
            raise RuntimeError("cannot dispatch")
        launched.append(workflow)
        return {
            "workflow": workflow,
            "run_id": len(launched),
            "run_attempt": 1,
            "url": "https://example.test/run",
        }

    def wait(items):
        completed.extend(item["workflow"] for item in items)
        return [
            (
                item,
                {
                    "conclusion": "failure"
                    if (
                        (failure == "test" and item["workflow"] == "ci.yml")
                        or (
                            failure == "certification"
                            and item["workflow"] == driver.CERTIFICATION_WORKFLOW
                        )
                    )
                    else "success"
                },
            )
            for item in items
        ]

    monkeypatch.setattr(driver, "dispatch", dispatch)
    monkeypatch.setattr(driver, "wait_for_workflows", wait)

    def inputs(_, ha_dev_sha):
        assert ha_dev_sha == DEV_SHA
        if failure == "evidence":
            raise RuntimeError("invalid evidence")
        return {"candidate_sha": driver.TARGET_SHA}

    monkeypatch.setattr(driver, "programme_inputs", inputs)
    monkeypatch.chdir(tmp_path)
    assert driver.main() == int(failure is not None)
    import json

    cohort = json.loads(Path("full-validation-cohort.json").read_text(encoding="utf-8"))
    assert cohort["candidate_sha"] == driver.TARGET_SHA
    assert cohort["ha_dev_sha"] == DEV_SHA
    assert cohort["passed"] is (failure is None)
    assert cohort["run_attempt"] == "1"
    assert len(cohort["runs"]) == len(completed)
    assert (driver.CERTIFICATION_WORKFLOW in launched) == (
        failure not in {"test", "dispatch", "evidence"}
    )
    assert "nightly-programme.yml" in driver.SUMMARY_PATH.read_text()


@pytest.mark.parametrize(
    "defect",
    [
        None,
        "candidate",
        "failed",
        "partial",
        "empty",
        "expired",
        "version",
        "errors",
    ],
)
def test_programme_uses_this_runs_verified_environment(monkeypatch, tmp_path, defect):
    from ci.release_certification import GitHubActions

    driver = _driver(monkeypatch, tmp_path)
    artifact = {
        "name": "certification-index-123",
        "size_in_bytes": 100,
        "expired": False,
    }
    index = {
        "passed": True,
        "candidate_sha": driver.TARGET_SHA,
        "selected": "release",
        "expected_stable_ha_version": "2026.10.0",
        "jobs": [
            {"ha_point": "dev", "environment": {"homeassistant_source_commit": DEV_SHA}}
        ],
        "identity_errors": [],
        "execution_errors": [],
    }
    changes = {
        "candidate": {"candidate_sha": "other"},
        "failed": {"passed": False},
        "partial": {"selected": "runtime"},
        "version": {"expected_stable_ha_version": None},
        "errors": {"execution_errors": ["missing mandatory case"]},
        "dev-source": {
            "jobs": [
                {
                    "ha_point": "dev",
                    "environment": {"homeassistant_source_commit": "b" * 40},
                }
            ]
        },
        "missing-dev-source": {"jobs": []},
    }
    index.update(changes.get(defect, {}))
    if defect == "empty":
        artifact["size_in_bytes"] = 0
    if defect == "expired":
        artifact["expired"] = True
    artifacts = Mock(return_value=[artifact])
    monkeypatch.setattr(GitHubActions, "run_artifacts", artifacts)
    monkeypatch.setattr(GitHubActions, "artifact_json", lambda *_: deepcopy(index))
    results = [
        ({"workflow": "enhanced-stress.yml", "run_id": 42}, {"conclusion": "success"})
    ]
    if defect:
        with pytest.raises(RuntimeError):
            driver.programme_inputs(results, DEV_SHA)
    else:
        assert driver.programme_inputs(results, DEV_SHA) == {
            "candidate_sha": driver.TARGET_SHA,
            "ha_version": "2026.10.0",
            "full_architecture": "true",
            "validation_ref": driver.REF_NAME,
            "ha_dev_sha": DEV_SHA,
        }
    artifacts.assert_called_once_with(42)


def test_replay_pin_is_passed_to_resolver(monkeypatch, tmp_path):
    monkeypatch.setenv("FULL_VALIDATION_HA_DEV_SHA", DEV_SHA)
    driver = _driver(monkeypatch, tmp_path)
    driver.resolve_ha_dev_sha.side_effect = ValueError("stop before dispatch")
    with pytest.raises(ValueError, match="stop before dispatch"):
        driver.main()
    driver.resolve_ha_dev_sha.assert_called_once_with(DEV_SHA)


def test_duplicate_pinned_cohort_does_not_dispatch_or_certify(monkeypatch, tmp_path):
    driver = _driver(monkeypatch, tmp_path)
    monkeypatch.setenv("FULL_VALIDATION_EXPLICIT_SEED", "42")
    monkeypatch.setenv("FULL_VALIDATION_HA_DEV_SHA", DEV_SHA)
    earlier = {
        "id": 100,
        "head_sha": driver.TARGET_SHA,
        "display_title": f"Full validation · full · seed=42 · dev={DEV_SHA}",
        "status": "in_progress",
        "html_url": "https://example.test/earlier",
    }
    api = Mock(return_value={"workflow_runs": [earlier]})
    monkeypatch.setattr(driver, "api", api)
    dispatched = Mock()
    monkeypatch.setattr(driver, "dispatch", dispatched)
    monkeypatch.chdir(tmp_path)
    assert driver.main() == 1
    dispatched.assert_not_called()
    assert api.call_count == 1
    cohort = json.loads(Path("full-validation-cohort.json").read_text())
    assert cohort["passed"] is False
    assert cohort["duplicate_of"] == 100
    assert "earlier" in driver.SUMMARY_PATH.read_text()


def test_unseeded_or_unpinned_cohorts_are_not_treated_as_duplicates(
    monkeypatch, tmp_path
):
    driver = _driver(monkeypatch, tmp_path)
    api = Mock()
    monkeypatch.setattr(driver, "api", api)
    assert driver.duplicate_cohort() is None
    monkeypatch.setenv("FULL_VALIDATION_EXPLICIT_SEED", "42")
    monkeypatch.delenv("FULL_VALIDATION_HA_DEV_SHA", raising=False)
    assert driver.duplicate_cohort() is None
    api.assert_not_called()


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
def test_api_replays_only_reads(monkeypatch, tmp_path, method):
    from io import BytesIO
    from urllib.error import HTTPError

    from ci import resolve_ha_test_plugin

    driver = _driver(monkeypatch, tmp_path)
    error = HTTPError("https://example.test", 500, "", {}, BytesIO(b"down"))
    opening = Mock(side_effect=[error, BytesIO(b'{"ok": true}')])
    monkeypatch.setattr(driver, "urlopen", opening)
    monkeypatch.setattr(resolve_ha_test_plugin, "sleep", Mock())
    if method == "GET":
        assert driver.api(method, "compare/a...b") == {"ok": True}
        assert opening.call_count == 2
    else:
        with pytest.raises(RuntimeError, match="500"):
            driver.api(method, "actions/runs/42/rerun")
        opening.assert_called_once()


@pytest.mark.parametrize("workflow,step", [
    ("side-by-side-isolation.yml", "Resolve stable test versions"),
    ("haos-supervisor-vm-acceptance.yml", "Download HA OS image"),
    ("haos-supervisor-vm-acceptance.yml", "Resolve latest stable HA OS image"),
])
@pytest.mark.parametrize("case", [
    "recover", "repeat", "no marker", "test failure", "two jobs", "wrong source",
    "wrong workflow", "unknown attempt", "post timeout", "cancelled",
])
def test_selective_setup_retry(monkeypatch, tmp_path, workflow, step, case):
    import yaml

    driver = _driver(monkeypatch, tmp_path)
    spec = yaml.safe_load((Path(".github/workflows") / workflow).read_text())
    [(job_id, definition)] = spec["jobs"].items()
    steps = {s["name"]: s for s in definition["steps"]}
    assert "transient_read" in steps[driver.TRANSIENT_MARKER]["if"]
    assert steps[step]["id"] in {"download", "haos"}
    child = {"workflow": workflow, "run_id": 42, "run_attempt": 1, "url": "test"}
    sibling = {**child, "workflow": "ci.yml", "run_id": 41}
    first = {
        "id": 42, "run_attempt": 1, "path": f".github/workflows/{workflow}",
        "status": "completed", "conclusion": "failure", "event": "workflow_dispatch",
        "head_sha": driver.TARGET_SHA, "head_branch": driver.REF_NAME,
    }
    job = {
        "name": definition.get("name", job_id), "run_id": 42, "run_attempt": 1,
        "head_sha": driver.TARGET_SHA, "status": "completed", "conclusion": "failure",
        "steps": [
            {"name": step, "conclusion": "failure"},
            {"name": driver.TRANSIENT_MARKER, "conclusion": "success"},
        ],
    }
    if case == "no marker":
        job["steps"][1]["conclusion"] = "skipped"
    if case == "test failure":
        job["steps"].append({"name": "Run tests", "conclusion": "failure"})
    if case == "wrong source":
        job["head_sha"] = "another"
    if case == "wrong workflow":
        first["path"] = ".github/workflows/ci.yml"
    if case == "cancelled":
        first["conclusion"] = "cancelled"
    second = {
        **first, "run_attempt": 3 if case == "unknown attempt" else 2,
        "conclusion": "failure" if case == "repeat" else "success",
    }
    requests = []

    def api(method, endpoint):
        requests.append((method, endpoint))
        if endpoint == "actions/runs/41":
            return {**first, "id": 41, "path": ".github/workflows/ci.yml", "conclusion": "success"}
        if endpoint == "actions/runs/42":
            # The first refresh after POST still returns the old failed attempt.
            return first if requests.count((method, endpoint)) <= 2 else second
        if endpoint == "actions/runs/42/attempts/1/jobs?per_page=100":
            return {"total_count": 2 if case == "two jobs" else 1, "jobs": [job]}
        if method == "POST" and endpoint == "actions/runs/42/rerun":
            if case == "post timeout":
                raise TimeoutError
            return {}
        pytest.fail(endpoint)

    monkeypatch.setattr(driver, "api", api)
    monkeypatch.setattr(driver.time, "sleep", Mock())
    results = driver.wait_for_workflows([child, sibling])
    assert len(results) == 2
    assert requests.count(("GET", "actions/runs/41")) == 1
    posts = [r for r in requests if r[0] == "POST"]
    expected = case in {"recover", "repeat", "post timeout", "unknown attempt"}
    assert posts == ([("POST", "actions/runs/42/rerun")] if expected else [])
    [(item, run)] = [(i, r) for i, r in results if i["run_id"] == 42]
    assert (run["conclusion"] == "success") == (case == "recover")
    if case in {"recover", "repeat"}:
        assert item["run_attempt"] == run["run_attempt"] == 2
        assert item["retried_step"] == step
    if case == "post timeout":
        assert run["status"] == "retry_unavailable"
