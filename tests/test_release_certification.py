"""Release selection must be bound to one exact, completely certified SHA."""

from copy import deepcopy
import json

import pytest

from ci.enhanced_evidence import SCHEMA, environment_fingerprint
from ci.execution_contract import (
    CONTRACT,
    RELEASE_PROCESS_RECOVERY_MINIMUMS,
    expected_cases,
)
from ci.live_openai_evidence import (
    LIVE_OPENAI_MODELS,
    LIVE_OPENAI_REPORT,
    LIVE_OPENAI_SCHEMA,
    LIVE_OPENAI_WORKFLOW,
    live_openai_artifact_name,
    live_openai_journeys,
)
from ci.release_certification import (
    ADVISORY_SDK_LANE,
    HEAVY_JOBS,
    MUTATION_CAMPAIGNS,
    RELEASE_CAMPAIGNS,
    REQUIRED_WORKFLOWS,
    SDK_MANIFEST_JOBS,
    SPECIALIST_CERTIFICATION_WORKFLOWS,
    SUPPORTED_SDK_HA_VERSIONS,
    SUPPORTED_SDK_LANES,
    UPGRADE_EPOCHS,
    certify,
    required_release_jobs,
)
from ci.release_scope import release_optional_checks
from ci.validation_inventory import (
    CERTIFICATION_WORKFLOW,
    FULL_PROCESS_RECOVERY,
    OPTIONAL_RELEASE_WORKFLOWS,
    TEST_WORKFLOWS,
    release_workflow_names,
)

SOURCE = "b" * 40
PARENT = "a" * 40
LIVE_RUN_ID = 900
LIVE_RUN_ATTEMPT = 2
SPECIALIST_CHANGES = [
    {"filename": f".github/workflows/{name}"} for name in sorted(OPTIONAL_RELEASE_WORKFLOWS)
] + [
    {"filename": ".github/workflows/real-ha.yml"},
    {"filename": ".github/workflows/ha-browser-compatibility.yml"},
    {"filename": ".github/workflows/enhanced-stress.yml"},
    {"filename": "custom_components/extended_openai_conversation_responses/provider_responses.py", "patch": "+return result"},
]


