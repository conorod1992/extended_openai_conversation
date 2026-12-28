"""Contracts for the side-by-side original/fork identity acceptance lane."""

from pathlib import Path

from ci.specialist_evidence import REQUIRED_SOURCES, specialist_errors
import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "side-by-side-isolation.yml"
ACCEPTANCE = ROOT / "tests_real_ha" / "test_identity_isolation_matrix.py"
CHILD = ACCEPTANCE.with_name("side_by_side_child.py")

ORIGINAL_RELEASE = "2.0.2"
ORIGINAL_SHA = "ceb3dc224c1d59e526a565818b618daafeae3855"
CURRENT_SHA = "9a93bfd5ceb64f04fe9d6112bbf2148ba4fa35fd"


def test_workflow_pins_real_original_integration_and_runs_acceptance() -> None:
    """The lane must use an immutable upstream source, not a fake original domain."""
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "jekalmin/extended_openai_conversation.git" in workflow
    assert f'ORIGINAL_RELEASE: "{ORIGINAL_RELEASE}"' in workflow
    assert f'ORIGINAL_SHA: "{ORIGINAL_SHA}"' in workflow
    assert 'CURRENT_ORIGINAL_RELEASE: "2.0.3"' in workflow
    assert f'CURRENT_ORIGINAL_SHA: "{CURRENT_SHA}"' in workflow
    assert 'test "$(git -C "$root" rev-parse HEAD)" = "$sha"' in workflow
    for prefix in ("", "CURRENT_"):
        assert (
            f'stage_original "${prefix}ORIGINAL_RELEASE" "${prefix}ORIGINAL_SHA" {prefix}ORIGINAL_COMPONENT_DIR'
            in workflow
        )
    assert "--integration openai_conversation" in workflow
    assert "--report current-tests.xml --report specialist-tests.xml" in workflow
    assert "tests_real_ha/test_identity_isolation_matrix.py" in workflow


def test_acceptance_covers_documented_domain_and_generation_boundaries() -> None:
    """Protect the four reviewed identity/isolation obligations from being weakened."""
    child = CHILD.read_text(encoding="utf-8")
    assert "pytest_homeassistant" not in child
    assert "from tests_real_ha.test_" not in child
    source = ACCEPTANCE.read_text(encoding="utf-8") + child
    required = (
        "test_duplicate_conversation_titles_across_parents_keep_identity",
        "test_duplicate_ai_task_titles_across_parents_route_by_entity_identity",
        "test_deleted_parent_recreated_with_same_names_gets_fresh_generation",
        "test_original_and_fork_run_side_by_side_without_cross_domain_ownership",
        'extended_openai_conversation"',
        "extended_openai_conversation_responses",
        "FORK_SIDE_BY_SIDE_STORAGE_MARKER",
        "ORIGINAL_WORKSPACE_MARKER",
        "FORK_WORKSPACE_MARKER",
        "SERVICE_PROCESS",
        "DATA_PANELS",
        "skip_pip=True",
        "_remove_during_reply",
        'domain = "openai_conversation"',
    )
    for marker in required:
        assert marker in source, marker


@pytest.mark.parametrize("release", ["2.0.2", "2.0.3"])
@pytest.mark.parametrize("order", ["upstream", "fork"])
@pytest.mark.parametrize("removed", ["upstream", "fork"])
def test_missing_installation_trial_blocks_certification(release, order, removed):
    """Proving one release or direction cannot substitute for another."""
    workflow = "side-by-side-isolation.yml"
    run = {"id": 314, "run_attempt": 2}
    missing = f"[{release}-{order}-first-remove-{removed}]"
    cases = [case for case in REQUIRED_SOURCES[workflow] if not case.endswith(missing)]
    item = {
        "candidate_sha": ORIGINAL_SHA,
        "workflow": workflow,
        "run_id": 314,
        "run_attempt": 2,
        "passed": True,
        "executed_cases": cases,
    }
    errors = specialist_errors(item, workflow, ORIGINAL_SHA, run)
    assert len(errors) == 1 and missing in errors[0]
