"""Performance changes must preserve complete, source-bound lifetime coverage."""

from copy import deepcopy
import json
from pathlib import Path
import re
from types import SimpleNamespace

import pytest

from ci.actions_schedule import (
    ENHANCED_WEEKLY,
    PYTHON_CAMPAIGN_PARTITIONS,
    enhanced_plan,
    python_matrix,
)
from ci.enhanced_certification import merge_lifetime_partitions, merge_partitions
from ci.execution_contract import (
    CONTRACT,
    LIFETIME_PROFILES,
    check_execution,
    expected_cases,
    lifetime_errors,
    selected,
)
from ci.pytest_execution import ExecutionLedger


def lifetime_measurement(profile, partition):
    settings = LIFETIME_PROFILES[profile]
    return {
        "profile": profile,
        "expiry_clock": settings["expiry_clock"],
        "retention_interval": settings["retention_interval"],
        "elapsed_seconds": settings["elapsed_seconds"],
        "idle_seconds": settings["idle_seconds"],
        "retention_callbacks": settings["retention_callbacks"],
        "windows": 9,
        "workload_rounds": 41,
        "reloads": 4 if partition == "reload" else 0,
        "expired_transfer_reclaims": 1,
        "final_healthy_requests": 1,
    }


@pytest.mark.parametrize("profile", ["weekly", "full-validation"])
def test_lifetime_evidence_checks_each_partition_and_expected_profile(profile):
    item = {
        "lifetime_profile": profile,
        "lifetime_measurements": {
            partition: lifetime_measurement(profile, partition)
            for partition in ("reload", "uninterrupted")
        },
    }
    assert not lifetime_errors(item, profile)
    other_profile = "weekly" if profile == "full-validation" else "full-validation"
    assert lifetime_errors(item, other_profile)
    for key in ("profile", "expiry_clock", "retention_interval", "elapsed_seconds", "expired_transfer_reclaims"):
        broken = deepcopy(item)
        del broken["lifetime_measurements"]["uninterrupted"][key]
        assert lifetime_errors(broken, profile)


def test_lifetime_partitions_preserve_every_reviewed_node(monkeypatch):
    policy = json.loads(CONTRACT.read_text())
    expected = expected_cases(policy, "long-lifetime")
    monkeypatch.setenv("STRESS_CAMPAIGN", "long-lifetime")
    rows = []
    for partition in ("reload", "uninterrupted"):
        monkeypatch.setenv("EOAI_LIFETIME_PARTITION", partition)
        items = [SimpleNamespace(nodeid=node) for node in sorted(expected)]
        ledger = ExecutionLedger()
        for item in items:
            ledger.pytest_itemcollected(item)
        ledger.pytest_collection_modifyitems(items)
        assert ledger.collected == {item.nodeid for item in items}
        rows.append(
            {
                "campaign": "long-lifetime",
                "status": "success",
                "lifetime_partition": partition,
                "lifetime_measurements": lifetime_measurement("weekly", partition),
                "execution_cases": [
                    {
                        "nodeid": item.nodeid,
                        "collected": True,
                        "executed": True,
                        "outcome": "passed",
                    }
                    for item in items
                ],
                "measured_totals": policy["minimums"]["long-lifetime"]
                if partition == "reload"
                else {},
            }
        )
    merged = merge_lifetime_partitions(rows)
    assert {case["nodeid"] for case in merged["execution_cases"]} == expected
    assert not check_execution(merged, policy)
    broken = deepcopy(rows)
    broken[1]["execution_cases"].clear()
    assert check_execution(merge_lifetime_partitions(broken), policy)


@pytest.mark.parametrize(
    "fault", ["missing", "duplicate", "overlap", "sha", "environment", "seed", "metric"]
)
def test_lifetime_merge_rejects_incomplete_or_inconsistent_evidence(fault):
    rows = [
        {
            "campaign": "long-lifetime",
            "status": "success",
            "lifetime_partition": part,
            "execution_cases": [{"nodeid": part}],
            "eoai_sha": "a" * 40,
            "environment": {"python": "3.14"},
            "seed": "42",
        }
        for part in ("reload", "uninterrupted")
    ]
    if fault == "missing":
        rows.pop()
    elif fault == "duplicate":
        rows[1]["lifetime_partition"] = "reload"
    elif fault == "overlap":
        rows[1]["execution_cases"] = rows[0]["execution_cases"]
    elif fault == "metric":
        rows[1]["measured_totals"] = {"pre_gc_resource_samples": True}
    else:
        rows[1][{"sha": "eoai_sha"}.get(fault, fault)] = "wrong"
    with pytest.raises(AssertionError):
        merge_lifetime_partitions(rows)