class FakeActions:
    def __init__(self):
        self.runs = {}
        self.jobs = {}
        self.artifacts = {}
        self.contents = {}
        for index, filename in enumerate(REQUIRED_WORKFLOWS, 1):
            self.runs[filename] = [
                {
                    "id": index,
                    "workflow_id": index,
                    "head_sha": SOURCE,
                    "head_branch": "develop",
                    "event": "workflow_dispatch",
                    "status": "completed",
                    "conclusion": "success",
                    "html_url": f"https://example.test/actions/runs/{index}",
                }
            ]
            self.jobs[index] = [
                {"name": name, "conclusion": "success"} for name in HEAVY_JOBS
            ]

            self.artifacts[index] = []
            if filename == "enhanced-stress.yml":
                self._artifact(index, "certification-index-123", self._nightly())
            elif filename in {"upgrade-acceptance.yml", "openai-sdk-compatibility.yml"}:
                kind = "upgrade" if filename == "upgrade-acceptance.yml" else "sdk"
                lanes = (
                    UPGRADE_EPOCHS
                    if kind == "upgrade"
                    else (*SUPPORTED_SDK_LANES, ADVISORY_SDK_LANE)
                )
                self.jobs[index] = []
                for lane in lanes:
                    name = (
                        f"{lane} to develop"
                        if kind == "upgrade"
                        else f"SDK wire contract / {lane}"
                    )
                    self.jobs[index].append({"name": name, "conclusion": "success"})
                    ha_ref = SUPPORTED_SDK_HA_VERSIONS.get(lane, "2026.9.4")
                    ha_source = ha_ref if len(ha_ref) == 40 else None
                    self._artifact(
                        index,
                        f"{kind}-evidence-{lane}",
                        {
                            **self._envelope(
                                "release-" + kind,
                                sdk=lane if kind == "sdk" else "3.10.0",
                                ha="2027.1.0.dev0" if ha_source else ha_ref,
                                ha_source=ha_source,
                            ),
                            "workflow_kind": kind,
                            "lane": lane,
                            "source_version": "6.8.4" if lane == "latest" else lane,
                            "upgrade_source_sha": PARENT,
                        },
                    )
                if kind == "sdk":
                    self.jobs[index][:0] = [
                        {"name": name, "conclusion": "success"} for name in sorted(SDK_MANIFEST_JOBS)
                    ]
            elif filename == "mutation.yml":
                self.jobs[index] = [
                    {
                        "name": f"Mutation campaign ({campaign})",
                        "conclusion": "success",
                    }
                    for campaign in MUTATION_CAMPAIGNS
                ]
            elif filename == "official-ha-container.yml":
                self.jobs[index] = []
                for arch, machine, image_arch in (
                    ("amd64", "x86_64", "amd64"),
                    ("arm64", "aarch64", "arm64"),
                ):
                    self.jobs[index].append(
                        {
                            "name": f"Official HA Container runtime ({arch})",
                            "conclusion": "success",
                        }
                    )
                    self._artifact(
                        index,
                        f"official-ha-container-{arch}-evidence",
                        {
                            "candidate_sha": SOURCE,
                            "passed": True,
                            "official_container": True,
                            "homeassistant": "2026.9.4",
                            "image_id": "sha256:" + "c" * 64,
                            "machine": machine,
                            "container_machine": machine,
                            "image_architecture": image_arch,
                            "phases": ["seed", "recover", "entrypoint"],
                            "retained_entry": True,
                            "retained_entities": True,
                        },
                    )

            elif filename in SPECIALIST_CERTIFICATION_WORKFLOWS:
                from ci.specialist_evidence import REQUIRED_SOURCES
                self.runs[filename][0]["run_attempt"] = 1
                self.jobs[index] = [{"conclusion": "success", "steps": [{"name": "Record specialist execution evidence", "conclusion": "success"}]}]
                cases = [f"{source}.test_acceptance" for source in REQUIRED_SOURCES[filename]] or ["companion-app-smoke"]
                if filename == "haos-supervisor-vm-acceptance.yml":
                    cases = ["supervisor_core_restart", "supervisor_full_backup_restore_reboot"]
                self._artifact(index, "specialist-execution-evidence", {
                    "candidate_sha": SOURCE, "workflow": filename, "passed": True,
                    "run_id": index, "run_attempt": 1, "executed_cases": cases,
                })

        self.runs[LIVE_OPENAI_WORKFLOW] = [
            {
                "id": LIVE_RUN_ID,
                "workflow_id": LIVE_RUN_ID,
                "head_sha": SOURCE,
                "head_branch": "develop",
                "event": "workflow_dispatch",
                "status": "completed",
                "conclusion": "success",
                "run_attempt": LIVE_RUN_ATTEMPT,
                "html_url": f"https://example.test/actions/runs/{LIVE_RUN_ID}",
            }
        ]
        self.jobs[LIVE_RUN_ID] = []
        self.artifacts[LIVE_RUN_ID] = []
        for model in LIVE_OPENAI_MODELS:
            self.jobs[LIVE_RUN_ID].append(
                {
                    "name": f"Live release journey ({model}) / Real HA → EOAI → OpenAI tool continuation",
                    "status": "completed",
                    "conclusion": "success",
                    "head_sha": SOURCE,
                    "run_id": LIVE_RUN_ID,
                    "run_attempt": LIVE_RUN_ATTEMPT,
                }
            )
            self._artifact(
                LIVE_RUN_ID,
                live_openai_artifact_name(SOURCE, LIVE_RUN_ATTEMPT, model),
                {
                    "schema": LIVE_OPENAI_SCHEMA,
                    "candidate_sha": SOURCE,
                    "checkout_sha": SOURCE,
                    "model": model,
                    "api_mode": "responses",
                    "workflow_run_id": LIVE_RUN_ID,
                    "workflow_run_attempt": LIVE_RUN_ATTEMPT,
                    "job_status": "success",
                    "status": "success",
                    "journeys": {
                        name: {"status": "success"}
                        for name in live_openai_journeys("release")
                    },
                },
            )

    def _envelope(self, campaign, *, sdk="3.10.0", ha="2026.9.4", ha_source=None):
        identity = {
            "python": "3.14.0",
            "packages": {"homeassistant": ha, "openai": sdk},
            "homeassistant_source_commit": ha_source,
        }
        return {
            "schema": SCHEMA,
            "eoai_sha": SOURCE,
            "campaign": campaign,
            "status": "success",
            "environment": identity,
            "environment_fingerprint": environment_fingerprint(identity),
        }

    def _nightly(self):
        policy = json.loads(CONTRACT.read_text(encoding="utf-8"))
        groups = [
            (campaign, "heavy", None)
            for campaign in (
                *RELEASE_CAMPAIGNS,
                "browser",
            )
        ]
        jobs = []
        for campaign, intensity, point in groups:
            item = self._envelope(campaign)
            item.update(
                intensity=intensity,
                ha_point=point,
                execution_runs=[
                    {
                        **self._envelope(campaign),
                        "execution_id": "probe",
                        "runner": "pytest",
                    }
                ],
                execution_cases=[
                    {
                        "nodeid": node,
                        "collected": True,
                        "executed": True,
                        "outcome": "passed",
                        "execution_id": "probe",
                    }
                    for node in sorted(expected_cases(policy, campaign, release=True))
                ],
                measured_totals=policy.get("minimums", {}).get(campaign, {}),
            )
            jobs.append(item)
        return {
            "schema": SCHEMA,
            "candidate_sha": SOURCE,
            "selected": "release",
            "passed": True,
            "execution_errors": [],
            "identity_errors": [],
            "jobs": jobs,
        }

    def _artifact(self, run_id, name, contents):
        artifact_id = run_id * 100 + len(self.artifacts[run_id])
        self.artifacts[run_id].append(
            {"id": artifact_id, "name": name, "expired": False}
        )
        self.contents[artifact_id] = contents

    def get(self, path, **query):
        if path == "releases/latest":
            return {"tag_name": "6.8.4"}
        if path == "commits/6.8.4":
            return {"sha": PARENT}
        if path.startswith("compare/"):
            return {"status": "diverged", "files": [
                *SPECIALIST_CHANGES,
                {"filename": "custom_components/extended_openai_conversation_responses/memory.py"},
            ]}
        raise AssertionError(path)

    def run_artifacts(self, run_id):
        return self.artifacts[run_id]

    def artifact_json(self, artifact, filename):
        assert filename in {
            "workflow-evidence.json",
            "full-validation-cohort.json",
            "nightly-programme.json",
            "certification-final.json",
            "certification.json",
            "specialist-execution.json",
            LIVE_OPENAI_REPORT,
        }
        return deepcopy(self.contents[artifact["id"]])

    def workflow_runs(self, filename, source_sha):
        assert source_sha == SOURCE
        if filename == "full-validation.yml":
            return 1000, self.runs.get(filename, [])
        if filename == LIVE_OPENAI_WORKFLOW:
            return LIVE_RUN_ID, self.runs[filename]
        if filename not in REQUIRED_WORKFLOWS:
            return 2000 + list(self.runs).index(filename), self.runs.get(filename, [])
        return REQUIRED_WORKFLOWS.index(filename) + 1, self.runs[filename]

    def run_jobs(self, run_id, *, attempt=None):
        if run_id == LIVE_RUN_ID:
            assert attempt == LIVE_RUN_ATTEMPT
        return self.jobs[run_id]


