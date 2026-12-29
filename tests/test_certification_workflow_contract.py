"""Keep candidate checkout and release matrix policy aligned with actual workflows."""

import ast
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from packaging.requirements import Requirement
import pytest
import yaml

from ci.release_certification import (
    ADVISORY_SDK_LANE,
    SUPPORTED_SDK_LANES,
    UPGRADE_EPOCHS,
)

ROOT = Path(__file__).resolve().parents[1]


def test_all_genuine_dev_lanes_use_exact_native_fixtures():
    for filename, job_name, step_name in (
        (
            "real-ha.yml",
            "public-journeys",
            "Run reviewed HA feature compatibility contract",
        ),
        (
            "ha-browser-compatibility.yml",
            "native-browser",
            "Run one genuine native shell compatibility journey",
        ),
    ):
        step = next(
            step
            for step in workflow(filename)["jobs"][job_name]["steps"]
            if step.get("name") == step_name
        )
        assert step["env"]["HA_POINT"] == "${{ matrix.ha-version }}"
        assert (
            step["env"]["EXPECTED_HA_CORE_SHA"]
            == "${{ needs.prepare.outputs.ha-core-sha }}"
        )
        assert (
            'python ci/run_ha_dev_pytest.py --core-sha "$EXPECTED_HA_CORE_SHA"'
            in step["run"]
        )
    steps = workflow("real-ha.yml")["jobs"]["upcoming"]["steps"]
    fallback = next(
        step
        for step in steps
        if step.get("name")
        == "Run genuine Home Assistant acceptance tests against live fallback"
    )
    assert (
        fallback["env"]["EXPECTED_HA_CORE_SHA"]
        == "${{ needs.prepare.outputs.ha-core-sha }}"
    )
    upcoming = (ROOT / "ci/run_real_ha_upcoming_tests.sh").read_text()
    assert (
        'python ci/run_ha_dev_pytest.py --core-sha "${EXPECTED_HA_CORE_SHA:?}"'
        in upcoming
    )
    assert "bash ci/run_prebuilt_ha_dev.sh upcoming" in "\n".join(
        step.get("run", "") for step in steps
    )
    assert (
        "exec bash ci/run_real_ha_upcoming_tests.sh"
        in (ROOT / "ci/run_prebuilt_ha_dev.sh").read_text()
    )
    assert "components/esphome/manifest.json" in upcoming
    assert (
        'python ci/install_ha_dependencies.py --manifest "$ESPHOME_MANIFEST"'
        in upcoming
    )
    assert "tests_real_ha/test_exact_action_timing_esphome.py" in upcoming


def workflow(filename):
    return yaml.safe_load(
        (ROOT / ".github/workflows" / filename).read_text(encoding="utf-8")
    )


def test_release_acceptance_uses_exact_fixtures_and_core_dependencies():
    release = workflow("release.yml")["jobs"]["release"]["steps"]
    before_install, before_upgrade, verify, upgrade, restart = (
        next(index for index, step in enumerate(release) if step.get("name") == name)
        for name in (
            "Install stable Home Assistant test harness",
            "Install requirements for previous and candidate payloads",
            "Verify resolved Home Assistant environment",
            "Verify latest published release upgrades to staged candidate",
            "Verify clean packaged install and cold restart",
        )
    )
    assert before_install < before_upgrade < verify < upgrade < restart
    install = release[before_install]["run"]
    assert 'python ci/resolve_ha_test_plugin.py "$VERSION"' in install
    assert 'python ci/install_ha_test_plugin.py "$VERSION" "$PLUGIN_VERSION"' in install
    assert "python -m pip install --constraint" in install
    assert "ci/install_ha_dependencies.py" in release[before_upgrade]["run"]
    assert "steps.previous_release.outputs.historical_ha == ''" in release[before_upgrade]["if"]
    assert (
        ' --manifest "$FROM_COMPONENT/manifest.json"' in release[before_upgrade]["run"]
    )
    assert ' --manifest "$TO_COMPONENT/manifest.json"' in release[before_upgrade]["run"]
    assert "python -m ci.verify_release_ha_environment" in release[verify]["run"]
    assert "python -m pip check" in release[verify]["run"]
    historical = next(step for step in release if step.get("name") == "Prepare the compatible runtime for the published source")
    assert historical["env"]["HISTORICAL_HA_VERSION"] == "${{ steps.previous_release.outputs.historical_ha }}"
    assert "UPGRADE_RELEASED_PYTHON=" in historical["run"]
    acceptance = workflow("upgrade-acceptance.yml")["jobs"]["upgrade"]["steps"]
    dependencies = next(step for step in acceptance if step.get("name") == "Install requirements in the candidate environment")
    assert 'if [[ -z "$HISTORICAL_HA_VERSION" ]]; then' in dependencies["run"]


