"""Contract checks for iOS Companion-app acceptance."""

import json
import os
from pathlib import Path
import subprocess
import sys

import yaml

from ci.companion_app_server import write_configuration
from ci.patch_ios_companion_e2e import CALLS, MARKER

ROOT = Path(__file__).resolve().parents[1]


def _workflow():
    return yaml.safe_load(
        (ROOT / ".github/workflows/ios-companion-app.yml").read_text(encoding="utf-8")
    )


def test_ios_companion_workflow_pins_upstream_source_and_exact_candidate():
    data = _workflow()
    job = data["jobs"]["companion"]
    assert job["runs-on"] == (
        "${{ inputs.avrea && 'avrea-macos-27-8-vcpu' || 'xcode-27' }}"
    )
    assert job["env"]["IOS_SOURCE_SHA"] == ("0a3002690caf19ab6267d7573390798199172146")
    checkout = next(
        step
        for step in job["steps"]
        if step.get("name") == "Checkout exact EOAI candidate"
    )
    assert checkout["with"]["ref"] == (
        "${{ github.event.pull_request.head.sha || github.sha }}"
    )
    clone = next(
        step["run"]
        for step in job["steps"]
        if step.get("name") == "Clone pinned Home Assistant iOS source"
    )
    assert 'checkout --detach "$IOS_SOURCE_SHA"' in clone
    assert "rev-parse HEAD" in clone


def test_ios_companion_workflows_are_weekly_and_manual_only():
    data = _workflow()
    triggers = data.get("on", data.get(True))
    assert set(triggers) == {"workflow_dispatch", "workflow_call", "schedule"}
    assert "avrea" not in triggers["workflow_dispatch"]["inputs"]
    assert triggers["workflow_call"]["inputs"]["avrea"]["default"] is False
    fast = yaml.safe_load(
        (ROOT / ".github/workflows/ios-fast-avrea.yml").read_text(encoding="utf-8")
    )
    assert fast["name"] == "iOS Fast Avrea"
    assert set(fast.get("on", fast.get(True))) == {"workflow_dispatch"}
    assert fast["jobs"]["companion"] == {
        "uses": "./.github/workflows/ios-companion-app.yml",
        "with": {"avrea": True},
    }
    assert triggers["schedule"] == [
        {"cron": "35 5 * * 1"},
    ]
    assert "if" not in data["jobs"]["companion"]
    assert data["concurrency"]["queue"] == "max"
    assert "github.ref" not in data["concurrency"]["group"]


def test_ios_companion_uses_official_xcuitest_harness_and_fails_closed():
    job = _workflow()["jobs"]["companion"]
    journey = next(
        step
        for step in job["steps"]
        if step.get("name") == "Run genuine iOS Companion journey"
    )
    assert "bundle exec fastlane e2e" in journey["run"]
    assert journey["if"] == "env.IOS_WARM_ONLY != 'true'"
    assert "continue-on-error" not in journey

    evidence = next(
        step
        for step in job["steps"]
        if step.get("with", {}).get("name") == "ios-companion-app-evidence"
    )
    assert evidence["with"]["if-no-files-found"] == "error"

    record = next(
        step["run"]
        for step in job["steps"]
        if step.get("name") == "Record source-bound iOS Companion evidence"
    )
    assert '"candidate_sha": os.environ["CANDIDATE_SHA"]' in record
    assert '"ios_source_sha": os.environ["IOS_SOURCE_SHA"]' in record
    assert '"management_edit_save": True' in record
    assert '"background_resume": True' in record
    assert (
        'verify_saved_assistant(Path(os.environ["RUNNER_TEMP"]), "Companion app iOS saved title")'
        in record
    )
    assert '"cold_relaunch": True' in record
    assert '"saved_assistant_verified": True' in record
    assert '"assistant_switch": True' in record
    assert '"sibling_unchanged": True' in record