def test_exact_sha_with_all_certifications_passes():
    actions = CohortActions()
    assert certify(actions, SOURCE) == {
        name: actions.runs[name][0]["html_url"]
        for name in (*release_workflow_names(REQUIRED_WORKFLOWS, OPTIONAL_RELEASE_WORKFLOWS), LIVE_OPENAI_WORKFLOW)
    }


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("head_sha", PARENT),
        ("head_branch", "codex/early-evidence"),
        ("conclusion", "failure"),
        ("status", "in_progress"),
    ],
)
def test_release_requires_successful_live_run_on_final_develop_sha(field, value):
    actions = CohortActions()
    actions.runs[LIVE_OPENAI_WORKFLOW][0][field] = value
    with pytest.raises(RuntimeError, match=rf"{LIVE_OPENAI_WORKFLOW}.*{SOURCE}"):
        certify(actions, SOURCE)


def test_release_accepts_skipped_opt_in_camera_jobs_for_both_models():
    actions = CohortActions()
    # GitHub leaves matrix expressions unexpanded for these job-level skips.
    for model in LIVE_OPENAI_MODELS:
        for suffix in (
            "Camera Responses continuation / SDK ${{ matrix.sdk }}",
            "Camera Assist journey / HA ${{ matrix.ha }}",
        ):
            actions.jobs[LIVE_RUN_ID].append(
                {
                    **actions.jobs[LIVE_RUN_ID][0],
                    "name": f"Live release journey ({model}) / {suffix}",
                    "conclusion": "skipped",
                }
            )
    assert LIVE_OPENAI_WORKFLOW in certify(actions, SOURCE)


@pytest.mark.parametrize(
    "name",
    [
        "Live release journey (gpt-6.2-sol) / Camera Assist journey / HA required",
        "Live release journey (other) / Camera Responses continuation / SDK ${{ matrix.sdk }}",
        "Additional release check",
    ],
)
def test_release_rejects_unexpected_live_job_skips(name):
    actions = CohortActions()
    actions.jobs[LIVE_RUN_ID].append(
        {**actions.jobs[LIVE_RUN_ID][0], "name": name, "conclusion": "skipped"}
    )
    with pytest.raises(RuntimeError, match="Live workflow attempt contains a skipped job"):
        certify(actions, SOURCE)


@pytest.mark.parametrize("conclusion", ["failure", "skipped"])
def test_green_live_run_does_not_replace_required_job_success(conclusion):
    actions = CohortActions()
    actions.jobs[LIVE_RUN_ID][1]["conclusion"] = conclusion
    with pytest.raises(
        RuntimeError, match=r"Missing successful matrix job for gpt-6\.2-astra"
    ):
        certify(actions, SOURCE)


@pytest.mark.parametrize("old_attempt", [False, True])
def test_live_attempt_requires_a_current_report_artifact(old_attempt):
    actions = CohortActions()
    if old_attempt:
        actions.artifacts[LIVE_RUN_ID][1]["name"] = live_openai_artifact_name(
            SOURCE, LIVE_RUN_ATTEMPT - 1, LIVE_OPENAI_MODELS[1]
        )
    else:
        actions.artifacts[LIVE_RUN_ID].pop()
    with pytest.raises(RuntimeError, match="Missing unique live report"):
        certify(actions, SOURCE)


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"checkout_sha": PARENT}, "mismatched live report"),
        ({"workflow_run_id": LIVE_RUN_ID - 1}, "mismatched live report"),
        ({"workflow_run_attempt": LIVE_RUN_ATTEMPT - 1}, "mismatched live report"),
        ({"status": "inconclusive"}, "does not record success"),
        ({"journeys": {}}, "Incomplete live journey report"),
    ],
)
def test_live_report_binds_checkout_run_attempt_and_complete_outcome(change, error):
    actions = CohortActions()
    artifact = actions.artifacts[LIVE_RUN_ID][1]
    actions.contents[artifact["id"]].update(change)
    with pytest.raises(RuntimeError, match=error):
        certify(actions, SOURCE)


def test_green_live_report_cannot_hide_an_inconclusive_journey():
    actions = CohortActions()
    artifact = actions.artifacts[LIVE_RUN_ID][1]
    actions.contents[artifact["id"]]["journeys"]["device_state"]["status"] = (
        "inconclusive"
    )
    with pytest.raises(RuntimeError, match="Live journey device_state did not pass"):
        certify(actions, SOURCE)


@pytest.mark.parametrize("parent_mode", ["absent", "quick"])
def test_standalone_exact_sha_runs_cannot_certify_release(parent_mode):
    actions = FakeActions()
    if parent_mode == "quick":
        actions.runs["full-validation.yml"] = [
            {
                "id": 100,
                "workflow_id": 1000,
                "head_sha": SOURCE,
                "head_branch": "develop",
                "event": "workflow_dispatch",
                "run_attempt": 1,
                "status": "completed",
                "conclusion": "success",
            }
        ]
        actions.artifacts[100] = []
        actions._artifact(
            100,
            "full-validation-cohort",
            {
                "schema": 1,
                "candidate_sha": SOURCE,
                "mode": "quick",
                "passed": True,
            },
        )
    with pytest.raises(RuntimeError, match="Full Validation in full mode"):
        certify(actions, SOURCE)