@pytest.mark.skipif(
    os.name != "posix" or not shutil.which("bash"), reason="GitHub Bash runner"
)
@pytest.mark.parametrize(
    ("tag", "release", "diagnostic"),
    [
        ("different", "absent", "Tag 7.0.0 already exists"),
        ("absent", "absent", ""),
        ("unreachable", "absent", "Could not verify"),
        ("certified", "absent", ""),
        ("certified", "exists", "Release 7.0.0 already exists"),
        ("certified", "unreachable", "GitHub API unavailable"),
    ],
    ids=[
        "off-sha-tag",
        "confirmed-absent",
        "git-transport-failure",
        "retry-certified-tag",
        "release-exists",
        "api-transport-failure",
    ],
)
def test_candidate_tag_precheck_fails_closed(tmp_path, tag, release, diagnostic):
    steps = workflow("release.yml")["jobs"]["release"]["steps"]
    guard = next(step["run"] for step in steps if step.get("id") == "release_guard")
    output = tmp_path / "output"
    history = tmp_path / "history"
    fixture = """\
gh() {
    [[ "$*" == 'api --paginate repos/owner/repo/releases?per_page=100 --jq .[] | .tag_name' ]] || return 99
    case "$RELEASE" in
      exists) printf '6.8.3\\n7.0.0\\n' ;;
      absent) printf '6.8.3\\n' ;;
      unreachable) echo 'GitHub API unavailable' >&2; return 1 ;;
    esac
}
git() {
    [[ "$*" == "ls-remote --exit-code --tags origin refs/tags/7.0.0" ]] || return 99
    case "$TAG" in
      certified) printf '%s\\trefs/tags/7.0.0\\n' "$RELEASE_SHA" ;;
      different) printf '%s\\trefs/tags/7.0.0\\n' bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb ;;
      absent) return 2 ;;
      unreachable) echo 'fatal: repository transport unavailable' >&2; return 128 ;;
    esac
}
python() {
    [[ "$*" == "-m ci.release_history --repository owner/repo" ]] || return 99
    touch "$HISTORY_LOOKUP"
}
"""
    result = subprocess.run(
        ["bash", "-ec", fixture + guard],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "VERSION": "7.0.0",
            "RELEASE_REPOSITORY": "owner/repo",
            "RELEASE_SHA": "a" * 40,
            "TAG": tag,
            "RELEASE": release,
            "GITHUB_OUTPUT": str(output),
            "HISTORY_LOOKUP": str(history),
        },
        check=False,
    )
    if not diagnostic:
        assert result.returncode == 0
        assert output.read_text() == "latest_release=\n"
        assert history.exists()
    else:
        assert result.returncode != 0
        assert diagnostic in result.stdout + result.stderr
        assert not output.exists()
        assert not history.exists()


def test_release_browser_selection_matches_clean_install():
    release = workflow("release.yml")["jobs"]["release"]
    steps = {step.get("name"): step for step in release["steps"]}
    install = steps["Install Firefox and WebKit"]
    smoke = steps["Verify Firefox and WebKit critical browser paths"]
    installed = install["run"].split()[-2:]
    command = smoke["run"]
    assert install["env"] == smoke["env"] == {
        "PLAYWRIGHT_BROWSERS_PATH": "${{ runner.temp }}/release-browsers"
    }
    assert [flag.removeprefix("--project=") for flag in command.split() if flag.startswith("--project=")] == installed
    assert "--config=playwright.cross-browser-smoke.config.mjs" in command


@pytest.mark.parametrize(
    ("filename", "job_id", "test_command"),
    [
        ("cross-browser-smoke.yml", "smoke", "playwright.cross-browser-smoke.config.mjs"),
        ("frontend.yml", "browser-smoke", "playwright.config.mjs"),
        (
            "ha-browser-compatibility.yml",
            "native-browser",
            "tests_real_ha/test_browser_compatibility_acceptance.py",
        ),
        (
            "ha-browser-compatibility.yml",
            "cross-engine-handoff",
            "tests_real_ha/test_browser_cross_engine_handoff_acceptance.py",
        ),
    ],
)
def test_certification_browser_jobs_use_prebuilt_matching_engines(
    filename, job_id, test_command
):
    definition = workflow(filename)
    job = definition["jobs"][job_id]
    commands = "\n".join(step.get("run", "") for step in job["steps"])
    runner = re.search(r"@playwright/test@(\d+\.\d+\.\d+)", commands)
    assert runner
    version = runner[1]
    assert job["runs-on"] == "ubuntu-24.04"
    if filename == "ha-browser-compatibility.yml":
        image = definition["env"]["EOAI_PLAYWRIGHT_IMAGE"]
        assert "bash ci/start_playwright_browser.sh" in commands
        assert "container" not in job
    else:
        image = job["container"]["image"]
    if filename == "cross-browser-smoke.yml":
        smoke = next(step for step in job["steps"] if test_command in step.get("run", ""))
        assert smoke["env"]["HOME"] == "/root"
    assert re.fullmatch(
        rf"mcr\.microsoft\.com/playwright:v{re.escape(version)}-noble@sha256:[a-f0-9]{{64}}",
        image,
    )
    assert "playwright install" not in commands
    assert test_command in commands


