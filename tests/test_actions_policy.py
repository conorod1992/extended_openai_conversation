"""Scheduling and aggregate checks must fail closed without losing coverage."""

import json
from pathlib import Path

import pytest
import yaml

from ci.actions_schedule import CAMPAIGNS, ENHANCED_WEEKLY, enhanced_plan
from ci.pr_validation import POLICY, select, validation_errors


def test_published_compatibility_runs_the_release_in_isolation():
    workflow = yaml.safe_load(
        Path(".github/workflows/released-ha-dev.yml").read_text(encoding="utf-8")
    )
    triggers = workflow.get("on", workflow.get(True))
    assert triggers["schedule"] and "workflow_dispatch" in triggers
    assert workflow["permissions"] == {"contents": "read"}
    steps = workflow["jobs"]["published"]["steps"]
    resolve, checkout, install, run = steps[1], steps[2], steps[-2], steps[-1]
    assert "releases/latest" in resolve["run"]
    assert checkout["with"]["ref"] == "refs/tags/${{ steps.versions.outputs.tag }}"
    assert checkout["with"]["path"] == run["working-directory"] == "published"
    assert "published/requirements_test.txt" in install["run"]
    assert "published/custom_components/extended_openai_conversation_responses/manifest.json" in install["run"]
    assert install["env"]["CORE_SHA"] == run["env"]["CORE_SHA"] == "${{ steps.versions.outputs.core }}"
    assert 'export PYTHONPATH="$PWD"' in run["run"]
    assert 'run_ha_dev_pytest.py --core-sha "$CORE_SHA"' in run["run"]
    assert "tests/test_strict_store.py" in run["run"]
    assert "tests/test_energy_filtering.py" in run["run"]
    assert not any(step.get("continue-on-error") for step in steps)


def test_enhanced_schedule_is_weekly_only():
    workflow = yaml.safe_load(
        Path(".github/workflows/enhanced-stress.yml").read_text(encoding="utf-8")
    )
    triggers = workflow.get("on", workflow.get(True))
    assert triggers["schedule"] == [{"cron": ENHANCED_WEEKLY}]
    assert "workflow_dispatch" in triggers
    with pytest.raises(ValueError, match="Unreviewed Enhanced schedule"):
        enhanced_plan("schedule", "15 3 * * 1-6")


def test_weekly_and_full_validation_preserve_full_programme():
    weekly = enhanced_plan("schedule", ENHANCED_WEEKLY)
    full = enhanced_plan("workflow_dispatch", campaign="all", intensity="all")
    assert (
        weekly
        == full
        == {"campaigns": list(CAMPAIGNS), "intensities": ["normal", "heavy"]}
    )
    assert enhanced_plan("workflow_dispatch", campaign="all", intensity="heavy")[
        "intensities"
    ] == ["heavy"]


@pytest.mark.parametrize("intensity", ["normal", "heavy", "all"])
def test_manual_all_except_long_lifetime_preserves_other_campaigns(intensity):
    full = enhanced_plan("workflow_dispatch", campaign="all", intensity=intensity)
    quick = enhanced_plan(
        "workflow_dispatch", campaign="all-except-long-lifetime", intensity=intensity
    )
    assert quick["campaigns"] == [
        name for name in full["campaigns"] if name != "long-lifetime"
    ]
    assert quick["intensities"] == full["intensities"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"event": "push"},
        {"event": "schedule", "schedule": "unknown"},
        {"event": "workflow_dispatch", "intensity": "unknown"},
    ],
)
def test_unknown_execution_policy_is_rejected(kwargs):
    with pytest.raises(ValueError):
        enhanced_plan(**kwargs)


def test_documentation_and_backend_paths_select_distinct_coverage():
    docs = select(["docs/development/example.md"], "develop")
    assert docs["docs"] and not docs["real-ha"] and not docs["ci-image-stable"]
    backend = select(
        ["custom_components/extended_openai_conversation_responses/conversation.py"],
        "develop",
    )
    assert backend["ci"] and backend["real-ha"] and not backend["ci-image-stable"]
    assert select(["ci/Dockerfile.stable"], "develop")["ci-image-stable"]
    assert not select(["ci/pr_validation_unrelated.py"], "develop")["ci-image-stable"]


