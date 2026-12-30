"""Verify exact-source evidence before the release workflow prepares a candidate."""

from __future__ import annotations

import argparse
from io import BytesIO
import json
import os
import sys
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen
from zipfile import ZipFile

try:
    from .actions_schedule import CAMPAIGNS, RELEASE_CAMPAIGNS, campaign_partitions
    from .candidate_evidence import check_candidate, valid_sha
    from .enhanced_evidence import SCHEMA
    from .execution_contract import CONTRACT, check_execution
    from .live_openai_evidence import (
        LIVE_OPENAI_MODELS,
        LIVE_OPENAI_REPORT,
        LIVE_OPENAI_SCHEMA,
        LIVE_OPENAI_WORKFLOW,
        live_openai_artifact_name,
        live_openai_journeys,
    )
    from .release_scope import release_optional_checks
    from .specialist_evidence import collect_specialist
    from .upgrade_policy import UPGRADE_EPOCHS as UPGRADE_EPOCHS, release_upgrade_policy
    from .validation_inventory import (
        CERTIFICATION_WORKFLOW,
        CROSS_ENGINE_HANDOFF,
        EXTERNAL_RECORDER,
        FULL_PROCESS_RECOVERY,
        FULL_UPCOMING_HA,
        TEST_WORKFLOWS,
        release_workflow_names,
    )
except ImportError:
    from actions_schedule import CAMPAIGNS, RELEASE_CAMPAIGNS, campaign_partitions
    from candidate_evidence import check_candidate, valid_sha
    from enhanced_evidence import SCHEMA
    from execution_contract import CONTRACT, check_execution
    from live_openai_evidence import (
        LIVE_OPENAI_MODELS,
        LIVE_OPENAI_REPORT,
        LIVE_OPENAI_SCHEMA,
        LIVE_OPENAI_WORKFLOW,
        live_openai_artifact_name,
        live_openai_journeys,
    )
    from release_scope import release_optional_checks
    from specialist_evidence import collect_specialist
    from upgrade_policy import UPGRADE_EPOCHS as UPGRADE_EPOCHS, release_upgrade_policy
    from validation_inventory import (
        CERTIFICATION_WORKFLOW,
        CROSS_ENGINE_HANDOFF,
        EXTERNAL_RECORDER,
        FULL_PROCESS_RECOVERY,
        FULL_UPCOMING_HA,
        TEST_WORKFLOWS,
        release_workflow_names,
    )

# The release caller leaves both opt-in camera matrices disabled. GitHub
# reports their job names before expanding the matrix expressions.
OPTIONAL_LIVE_CAMERA_JOBS = frozenset(
    f"Live release journey ({model}) / {suffix}"
    for model in LIVE_OPENAI_MODELS
    for suffix in (
        "Camera Responses continuation / SDK ${{ matrix.sdk }}",
        "Camera Assist journey / HA ${{ matrix.ha }}",
    )
)

SPECIALIST_CERTIFICATION_WORKFLOWS = (
    "android-companion-app.yml",
    "haos-supervisor-vm-acceptance.yml",
    "hacs-install-update-acceptance.yml",
    "ipv6-only-networking-acceptance.yml",
    "frontend-backend-version-skew.yml",
    "ha-version-upgrade-acceptance.yml",
    "deployment-recovery.yml",
    "side-by-side-isolation.yml",
)