def test_release_certifies_source_then_tests_and_publishes_versioned_candidate():
    release = workflow("release.yml")["jobs"]["release"]["steps"]
    certification = next(
        step for step in release
        if step.get("name") == "Verify exact-source Full Validation and live OpenAI certification"
    )
    publish = next(step for step in release if step.get("name") == "Create GitHub release")
    freshness = next(step for step in release if step.get("name") == "Refuse to publish from stale develop")
    guard = next(step for step in release if step.get("id") == "release_guard")
    source = next(step for step in release if step.get("id") == "source")
    candidate = next(step for step in release if step.get("id") == "candidate")
    payload = next(step for step in release if step.get("id") == "payload")
    browser = next(step for step in release if step.get("name") == "Verify Firefox and WebKit critical browser paths")
    restart = next(step for step in release if step.get("name") == "Verify clean packaged install and cold restart")
    ordered = [source, certification, candidate, guard, browser, payload, restart, freshness, publish]
    assert [release.index(step) for step in ordered] == sorted(
        release.index(step) for step in ordered
    )
    assert 'git fetch origin refs/heads/develop' in source["run"]
    assert 'git fetch origin refs/heads/develop' in freshness["run"]
    for step in (certification, candidate, freshness):
        assert step["env"]["SOURCE_SHA"] == "${{ steps.source.outputs.sha }}"
    for step in (guard, payload, publish):
        assert step["env"]["RELEASE_SHA"] == "${{ steps.candidate.outputs.sha }}"
    assert 'git archive "$RELEASE_SHA"' in payload["run"]
    command = publish["run"]
    assert 'git push origin "$RELEASE_SHA:$TAG_REF"' in command
    assert command.index("git ls-remote") < command.index("gh release create")
    assert '!= "$RELEASE_SHA"' in command
    assert "--verify-tag" in command


@pytest.mark.skipif(
    os.name != "posix" or not shutil.which("bash"), reason="GitHub Bash runner"
)
@pytest.mark.parametrize("version", ["7.0.0", "7.0.1"])
def test_versioned_candidate_changes_only_version_values_and_can_be_recreated(tmp_path, version):
    steps = workflow("release.yml")["jobs"]["release"]["steps"]
    candidate = next(step for step in steps if step.get("id") == "candidate")
    command = candidate["run"]

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    helper = Path("scripts/set_release_version.py")
    (tmp_path / helper.parent).mkdir()
    shutil.copyfile(ROOT / helper, tmp_path / helper)
    component = Path("custom_components/extended_openai_conversation_responses")
    (tmp_path / component).mkdir(parents=True)
    manifest = component / "manifest.json"
    frontend = component / "frontend_version.py"
    (tmp_path / manifest).write_text(
        '{\n  "version": "7.0.0"\n}\n', encoding="utf-8"
    )
    (tmp_path / frontend).write_text('FRONTEND_VERSION = "7.0.0"\n', encoding="utf-8")

    git("init")
    git("add", ".")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
        "-c", "commit.gpgsign=false", "commit", "-m", "Certified develop source")
    source_sha = git("rev-parse", "HEAD")
    output = tmp_path / "output"
    env = {
        **os.environ,
        **{key: value for key, value in candidate["env"].items() if key.startswith("GIT_")},
        "SOURCE_SHA": source_sha,
        "VERSION": version,
        "GITHUB_OUTPUT": str(output),
    }

    def prepare():
        result = subprocess.run(
            ["bash", "-ec", command], cwd=tmp_path, env=env,
            capture_output=True, text=True, check=False,
        )
        assert result.returncode == 0, result.stderr
        sha = git("rev-parse", "HEAD")
        assert output.read_text().splitlines()[-1] == f"sha={sha}"
        return sha

    release_sha = prepare()
    if version == "7.0.0":
        assert release_sha == source_sha
    else:
        assert git("rev-list", "--parents", "-n", "1", release_sha) == f"{release_sha} {source_sha}"
        assert set(git("diff", "--name-only", source_sha, release_sha).splitlines()) == {
            manifest.as_posix(), frontend.as_posix()
        }
        assert json.loads(git("show", f"{release_sha}:{manifest.as_posix()}"))["version"] == version
        assert f'FRONTEND_VERSION = "{version}"' in git("show", f"{release_sha}:{frontend.as_posix()}")
    git("checkout", "--detach", source_sha)
    assert prepare() == release_sha