def test_ios_e2e_patcher_extends_the_upstream_onboarding_test():
    patcher = (ROOT / "ci/patch_ios_companion_e2e.py").read_text(encoding="utf-8")
    assert "OnboardingE2ETests.swift" in patcher
    assert "openExtendedOpenAIAndEditAgent()" in patcher
    assert "verifyExtendedOpenAIAfterBackgroundResume()" in patcher
    assert "Companion app iOS saved title" in patcher
    assert "XCUIDevice.shared.press(.home)" in patcher
    assert '"keyboard Done button"' in patcher
    assert "app.keyboards.firstMatch.waitForNonExistence" in patcher
    assert patcher.index("keyboardDone.tap()") < patcher.index(
        'tapWebElement(labelContaining: "save changes"'
    )
    assert "-collect-test-diagnostics never" in patcher
    assert (
        'until: extendedOpenAI,\n                "frontend sidebar",\n                requireHittable: false'
        in patcher
    )
    assert "XCTAssertTrue(extendedOpenAI.isHittable" in patcher
    assert "sidebarScrolls < 6" in patcher
    assert 'NSPredicate(format: "label BEGINSWITH[c] %@", "Navigate")' in patcher
    assert "let general = webView.links" in patcher
    assert 'NSPredicate(format: "label ==[c] %@", "General")' in patcher
    assert "tapEOAIElement(extendedOpenAI, until: navigate" in patcher
    assert "tapEOAIElement(navigate, until: general" in patcher
    assert "tapEOAIElement(general, until: eoaiName" in patcher
    assert 'let picker = webElement(labelContaining: "editing assistant")' in patcher
    assert 'for name in ["Visiting assistant", title]' in patcher
    assert "let option = webView.buttons" in patcher
    assert 'NSPredicate(format: "label BEGINSWITH[c] %@", name)' in patcher
    assert '"Assistant name", name' in patcher
    assert (
        patcher.index("tapEOAIElement(picker, until: option")
        < patcher.index("tapEOAIElement(option, until: field")
        < patcher.index(
            'visitOtherAssistant(returningTo: "Companion acceptance assistant")'
        )
        < patcher.index("nameField.tap()")
    )
    assert 'NSPredicate(format: "label BEGINSWITH[c] %@", "Assistant name")' in patcher
    assert 'tapWebElement(labelContaining: "assistant"' not in patcher
    assert '"Agent name"' not in patcher
    assert patcher.index("review.tap()") < patcher.index(
        'tapWebElement(labelContaining: "save changes"'
    )
    assert "save.waitForNonExistence" in patcher
    assert '"Assistant name", "Companion app iOS saved title"' in patcher
    assert (
        patcher.index("app.activate()")
        < patcher.index("app.terminate()")
        < patcher.index("app.launch()")
    )
    assert (
        patcher.index("app.launch()")
        < patcher.rindex("openEOAIGeneral()")
        < patcher.index('verifyEOAITitle("after relaunch")')
        < patcher.index(
            'visitOtherAssistant(returningTo: "Companion app iOS saved title")'
        )
    )
    assert 'let request = app.buttons[.notificationPermissionRequestPrimary]' in patcher
    assert 'if request.exists {\n            grantNotificationPermission()' in patcher
    assert 'dismissLateNotificationPrompts(waitForAlert: Timeout.optional)' in patcher
    assert 'let heading = webView.descendants' not in patcher


def test_ios_companion_caches_expensive_build_state_across_retries():
    job = _workflow()["jobs"]["companion"]
    steps = job["steps"]

    restore_derived = next(
        step for step in steps if step.get("name") == "Restore iOS DerivedData cache"
    )
    assert restore_derived["uses"].startswith("actions/cache/restore@")
    assert "IOS_INCREMENTAL_CACHE_ID" in restore_derived["with"]["key"]
    assert "IOS_CACHE_COMPATIBILITY" in restore_derived["with"]["restore-keys"]
    assert "github.sha" not in restore_derived["with"]["key"]
    assert "Logs" not in restore_derived["with"]["path"]
    assert restore_derived["with"]["path"].endswith("/ModuleCache.noindex\n")
    native = next(step for step in steps if step.get("id") == "github-native")
    assert 'ios_companion_build.py prepare "$IOS_DIR"' in native["run"]

    save_derived = next(
        step for step in steps if step.get("name") == "Save iOS DerivedData cache"
    )
    assert save_derived["uses"].startswith("actions/cache/save@")
    assert "github.event.repository.default_branch" in save_derived["if"]
    assert "steps.ios-native-build.outcome == 'success'" in save_derived["if"]

    ruby = next(
        step for step in steps if step.get("uses", "").startswith("ruby/setup-ruby@")
    )
    assert ruby["with"]["bundler-cache"] is True
    assert ruby["with"]["working-directory"] == "${{ env.IOS_DIR }}"
    install = next(step for step in steps if step.get("id") == "ios-packages-resolve")
    assert "xcodebuild -resolvePackageDependencies" in install["run"]
    assert "-clonedSourcePackagesDirPath" in install["run"]