REQUIRED_WORKFLOWS = (
    "ci.yml",
    "frontend.yml",
    "cross-browser-smoke.yml",
    "real-ha.yml",
    "release-smoke.yml",
    "enhanced-stress.yml",
    "upgrade-acceptance.yml",
    "openai-sdk-compatibility.yml",
    "ha-browser-compatibility.yml",
    "deployment-architecture.yml",
    "resource-constrained.yml",
    "mutation.yml",
    "official-ha-container.yml",
    *SPECIALIST_CERTIFICATION_WORKFLOWS,
)
MUTATION_CAMPAIGNS = (
    "function-tools",
    "guest-security",
    "ha-permissions",
    "request-rules",
    "function-groups",
    "contract-sensitivity",
)
SUPPORTED_SDK_LANES = ("2.21.0", "2.45.0", "3.10.0", "3.26.0", "3.60.0")
RELEASE_SDK_LANES = (SUPPORTED_SDK_LANES[0], SUPPORTED_SDK_LANES[-1])
SDK_MANIFEST_JOBS = frozenset(
    f"Manifest requirements / HA {track}" for track in ("oldest-supported", "stable", "dev")
)
# Historical SDKs intentionally run against compatible historical HA snapshots.
SUPPORTED_SDK_HA_VERSIONS = {
    "2.21.0": "2026.7.0",
    "2.45.0": "2026.8.0",
    "3.10.0": "2026.10.0",
    "3.26.0": "2026.11.3",
    "3.60.0": "8f8659bb9b8809725b2659718ffdbe836d4a808d",
}
ADVISORY_SDK_LANE = "ha-dev-sdk-early-warning"
HEAVY_CAMPAIGNS = tuple(campaign for campaign in CAMPAIGNS if campaign != "long-lifetime")
EXTERNAL_RECORDER_JOB = "External Recorder / MariaDB + PostgreSQL"
HEAVY_JOBS = frozenset(
    {"prepare", "Consolidated nightly certification", EXTERNAL_RECORDER_JOB}
    | {
        f"{campaign} / heavy" + (f" / {part}" if part else "")
        for campaign in RELEASE_CAMPAIGNS
        for part in campaign_partitions(campaign, "heavy", release=True) or ("",)
    }
    | {"browser / heavy / static", "browser / heavy / native"}
)


def required_release_jobs(workflow, checks):
    """Require successful jobs whose coverage varies within a selected workflow."""
    if workflow == "enhanced-stress.yml":
        return HEAVY_JOBS if EXTERNAL_RECORDER in checks else HEAVY_JOBS - {EXTERNAL_RECORDER_JOB}
    if workflow == "real-ha.yml":
        profile = "upcoming" if FULL_UPCOMING_HA in checks else "upcoming smoke"
        return {f"Genuine Home Assistant lifecycle ({profile})"}
    if workflow == "ha-browser-compatibility.yml" and CROSS_ENGINE_HANDOFF in checks:
        return {"Cross-engine persisted-state handoff"}
    return set()


def qualifying_run(
    run: dict, *, workflow_id: int, source_sha: str, events=None, branch="develop"
) -> bool:
    """Reject ancestors, other workflows, unfinished and non-successful runs."""
    return (
        run.get("workflow_id") == workflow_id
        and run.get("head_sha") == source_sha
        and run.get("head_branch") == branch
        and run.get("event") in (events or {"push", "workflow_dispatch"})
        and run.get("status") == "completed"
        and run.get("conclusion") == "success"
    )


def enhanced_release_errors(index: dict, source_sha: str, *, full_process_recovery=True) -> list[str]:
    """Recheck the full heavy certificate against this exact source's contract."""
    errors = []
    if (
        index.get("schema") != SCHEMA
        or index.get("passed") is not True
        or index.get("selected") != "release"
    ):
        errors.append("Full successful enhanced certificate is required")
    if index.get("candidate_sha") != source_sha:
        errors.append(
            f"Enhanced intended candidate {index.get('candidate_sha')}, release source {source_sha}"
        )
    if index.get("execution_errors") or index.get("identity_errors"):
        errors.append(
            "Enhanced certificate contains rejected execution/identity evidence"
        )
    required = {(campaign, "heavy", None) for campaign in RELEASE_CAMPAIGNS}
    required.add(("browser", "heavy", None))
    jobs = index.get("jobs", [])
    keys = [
        (item.get("campaign"), item.get("intensity"), item.get("ha_point"))
        for item in jobs
    ]
    if set(keys) != required or len(keys) != len(required):
        errors.append("Missing, duplicate or unreviewed release campaign evidence")
    contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
    for item in jobs:
        if item.get("status") != "success" or item.get("schema") != SCHEMA:
            errors.append(f"Invalid enhanced envelope: {item.get('campaign')}")
        errors.extend(check_candidate(item, source_sha))
        errors.extend(check_execution(
            item, contract, release=True, full_process_recovery=full_process_recovery
        ))
    return errors