@pytest.mark.skipif(
    os.name != "posix" or not shutil.which("bash"), reason="GitHub Bash runner"
)
@pytest.mark.parametrize("existing", ["absent", "certified", "different"])
@pytest.mark.parametrize("unreleased", [True, False])
def test_publish_shell_fails_closed_on_concurrent_tag(tmp_path, existing, unreleased):
    steps = workflow("release.yml")["jobs"]["release"]["steps"]
    command = next(step["run"] for step in steps if step.get("name") == "Create GitHub release")
    source = "a" * 40
    tag = "refs/tags/7.0.0"
    fixture = """\
git() {
    case "$1" in
      push)
        [[ "$*" == "push origin $RELEASE_SHA:refs/tags/$VERSION" ]] || return 99
        if [[ "$EXISTING" == absent ]]; then printf '%s' "$RELEASE_SHA" > "$TAG_FILE"; fi ;;
      ls-remote)
        printf '%s\trefs/tags/%s\n' "$(cat "$TAG_FILE")" "$VERSION" ;;
      *) return 99 ;;
    esac
}
gh() {
    expected="release create $VERSION --verify-tag --title $VERSION --generate-notes"
    if [[ "$UNRELEASED" == True ]]; then
        [[ "$*" == "$expected --notes "* ]]
        [[ "$*" == *"change_config"* && "$*" == *"/blob/$VERSION/docs/services.md#update-provider-settings"* ]]
    else
        [[ "$*" == "$expected" ]]
    fi
    touch "$PUBLISHED"
}
"""
    tag_file = tmp_path / "tag"
    published = tmp_path / "published"
    docs = tmp_path / "docs"
    docs.mkdir()
    notice = (ROOT / "docs/release-notes.md").read_text(encoding="utf-8")
    heading = "### Breaking change for provider-switching automations"
    warning = notice.split(heading, 1)[1].split("\n#", 1)[0]
    section = "Unreleased" if unreleased else "Previous release"
    (docs / "release-notes.md").write_text(f"## {section}\n{heading}{warning}", encoding="utf-8")
    if existing != "absent":
        tag_file.write_text(source if existing == "certified" else "b" * 40)
    result = subprocess.run(
        ["bash", "-ec", fixture + command],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "UNRELEASED": str(unreleased),
            "EXISTING": existing,
            "RELEASE_SHA": source,
            "GITHUB_REPOSITORY": "example/eoai",
            "TAG_FILE": str(tag_file),
            "PUBLISHED": str(published),
            "VERSION": tag.rsplit("/", 1)[-1],
        },
        check=False,
    )
    assert (result.returncode == 0) == (existing != "different"), result.stderr
    assert published.exists() == (existing != "different")
    assert tag_file.read_text() == (source if existing != "different" else "b" * 40)


def test_release_requires_fresh_upgrade_from_verified_published_release():
    release = workflow("release.yml")["jobs"]["release"]["steps"]
    by_id = {step.get("id"): step for step in release}
    guard = by_id["release_guard"]
    previous = by_id["previous_release"]
    upgrade = next(
        step
        for step in release
        if step.get("name")
        == "Verify latest published release upgrades to staged candidate"
    )
    assert release.index(guard) < release.index(previous) < release.index(upgrade)
    assert "set -euo pipefail" in guard["run"]
    assert (
        'LATEST_RELEASE="$(python -m ci.release_history --repository "$RELEASE_REPOSITORY")"'
        in guard["run"]
    )
    assert 'echo "latest_release=$LATEST_RELEASE" >> "$GITHUB_OUTPUT"' in guard["run"]
    assert (
        previous["env"]["LATEST_RELEASE"]
        == "${{ steps.release_guard.outputs.latest_release }}"
    )
    assert 'git archive "$LATEST_RELEASE"' in previous["run"]
    assert upgrade["if"] == "steps.previous_release.outputs.has_previous == 'true'"
    assert (
        upgrade["env"]["UPGRADE_FROM_VERSION"]
        == "${{ steps.previous_release.outputs.version }}"
    )
    assert "tests_real_ha/test_release_upgrade_acceptance.py" in upgrade["run"]


def test_every_enhanced_job_checks_out_the_one_prepare_candidate():
    jobs = workflow("enhanced-stress.yml")["jobs"]
    assert (
        jobs["prepare"]["outputs"]["candidate_sha"]
        == "${{ steps.candidate.outputs.sha }}"
    )
    checkouts = []
    for name, job in jobs.items():
        for step in job["steps"]:
            if step.get("uses", "").startswith("actions/checkout@"):
                checkouts.append(name)
                assert step["with"]["ref"] == (
                    "${{ github.sha }}"
                    if name == "prepare"
                    else "${{ needs.prepare.outputs.candidate_sha }}"
                )
    assert set(checkouts) == set(jobs)
    step = next(
        step
        for step in jobs["certify"]["steps"]
        if step.get("name") == "Consolidate actual job results"
    )
    assert (
        step["env"]["ENHANCED_CANDIDATE_SHA"]
        == "${{ needs.prepare.outputs.candidate_sha }}"
    )
    assert jobs["prepare"]["outputs"]["ha_version"] == "${{ steps.ha.outputs.version }}"
    assert (
        step["env"]["ENHANCED_EXPECTED_STABLE_HA_VERSION"]
        == "${{ needs.prepare.outputs.ha_version }}"
    )