def test_ios_host_tools_are_prepared_for_cold_builds_before_the_journey():
    steps = _workflow()["jobs"]["companion"]["steps"]
    preparation = next(
        step for step in steps if step.get("id") == "ios-buildtools-prepare"
    )
    journey = next(
        step
        for step in steps
        if step.get("name") == "Run genuine iOS Companion journey"
    )
    assert "prepare_ios_build_tools.sh" in preparation["run"]
    assert preparation["timeout-minutes"] == 20
    assert preparation["if"] == "steps.ios-native.outputs.hit != 'true'"
    assert steps.index(preparation) < steps.index(journey)
    assert "continue-on-error" not in journey
    restored = next(step for step in steps if step.get("id") == "ios-buildtools-cache")
    saved = next(
        step for step in steps if step.get("name") == "Save iOS host build-tool cache"
    )
    assert restored["with"]["path"] == saved["with"]["path"]
    assert restored["with"]["key"] == saved["with"]["key"]
    assert "IOS_TOOLS_CACHE_ID" in restored["with"]["key"]
    assert "BuildTools/.build" in restored["with"]["path"]
    assert "${{ env.IOS_DIR }}/.build" in restored["with"]["path"]
    assert "steps.ios-buildtools-prepare.outcome == 'success'" in saved["if"]
    record = next(
        step
        for step in steps
        if step.get("name") == "Record source-bound iOS Companion evidence"
    )
    assert record["if"] == "success() && env.IOS_WARM_ONLY != 'true'"


def test_compiled_artifact_reuse_does_not_reuse_acceptance_evidence():
    workflow = _workflow()
    assert workflow["permissions"]["actions"] == "write"
    steps = workflow["jobs"]["companion"]["steps"]
    build = next(step for step in steps if step.get("id") == "ios-native-build")
    assert build["if"] == "steps.ios-native.outputs.hit != 'true'"
    assert build["run"] == "bundle exec fastlane eoai_build"
    publish = next(
        step
        for step in steps
        if step.get("name") == "Publish reusable compiled iOS test artifact"
    )
    assert publish["with"]["path"].endswith("/native-products.tar")
    assert publish["with"]["retention-days"] == 30
    package = next(step for step in steps if step.get("name") == "Package compiled iOS test products")
    assert package["if"] == (
        "!inputs.avrea && (steps.ios-native.outputs.hit != 'true' "
        "|| env.IOS_WARM_ONLY == 'true' || github.event_name == 'schedule')"
    )
    assert publish["if"] == "steps.ios-native-package.outcome == 'success'"
    restore_avrea = next(step for step in steps if step.get("id") == "avrea-native")
    save_avrea = next(step for step in steps if step.get("name") == "Save exact Avrea native bundle")
    assert restore_avrea["if"] == "inputs.avrea"
    assert restore_avrea["with"] == save_avrea["with"]
    assert "restore-keys" not in restore_avrea["with"]
    assert "IOS_BUILD_CACHE_ID" in restore_avrea["with"]["key"]
    verify = next(step for step in steps if step.get("id") == "ios-native")
    assert 'ios_companion_build.py verify-cache "$IOS_DIR"' in verify["run"]
    assert steps.index(restore_avrea) < steps.index(verify) < steps.index(build)
    assert steps.index(package) < steps.index(publish)
    prune = next(step for step in steps if step.get("name") == "Retain two reusable native build variants")
    assert prune["if"] == "always() && github.ref_name == github.event.repository.default_branch && steps.ios-native-publish.outcome == 'success'"
    journey = next(
        step
        for step in steps
        if step.get("name") == "Run genuine iOS Companion journey"
    )
    assert steps.index(publish) < steps.index(journey)
    assert journey["if"] == "env.IOS_WARM_ONLY != 'true'"
    record = next(
        step
        for step in steps
        if step.get("name") == "Record source-bound iOS Companion evidence"
    )
    assert record["if"] == "success() && env.IOS_WARM_ONLY != 'true'"
    assert '"native_build_identity"' in record["run"]


def test_ios_fixture_uses_a_dashboard_with_an_unobstructed_header(tmp_path):
    job = _workflow()["jobs"]["companion"]
    startup = next(
        step
        for step in job["steps"]
        if step.get("name") == "Start disposable Home Assistant"
    )
    assert "--classic-dashboard" in startup["run"]
    write_configuration(tmp_path, classic_dashboard=True)
    config = yaml.safe_load((tmp_path / "configuration.yaml").read_text())
    store = json.loads((tmp_path / ".storage" / "frontend.system_data").read_text())
    default_panel = store["data"]["core"]["default_panel"]
    dashboard_entry = config["lovelace"]["dashboards"][default_panel]
    assert dashboard_entry["mode"] == "yaml"
    dashboard = yaml.safe_load((tmp_path / dashboard_entry["filename"]).read_text())
    assert dashboard["views"][0]["cards"][0]["type"] == "markdown"


def test_default_companion_fixture_keeps_its_existing_dashboard(tmp_path):
    write_configuration(tmp_path)
    assert "lovelace" not in yaml.safe_load(
        (tmp_path / "configuration.yaml").read_text()
    )
    assert not (tmp_path / "ui-lovelace.yaml").exists()
    assert not (tmp_path / ".storage" / "frontend.system_data").exists()