def matrix_envelope_errors(
    item: dict, source_sha: str, kind: str, lane: str
) -> list[str]:
    errors = check_candidate(item, source_sha, execution=False)
    if (
        item.get("schema") != SCHEMA
        or item.get("status") != "success"
        or item.get("workflow_kind") != kind
        or item.get("lane") != lane
    ):
        errors.append(f"Missing successful {kind} evidence for {lane}")
    if kind == "sdk":
        environment = item.get("environment", {})
        actual = environment.get("packages", {}).get("openai")
        if actual != lane:
            errors.append(f"SDK lane {lane} actually exercised {actual}")
        intended_ha = SUPPORTED_SDK_HA_VERSIONS.get(lane)
        if (
            valid_sha(intended_ha)
            and environment.get("homeassistant_source_commit") != intended_ha
        ):
            errors.append(f"SDK lane {lane} did not exercise HA Core {intended_ha}")
    elif (
        not valid_sha(item.get("upgrade_source_sha"))
        or not item.get("source_version")
        or (lane != "latest" and item.get("source_version") != lane)
    ):
        errors.append(f"Upgrade lane {lane} lacks matching released payload identity")
    return errors


def official_container_errors(
    item: dict,
    source_sha: str,
    *,
    expected_machine: str,
    expected_image_arch: str,
) -> list[str]:
    """Require a source-bound proof from the published Home Assistant image."""
    errors = []
    if item.get("candidate_sha") != source_sha:
        errors.append("Official HA Container evidence is for another candidate")
    if item.get("passed") is not True or item.get("official_container") is not True:
        errors.append("Official HA Container acceptance did not pass")
    if set(item.get("phases", [])) != {"seed", "recover", "entrypoint"}:
        errors.append("Official HA Container lifecycle evidence is incomplete")
    if not item.get("retained_entry") or not item.get("retained_entities"):
        errors.append("Official HA Container restart did not preserve runtime identity")
    if not item.get("homeassistant") or not item.get("image_id"):
        errors.append("Official HA Container environment identity is incomplete")
    if item.get("machine") != expected_machine:
        errors.append(
            f"Official HA Container runner machine {item.get('machine')} != {expected_machine}"
        )
    if item.get("container_machine") != expected_machine:
        errors.append(
            f"Official HA Container runtime machine {item.get('container_machine')} != {expected_machine}"
        )
    if item.get("image_architecture") != expected_image_arch:
        errors.append(
            f"Official HA Container image architecture {item.get('image_architecture')} != {expected_image_arch}"
        )
    return errors


class _NoArtifactRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        # The signed blob request must never receive the GitHub bearer token.
        return None


def _open_evidence(request, opener=None):
    """Retry transient GET failures while keeping unavailable evidence a failure."""
    open_request = opener or urlopen
    for attempt in range(5):
        try:
            return open_request(request, timeout=30)
        except HTTPError as error:
            if error.code not in {429, 500, 502, 503, 504} or attempt == 4:
                raise
            delay = min(30, 5 * 2**attempt)
            retry_after = error.headers.get("Retry-After", "") if error.headers else ""
            if retry_after.isdecimal():
                delay = min(60, max(delay, int(retry_after)))
            print(f"Retrying evidence download after HTTP {error.code} ({attempt + 2}/5)", file=sys.stderr, flush=True)
            error.close()
            time.sleep(delay)