def test_enhanced_dispatch_can_run_the_scheduled_intensity_matrix():
    data = workflow("enhanced-stress.yml")
    triggers = data.get("on", data.get(True))
    intensity = triggers["workflow_dispatch"]["inputs"]["intensity"]
    assert intensity["options"] == ["normal", "heavy", "all"]

    jobs = data["jobs"]
    controls = next(
        step
        for step in jobs["prepare"]["steps"]
        if step.get("name") == "Resolve reproducible run controls"
    )
    assert "python ci/actions_schedule.py" in controls["run"]
    assert '--intensity "$INTENSITY"' in controls["run"]
    assert '--schedule "$RUN_SCHEDULE"' in controls["run"]
    from ci.actions_schedule import ENHANCED_WEEKLY, enhanced_plan, python_matrix

    assert jobs["python-campaigns"]["strategy"]["matrix"]["include"] == (
        "${{ fromJSON(needs.prepare.outputs.python_matrix) }}"
    )
    weekly = python_matrix(enhanced_plan("schedule", ENHANCED_WEEKLY), scheduled=True)
    lifetime = [row for row in weekly if row["campaign"] == "long-lifetime"]
    assert {(row["intensity"], row["partition"]) for row in lifetime} == {
        ("normal", "reload"),
        ("normal", "uninterrupted"),
    }


def test_all_except_long_lifetime_includes_every_supplementary_lane():
    data = workflow("enhanced-stress.yml")
    triggers = data.get("on", data.get(True))
    campaign = triggers["workflow_dispatch"]["inputs"]["campaign"]
    assert campaign["default"] == "all"
    assert "all-except-long-lifetime" in campaign["options"]
    jobs = data["jobs"]
    conditions = [
        jobs[name]["if"]
        for name in (
            "persistence_runtime",
            "external-recorder",
            "browser",
            "browser-engines",
            "ha-lifecycle-matrix",
            "ha-lifecycle-dev",
        )
    ]
    release = next(
        step for step in jobs["prepare"]["steps"] if step.get("id") == "release"
    )
    conditions.append(release["if"])
    assert all(
        "inputs.campaign == 'all-except-long-lifetime'" in value for value in conditions
    )


def test_full_validation_form_passes_mode_to_dispatcher():
    data = workflow("full-validation.yml")
    triggers = data.get("on", data.get(True))
    mode = triggers["workflow_dispatch"]["inputs"]["mode"]
    assert mode["type"] == "choice"
    assert mode["default"] == "quick"
    assert mode["options"] == ["full", "quick"]
    step = next(
        step
        for step in data["jobs"]["dispatch"]["steps"]
        if step.get("run") == "python3 ci/full_validation.py"
    )
    assert step["env"]["FULL_VALIDATION_MODE"] == "${{ inputs.mode }}"
    assert triggers["workflow_dispatch"]["inputs"]["ha_dev_sha"]["type"] == "string"
    assert step["env"]["FULL_VALIDATION_HA_DEV_SHA"] == "${{ inputs.ha_dev_sha }}"


def test_existing_historical_matrix_supports_complete_dispatch_and_exact_checkout():
    upgrade = workflow("upgrade-acceptance.yml")["jobs"]["upgrade"]
    matrix = upgrade["strategy"]["matrix"]["from_version"]
    epochs = json.loads(re.search(r"'(\[\"latest\"[^']+\])'", matrix).group(1))
    assert epochs == list(UPGRADE_EPOCHS)
    assert "inputs.from_version == 'all'" in matrix
    checkout = next(
        step
        for step in upgrade["steps"]
        if step.get("uses", "").startswith("actions/checkout@")
    )
    assert checkout["with"]["ref"] == "${{ github.sha }}"
    assert any(
        step.get("with", {}).get("name")
        == "upgrade-evidence-${{ matrix.from_version }}"
        and step.get("if") == "always()"
        for step in upgrade["steps"]
    )