def test_passing_parent_sha_cannot_certify_source():
    actions = CohortActions()
    actions.runs["full-validation.yml"][0]["head_sha"] = PARENT
    with pytest.raises(RuntimeError, match=f"Release source {SOURCE} is not certified"):
        certify(actions, SOURCE)


@pytest.mark.parametrize(
    "nightly_change",
    [
        "missing",
        "normal",
        "failed",
        "diagnostics",
        "cancelled_job",
    ],
)
def test_ordinary_ci_does_not_replace_complete_heavy_nightly(nightly_change):
    actions = CohortActions()
    nightly = actions.runs["enhanced-stress.yml"]
    if nightly_change == "missing":
        nightly.clear()
    elif nightly_change == "normal":
        actions.jobs[6] = [
            {"name": name.replace(" / heavy", " / normal"), "conclusion": "success"}
            for name in HEAVY_JOBS
        ]
    elif nightly_change == "failed":
        nightly[0]["conclusion"] = "failure"
    elif nightly_change == "diagnostics":
        actions.jobs[6] = [{"name": "diagnostics / heavy", "conclusion": "success"}]
    else:
        next(job for job in actions.jobs[6] if job["name"] == "Consolidated nightly certification")["conclusion"] = "cancelled"
    with pytest.raises(RuntimeError, match=r"enhanced-stress\.yml"):
        certify(actions, SOURCE)


@pytest.mark.parametrize("missing", [None, "static", "native"])
def test_heavy_browser_certification_requires_both_workflow_partitions(missing):
    actions = CohortActions()
    nightly = actions.runs["enhanced-stress.yml"][0]
    jobs = [
        job
        for job in actions.jobs[nightly["id"]]
        if not job["name"].startswith("browser / heavy")
    ]
    jobs.extend(
        {"name": f"browser / heavy / {partition}", "conclusion": "success"}
        for partition in ("static", "native")
        if partition != missing
    )
    actions.jobs[nightly["id"]] = jobs
    if missing is None:
        assert certify(actions, SOURCE)["enhanced-stress.yml"] == nightly["html_url"]
    else:
        jobs.append({"name": "browser / heavy", "conclusion": "success"})
        with pytest.raises(RuntimeError, match=f"Required successful jobs absent: browser / heavy / {missing}"):
            certify(actions, SOURCE)


def test_unrelated_workflow_and_cancelled_or_skipped_runs_do_not_count():
    actions = CohortActions()
    actions.runs["ci.yml"][0]["workflow_id"] = 999
    actions.runs["ci.yml"].append(
        {**actions.runs["ci.yml"][0], "workflow_id": 1, "conclusion": "cancelled"}
    )
    actions.runs["ci.yml"].append(
        {**actions.runs["ci.yml"][0], "workflow_id": 1, "conclusion": "skipped"}
    )
    with pytest.raises(RuntimeError, match=r"ci\.yml"):
        certify(actions, SOURCE)


def test_only_the_recorded_complete_heavy_run_can_certify_its_cohort():
    actions = CohortActions()
    nightly_runs = actions.runs["enhanced-stress.yml"]
    recorded = nightly_runs[0]
    unrecorded = {
        **recorded,
        "id": 999,
        "html_url": "https://example.test/actions/runs/999",
    }
    actions.jobs[unrecorded["id"]] = actions.jobs[recorded["id"]]
    actions.artifacts[unrecorded["id"]] = actions.artifacts[recorded["id"]]
    nightly_runs.insert(0, unrecorded)
    assert certify(actions, SOURCE)["enhanced-stress.yml"] == recorded["html_url"]
    recorded["conclusion"] = "failure"
    with pytest.raises(RuntimeError, match=r"enhanced-stress\.yml"):
        certify(actions, SOURCE)


def test_unavailable_workflow_metadata_fails_with_source_and_expected_check():
    actions = CohortActions()

    def unavailable(filename, source_sha):
        if filename == "frontend.yml":
            raise OSError("Actions API unavailable")
        return FakeActions.workflow_runs(actions, filename, source_sha)

    actions.workflow_runs = unavailable
    with pytest.raises(
        RuntimeError, match=f"Release source {SOURCE} is not certified"
    ) as error:
        certify(actions, SOURCE)
    assert "frontend.yml: expected successful workflow run" in str(error.value)


@pytest.mark.parametrize("other", [PARENT, "c" * 40])
def test_ancestor_and_descendant_never_replace_candidate(other):
    actions = CohortActions()
    actions.runs["upgrade-acceptance.yml"][0]["head_sha"] = other
    with pytest.raises(RuntimeError, match="upgrade-acceptance"):
        certify(actions, SOURCE)


def test_same_sha_on_other_branch_does_not_certify_release_policy():
    actions = CohortActions()
    actions.runs["ci.yml"][0]["head_branch"] = "another-branch"
    with pytest.raises(RuntimeError, match=r"ci\.yml"):
        certify(actions, SOURCE)


def test_latest_only_upgrade_cannot_replace_historical_epochs():
    actions = CohortActions()
    actions.jobs[7] = [actions.jobs[7][0]]
    with pytest.raises(RuntimeError, match=r"6\.2\.0 to develop"):
        certify(actions, SOURCE)


@pytest.mark.parametrize("change", ["missing", "failed", "wrong_sdk", "wrong_sha"])
def test_supported_sdk_lane_requires_exact_successful_environment(change):
    actions = CohortActions()
    if change == "missing":
        actions.artifacts[8].pop(0)
    elif change == "failed":
        next(job for job in actions.jobs[8] if job["name"] == "SDK wire contract / 2.21.0")["conclusion"] = "failure"
    else:
        item = actions.contents[actions.artifacts[8][0]["id"]]
        if change == "wrong_sha":
            item["eoai_sha"] = PARENT
        else:
            item["environment"]["packages"]["openai"] = "9.9.9"
            item["environment_fingerprint"] = environment_fingerprint(
                item["environment"]
            )
    with pytest.raises(RuntimeError, match="openai-sdk-compatibility"):
        certify(actions, SOURCE)