class GitHubActions:
    """Small, read-only GitHub Actions REST client."""

    def __init__(self, repository: str, token: str) -> None:
        self.repository = repository
        self.token = token

    def get(self, path: str, **query: object) -> dict:
        url = f"https://api.github.com/repos/{self.repository}/{path}"
        if query:
            url += "?" + urlencode(query)
        request = Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with _open_evidence(request) as response:
            return json.load(response)

    def workflow_runs(self, filename: str, source_sha: str) -> tuple[int, list[dict]]:
        workflow_id = self.get(f"actions/workflows/{quote(filename)}")["id"]
        runs = []
        for page in range(1, 11):
            batch = self.get(
                f"actions/workflows/{workflow_id}/runs",
                head_sha=source_sha,
                per_page=100,
                page=page,
            ).get("workflow_runs", [])
            runs.extend(batch)
            if len(batch) < 100:
                break
        else:
            raise RuntimeError(
                f"Too many {filename} runs for {source_sha}; cannot certify"
            )
        return workflow_id, runs

    def run_jobs(self, run_id: int, *, attempt: int | None = None) -> list[dict]:
        path = f"actions/runs/{run_id}"
        if attempt is not None:
            path += f"/attempts/{attempt}"
        result = self.get(f"{path}/jobs", per_page=100)
        if result.get("total_count", 0) > 100:
            raise RuntimeError(f"Run {run_id} has too many jobs to certify")
        return result.get("jobs", [])

    def run_artifacts(self, run_id: int) -> list[dict]:
        result = self.get(f"actions/runs/{run_id}/artifacts", per_page=100)
        if result.get("total_count", 0) > 100:
            raise RuntimeError(f"Run {run_id} has too many artifacts to certify")
        return result.get("artifacts", [])

    def artifact_json(self, artifact: dict, filename: str) -> dict:
        if artifact.get("expired"):
            raise RuntimeError(f"Required artifact {artifact['name']} expired")
        request = Request(
            f"https://api.github.com/repos/{self.repository}/actions/artifacts/{artifact['id']}/zip",
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
            },
        )
        opener = build_opener(_NoArtifactRedirect())
        try:
            response = _open_evidence(request, opener.open)
        except HTTPError as error:
            if error.code != 302:
                raise
            location = error.headers.get("Location", "")
            error.close()
            parsed = urlsplit(location)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username
                or parsed.password
            ):
                raise RuntimeError("Invalid artifact download redirect") from None
            response = _open_evidence(Request(location))  # No authorization header.
        with response:
            archive = response.read(32 * 1024 * 1024 + 1)
        if len(archive) > 32 * 1024 * 1024:
            raise RuntimeError("Certification artifact exceeds bounded download size")
        with ZipFile(BytesIO(archive)) as zipped:
            matching = [
                entry
                for entry in zipped.infolist()
                if entry.filename.rsplit("/", 1)[-1] == filename
            ]
            if len(matching) != 1 or matching[0].file_size > 32 * 1024 * 1024:
                raise RuntimeError(
                    f"Artifact must contain exactly one bounded {filename}"
                )
            # Read the one structural JSON member; never extract archive paths.
            return json.loads(zipped.read(matching[0]))


def completed_async_cohort(actions, parent, launch):
    """Resolve a completed collector proof without treating dispatch as success."""
    name = f"full-validation-result-{parent['id']}-{parent['run_attempt']}"
    artifacts = actions.get("actions/artifacts", name=name, per_page=100).get(
        "artifacts", []
    )
    if len(artifacts) != 1 or artifacts[0].get("expired"):
        raise RuntimeError("Asynchronous Full Validation has no unique live result")
    artifact = artifacts[0]
    run = actions.get(f"actions/runs/{artifact['workflow_run']['id']}")
    workflow = actions.get("actions/workflows/full-validation-collect.yml")
    if (
        run.get("workflow_id") != workflow["id"]
        or run.get("status") != "completed"
        or run.get("conclusion") != "success"
        or run.get("event") not in {"workflow_run", "workflow_dispatch"}
        or run.get("head_repository", {}).get("full_name") != actions.repository
    ):
        raise RuntimeError(
            "Full Validation result is not from a successful trusted collector"
        )
    proof = actions.artifact_json(artifact, "full-validation-cohort.json")
    if (
        proof.get("schema") != 2
        or proof.get("state") != "completed"
        or str(proof.get("collector_run_id")) != str(run["id"])
        or any(
            proof.get(key) != launch.get(key)
            for key in (
                "candidate_sha",
                "run_id",
                "run_attempt",
                "validation_ref",
                "ha_dev_sha",
                "stress_seed",
                "platform_workflows",
                "mode",
                "check_id",
            )
        )
    ):
        raise RuntimeError("Collector proof differs from its parent dispatch manifest")
    return proof