def test_supported_sdk_policy_matches_matrix_and_manifest_range():
    jobs = workflow("openai-sdk-compatibility.yml")["jobs"]
    sdk, dev_sdk = jobs["sdk-contract"], jobs["ha-dev-sdk-contract"]
    def configured_lanes(job):
        matrix = job["strategy"]["matrix"]["include"]
        rows = max((json.loads(value) for value in re.findall(r"'(\[.*?\])'", matrix)), key=len)
        return [row["sdk"] for row in rows]

    stable_lanes = configured_lanes(sdk)
    dev_lanes = configured_lanes(dev_sdk)
    assert stable_lanes + dev_lanes == [*SUPPORTED_SDK_LANES, ADVISORY_SDK_LANE]
    assert "continue-on-error" not in sdk
    assert (
        dev_sdk["continue-on-error"]
        == "${{ matrix.sdk == 'ha-dev-sdk-early-warning' }}"
    )
    checkout = next(
        step
        for step in sdk["steps"]
        if step.get("uses", "").startswith("actions/checkout@")
    )
    assert checkout["with"]["ref"] == "${{ github.sha }}"
    manifest = json.loads(
        (
            ROOT
            / "custom_components/extended_openai_conversation_responses/manifest.json"
        ).read_text(encoding="utf-8")
    )
    supported = next(
        value for value in manifest["requirements"] if value.startswith("openai")
    )
    requirement = Requirement(supported)
    assert requirement == Requirement(f"openai>={SUPPORTED_SDK_LANES[0]},<4")
    assert all(pin in requirement.specifier for pin in SUPPORTED_SDK_LANES)


def test_mutation_baselines_use_matching_released_core_and_fixtures():
    """Prevent a broad plugin requirement from replacing the chosen stable Core."""
    from scripts.run_mutation_campaign import MUTMUT_VERSION

    steps = workflow("mutation.yml")["jobs"]["mutation"]["steps"]
    [install] = [
        step for step in steps if "ci/install_ha_test_plugin.py" in step.get("run", "")
    ]
    assert "if" not in install
    script = install["run"]
    sequence = [
        "https://pypi.org/pypi/homeassistant/json",
        'python ci/resolve_ha_test_plugin.py "$VERSION"',
        "requirements_test.txt",
        f'"mutmut=={MUTMUT_VERSION}"',
        'python ci/install_ha_test_plugin.py "$VERSION" "$PLUGIN_VERSION"',
        "python ci/install_ha_dependencies.py --manifest",
        "python -m pip check",
    ]
    positions = [script.index(token) for token in sequence]
    assert positions == sorted(positions)
    remaining = steps[steps.index(install) + 1 :]
    for step in remaining:
        assert "pip install" not in step.get("run", "")
    for runner in ("run_contract_sensitivity.py", "run_mutation_campaign.py"):
        assert any(runner in step.get("run", "") for step in remaining)


def test_mutation_dispatch_can_certify_the_complete_campaign_matrix():
    data = workflow("mutation.yml")
    triggers = data.get("on", data.get(True))
    options = triggers["workflow_dispatch"]["inputs"]["campaign"]["options"]
    assert options[0] == "all"
    matrix = data["jobs"]["mutation"]["strategy"]["matrix"]["campaign"]
    assert "inputs.campaign == 'all'" in matrix
    for campaign in (
        "function-tools",
        "guest-security",
        "ha-permissions",
        "request-rules",
        "function-groups",
        "contract-sensitivity",
    ):
        assert campaign in matrix


def test_official_container_workflow_binds_image_evidence_to_exact_candidate():
    data = workflow("official-ha-container.yml")
    job = data["jobs"]["official-container"]
    checkout = next(
        step
        for step in job["steps"]
        if step.get("uses", "").startswith("actions/checkout@")
    )
    assert checkout["with"]["ref"] == ("${{ github.sha }}")
    runner = next(
        step
        for step in job["steps"]
        if step.get("name") == "Exercise staged EOAI inside official runtime"
    )
    assert '--candidate-sha "$CANDIDATE_SHA"' in runner["run"]
    assert runner["env"]["CANDIDATE_SHA"] == checkout["with"]["ref"]
    assert "ghcr.io/home-assistant/home-assistant:" in next(
        step["run"]
        for step in job["steps"]
        if step.get("name") == "Resolve stable Home Assistant image"
    )
    upload = next(
        step
        for step in job["steps"]
        if step.get("uses", "").startswith("actions/upload-artifact@")
    )
    assert upload["with"]["name"] == "official-ha-container-${{ matrix.arch }}-evidence"
    assert upload["with"]["if-no-files-found"] == "error"


def test_standalone_certification_imports_support_the_lightweight_runner_python():
    # The final gate uses ubuntu-latest's Python, independently of HA's Python.
    # Parse its complete dependency chain using that runner's older grammar.
    for filename in (
        "enhanced_certification.py",
        "candidate_evidence.py",
        "compatibility_evidence.py",
        "enhanced_evidence.py",
        "execution_contract.py",
        "release_certification.py",
    ):
        path = ROOT / "ci" / filename
        ast.parse(
            path.read_text(encoding="utf-8"),
            filename=str(path),
            feature_version=(3, 12),
        )