def test_advisory_sdk_failure_does_not_replace_or_block_supported_lanes():
    actions = CohortActions()
    actions.jobs[8][-1]["conclusion"] = "failure"
    actions.artifacts[8].pop()
    assert certify(actions, SOURCE)
    actions.jobs[8] = [job for job in actions.jobs[8] if job["name"] != "SDK wire contract / 2.21.0"]
    with pytest.raises(RuntimeError, match=r"SDK wire contract / 2\.21\.0"):
        certify(actions, SOURCE)


@pytest.mark.parametrize(
    "change",
    [
        "candidate",
        "all_jobs",
        "one_job",
        "skipped_case",
        "missing_artifact",
        "missing_heavy",
        "unexpected_lifetime",
        "missing_runtime",
    ],
)
def test_release_rechecks_exact_enhanced_execution_artifact(change):
    actions = CohortActions()
    index = actions.contents[actions.artifacts[6][0]["id"]]
    if change == "missing_artifact":
        actions.artifacts[6].clear()
    elif change == "candidate":
        index["candidate_sha"] = PARENT
    elif change in {"all_jobs", "one_job"}:
        for item in index["jobs"] if change == "all_jobs" else index["jobs"][:1]:
            item["eoai_sha"] = PARENT
            item["execution_runs"][0]["eoai_sha"] = PARENT
    elif change == "skipped_case":
        index["jobs"][0]["execution_cases"][0]["outcome"] = "skipped"
    elif change == "unexpected_lifetime":
        index["jobs"].append({**index["jobs"][0], "campaign": "long-lifetime"})
    elif change == "missing_runtime":
        index["jobs"] = [job for job in index["jobs"] if job["campaign"] != "runtime"]
    else:
        index["jobs"].pop(0)
    with pytest.raises(RuntimeError, match="enhanced-stress"):
        certify(actions, SOURCE)


def test_upgrade_envelope_must_name_the_actual_reviewed_source_epoch():
    actions = CohortActions()
    item = actions.contents[actions.artifacts[7][-1]["id"]]
    item["source_version"] = "6.8.4"
    with pytest.raises(RuntimeError, match="matching released payload"):
        certify(actions, SOURCE)


def test_release_does_not_depend_on_weekly_mutation_results():
    actions = CohortActions()
    run_id = REQUIRED_WORKFLOWS.index("mutation.yml") + 1
    actions.jobs[run_id].pop()
    assert "mutation.yml" not in certify(actions, SOURCE)


@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "missing_lane",
        "candidate",
        "passed",
        "phases",
        "retention",
        "identity",
        "architecture",
    ],
)
def test_official_container_evidence_is_source_bound_and_complete(change):
    actions = CohortActions()
    run_id = REQUIRED_WORKFLOWS.index("official-ha-container.yml") + 1
    artifact = actions.artifacts[run_id][0]
    proof = actions.contents[artifact["id"]]
    if change == "missing":
        actions.artifacts[run_id].clear()
    elif change == "missing_lane":
        actions.jobs[run_id] = [
            job
            for job in actions.jobs[run_id]
            if job["name"] != "Official HA Container runtime (arm64)"
        ]
    elif change == "candidate":
        proof["candidate_sha"] = PARENT
    elif change == "passed":
        proof["passed"] = False
    elif change == "phases":
        proof["phases"].remove("entrypoint")
    elif change == "retention":
        proof["retained_entry"] = False
    elif change == "architecture":
        proof["container_machine"] = "wrong-arch"
    else:
        proof["image_id"] = ""
    with pytest.raises(RuntimeError, match="official-ha-container"):
        certify(actions, SOURCE)


def test_all_new_certification_workflows_are_exact_sha_requirements():
    required = {
        "ha-browser-compatibility.yml",
        "deployment-architecture.yml",
        "resource-constrained.yml",
        "mutation.yml",
        "official-ha-container.yml",
    }
    assert required <= set(REQUIRED_WORKFLOWS)


@pytest.mark.parametrize("failures", [0, 1])
def test_signed_artifact_download_never_forwards_github_authorization(monkeypatch, failures):
    from io import BytesIO
    from urllib.error import HTTPError
    from zipfile import ZipFile

    from ci import release_certification as module

    buffer = BytesIO()
    with ZipFile(buffer, "w") as zipped:
        zipped.writestr("workflow-evidence.json", json.dumps({"eoai_sha": SOURCE}))
    archive = buffer.getvalue()
    requests = []
    delays = []

    class Opener:
        def open(self, request, timeout):
            requests.append(request)
            assert request.get_header("Authorization") == "Bearer fixture-token"
            raise HTTPError(
                request.full_url,
                302,
                "Found",
                {
                    "Location": "https://signed-blob.example.test/artifact?signature=fixture"
                },
                BytesIO(),
            )

    def signed_download(request, timeout):
        requests.append(request)
        assert request.get_header("Authorization") is None
        if len(requests) <= failures + 1:
            raise HTTPError(request.full_url, 503, "temporary", {}, BytesIO())
        return BytesIO(archive)

    monkeypatch.setattr(module, "build_opener", lambda _: Opener())
    monkeypatch.setattr(module, "urlopen", signed_download)
    monkeypatch.setattr(module.time, "sleep", delays.append)
    actions = module.GitHubActions("owner/repo", "fixture-token")
    assert actions.artifact_json(
        {"id": 1, "name": "sdk-evidence", "expired": False}, "workflow-evidence.json"
    ) == {"eoai_sha": SOURCE}
    assert len(requests) == 2 + failures
    assert delays == [5] * failures