def full_validation_cohort(actions: GitHubActions, source_sha: str) -> dict[str, dict]:
    """Return one certified full-mode cohort's exact child attempts."""
    workflow_id, runs = actions.workflow_runs("full-validation.yml", source_sha)
    parents = [
        run
        for run in runs
        if qualifying_run(
            run,
            workflow_id=workflow_id,
            source_sha=source_sha,
            events={"workflow_dispatch"},
        )
    ]
    errors = []
    for parent in parents:
        try:
            artifacts = [
                item
                for item in actions.run_artifacts(parent["id"])
                if item["name"] == "full-validation-cohort"
            ]
            if (
                len(artifacts) != 1
                or artifacts[0].get("expired")
                or artifacts[0].get("size_in_bytes", 1) <= 0
            ):
                raise RuntimeError(
                    "Exactly one live Full Validation cohort artifact is required"
                )
            proof = actions.artifact_json(artifacts[0], "full-validation-cohort.json")
            if proof.get("mode") == "quick":
                continue  # Deliberately not a release candidate.
            if proof.get("mode") != "full":
                raise RuntimeError("Full Validation in full mode must be recorded")
            if proof.get("schema") == 2:
                proof = completed_async_cohort(actions, parent, proof)
            ref = f"full-validation-{parent['id']}-{parent['run_attempt']}"
            if (
                proof.get("schema") not in {1, 2}
                or proof.get("passed") is not True
                or proof.get("candidate_sha") != source_sha
                or proof.get("validation_ref") != ref
                or str(proof.get("run_id")) != str(parent["id"])
                or str(proof.get("run_attempt")) != str(parent["run_attempt"])
            ):
                raise RuntimeError(
                    "Full Validation candidate, parent or attempt differs"
                )
            rows = proof.get("runs", [])
            by_name = {row["workflow"]: row for row in rows}
            checks, _ = release_optional_checks(actions.get, source_sha)
            expected = release_workflow_names((name for name, _ in TEST_WORKFLOWS), checks) | {CERTIFICATION_WORKFLOW}
            required = release_workflow_names(REQUIRED_WORKFLOWS, checks)
            if (
                set(by_name) != expected
                or len(rows) != len(expected)
                or len({row["run_id"] for row in rows}) != len(rows)
            ):
                raise RuntimeError("Full Validation child inventory differs")
            children = {}
            for name, row in by_name.items():
                try:
                    child_workflow_id, candidates = actions.workflow_runs(
                        name, source_sha
                    )
                except Exception as exc:
                    raise RuntimeError(
                        f"{name}: expected successful workflow run; metadata could not be verified ({exc})"
                    ) from exc
                matching = [
                    run
                    for run in candidates
                    if qualifying_run(
                        run,
                        workflow_id=child_workflow_id,
                        source_sha=source_sha,
                        events={"workflow_dispatch"},
                        branch=ref,
                    )
                    and run.get("id") == row.get("run_id")
                    and run.get("run_attempt") == row.get("run_attempt")
                ]
                if len(matching) != 1:
                    raise RuntimeError(
                        f"{name}: recorded child attempt is absent, stale or unsuccessful"
                    )
                children[name] = matching[0]
            programme = children[CERTIFICATION_WORKFLOW]
            artifacts = [
                item
                for item in actions.run_artifacts(programme["id"])
                if item["name"] == f"nightly-programme-{source_sha}"
            ]
            if (
                len(artifacts) != 1
                or artifacts[0].get("expired")
                or artifacts[0].get("size_in_bytes", 1) <= 0
            ):
                raise RuntimeError(
                    "Full Validation programme certificate is missing or expired"
                )
            certificate = actions.artifact_json(artifacts[0], "nightly-programme.json")
            if (
                certificate.get("candidate_sha") != source_sha
                or certificate.get("passed") is not True
                or certificate.get("errors") != []
            ):
                raise RuntimeError("Full Validation programme certificate failed")
            evidence = certificate.get("workflows", {})
            for name in required:
                run = evidence.get(name, {}).get("run", {})
                if (
                    run.get("id") != children[name]["id"]
                    or run.get("run_attempt") != children[name]["run_attempt"]
                    or run.get("head_branch") != ref
                ):
                    raise RuntimeError(
                        f"{name}: programme evidence escaped its recorded cohort"
                    )
            # Recheck stable/dev identity, executed cases and both native architectures.
            try:
                from .nightly_programme import programme_errors
            except ImportError:
                from nightly_programme import programme_errors
            rejected = programme_errors(
                source_sha,
                certificate.get("ha_version"),
                required,
                evidence,
                full_architecture=True,
                expected_ha_dev_sha=proof.get("ha_dev_sha"),
                release=True,
                full_process_recovery=FULL_PROCESS_RECOVERY in checks,
            )
            if rejected:
                raise RuntimeError("; ".join(rejected))
            return children
        except (RuntimeError, KeyError, TypeError, ValueError) as error:
            errors.append(f"parent {parent['id']}: {error}")
    if errors:
        raise RuntimeError("Full Validation cohort rejected: " + "; ".join(errors))
    raise RuntimeError(
        "A successful exact-source Full Validation in full mode on develop is required"
    )