def test_enhanced_prebuilt_lanes_keep_exact_browser_ha_and_certification_coverage():
    jobs = workflow("enhanced-stress.yml")["jobs"]
    assert jobs["ha-lifecycle-matrix"]["strategy"]["matrix"]["ha-version"] == [
        "oldest",
        "stable",
    ]
    assert jobs["ha-lifecycle-matrix"]["container"]["image"].endswith(":ha-stable")
    lifecycle_step = next(
        step
        for step in jobs["ha-lifecycle-matrix"]["steps"]
        if step.get("name") == "Install test and selected HA environment"
    )
    assert lifecycle_step["shell"] == "bash"
    lifecycle_install = lifecycle_step["run"]
    assert 'ci/resolve_ha_test_plugin.py "$MINIMUM"' in lifecycle_install
    assert (
        'ci/install_ha_test_plugin.py "$MINIMUM" "$PLUGIN_VERSION"' in lifecycle_install
    )
    assert (
        "apt-get install -y --no-install-recommends build-essential"
        in lifecycle_install
    )
    assert 'test "$(python -c' in lifecycle_install
    assert '= "$MINIMUM"' in lifecycle_install
    assert "$EOAI_EXPECTED_HA_VERSION" in lifecycle_install
    assert jobs["ha-lifecycle-dev"]["steps"]
    assert any(
        step.get("name") == "Resolve exact HA dev commit and Python version"
        for step in jobs["ha-lifecycle-dev"]["steps"]
    )
    assert any(
        step.get("name")
        == "Construct the exact HA dev runtime when no matching image exists"
        for step in jobs["ha-lifecycle-dev"]["steps"]
    )
    assert "ha-lifecycle-dev" in jobs["certify"]["needs"]
    dev_steps = jobs["ha-lifecycle-dev"]["steps"]
    constructed_run = next(
        step
        for step in dev_steps
        if step.get("name") == "Run lifecycle contract in the constructed exact runtime"
    )
    assert (
        constructed_run["env"]["EXPECTED_HA_CORE_SHA"]
        == "${{ steps.python.outputs.sha }}"
    )
    lifecycle_runner = (ROOT / "ci/run_ha_lifecycle_contract.sh").read_text()
    assert (
        'python ci/run_ha_dev_pytest.py --core-sha "${EXPECTED_HA_CORE_SHA:?}"'
        in lifecycle_runner
    )
    assert '"${RUNNER[@]}"' in lifecycle_runner
    for name in (
        "Select only an exact immutable HA dev image",
        "Run lifecycle contract in the matching prebuilt runtime",
    ):
        environment = next(
            step["env"] for step in dev_steps if step.get("name") == name
        )
        assert environment["EXPECTED_HA_CORE_SHA"] == "${{ steps.python.outputs.sha }}"
        assert (
            environment["EXPECTED_PYTHON_VERSION"]
            == "${{ steps.python.outputs.version }}"
        )
    runtime = (ROOT / "ci/check_ha_dev_runtime.sh").read_text()
    assert 'test "$IMAGE_SHA" = "$EXPECTED_HA_CORE_SHA"' in runtime
    assert 'test "$IMAGE_PYTHON" = "$EXPECTED_PYTHON_VERSION"' in runtime
    assert "--check /opt/eoai-ci/environment.identity.json" in runtime

    engines = jobs["browser-engines"]
    assert engines["strategy"]["matrix"]["engine"] == ["firefox", "webkit"]
    assert "browser-${{ matrix.engine }}" in engines["container"]["image"]
    assert any(
        step.get("name") == "Verify prebuilt Playwright engine"
        for step in engines["steps"]
    )
    expose_playwright = next(
        step["run"]
        for step in engines["steps"]
        if step.get("name") == "Expose prebuilt Playwright packages to the checkout"
    )
    assert "ln -s" in expose_playwright
    assert 'import("@playwright/test")' in expose_playwright
    assert (
        'npm install --global "@playwright/test@${PLAYWRIGHT_VERSION}"'
        in Path("ci/Dockerfile.stable").read_text()
    )
    stable_images = workflow("ci-image-stable.yml")["jobs"]["build"]["steps"]
    assert any(
        step.get("name") == "Build and publish Firefox nightly image"
        for step in stable_images
    )
    assert any(
        step.get("name") == "Build and publish WebKit nightly image"
        for step in stable_images
    )
    stable_reconciler = Path("ci/reconcile_stable_environment.sh").read_text()
    assert "environment.identity.json" in stable_reconciler
    assert "sha256sum" in stable_reconciler
    assert "EOAI_EXPECTED_HA_TEST_PLUGIN_VERSION" in stable_reconciler
    assert (
        'python ci/install_ha_test_plugin.py "$EOAI_EXPECTED_HA_VERSION" "$EOAI_EXPECTED_HA_TEST_PLUGIN_VERSION"'
        in stable_reconciler
    )
    stable_image_workflow = workflow("ci-image-stable.yml")["jobs"]["build"]
    assert any(
        step.get("name") == "Resolve stable Home Assistant and compatible test plugin"
        for step in stable_image_workflow["steps"]
    )
    stable_dockerfile = Path("ci/Dockerfile.stable").read_text()
    assert (
        'install_ha_test_plugin.py "${HOMEASSISTANT_VERSION}" "${HA_TEST_PLUGIN_VERSION}"'
        in stable_dockerfile
    )
    assert "homeassistant==${HOMEASSISTANT_VERSION}" in stable_dockerfile

    dev_image_verify = next(
        step["run"]
        for step in workflow("ci-image-dev.yml")["jobs"]["build"]["steps"]
        if step.get("name") == "Verify published image"
    )
    assert 'if [[ "$GITHUB_EVENT_NAME" != pull_request ]]' in dev_image_verify
    assert "check_ha_dev_runtime.sh" in dev_image_verify
    assert 'docker pull "${IMAGE_NAME}:typecheck-' in dev_image_verify
    assert 'docker pull "${IMAGE_NAME}:ha-dev"' in dev_image_verify

    persistence_job = jobs["persistence_runtime"]
    assert persistence_job["needs"] == ["prepare", "lifetime-start"]
    assert "HISTORICAL_RELEASE_SHA" in persistence_job["env"]
    assert all(
        "${{ runner." not in str(value) for value in persistence_job["env"].values()
    )
    assert any(
        step.get("uses", "").startswith("actions/cache@")
        for step in persistence_job["steps"]
    )
    historical_runtime = Path("ci/prepare_historical_runtime.sh").read_text()
    assert 'python -m venv "$HISTORICAL_RUNTIME_DIR"' in historical_runtime
    assert "homeassistant==$HISTORICAL_HA_VERSION" in historical_runtime
    assert jobs["python-campaigns"]["needs"] == ["prepare", "lifetime-start"]
    persistence_campaign = jobs["persistence-campaign"]
    assert persistence_campaign["needs"] == ["prepare", "persistence_runtime"]
    assert "always()" in persistence_campaign["if"]
    assert "Verify or safely build the historical runtime" in [
        step.get("name") for step in persistence_campaign["steps"]
    ]

    dev_runner = Path("ci/run_prebuilt_ha_dev.sh").read_text()
    assert '[[ -z "$BASE_IMAGE" ]]' in dev_runner
    assert "this legacy image will be reconciled on each run" in dev_runner

    assert jobs["prepare"]["steps"]
    schedule_campaigns = next(
        step
        for step in jobs["prepare"]["steps"]
        if step.get("name") == "Resolve reproducible run controls"
    )
    assert "python ci/actions_schedule.py" in schedule_campaigns["run"]