def test_expired_matrix_artifact_fails_before_network_access():
    from ci.release_certification import GitHubActions

    with pytest.raises(RuntimeError, match="expired"):
        GitHubActions("owner/repo", "fixture-token").artifact_json(
            {"id": 1, "name": "sdk-evidence", "expired": True}, "workflow-evidence.json"
        )


def test_specialist_environment_workflows_are_exact_sha_release_requirements():
    expected = {
        "android-companion-app.yml",
        "haos-supervisor-vm-acceptance.yml",
        "hacs-install-update-acceptance.yml",
        "ipv6-only-networking-acceptance.yml",
        "frontend-backend-version-skew.yml",
        "ha-version-upgrade-acceptance.yml",
        "deployment-recovery.yml",
        "side-by-side-isolation.yml",
    }
    assert set(SPECIALIST_CERTIFICATION_WORKFLOWS) == expected
    assert expected <= set(REQUIRED_WORKFLOWS)
    assert expected <= {name for name, _ in TEST_WORKFLOWS}


@pytest.mark.parametrize("workflow", SPECIALIST_CERTIFICATION_WORKFLOWS)
def test_specialist_release_workflow_requires_success_on_exact_cohort_sha(workflow):
    actions = CohortActions()
    assert certify(actions, SOURCE)

    actions.runs[workflow][0]["head_sha"] = PARENT
    with pytest.raises(RuntimeError, match=workflow.replace(".", r"\.")):
        certify(actions, SOURCE)

    actions = CohortActions()
    actions.runs[workflow][0]["head_branch"] = "feature-branch"
    with pytest.raises(RuntimeError, match=workflow.replace(".", r"\.")):
        certify(actions, SOURCE)

    actions = CohortActions()
    actions.runs[workflow][0]["event"] = "pull_request"
    with pytest.raises(RuntimeError, match=workflow.replace(".", r"\.")):
        certify(actions, SOURCE)


@pytest.mark.parametrize("workflow", SPECIALIST_CERTIFICATION_WORKFLOWS)
def test_missing_or_failed_specialist_workflow_blocks_release(workflow):
    actions = CohortActions()
    actions.runs[workflow][0]["conclusion"] = "failure"
    with pytest.raises(RuntimeError, match=workflow.replace(".", r"\.")):
        certify(actions, SOURCE)

    actions = CohortActions()
    actions.runs[workflow] = []
    with pytest.raises(RuntimeError, match=workflow.replace(".", r"\.")):
        certify(actions, SOURCE)


@pytest.mark.parametrize("workflow", SPECIALIST_CERTIFICATION_WORKFLOWS)
@pytest.mark.parametrize("fault", ["missing", "empty", "expired", "skipped-job", "skipped-step", "zero-tests", "wrong-tests", "candidate", "run", "attempt"])
def test_specialist_execution_evidence_is_mandatory(workflow, fault):
    actions = CohortActions()
    run_id = actions.runs[workflow][0]["id"]
    artifact = actions.artifacts[run_id][0]
    item = actions.contents[artifact["id"]]
    if fault == "missing":
        actions.artifacts[run_id] = []
    elif fault == "empty":
        artifact["size_in_bytes"] = 0
    elif fault == "expired":
        artifact["expired"] = True
    elif fault == "skipped-job":
        actions.jobs[run_id][0]["conclusion"] = "skipped"
    elif fault == "skipped-step":
        actions.jobs[run_id][0]["steps"][0]["conclusion"] = "skipped"
    elif fault == "zero-tests":
        item["executed_cases"] = []
    elif fault == "wrong-tests":
        if workflow == "android-companion-app.yml":
            item["executed_cases"] = []
        else:
            item["executed_cases"] = ["unrelated.test"]
    elif fault == "candidate":
        item["candidate_sha"] = PARENT
    elif fault == "run":
        item["run_id"] = 99999
    else:
        item["run_attempt"] = 99999
    with pytest.raises(RuntimeError, match=workflow):
        certify(actions, SOURCE)


@pytest.mark.parametrize("xml", ["<testsuites/>", '<testsuite><testcase name="skipped"><skipped/></testcase></testsuite>', '<testsuite><testcase name="failed"><failure/></testcase></testsuite>'])
def test_specialist_report_rejects_zero_execution(tmp_path, xml):
    from ci.specialist_evidence import execution_cases
    path = tmp_path / "report.xml"
    path.write_text(xml)
    if "skipped" in xml:
        assert execution_cases(path) == []
    else:
        with pytest.raises(ValueError):
            execution_cases(path)


def test_specialist_report_records_only_executed_cases(tmp_path):
    from ci.specialist_evidence import execution_cases
    path = tmp_path / "report.xml"
    path.write_text('<testsuites><testsuite><testcase classname="tests_real_ha.test_acceptance" name="public_path"/><testcase name="skipped"><skipped/></testcase></testsuite></testsuites>')
    assert execution_cases(path) == ["tests_real_ha.test_acceptance.public_path"]


