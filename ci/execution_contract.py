"""Reviewed nightly case contract; missing evidence always fails closed."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from functools import lru_cache
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "tests_stress/nightly_execution_contract.json"
LIFETIME_PROFILES = {
    "full-validation": {
        "window_seconds": 80,
        "retention_interval": 30,
        "expiry_clock": "controlled",
        "elapsed_seconds": 630,
        "idle_seconds": 500,
        "retention_callbacks": 18,
    },
    "weekly": {
        "window_seconds": 150,
        "retention_interval": 60,
        "expiry_clock": "real",
        "elapsed_seconds": 1200,
        "idle_seconds": 1000,
        "retention_callbacks": 20,
    },
}
def lifetime_errors(item, expected_profile=None):
    profile = item.get("lifetime_profile")
    if not isinstance(profile, str) or profile not in LIFETIME_PROFILES:
        return ["long-lifetime: missing or unknown soak profile"]
    if expected_profile is not None and profile != expected_profile:
        return [f"long-lifetime: {profile!r} profile, expected {expected_profile!r}"]
    measurements = item.get("lifetime_measurements", {})
    if not isinstance(measurements, dict) or set(measurements) != {"reload", "uninterrupted"}:
        return ["long-lifetime: both soak partitions must have measurements"]
    settings = LIFETIME_PROFILES[profile]
    errors = []
    for partition, row in measurements.items():
        if not isinstance(row, dict):
            errors.append(f"long-lifetime / {partition}: missing soak measurements")
            continue
        if (
            row.get("profile") != profile
            or row.get("expiry_clock") != settings["expiry_clock"]
            or row.get("retention_interval") != settings["retention_interval"]
        ):
            errors.append(f"long-lifetime / {partition}: measured timing profile differs")
        if type(row.get("reloads")) is not int or row["reloads"] != (4 if partition == "reload" else 0):
            errors.append(f"long-lifetime / {partition}: incorrect reload count")
        minimums = {
            **{name: settings[name] for name in ("elapsed_seconds", "idle_seconds", "retention_callbacks")},
            "windows": 9,
            "workload_rounds": 41,
            "expired_transfer_reclaims": 1,
            "final_healthy_requests": 1,
        }
        for name, minimum in minimums.items():
            value = row.get(name)
            if type(value) is not int or value < minimum:
                errors.append(f"long-lifetime / {partition}: {name}={value}, required minimum {minimum}")
    return errors


def python_selections(workflow=None):
    text = (workflow or ROOT / ".github/workflows/enhanced-stress.yml").read_text(
        encoding="utf-8"
    )
    selections = {}
    for campaign, partition, paths in re.findall(
        r"^ +([a-z-]+)(?::([a-z-]+))?\) TEST_PATHS=\(([^)]+)\)", text, re.M
    ):
        if partition:
            selections.setdefault(campaign, []).extend(paths.split())
        else:
            selections[campaign] = paths.split()
    jobs = {
        "lifecycle-matrix": "ha-lifecycle-matrix",
        "browser": "browser",
        "browser-firefox": "browser-engines",
        "browser-webkit": "browser-engines",
    }
    for campaign, job in jobs.items():
        section = text.split(f"\n  {job}:\n", 1)[1]
        section = re.split(r"\n  [a-z-]+:\n", section, maxsplit=1)[0]
        selections[campaign] = sorted(
            set(
                re.findall(
                    r"tests(?:_stress|_real_ha)?/[A-Za-z0-9_./-]+\.py(?:::[A-Za-z0-9_]+)?",
                    section,
                )
            )
        )
    # Each engine job collects its own handoff parameter. The independently
    # reviewed catalog still requires both parameters across the two jobs.
    handoff = "tests_real_ha/test_browser_cross_engine_handoff_acceptance.py"
    for engine in ("firefox", "webkit"):
        campaign = f"browser-{engine}"
        selections[campaign] = sorted(
            [selector for selector in selections[campaign] if selector != handoff]
            + [
                f"{handoff}::test_cross_browser_state_handoff_survives_true_ha_restart[{engine}]"
            ]
        )
    lifecycle_runner = (ROOT / "ci/run_ha_lifecycle_contract.sh").read_text(
        encoding="utf-8"
    )
    selections["lifecycle-matrix"] = sorted(
        set(
            re.findall(
                r"tests(?:_stress|_real_ha)?/[A-Za-z0-9_./-]+\.py(?:::[A-Za-z0-9_]+)?",
                lifecycle_runner,
            )
        )
    )
    return selections


def selected(node, selector):
    return (
        node == selector
        or node.startswith(selector + "::")
        or node.startswith(selector + "[")
        or node.startswith(selector.rstrip("/") + "/")
    )


RELEASE_WEEKLY_ONLY_CASES = {
    "tests_stress/test_generated_valid_transitions.py::test_transition_seed_reproduces_and_changes_equivalent_paths",
    "tests_stress/test_generated_valid_transitions.py::test_transition_paths_cover_every_enterable_value_with_valid_aba_returns",
}

RELEASE_PROCESS_RECOVERY_CASES = (
    "tests_real_ha/test_immediate_tool_process_crash.py::test_immediate_tool_side_effect_is_not_replayed_after_process_crash",
    "tests_real_ha/test_store_write_process_crash.py::test_completed_store_write_survives_process_kill[memory]",
    "tests_real_ha/test_delayed_tool_process_restart.py::test_delayed_tool_survives_process_restart_and_never_replays_execution_boundary[exact-time]",
    "tests_stress/test_filesystem_process_recovery.py::test_booted_filesystem_recovers_after_hard_kill[publish]",
)
RELEASE_PROCESS_RECOVERY_MINIMUMS = {
    "process_terminations": 1,
    "filesystem_recovery_cases": 1,
    "filesystem_recovery_kills": 1,
}


@lru_cache(maxsize=32)
def _selected_cases(nodes: tuple[str, ...], selectors: tuple[str, ...]) -> frozenset[str]:
    """Reuse the reviewed selection across shards and independent evidence checks.

    Both inputs are snapshots. A changed selector or case list must invalidate
    the result even when a caller edits the same contract object in place.
    """
    return frozenset(node for node in nodes if any(selected(node, p) for p in selectors))


def expected_cases(contract, campaign, *, release=False, full_process_recovery=True):
    # The reviewed selector catalog is the independent obligation boundary.
    # Never infer it from the live workflow: narrowing a workflow selector must
    # leave the already-reviewed required cases intact.
    selectors = contract.get("selections", {}).get(campaign, [])
    python = set(_selected_cases(tuple(contract["pytest"]), tuple(selectors)))
    browser = set(contract.get("browser", {}).get(campaign, []))
    if release and campaign == "feature-crossroads":
        python -= RELEASE_WEEKLY_ONLY_CASES
    if release and campaign == "process-chaos" and not full_process_recovery:
        retained = (*RELEASE_PROCESS_RECOVERY_CASES, "tests_real_ha/test_restore_transaction_process_crash.py")
        python = {node for node in python if any(selected(node, path) for path in retained)}
    return python | browser


def check_execution(item, contract=None, *, lifetime_profile=None, release=False, full_process_recovery=True):
    contract = contract or json.loads(CONTRACT.read_text(encoding="utf-8"))
    campaign = item["campaign"]
    expected = expected_cases(
        contract, campaign, release=release, full_process_recovery=full_process_recovery
    )
    errors = []
    if campaign == "long-lifetime":
        errors.extend(lifetime_errors(item, lifetime_profile))
    if not expected:
        errors.append(f"{campaign}: no reviewed mandatory cases")
    by_node = defaultdict(list)
    for case in item.get("execution_cases", []):
        by_node[case["nodeid"]].append(case)
    allowances = contract.get("allowances", {})
    for node in sorted(expected):
        cases = by_node.get(node, [])
        allowance = allowances.get(node)
        if allowance and (
            not allowance.get("reason")
            or not allowance.get("review")
            or date.fromisoformat(allowance["expires"]) < date.today()
        ):
            errors.append(f"{node}: invalid/expired reviewed allowance")
            continue
        if not cases:
            errors.append(f"{node}: mandatory case absent")
            continue
        passed = any(
            case.get("collected")
            and case.get("executed")
            and case.get("outcome") == "passed"
            for case in cases
        )
        allowed = set(allowance.get("outcomes", [])) if allowance else set()
        if not passed and not (
            allowance
            and not allowance.get("requires_pass", True)
            and allowed
            and all(case.get("outcome") in allowed for case in cases)
        ):
            errors.append(
                f"{node}: mandatory case did not pass ({[case.get('outcome') for case in cases]})"
            )
        for case in cases:
            outcome = case.get("outcome")
            if outcome != "passed" and outcome not in allowed:
                errors.append(f"{node}: unexpected {outcome}")
    # Newly selected cases must be reviewed too. Reused fixture-only skip copies
    # are explicitly declared; absence of their required genuine pass still fails.
    for node in sorted(by_node.keys() - expected):
        reason = contract.get("fixture_only", {}).get(node)
        if not reason or any(
            case.get("outcome") != "skipped" for case in by_node[node]
        ):
            errors.append(f"{node}: collected case is not reviewed for {campaign}")
    minimums = contract.get("minimums", {}).get(campaign, {})
    if release and campaign == "process-chaos" and not full_process_recovery:
        minimums = RELEASE_PROCESS_RECOVERY_MINIMUMS
    for metric, minimum in minimums.items():
        value = item.get("measured_totals", {}).get(metric, 0)
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or value < minimum
        ):
            errors.append(f"{campaign}: {metric}={value}, required minimum {minimum}")
    return errors