def test_scheduled_matrix_preserves_original_intensities():
    plan = {
        "campaigns": ["runtime", "long-lifetime"],
        "intensities": ["normal", "heavy"],
    }
    rows = python_matrix(plan, scheduled=True)
    assert len(rows) == 4
    assert {r["partition"] for r in rows if r["campaign"] == "long-lifetime"} == {
        "reload",
        "uninterrupted",
    }
    assert all(
        r["intensity"] == "normal" for r in rows if r["campaign"] == "long-lifetime"
    )
    manual = python_matrix(
        enhanced_plan("workflow_dispatch", campaign="long-lifetime", intensity="all"),
        scheduled=False,
    )
    assert len(manual) == 4


@pytest.mark.parametrize(
    "event,schedule,intensity,expected",
    [
        ("schedule", ENHANCED_WEEKLY, "all", {("heavy", "a"), ("heavy", "b")}),
        ("workflow_dispatch", "", "normal", {("normal", "")}),
        ("workflow_dispatch", "", "all", {("normal", ""), ("heavy", "a"), ("heavy", "b")}),
    ],
)
def test_functions_selects_the_requested_intensity_or_weekly_heavy(
    event, schedule, intensity, expected
):
    plan = enhanced_plan(
        event, schedule=schedule, campaign="functions", intensity=intensity
    )
    rows = python_matrix(plan, scheduled=event == "schedule")
    assert {
        (row["intensity"], row["partition"])
        for row in rows
        if row["campaign"] == "functions"
    } == expected


@pytest.mark.parametrize("campaign", [*PYTHON_CAMPAIGN_PARTITIONS, "functions"])
def test_isolated_campaigns_preserve_the_reviewed_inventory(campaign):
    policy = json.loads(CONTRACT.read_text(encoding="utf-8"))
    expected = expected_cases(policy, campaign)
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/enhanced-stress.yml"
    parts = dict(re.findall(
        rf"^ +{campaign}:([a-z-]+)\) TEST_PATHS=\(([^)]+)\)",
        workflow.read_text(encoding="utf-8"),
        re.M,
    ))
    matrix = python_matrix(
        enhanced_plan("workflow_dispatch", campaign=campaign, intensity="all"),
        scheduled=False,
    )
    for intensity in ("normal", "heavy"):
        partitions = {""} if campaign == "functions" and intensity == "normal" else set(parts)
        assert {row["partition"] for row in matrix if row["intensity"] == intensity} == partitions
    rows = []
    for part, selectors in parts.items():
        cases = [
            {"nodeid": node, "collected": True, "executed": True, "outcome": "passed"}
            for node in sorted(expected)
            if any(selected(node, selector) for selector in selectors.split())
        ]
        assert cases
        rows.append({
            "campaign": campaign,
            "campaign_partition": part,
            "status": "success",
            "execution_cases": cases,
        })
    rows[0]["measured_totals"] = policy["minimums"].get(campaign, {})
    merged = merge_partitions(rows, campaign, "campaign_partition", set(parts))
    assert check_execution(merged, policy) == []
    with pytest.raises(AssertionError, match="Incorrect partition count"):
        merge_partitions(rows[:-1], campaign, "campaign_partition", set(parts))
    rows[0]["execution_cases"].extend(rows[1]["execution_cases"])
    with pytest.raises(AssertionError, match="Overlapping"):
        merge_partitions(rows, campaign, "campaign_partition", set(parts))


def test_ios_cache_warms_default_branch_and_uses_exact_build_identity():
    from pathlib import Path

    import yaml

    workflow = yaml.safe_load(
        (
            Path(__file__).resolve().parents[1]
            / ".github/workflows/ios-companion-app.yml"
        ).read_text(encoding="utf-8")
    )
    triggers = workflow.get("on", workflow.get(True))
    assert triggers["schedule"]
    steps = workflow["jobs"]["companion"]["steps"]
    # Executable identity is verified by the native artifact helper. Incremental
    # caches have their own compatibility keys and intentionally allow restores.
    artifact = next(step for step in steps if step.get("id") == "github-native")
    assert 'ios_companion_build.py prepare "$IOS_DIR"' in artifact["run"]
    verify = next(
        step for step in steps if step.get("name") == "Recheck restored artifact identity"
    )
    assert verify["if"] == "steps.ios-native.outputs.hit == 'true'"
    assert 'ios_companion_build.py verify "$IOS_DIR"' in verify["run"]
    names = [step.get("name") for step in steps]
    assert names.index("Patch pinned iOS E2E journey for EOAI") < steps.index(verify)
    assert steps.index(verify) < names.index("Start fresh iOS simulator in background")
    restored = {
        step["with"]["key"]: step["with"]["path"]
        for step in steps
        if step.get("uses", "").startswith("actions/cache/restore@")
    }
    saved = {
        step["with"]["key"]: step["with"]["path"]
        for step in steps
        if step.get("uses", "").startswith("actions/cache/save@")
    }
    assert len(restored) == len(saved) == 5
    assert restored == saved
    for step in steps:
        if step.get("uses", "").startswith("actions/cache/save@"):
            if step["name"] == "Save exact Avrea native bundle":
                assert step["if"] == "inputs.avrea && steps.ios-native-build.outcome == 'success'"
            else:
                assert "github.event.repository.default_branch" in step["if"]