@pytest.mark.parametrize("workflow", SPECIALIST_CERTIFICATION_WORKFLOWS)
def test_specialist_producer_emits_candidate_bound_executed_report(tmp_path, monkeypatch, workflow):
    import sys

    from ci import specialist_evidence as producer

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CANDIDATE_SHA", SOURCE)
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setattr(producer.subprocess, "check_output", lambda *a, **k: SOURCE)
    if workflow == "haos-supervisor-vm-acceptance.yml":
        report = tmp_path / "proof.json"
        report.write_text(json.dumps({"candidate_sha": SOURCE, "provider_calls": 5, "tool_marker": "verified", "supervisor_core_restart": True, "supervisor_full_backup_restore_reboot": True}))
        args = ["--haos-proof", str(report)]
    else:
        report = tmp_path / "tests.xml"
        report.write_text(
            "<testsuite>"
            + "".join(
                f'<testcase classname="acceptance" name="{name}"/>'
                for name in producer.REQUIRED_SOURCES[workflow]
            )
            + "</testsuite>"
        )
        args = ["--report", str(report)]
    monkeypatch.setattr(sys, "argv", ["producer", "--workflow", workflow, *args])
    producer.main()
    item = json.loads((tmp_path / "specialist-execution.json").read_text())
    assert not producer.specialist_errors(
        item, workflow, SOURCE, {"id": 42, "run_attempt": 2}
    )
    assert producer.specialist_errors(
        item, workflow, PARENT, {"id": 42, "run_attempt": 2}
    )


class CohortActions(FakeActions):
    """A complete Full Validation cohort with genuine programme evidence."""

    def __init__(self, *, routine=False):
        super().__init__()
        from ci.nightly_programme import collect

        if routine:
            normal_get = self.get
            self.get = lambda path, **query: (
                {"status": "ahead", "files": [{"filename": "docs/index.md"}]}
                if path.startswith("compare/") else normal_get(path, **query)
            )
        checks, _ = release_optional_checks(self.get, SOURCE)
        selected = release_workflow_names((name for name, _ in TEST_WORKFLOWS), checks)
        self.ref = "full-validation-100-1"
        for name in [*(name for name, _ in TEST_WORKFLOWS), CERTIFICATION_WORKFLOW]:
            if name not in self.runs:
                run_id = 200 + len(self.runs)
                self.runs[name] = [
                    {
                        "id": run_id,
                        "workflow_id": 2000 + len(self.runs),
                        "head_sha": SOURCE,
                        "status": "completed",
                        "conclusion": "success",
                    }
                ]
                self.artifacts[run_id] = []
                self.jobs[run_id] = []
            self.runs[name][0].update(
                head_branch=self.ref, event="workflow_dispatch", run_attempt=1
            )
            if scoped_jobs := required_release_jobs(name, checks):
                self.jobs[self.runs[name][0]["id"]] = [
                    {"name": job, "conclusion": "success"} for job in sorted(scoped_jobs)
                ]
        self.runs["full-validation.yml"] = [
            {
                "id": 100,
                "workflow_id": 1000,
                "head_sha": SOURCE,
                "head_branch": "develop",
                "event": "workflow_dispatch",
                "run_attempt": 1,
                "status": "completed",
                "conclusion": "success",
            }
        ]
        self.artifacts[100] = []
        self.proof = {
            "schema": 1,
            "mode": "full",
            "candidate_sha": SOURCE,
            "passed": True,
            "validation_ref": self.ref,
            "run_id": "100",
            "run_attempt": "1",
            "runs": [
                {"workflow": name, "run_id": self.runs[name][0]["id"], "run_attempt": 1}
                for name in sorted(selected | {CERTIFICATION_WORKFLOW})
            ],
        }
        self._artifact(100, "full-validation-cohort", self.proof)
        minimum = json.loads(
            __import__("pathlib").Path("hacs.json").read_text(encoding="utf-8")
        )["homeassistant"]
        for value in self.contents.values():
            for envelope in value.get("jobs", []):
                if envelope.get("campaign") == "process-chaos" and FULL_PROCESS_RECOVERY not in checks:
                    reviewed = expected_cases(
                        json.loads(CONTRACT.read_text(encoding="utf-8")), "process-chaos",
                        release=True, full_process_recovery=False,
                    )
                    envelope["execution_cases"] = [
                        case for case in envelope["execution_cases"] if case["nodeid"] in reviewed
                    ]
                    envelope["measured_totals"] = dict(RELEASE_PROCESS_RECOVERY_MINIMUMS)
                point = envelope.get("ha_point")
                for item in [envelope, *envelope.get("execution_runs", [])]:
                    if point == "oldest":
                        item["environment"]["packages"]["homeassistant"] = minimum
                    elif point == "dev":
                        item["environment"]["homeassistant_source_commit"] = "d" * 40
                    item["environment_fingerprint"] = environment_fingerprint(
                        item["environment"]
                    )
        real_ha = self.runs["real-ha.yml"][0]["id"]
        policy = json.loads(CONTRACT.read_text(encoding="utf-8"))
        for point in ("oldest", "stable", "dev"):
            campaign = "minimum-ha-features" if point == "oldest" else "public-version-journeys"
            envelope = self._envelope(campaign)
            if point == "oldest":
                envelope["environment"]["packages"]["homeassistant"] = minimum
            elif point == "dev":
                envelope["environment"]["homeassistant_source_commit"] = "d" * 40
            envelope["environment_fingerprint"] = environment_fingerprint(envelope["environment"])
            self._artifact(real_ha, f"ha-feature-compatibility-{point}", {
                **envelope,
                "ha_point": point,
                "execution_runs": [{**envelope, "execution_id": point, "runner": "pytest"}],
                "execution_cases": [
                    {"nodeid": node, "collected": True, "executed": True, "outcome": "passed", "execution_id": point}
                    for node in sorted(expected_cases(policy, campaign))
                ],
            })
        # Native browser and architecture proofs are collected by the same production collector.
        browser = self.runs["ha-browser-compatibility.yml"][0]["id"]
        for point in ("oldest", "stable", "dev"):
            envelope = self._envelope("browser")
            envelope["ha_point"] = point
            if point == "oldest":
                envelope["environment"]["packages"]["homeassistant"] = minimum
            elif point == "dev":
                envelope["environment"]["homeassistant_source_commit"] = "d" * 40
            envelope["environment_fingerprint"] = environment_fingerprint(
                envelope["environment"]
            )
            self._artifact(browser, f"ha-native-browser-{point}-chromium", envelope)
        architecture = self.runs["deployment-architecture.yml"][0]["id"]
        for machine, arch in (("x86_64", "x86_64-native"), ("aarch64", "arm64-native")):
            self._artifact(
                architecture,
                f"isolated-deployment-{arch}",
                {
                    "candidate_sha": SOURCE,
                    "passed": True,
                    "homeassistant": "2026.9.4",
                    "machine": machine,
                    "phases": [
                        "seed",
                        "recover",
                        "recover-recorder-first",
                        "recover-provider-first",
                        "auth",
                    ],
                },
            )
        self.certificate = {
            "candidate_sha": SOURCE,
            "ha_version": "2026.9.4",
            "passed": True,
            "errors": [],
            "workflows": collect(self, SOURCE, validation_ref=self.ref),
        }
        programme = self.runs[CERTIFICATION_WORKFLOW][0]["id"]
        self._artifact(programme, f"nightly-programme-{SOURCE}", self.certificate)


