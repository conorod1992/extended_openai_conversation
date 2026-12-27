"""Contract checks for Android Companion-app acceptance."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def _workflow():
    return yaml.safe_load(
        (ROOT / ".github/workflows/android-companion-app.yml").read_text(
            encoding="utf-8"
        )
    )


def test_companion_workflow_pins_released_app_and_exact_candidate():
    data = _workflow()
    job = data["jobs"]["companion"]
    assert job["env"]["COMPANION_VERSION"] == "2026.8.4"
    assert len(job["env"]["COMPANION_APK_SHA256"]) == 64
    checkout = next(
        step
        for step in job["steps"]
        if step.get("uses", "").startswith("actions/checkout@")
    )
    assert checkout["with"]["ref"] == "${{ github.sha }}"
    emulator = next(
        step
        for step in job["steps"]
        if step.get("name") == "Run real Companion app journey"
    )
    assert (
        emulator["uses"]
        == "reactivecircus/android-emulator-runner@a421e43855164a8197daf9d8d40fe71c6996bb0d"
    )
    assert "adb install -r" in emulator["with"]["script"]
    assert "bash ci/run_android_companion.sh" in emulator["with"]["script"]
    runner = (ROOT / "ci/run_android_companion.sh").read_text(encoding="utf-8")
    assert "maestro test tests_mobile/companion-app-smoke.yaml" in runner
    assert '--test-output-dir "$diagnostics"' in runner
    assert runner.index("adb shell pm clear") < runner.index("maestro test")
    assert "adb wait-for-device" in runner
    assert '[[ "$stable" == 5 ]]' in runner


def test_companion_evidence_fails_closed_and_names_native_boundaries():
    job = _workflow()["jobs"]["companion"]
    evidence = next(
        step
        for step in job["steps"]
        if step.get("with", {}).get("name") == "android-companion-app-evidence"
    )
    assert evidence["with"]["if-no-files-found"] == "error"
    record = next(
        step["run"]
        for step in job["steps"]
        if step.get("name") == "Record source-bound Companion evidence"
    )
    assert '"candidate_sha": os.environ["CANDIDATE_SHA"]' in record
    assert '"management_edit_save": True' in record
    assert '"background_resume": True' in record
    assert '"deep_link_reentry": True' in record
    assert '"cold_relaunch": True' in record
    assert '"saved_assistant_verified": True' in record
    assert (
        'verify_saved_assistant(Path(os.environ["RUNNER_TEMP"]), "Companion app saved title")'
        in record
    )
    assert evidence["if"] == "always() && steps.android-evidence.outcome == 'success'"
    assert (
        next(step for step in job["steps"] if step.get("id") == "android-evidence")[
            "if"
        ]
        == "success()"
    )


def test_companion_flow_uses_real_release_app_and_native_navigation_boundary():
    flow = (ROOT / "tests_mobile/companion-app-smoke.yaml").read_text(encoding="utf-8")
    assert "appId: io.homeassistant.companion.android" in flow
    assert "Enter address manually" in flow
    assert "Forgot password?" in flow
    assert "homeassistant://navigate/extended-openai/assistant/basics" in flow
    _, actions = yaml.safe_load_all(flow)
    links = [i for i, action in enumerate(actions) if "openLink" in action]
    assert len(links) == 2
    journey = actions[links[0] :]
    # Maestro rejects paths that leave the run-specific output directory.
    assert [a["takeScreenshot"] for a in journey if "takeScreenshot" in a] == [
        "general",
        "landscape-draft",
        "footer",
        "saved",
        "relaunched",
    ]
    assert [action["extendedWaitUntil"]["visible"] for action in journey[1:4]] == [
        "(?i)^Navigate.*",
        "General",
        "Assistant name",
    ]
    assert not any("point" in str(action) for action in journey)
    taps = [action["tapOn"] for action in journey if "tapOn" in action]
    assert taps == [
        {"text": "Companion acceptance assistant", "below": "Assistant name"},
        {"text": "^Review changes.*"},
        "Save changes",
    ]
    review = actions.index({"tapOn": taps[1]})
    save = actions.index({"tapOn": "Save changes"})
    edit = actions.index({"inputText": "Companion app saved title"})
    landscape = actions.index({"setOrientation": "LANDSCAPE_LEFT"})
    portrait = actions.index({"setOrientation": "PORTRAIT"})
    assert edit < landscape < portrait < review
    assert actions[portrait + 1]["extendedWaitUntil"]["visible"] == {
        "text": "Companion app saved title",
        "below": "Assistant name",
    }
    assert actions[review + 1] == {"takeScreenshot": "footer"}
    assert actions[save - 1]["extendedWaitUntil"]["visible"] == "^Save changes$"
    assert actions[save + 1]["extendedWaitUntil"]["notVisible"] == "^Review changes.*"
    assert {"inputText": "Companion app saved title"} in journey
    resume = actions.index({"pressKey": "Home"})
    cold = actions.index({"launchApp": {"stopApp": True, "clearState": False}})
    assert review < save < resume < cold < links[1]
    assert actions[resume + 1] == {"launchApp": {"stopApp": False}}
    for phase in (actions[resume:cold], actions[links[1] :]):
        assert any(
            action.get("extendedWaitUntil", {}).get("visible")
            == {"text": "Companion app saved title", "below": "Assistant name"}
            for action in phase
        )