def test_diagnostics_patch_targets_e2e_instead_of_the_first_unit_lane(tmp_path):
    target = tmp_path / "Tests/UI/OnboardingE2ETests.swift"
    target.parent.mkdir(parents=True)
    target.write_text(CALLS + MARKER, encoding="utf-8")
    lane = tmp_path / "fastlane/lanes/testing.rb"
    lane.parent.mkdir(parents=True)
    options = "    result_bundle: true,\n    skip_package_dependencies_resolution: true,\n    xcargs: 'COMPILER_INDEX_STORE_ENABLE=NO',\n"
    unit_lane = "lane :test do\n" + options + "end\n"
    lane.write_text(
        unit_lane
        + 'lane :e2e do |options|\n  udid = newest_simulator(model, \'iOS\')\n  sh("xcrun simctl shutdown #{udid} || true")\n  sh("xcrun simctl erase #{udid}")\n'
        + options
        + "end\n",
        encoding="utf-8",
    )
    subprocess.run(
        [sys.executable, str(ROOT / "ci/patch_ios_companion_e2e.py"), str(tmp_path)],
        check=True,
    )
    patched = lane.read_text(encoding="utf-8")
    earlier, _, e2e = patched.partition("lane :e2e do |options|")
    assert earlier == unit_lane
    assert "-collect-test-diagnostics never" in e2e
    assert "collect_test_diagnostics:" not in patched
    assert 'sh("xcrun simctl boot #{udid}")' not in e2e
    assert 'sh("xcrun simctl erase #{udid}")' not in e2e
    assert "ENV.fetch('IOS_SIMULATOR_UDID')" in e2e
    assert "test_without_building: true" in e2e
    assert "build_for_testing: true" in e2e
    assert "lane :eoai_build do" in e2e
    assert "derived_data_path:" in e2e
    assert "cloned_source_packages_path:" in e2e


def test_services_start_before_compilation_but_readiness_gates_testing():
    steps = _workflow()["jobs"]["companion"]["steps"]
    names = [step.get("name") for step in steps]
    build = names.index("Build pinned iOS app and test runner once")
    ready = names.index("Wait for fresh simulator and Home Assistant")
    assert names.index("Start fresh iOS simulator in background") < build
    assert names.index("Start disposable Home Assistant") < build
    assert build < ready < names.index("Run genuine iOS Companion journey")
    ha = steps[names.index("Start disposable Home Assistant")]["run"]
    assert "sleep" not in ha
    assert "--classic-dashboard" in ha


def test_housekeeping_cannot_block_the_journey_or_hide_its_failure():
    steps = _workflow()["jobs"]["companion"]["steps"]
    by_name = {step.get("name"): step for step in steps}
    journey = by_name["Run genuine iOS Companion journey"]
    evidence = by_name["Upload iOS Companion evidence"]
    assert "continue-on-error" not in journey
    assert evidence["if"] == "always() && steps.ios-evidence.outcome == 'success'"
    assert evidence["with"]["if-no-files-found"] == "error"
    record = by_name["Record source-bound iOS Companion evidence"]
    assert record["id"] == "ios-evidence"
    assert record["if"].startswith("success()")
    for name in (
        "Retain two reusable native build variants",
        "Report completed step timings",
    ):
        maintenance = by_name[name]
        assert maintenance["continue-on-error"] is True
        assert steps.index(maintenance) > steps.index(evidence) > steps.index(journey)


def test_optional_cache_failures_do_not_gate_acceptance():
    steps = _workflow()["jobs"]["companion"]["steps"]
    for step in steps:
        if step.get("uses", "").startswith("actions/cache/"):
            assert step["continue-on-error"] is True
        if (
            step.get("id") == "ios-native"
            or step.get("name") == "Run genuine iOS Companion journey"
        ):
            assert "continue-on-error" not in step
    source = (ROOT / ".github/workflows/ios-companion-app.yml").read_text()
    assert "hashFiles(" not in source


def test_screen_export_survives_a_failure_before_checkout_setup(tmp_path):
    step = next(
        step
        for step in _workflow()["jobs"]["companion"]["steps"]
        if step.get("name") == "Export iOS screen recordings"
    )
    assert "env.IOS_DIR != ''" in step["if"]
    script = tmp_path / "export.sh"
    script.write_text(step["run"], encoding="utf-8", newline="\n")
    env = {key: value for key, value in os.environ.items() if key != "IOS_DIR"}
    bash = "C:/Program Files/Git/bin/bash.exe" if os.name == "nt" else "bash"
    result = subprocess.run(
        [bash, script.as_posix()], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