def test_full_validation_cohort_can_certify_release():
    expected = release_workflow_names(REQUIRED_WORKFLOWS, OPTIONAL_RELEASE_WORKFLOWS)
    assert set(certify(CohortActions(), SOURCE)) == {*expected, LIVE_OPENAI_WORKFLOW}


def test_routine_release_accepts_focused_checks_and_rejects_missing_smoke():
    actions = CohortActions(routine=True)
    assert set(certify(actions, SOURCE)) == {
        *release_workflow_names(REQUIRED_WORKFLOWS, ()), LIVE_OPENAI_WORKFLOW,
    }
    actions.jobs[actions.runs["real-ha.yml"][0]["id"]] = []
    with pytest.raises(RuntimeError, match="upcoming smoke"):
        certify(actions, SOURCE)


@pytest.mark.parametrize(("workflow", "job"), [
    ("ha-browser-compatibility.yml", "Cross-engine persisted-state handoff"),
    ("enhanced-stress.yml", "External Recorder / MariaDB + PostgreSQL"),
    ("real-ha.yml", "Genuine Home Assistant lifecycle (upcoming)"),
])
def test_release_rejects_missing_selected_job(workflow, job):
    actions = CohortActions()
    run_jobs = actions.jobs[actions.runs[workflow][0]["id"]]
    run_jobs[:] = [row for row in run_jobs if row["name"] != job]
    with pytest.raises(RuntimeError, match="Required successful jobs absent"):
        certify(actions, SOURCE)


def test_latest_only_upgrade_evidence_is_accepted_until_storage_changes(monkeypatch):
    actions = CohortActions()
    real_get = actions.get
    run_id = actions.runs["upgrade-acceptance.yml"][0]["id"]
    actions.jobs[run_id] = [job for job in actions.jobs[run_id] if job["name"] == "latest to develop"]
    actions.artifacts[run_id] = [row for row in actions.artifacts[run_id] if row["name"] == "upgrade-evidence-latest"]

    monkeypatch.setattr(actions, "get", lambda path: {
        "status": "ahead", "files": [
            *SPECIALIST_CHANGES,
        ],
    } if path.startswith("compare/") else real_get(path))
    assert "upgrade-acceptance.yml" in certify(actions, SOURCE)

    monkeypatch.setattr(actions, "get", real_get)
    with pytest.raises(RuntimeError, match="Required successful matrix lane absent"):
        certify(actions, SOURCE)


@pytest.mark.parametrize(
    "damage",
    [
        "missing_child",
        "child_attempt",
        "failed_child",
        "expired",
        "candidate",
        "missing_mode",
        "unknown_mode",
        "missing_programme",
        "escaped",
        "environment",
        "cases",
    ],
)
def test_full_validation_cohort_rejects_incomplete_or_stale_proof(damage):
    actions = CohortActions()
    if damage == "missing_child":
        actions.proof["runs"] = [
            row
            for row in actions.proof["runs"]
            if row["workflow"] != "android-companion-app.yml"
        ]
    elif damage == "child_attempt":
        actions.runs["ci.yml"][0]["run_attempt"] = 2
    elif damage == "failed_child":
        actions.runs["ci.yml"][0]["conclusion"] = "failure"
    elif damage == "expired":
        actions.artifacts[100][0]["expired"] = True
    elif damage == "candidate":
        actions.proof["candidate_sha"] = PARENT
    elif damage == "missing_mode":
        del actions.proof["mode"]
    elif damage == "unknown_mode":
        actions.proof["mode"] = "unsupported"
    elif damage == "missing_programme":
        programme = actions.runs[CERTIFICATION_WORKFLOW][0]["id"]
        actions.artifacts[programme].clear()
    elif damage == "escaped":
        actions.certificate["workflows"]["ci.yml"]["run"]["id"] = 9876
    elif damage == "environment":
        actions.certificate["workflows"]["enhanced-stress.yml"]["envelopes"][0][
            "environment"
        ]["packages"]["homeassistant"] = "1900.1.0"
    elif damage == "cases":
        actions.certificate["workflows"]["enhanced-stress.yml"]["envelopes"][0][
            "execution_cases"
        ] = []
    with pytest.raises(RuntimeError):
        certify(actions, SOURCE)