def live_openai_release_run(actions: GitHubActions, source_sha: str) -> dict:
    """Require both current-attempt jobs and reports from one trusted live run."""
    failures = []
    try:
        workflow_id, runs = actions.workflow_runs(LIVE_OPENAI_WORKFLOW, source_sha)
        for run in runs:
            if not qualifying_run(
                run,
                workflow_id=workflow_id,
                source_sha=source_sha,
                events={"workflow_dispatch"},
            ):
                continue
            try:
                _verify_live_openai_attempt(actions, run, source_sha)
            except Exception as exc:
                failures.append(f"run {run.get('id')}: {exc}")
            else:
                return run
    except Exception as exc:
        failures.append(str(exc))
    detail = "; ".join(failures) or "No completed successful run on this SHA"
    raise RuntimeError(
        f"Run Live OpenAI release models ({LIVE_OPENAI_WORKFLOW}) on protected "
        f"develop at {source_sha} and rerun all matrix jobs if retrying. {detail}."
    )


def _verify_live_openai_attempt(
    actions: GitHubActions, run: dict, source_sha: str
) -> None:
    run_id = run["id"]
    attempt = run.get("run_attempt")
    if type(attempt) is not int or attempt < 1:
        raise RuntimeError("Missing or invalid workflow attempt")
    jobs = actions.run_jobs(run_id, attempt=attempt)
    artifacts = actions.run_artifacts(run_id)
    for model in LIVE_OPENAI_MODELS:
        name = f"Live release journey ({model}) / Real HA → EOAI → OpenAI tool continuation"
        selected = [job for job in jobs if job.get("name") == name]
        if len(selected) != 1 or any(
            selected[0].get(key) != value
            for key, value in {
                "status": "completed",
                "conclusion": "success",
                "head_sha": source_sha,
                "run_id": run_id,
                "run_attempt": attempt,
            }.items()
        ):
            raise RuntimeError(
                f"Missing successful matrix job for {model} in attempt {attempt}"
            )
        artifact_name = live_openai_artifact_name(source_sha, attempt, model)
        evidence = [item for item in artifacts if item.get("name") == artifact_name]
        if len(evidence) != 1:
            raise RuntimeError(
                f"Missing unique live report for {model} in attempt {attempt}"
            )
        report = actions.artifact_json(evidence[0], LIVE_OPENAI_REPORT)
        if not isinstance(report, dict) or any(
            report.get(key) != value
            for key, value in {
                "schema": LIVE_OPENAI_SCHEMA,
                "candidate_sha": source_sha,
                "checkout_sha": source_sha,
                "workflow_run_id": run_id,
                "workflow_run_attempt": attempt,
                "model": model,
                "api_mode": "responses",
                "job_status": "success",
            }.items()
        ):
            raise RuntimeError(f"Stale or mismatched live report for {model}")
        if report.get("status") != "success":
            raise RuntimeError(f"Live report for {model} does not record success")
        journeys = report.get("journeys")
        required_journeys = live_openai_journeys("release")
        if not isinstance(journeys, dict) or set(journeys) != set(required_journeys):
            raise RuntimeError(f"Incomplete live journey report for {model}")
        for name in required_journeys:
            journey = journeys[name]
            if not isinstance(journey, dict) or journey.get("status") != "success":
                raise RuntimeError(f"Live journey {name} did not pass for {model}")
    if any(
        job.get("conclusion") == "skipped"
        and job.get("name") not in OPTIONAL_LIVE_CAMERA_JOBS
        for job in jobs
    ):
        raise RuntimeError("Live workflow attempt contains a skipped job")


