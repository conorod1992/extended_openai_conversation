"""The early-warning lane must follow the selected HA Core source and pin."""

import json
from pathlib import Path
import re

from packaging.requirements import InvalidRequirement
import pytest
import yaml

from ci.sdk_advisory import openai_pin


@pytest.mark.parametrize("pin", ["3.26.0", "3.60.0", "4.0.0rc1"])
def test_openai_pin_tracks_the_snapshot(pin):
    constraints = (
        f"# old pin\nopenai==1.0; python_version < '3.0'\n"
        f"OpenAI == {pin} # active pin\nhttpx==0.28.1"
    )
    assert openai_pin(constraints) == pin


@pytest.mark.parametrize(
    "constraints",
    [
        "openai>=3.26",
        "openai==3.*",
        "openai-extra==3.60.0",
        "openai==3.60.0\nopenai==3.61.0",
    ],
)
def test_openai_pin_rejects_missing_or_ambiguous_exact_pins(constraints):
    with pytest.raises(ValueError, match="one active exact OpenAI SDK pin"):
        openai_pin(constraints)


def test_malformed_sdk_constraint_fails():
    with pytest.raises(InvalidRequirement):
        openai_pin("openai==not-a-version")


def test_workflow_runs_advisory_against_resolved_dev_pin():
    root = Path(__file__).resolve().parents[1]
    job = yaml.safe_load(
        (root / ".github/workflows/openai-sdk-compatibility.yml").read_text(
            encoding="utf-8"
        )
    )["jobs"]["ha-dev-sdk-contract"]
    matrix = job["strategy"]["matrix"]["include"]
    release, scheduled = [json.loads(value) for value in re.findall(r"'(\[.*?\])'", matrix)]
    advisory = {"sdk": "ha-dev-sdk-early-warning", "ha": "dev"}
    assert advisory in scheduled
    assert advisory not in release
    steps = {step["name"]: step for step in job["steps"] if "name" in step}
    resolve = steps["Resolve Home Assistant source and constraints"]
    assert resolve["env"]["REQUESTED_HA_DEV_SHA"] == "${{ inputs.ha_dev_sha }}"
    assert 'ci/ha_dev_snapshot.py --sha "$ref"' in resolve["run"]
    install = steps["Install matched Home Assistant and SDK"]["run"]
    assert 'python -m venv "$RUNNER_TEMP/ha-sdk-venv"' in install
    assert "bash ci/install_ha_dev_sdk.sh" in install
    assert (
        steps["Run focused real SDK wire and native HA contracts"]["run"]
        == "bash ci/run_openai_sdk_contract.sh"
    )
    assert steps["Record exact-source SDK evidence"]["if"] == "always()"
