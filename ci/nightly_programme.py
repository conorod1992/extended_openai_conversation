"""Certify required nightly evidence together for one immutable candidate."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path

from ci.candidate_evidence import check_candidate, valid_sha
from ci.compatibility_evidence import check_ha_environment
from ci.execution_contract import check_execution
from ci.release_certification import (
    HEAVY_CAMPAIGNS,
    MUTATION_CAMPAIGNS,
    RELEASE_SDK_LANES,
    REQUIRED_WORKFLOWS,
    SDK_MANIFEST_JOBS,
    SPECIALIST_CERTIFICATION_WORKFLOWS,
    SUPPORTED_SDK_HA_VERSIONS,
    SUPPORTED_SDK_LANES,
    UPGRADE_EPOCHS,
    GitHubActions,
    enhanced_release_errors,
    matrix_envelope_errors,
    official_container_errors,
    required_release_jobs,
)
from ci.release_scope import release_optional_checks
from ci.specialist_evidence import collect_specialist, specialist_errors
from ci.upgrade_policy import release_upgrade_policy
from ci.validation_inventory import (
    FULL_PROCESS_RECOVERY,
    OPTIONAL_RELEASE_CHECKS,
    release_workflow_names,
)

WORKFLOWS = REQUIRED_WORKFLOWS


def programme_errors(candidate_sha, stable_version, required, evidence, *, full_architecture=False, expected_ha_dev_sha=None, release=False, full_process_recovery=True):
    """Reject missing workflows, stale candidates and independently drifting HA."""
    errors = []
    if not valid_sha(candidate_sha) or not stable_version:
        return ["Programme requires an immutable candidate and resolved HA version"]
    if expected_ha_dev_sha is not None and not valid_sha(expected_ha_dev_sha):
        return ["Programme requires an immutable expected HA dev source"]
    if set(evidence) != set(required):
        errors.append("Required nightly workflow inventory differs from evidence")
    dev_sources = set()
    for workflow, row in evidence.items():
        run = row["run"]
        if run.get("head_sha") != candidate_sha or run.get("status") != "completed" or run.get("conclusion") != "success":
            errors.append(f"{workflow}: missing successful exact-candidate run")
        if workflow == "deployment-architecture.yml":
            proofs = row.get("isolated", [])
            if {proof.get("machine") for proof in proofs} != {"x86_64", "aarch64"} or len(proofs) != 2:
                errors.append("Isolated runtime requires both native architecture proofs")
            for proof in proofs:
                if proof.get("candidate_sha") != candidate_sha or proof.get("passed") is not True or proof.get("homeassistant") != stable_version:
                    errors.append("Isolated runtime candidate/environment/result differs")
                if set(proof.get("phases", [])) != {"seed", "recover", "recover-recorder-first", "recover-provider-first", "auth"}:
                    errors.append("Isolated runtime cold-start evidence is incomplete")
        if workflow in SPECIALIST_CERTIFICATION_WORKFLOWS:
            errors += specialist_errors(row.get("specialist", {}), workflow, candidate_sha, run)
        if workflow == "official-ha-container.yml":
            proofs = row.get("official", {})
            expected = {"amd64", "arm64"} if full_architecture else {"amd64"}
            if not isinstance(proofs, dict) or not expected <= set(proofs) or set(proofs) - {"amd64", "arm64"}:
                errors.append("Official HA Container architecture evidence is missing")
            else:
                for arch, proof in proofs.items():
                    errors += [f"{workflow}/{arch}: {error}" for error in official_container_errors(
                        proof, candidate_sha, expected_machine="x86_64" if arch == "amd64" else "aarch64", expected_image_arch=arch)]
                    if proof.get("homeassistant") != stable_version:
                        errors.append("Official HA Container did not exercise resolved stable HA")
        for envelope in row.get("envelopes", []):
            if envelope.get("status") != "success":
                errors.append(f"{workflow}: unsuccessful evidence envelope")
            errors += [f"{workflow}: {error}" for error in check_candidate(envelope, candidate_sha, execution=bool(envelope.get("execution_runs")) or (release and workflow == "real-ha.yml"))]
            if workflow == "openai-sdk-compatibility.yml":
                lane = envelope.get("lane")
                intended_ha = SUPPORTED_SDK_HA_VERSIONS.get(lane)
                if intended_ha is None:
                    errors.append(f"{workflow}: unreviewed SDK lane {lane}")
                else:
                    errors += matrix_envelope_errors(envelope, candidate_sha, "sdk", lane)
                    if not valid_sha(intended_ha):
                        errors += [f"{workflow}: {error}" for error in check_ha_environment(envelope, version=intended_ha)]
            elif envelope.get("ha_point") not in {"oldest", "dev"}:
                errors += [f"{workflow}: {error}" for error in check_ha_environment(envelope, version=stable_version)]
            elif envelope.get("ha_point") == "dev":
                source = envelope.get("environment", {}).get("homeassistant_source_commit")
                if not valid_sha(source):
                    errors.append(f"{workflow}: missing immutable HA dev source")
                dev_sources.add(source)
            else:
                minimum = json.loads((Path(__file__).resolve().parents[1] / "hacs.json").read_text(encoding="utf-8"))["homeassistant"]
                errors += check_ha_environment(envelope, version=minimum)
            if envelope.get("execution_runs"):
                errors += [f"{workflow}: {error}" for error in check_execution(
                    envelope, release=release, full_process_recovery=full_process_recovery
                )]
        if release and workflow == "real-ha.yml":
            journeys = [(item.get("ha_point"), item.get("campaign")) for item in row.get("envelopes", [])]
            if sorted(journeys) != [("dev", "public-version-journeys"), ("oldest", "minimum-ha-features"), ("stable", "public-version-journeys")]:
                errors.append("Real HA release evidence must include all three compatibility points")
        if workflow in {"enhanced-stress.yml", "upgrade-acceptance.yml", "openai-sdk-compatibility.yml", "ha-browser-compatibility.yml"} and not row.get("envelopes"):
            errors.append(f"{workflow}: missing required source/environment-bound artifacts")
    if len(dev_sources) > 1:
        errors.append("Nightly workflows exercised different HA dev snapshots")
    if expected_ha_dev_sha is not None and dev_sources != {expected_ha_dev_sha}:
        errors.append("Nightly HA dev evidence differs from the pinned validation source")
    return errors


def collect(actions, candidate_sha, *, validation_ref=None, scope=None):
    """Read independent workflows concurrently; retain every evidence check."""
    upgrade_policy = release_upgrade_policy(actions.get, candidate_sha) if validation_ref else (UPGRADE_EPOCHS, None)
    checks, sdk_history = scope or (
        release_optional_checks(actions.get, candidate_sha) if validation_ref
        else (OPTIONAL_RELEASE_CHECKS, True)
    )
    workflows = release_workflow_names(WORKFLOWS, checks) if validation_ref else WORKFLOWS
    sdk_lanes = SUPPORTED_SDK_LANES if sdk_history else RELEASE_SDK_LANES
    with ThreadPoolExecutor(max_workers=4) as pool:
        pending = [
            pool.submit(_collect_workflow, actions, candidate_sha, workflow, validation_ref, upgrade_policy, sdk_lanes, checks)
            for workflow in WORKFLOWS if workflow in workflows
        ]
        # Ordered results keep the certificate deterministic; any read or
        # validation error still rejects the complete programme.
        rows = [result.result() for result in pending]
    return dict(row for row in rows if row is not None)


def _collect_workflow(actions, candidate_sha, workflow, validation_ref, upgrade_policy=(UPGRADE_EPOCHS, None), sdk_lanes=SUPPORTED_SDK_LANES, checks=OPTIONAL_RELEASE_CHECKS):
    workflow_id, runs = actions.workflow_runs(workflow, candidate_sha)
    candidates = [run for run in runs if run.get("workflow_id") == workflow_id and run.get("head_sha") == candidate_sha and run.get("status") == "completed" and run.get("conclusion") == "success" and run.get("event") in {"push", "schedule", "workflow_dispatch"} and (not validation_ref or run.get("head_branch") == validation_ref)]
    if not candidates:
        return None
    run = candidates[0]
    scoped_jobs = required_release_jobs(workflow, checks) if validation_ref else set()
    if scoped_jobs:
        successful = {
            job.get("name") for job in actions.run_jobs(run["id"], attempt=run["run_attempt"])
            if job.get("conclusion") == "success"
        }
        if missing := scoped_jobs - successful:
            raise RuntimeError(f"{workflow}: required successful jobs absent: " + ", ".join(sorted(missing)))
    artifacts = actions.run_artifacts(run["id"])
    envelopes = []
    isolated = []
    official = {}
    specialist = None
    if workflow == "mutation.yml":
        jobs = actions.run_jobs(run["id"])
        successful = {
            job.get("name")
            for job in jobs
            if job.get("conclusion") == "success"
        }
        required = {
            f"Mutation campaign ({campaign})"
            for campaign in MUTATION_CAMPAIGNS
        }
        if not required <= successful:
            raise RuntimeError("Nightly mutation campaign inventory is incomplete")
    if workflow == "enhanced-stress.yml":
        indexes = [artifact for artifact in artifacts if artifact["name"].startswith("certification-index-")]
        if len(indexes) != 1:
            raise RuntimeError("Exactly one Enhanced index is required")
        index = actions.artifact_json(indexes[0], "certification-final.json")
        envelopes = index["jobs"]
        if validation_ref:
            errors = enhanced_release_errors(
                index, candidate_sha, full_process_recovery=FULL_PROCESS_RECOVERY in checks
            )
            if errors:
                raise RuntimeError("; ".join(errors))
        else:
            if index.get("passed") is not True or index.get("candidate_sha") != candidate_sha or index.get("selected") != "all" or index.get("execution_errors") or index.get("identity_errors"):
                raise RuntimeError("Enhanced programme evidence was rejected")
            required_campaigns = {*HEAVY_CAMPAIGNS, "browser", "browser-firefox", "browser-webkit", "lifecycle-matrix"}
            if not required_campaigns <= {item.get("campaign") for item in envelopes}:
                raise RuntimeError("Enhanced programme inventory is incomplete")
    elif workflow in {"upgrade-acceptance.yml", "openai-sdk-compatibility.yml"}:
        kind = "upgrade" if workflow == "upgrade-acceptance.yml" else "sdk"
        upgrade_lanes, latest_sha = upgrade_policy
        if kind == "sdk" and validation_ref:
            successful = {job["name"] for job in actions.run_jobs(run["id"]) if job.get("conclusion") == "success"}
            if SDK_MANIFEST_JOBS - successful:
                raise RuntimeError("Required SDK manifest checks are missing")
        for lane in upgrade_lanes if kind == "upgrade" else sdk_lanes:
            selected = [artifact for artifact in artifacts if artifact["name"] == f"{kind}-evidence-{lane}"]
            if len(selected) != 1:
                raise RuntimeError(f"Missing {kind} evidence for {lane}")
            envelope = actions.artifact_json(selected[0], "workflow-evidence.json")
            errors = matrix_envelope_errors(envelope, candidate_sha, kind, lane)
            if kind == "upgrade" and lane == "latest" and latest_sha and envelope.get("upgrade_source_sha") != latest_sha:
                errors.append("Latest upgrade evidence used a different published source")
            if errors:
                raise RuntimeError("; ".join(errors))
            envelopes.append(envelope)
    elif workflow == "real-ha.yml" and validation_ref:
        for point in ("oldest", "stable", "dev"):
            selected = [artifact for artifact in artifacts if artifact["name"] == f"ha-feature-compatibility-{point}"]
            if len(selected) != 1:
                raise RuntimeError(f"Missing Real HA compatibility evidence for {point}")
            envelopes.append(actions.artifact_json(selected[0], "certification.json"))
    elif workflow == "ha-browser-compatibility.yml":
        for point in ("oldest", "stable", "dev"):
            selected = [artifact for artifact in artifacts if artifact["name"] == f"ha-native-browser-{point}-chromium"]
            if len(selected) != 1:
                raise RuntimeError(f"Missing native browser evidence for {point}")
            envelopes.append(actions.artifact_json(selected[0], "certification.json"))
    if workflow == "deployment-architecture.yml":
        for architecture in ("x86_64-native", "arm64-native"):
            selected = [artifact for artifact in artifacts if artifact["name"] == f"isolated-deployment-{architecture}"]
            if len(selected) != 1:
                raise RuntimeError(f"Missing isolated runtime evidence for {architecture}")
            isolated.append(actions.artifact_json(selected[0], "certification.json"))
    if workflow in SPECIALIST_CERTIFICATION_WORKFLOWS:
        specialist = collect_specialist(actions, artifacts, actions.run_jobs(run["id"]), workflow, candidate_sha, run)
    if workflow == "official-ha-container.yml":
        jobs = actions.run_jobs(run["id"])
        for arch in ("amd64", "arm64"):
            selected = [artifact for artifact in artifacts if artifact["name"] == f"official-ha-container-{arch}-evidence"]
            if arch == "arm64" and not selected:
                continue
            if len(selected) != 1 or selected[0].get("expired") or selected[0].get("size_in_bytes", 1) <= 0:
                raise RuntimeError(f"Missing official HA Container evidence for {arch}")
            if not any(job.get("name") == f"Official HA Container runtime ({arch})" and job.get("conclusion") == "success" for job in jobs):
                raise RuntimeError(f"Official HA Container {arch} job did not succeed")
            official[arch] = actions.artifact_json(selected[0], "certification.json")
    return workflow, {
        "run": run,
        "envelopes": envelopes,
        "isolated": isolated,
        "official": official,
        "specialist": specialist,
    }

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--ha-version", required=True)
    parser.add_argument("--full-architecture", action="store_true")
    parser.add_argument("--validation-ref")
    parser.add_argument("--ha-dev-sha")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    actions = GitHubActions(os.environ["GITHUB_REPOSITORY"], os.environ["GH_TOKEN"])
    try:
        scope = release_optional_checks(actions.get, args.candidate) if args.validation_ref else (OPTIONAL_RELEASE_CHECKS, True)
        evidence = collect(actions, args.candidate, validation_ref=args.validation_ref, scope=scope)
        required = release_workflow_names(WORKFLOWS, scope[0]) if args.validation_ref else WORKFLOWS
        errors = programme_errors(args.candidate, args.ha_version, required, evidence, full_architecture=args.full_architecture, expected_ha_dev_sha=args.ha_dev_sha, release=bool(args.validation_ref), full_process_recovery=FULL_PROCESS_RECOVERY in scope[0])
    except (RuntimeError, OSError, ValueError, KeyError) as error:
        evidence, errors = {}, [str(error)]
    args.output.write_text(json.dumps({"candidate_sha": args.candidate, "ha_version": args.ha_version, "ha_dev_sha": args.ha_dev_sha, "passed": not errors, "errors": errors, "workflows": evidence}, indent=2) + "\n", encoding="utf-8")
    print("Programme certification: " + ("FAILED" if errors else "PASSED"), flush=True)
    for error in errors:
        print(f"- {error}", flush=True)
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