def certify(actions: GitHubActions, source_sha: str) -> dict[str, str]:
    """Return evidence URLs or fail closed with the missing check classes."""
    if not valid_sha(source_sha):
        raise RuntimeError("Release source must be one full immutable commit SHA")
    evidence = {}
    missing = []
    try:
        live = live_openai_release_run(actions, source_sha)
        evidence[LIVE_OPENAI_WORKFLOW] = live["html_url"]
    except RuntimeError as exc:
        missing.append(str(exc))
    try:
        cohort = full_validation_cohort(actions, source_sha)
        checks, sdk_history = release_optional_checks(actions.get, source_sha)
    except Exception as exc:
        missing.append(str(exc))
        cohort = {}
    for filename in sorted(release_workflow_names(REQUIRED_WORKFLOWS, checks)) if cohort else ():
        run = cohort[filename]
        validation_errors = []
        scoped_jobs = required_release_jobs(filename, checks)
        if filename in {
            *SPECIALIST_CERTIFICATION_WORKFLOWS,
            "enhanced-stress.yml",
            "upgrade-acceptance.yml",
            "openai-sdk-compatibility.yml",
            "official-ha-container.yml",
        } or scoped_jobs:
            try:
                jobs = actions.run_jobs(run["id"], attempt=run["run_attempt"])
                successful = {
                    job.get("name")
                    for job in jobs
                    if job.get("conclusion") == "success"
                }
                if missing_jobs := scoped_jobs - successful:
                    raise RuntimeError("Required successful jobs absent: " + ", ".join(sorted(missing_jobs)))
                artifacts = actions.run_artifacts(run["id"]) if filename not in {"real-ha.yml", "ha-browser-compatibility.yml"} else []
                errors = []
                if filename in SPECIALIST_CERTIFICATION_WORKFLOWS:
                    collect_specialist(
                        actions, artifacts, jobs, filename, source_sha, run
                    )
                elif filename == "enhanced-stress.yml":
                    selected = [
                        item
                        for item in artifacts
                        if item["name"].startswith("certification-index-")
                    ]
                    if len(selected) != 1:
                        raise RuntimeError(
                            "Exactly one final enhanced certificate is required"
                        )
                    errors = enhanced_release_errors(
                        actions.artifact_json(selected[0], "certification-final.json"),
                        source_sha,
                        full_process_recovery=FULL_PROCESS_RECOVERY in checks,
                    )
                elif filename == "official-ha-container.yml":
                    architectures = {
                        "amd64": ("x86_64", "amd64"),
                        "arm64": ("aarch64", "arm64"),
                    }
                    for arch, (machine, image_arch) in architectures.items():
                        job_name = f"Official HA Container runtime ({arch})"
                        if job_name not in successful:
                            errors.append(
                                f"Required successful architecture lane absent: {job_name}"
                            )
                        selected = [
                            item
                            for item in artifacts
                            if item["name"] == f"official-ha-container-{arch}-evidence"
                        ]
                        if len(selected) != 1:
                            errors.append(
                                f"Exactly one official HA Container {arch} evidence artifact is required"
                            )
                            continue
                        errors.extend(
                            official_container_errors(
                                actions.artifact_json(
                                    selected[0], "certification.json"
                                ),
                                source_sha,
                                expected_machine=machine,
                                expected_image_arch=image_arch,
                            )
                        )
                elif filename in {"upgrade-acceptance.yml", "openai-sdk-compatibility.yml"}:
                    kind = "upgrade" if filename == "upgrade-acceptance.yml" else "sdk"
                    if kind == "upgrade":
                        lanes, latest_sha = release_upgrade_policy(actions.get, source_sha)
                    else:
                        lanes = SUPPORTED_SDK_LANES if sdk_history else RELEASE_SDK_LANES
                        latest_sha = None
                    if kind == "sdk" and (missing_manifests := SDK_MANIFEST_JOBS - successful):
                        errors.append("Required SDK manifest checks absent: " + ", ".join(sorted(missing_manifests)))
                    for lane in lanes:
                        name = (
                            f"{lane} to develop"
                            if kind == "upgrade"
                            else f"SDK wire contract / {lane}"
                        )
                        if name not in successful:
                            errors.append(
                                f"Required successful matrix lane absent: {name}"
                            )
                        selected = [
                            item
                            for item in artifacts
                            if item["name"] == f"{kind}-evidence-{lane}"
                        ]
                        if len(selected) != 1:
                            errors.append(
                                f"Exactly one {kind} envelope is required for {lane}"
                            )
                            continue
                        envelope = actions.artifact_json(selected[0], "workflow-evidence.json")
                        errors.extend(matrix_envelope_errors(envelope, source_sha, kind, lane))
                        if kind == "upgrade" and lane == "latest" and envelope.get("upgrade_source_sha") != latest_sha:
                            errors.append("Latest upgrade evidence used a different published source")
                    # The HA dev SDK lane is deliberately advisory beyond the
                    # reviewed supported ceiling; it cannot replace a supported lane.
                if errors:
                    raise RuntimeError("; ".join(errors))
            except Exception as exc:
                validation_errors.append(f"run {run['id']}: {exc}")
        if not validation_errors:
            evidence[filename] = run["html_url"]
        else:
            detail = (
                "complete heavy Enhanced nightly"
                if filename == "enhanced-stress.yml"
                else "successful workflow run"
            )
            suffix = (
                f"; evidence validation errors: {', '.join(validation_errors)}"
                if validation_errors
                else ""
            )
            missing.append(f"{filename}: expected {detail} on this exact SHA{suffix}")
    if missing:
        raise RuntimeError(
            f"Release source {source_sha} is not certified:\n- "
            + "\n- ".join(missing)
            + "\nA passing ancestor or another branch's latest run is insufficient."
        )
    return evidence


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--sha", required=True)
    args = parser.parse_args()
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        parser.error("GH_TOKEN or GITHUB_TOKEN is required")
    try:
        evidence = certify(GitHubActions(args.repository, token), args.sha)
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"Release source {args.sha} has exact-SHA certification:")
    for filename, url in evidence.items():
        print(f"- {filename}: {url}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