def test_documentation_and_mobile_evidence_dependencies_select_their_owners():
    component = "custom_components/extended_openai_conversation_responses/"
    for path in (
        "scripts/build_documentation.py",
        "scripts/panel_navigation.py",
        "scripts/docs-theme/main.html",
        component + "frontend/agent-config-help-content.js",
        component + "frontend/frontend-navigation.js",
        component + "frontend/management-config-owners.js",
        component + "frontend/management-setting-lookup.js",
        component + "manifest.json",
    ):
        assert select([path], "develop")["docs"], path
    plan = select(["ci/browser_http.py"], "develop")
    assert plan["android-companion-app"] and plan["ha-browser-compatibility"]
    for path in (
        "tests_real_ha/test_browser_process_restart_acceptance.py",
        "tests_real_ha/process_harness.py",
    ):
        assert select([path], "develop")["ha-browser-compatibility"], path
    plan = select(["ci/companion_evidence.py"], "develop")
    assert plan["android-companion-app"] and not plan["docs"]
    assert not select(["scripts/docs-theme/main.html"], "develop")[
        "android-companion-app"
    ]


@pytest.mark.parametrize(
    "paths",
    [
        [],
        ["ci/pr_validation.py"],
        ["ci/pr_workflows.json"],
        [".github/workflows/pr-validation.yml"],
    ],
)
def test_selector_changes_force_every_lane(paths):
    assert all(select(paths, "develop").values())


def test_validation_requires_exact_dependency_results():
    plan = {"required": True, "excluded": False}
    needs = {
        "select": {"result": "success"},
        "required": {"result": "success"},
        "excluded": {"result": "skipped"},
    }
    assert not validation_errors(plan, needs, set(plan))
    for lane, result in [
        ("select", "failure"),
        ("required", "skipped"),
        ("required", "cancelled"),
        ("required", "failure"),
        ("excluded", "success"),
    ]:
        changed = {**needs, lane: {"result": result}}
        assert validation_errors(plan, changed, set(plan))
    assert validation_errors(plan, {"select": needs["select"]}, set(plan))
    assert validation_errors({"required": "true", "excluded": False}, needs, set(plan))


def test_aggregate_inventory_matches_reusable_lanes_and_needs():
    policy = json.loads(POLICY.read_text(encoding="utf-8"))
    workflow = yaml.safe_load(
        Path(".github/workflows/pr-validation.yml").read_text(encoding="utf-8")
    )
    triggers = workflow.get("on", workflow.get(True))
    assert triggers == {"pull_request": None}
    jobs = workflow["jobs"]
    assert set(jobs) == set(policy) | {"select", "validation"}
    assert set(jobs["validation"]["needs"]) == set(policy) | {"select"}
    assert jobs["validation"]["if"] in {"always()", "${{ always() }}"}
    assert jobs["validation"]["name"] == "PR validation"
    assert "git ls-remote" in jobs["validation"]["steps"][-1]["run"]
    for lane in policy:
        child = yaml.safe_load(Path(jobs[lane]["uses"]).read_text(encoding="utf-8"))
        child_triggers = child.get("on", child.get(True))
        assert "workflow_call" in child_triggers
        assert "pull_request" not in child_triggers
        assert "github.workflow" not in child.get("concurrency", {}).get("group", "")


def test_post_merge_smoke_resolves_required_environment_before_reconciliation():
    workflow = yaml.safe_load(Path(".github/workflows/post-merge-smoke.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["smoke"]["steps"]
    setup = next(step["run"] for step in steps if step.get("name") == "Reconcile stable environment")
    reconcile = setup.index("bash ci/reconcile_stable_environment.sh")
    for name in ("EOAI_EXPECTED_HA_VERSION", "EOAI_EXPECTED_HA_TEST_PLUGIN_VERSION"):
        assert setup.index("export " + name + "=") < reconcile
    assert "https://pypi.org/pypi/homeassistant/json" in setup
    assert 'ci/resolve_ha_test_plugin.py "$VERSION"' in setup