@pytest.mark.parametrize(
    "companion_result,expected", [("success", 0), ("failure", 1), (None, 1)]
)
def test_final_gate_requires_both_isolated_jobs(
    tmp_path, monkeypatch, companion_result, expected
):
    from ci import enhanced_certification as gate
    from tests.test_candidate_certification import SOURCE, lifecycle_item

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    for key, value in {
        "ENHANCED_CANDIDATE_SHA": SOURCE,
        "ENHANCED_EXPECTED_STABLE_HA_VERSION": "2026.9.4",
        "ENHANCED_CAMPAIGNS": '["long-lifetime"]',
        "ENHANCED_INTENSITIES": '["normal"]',
        "ENHANCED_SELECTED": "long-lifetime",
        "STRESS_SEED": "123",
        "ENHANCED_NEEDS": "{}",
    }.items():
        monkeypatch.setenv(key, value)
    policy = json.loads(CONTRACT.read_text())
    for partition in ("reload", "uninterrupted"):
        row = lifecycle_item("stable", "2026.9.4")
        row.pop("ha_point")
        row.update(
            campaign="long-lifetime",
            intensity="normal",
            lifetime_partition=partition,
            lifetime_measurements=lifetime_measurement("weekly", partition),
        )
        row["execution_runs"][0]["execution_id"] = partition
        row["execution_cases"] = [
            {
                "nodeid": node,
                "execution_id": partition,
                "collected": True,
                "executed": True,
                "outcome": "passed",
            }
            for node in sorted(expected_cases(policy, "long-lifetime"))
            if (
                "::test_booted_process_uninterrupted_runtime_survives_populated_lifetime"
                in node
            )
            == (partition == "uninterrupted")
        ]
        row["measured_totals"] = (
            policy["minimums"]["long-lifetime"] if partition == "reload" else {}
        )
        folder = tmp_path / partition
        folder.mkdir()
        (folder / "certification.json").write_text(json.dumps(row), encoding="utf-8")
    jobs = {"long-lifetime / normal / reload": "success"}
    if companion_result is not None:
        jobs["long-lifetime / normal / uninterrupted"] = companion_result
    monkeypatch.setattr(gate, "actual_jobs", lambda: jobs)
    assert gate.main(tmp_path) == expected
    result = json.loads((tmp_path / "certification-final.json").read_text())
    assert result["lifetime_profile"] == "weekly"


@pytest.mark.parametrize("partition", ["reload", "uninterrupted"])
def test_real_pytest_partition_records_only_assigned_cases(tmp_path, partition):
    import os
    from pathlib import Path
    import subprocess
    import sys

    suite = tmp_path / "tests_stress"
    suite.mkdir()
    companion = "test_booted_process_uninterrupted_runtime_survives_populated_lifetime"
    (suite / "test_process_resource_soak.py").write_text(
        f"def test_reload(): pass\ndef {companion}(): pass\n", encoding="utf-8"
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "ci.pytest_execution",
            "--rootdir=.",
            "-o",
            "addopts=",
            "-q",
            "tests_stress",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        env={
            **os.environ,
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "ENHANCED_EXECUTION_EVIDENCE": "1",
            "STRESS_CAMPAIGN": "long-lifetime",
            "EOAI_LIFETIME_PARTITION": partition,
            "STRESS_ARTIFACT_DIR": str(tmp_path / "evidence"),
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    ledger = json.loads(
        next((tmp_path / "evidence").glob("execution-*.json")).read_text()
    )
    assert len(ledger["cases"]) == 1
    case = ledger["cases"][0]
    assert case["outcome"] == "passed"
    assert case["nodeid"].endswith(
        companion if partition == "uninterrupted" else "test_reload"
    )