def test_release_upgrade_builds_a_verified_historical_runtime_for_published_pins():
    steps = workflow("upgrade-acceptance.yml")["jobs"]["upgrade"]["steps"]
    historical = next(
        step
        for step in steps
        if step.get("name") == "Build compatible runtime for the published release"
    )
    assert historical["if"] == "steps.payloads.outputs.historical_ha != ''"
    assert historical["env"]["HISTORICAL_HA_VERSION"] == "${{ steps.payloads.outputs.historical_ha }}"
    payloads = next(step for step in steps if step.get("id") == "payloads")
    assert 'print("2026.9.4" if "openai==2.45.0"' in payloads["run"]
    assert "bash ci/prepare_historical_runtime.sh" in historical["run"]
    assert (
        "UPGRADE_RELEASED_PYTHON=$HISTORICAL_RUNTIME_DIR/bin/python"
        in historical["run"]
    )
    assert (
        historical["env"]["HISTORICAL_RELEASE_SHA"]
        == "${{ steps.payloads.outputs.from_sha }}"
    )


def test_release_dispatches_docs_on_allowed_branch():
    release = workflow("release.yml")
    assert release[True]["release"]["types"] == ["published"]
    jobs = release["jobs"]
    assert jobs["release"]["if"] == (
        "github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/develop'"
    )
    refresh = jobs["refresh-guides"]
    assert "!cancelled()" in refresh["if"]
    assert "needs.release.result == 'success'" in refresh["if"]
    assert "github.event_name == 'release' && !github.event.release.prerelease" in refresh["if"]
    assert refresh["needs"] == "release"
    assert refresh["permissions"] == {"actions": "write"}
    assert refresh["steps"][0]["run"] == "gh workflow run docs.yml --ref develop -f publish_guides=true"
    assert "publish_guides" in workflow("docs.yml")[True]["workflow_dispatch"]["inputs"]
