"""Provider interpretation changes must exercise the supported SDK lanes."""

import json
from pathlib import Path

import yaml

from ci.pr_validation import select


def test_provider_classification_selects_sdk_contract_and_its_regressions():
    root = Path(__file__).resolve().parents[1]
    registry = json.loads((root / "ci/pr_workflows.json").read_text())
    paths = registry["openai-sdk-compatibility"]["paths"]
    for name in ("assistant_response.py", "entity.py", "completion_events.py"):
        assert f"custom_components/extended_openai_conversation_responses/{name}" in paths
    workflow = yaml.safe_load((root / ".github/workflows/openai-sdk-compatibility.yml").read_text())
    command = "bash ci/run_openai_sdk_contract.sh"
    for job in ("sdk-contract", "ha-dev-sdk-contract"):
        assert any(step.get("run") == command for step in workflow["jobs"][job]["steps"])
    runner = (root / "ci/run_openai_sdk_contract.sh").read_text()
    assert "tests/test_provider_output_classification.py" in runner
    assert "tests/test_responses_history_coherence.py" in runner
    assert "tests/test_openai_sdk_catalog_matrix.py" in runner


def test_catalogue_data_and_request_changes_select_the_sdk_wire_matrix():
    for file in ("model_catalog.json", "model_catalog.py", "model_capabilities.py", "request.py"):
        path = f"custom_components/extended_openai_conversation_responses/{file}"
        assert select([path], "develop")["openai-sdk-compatibility"], path
