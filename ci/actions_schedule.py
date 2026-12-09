"""Select weekly and manually dispatched Enhanced work without weakening selected-case certification."""

from __future__ import annotations

import argparse
import json

RELEASE_PROFILE = "release"
ENHANCED_WEEKLY = "15 3 * * 0"
CAMPAIGNS = (
    "runtime",
    "lifecycle",
    "ai-task",
    "voice-intercom",
    "archive",
    "feature-crossroads",
    "setup",
    "backup",
    "backup-transfer",
    "persistence",
    "request-rules",
    "guest-security",
    "quiet-hours",
    "functions",
    "provider-resilience",
    "memory-knowledge",
    "large-installation",
    "chaos",
    "process-chaos",
    "long-lifetime",
)
RELEASE_CAMPAIGNS = tuple(
    name for name in CAMPAIGNS if name not in {"long-lifetime", "large-installation"}
)
PYTHON_CAMPAIGN_PARTITIONS = {
    "feature-crossroads": ("planner-seed", "planner-coverage", "live-transition", "core"),
    "process-chaos": ("restore", "process-recovery"),
}


def enhanced_plan(
    event: str, schedule: str = "", campaign: str = "all", intensity: str = "normal"
) -> dict:
    if event == "schedule":
        if schedule != ENHANCED_WEEKLY:
            raise ValueError("Unreviewed Enhanced schedule")
        return {
            "campaigns": list(CAMPAIGNS),
            "intensities": ["normal", "heavy"],
        }
    if event != "workflow_dispatch":
        raise ValueError("Enhanced must be scheduled or explicitly dispatched")
    campaign = campaign or "all"
    intensity = intensity or "normal"
    if intensity not in {"normal", "heavy", "all"}:
        raise ValueError("Unreviewed stress intensity")
    if campaign == "all-except-long-lifetime":
        campaigns = [name for name in CAMPAIGNS if name != "long-lifetime"]
    elif campaign == RELEASE_PROFILE:
        campaigns = list(RELEASE_CAMPAIGNS)
    elif campaign in {"all", "browser"}:
        campaigns = list(CAMPAIGNS)
    elif campaign == "browser-engines":
        campaigns = []
    elif campaign in {*CAMPAIGNS, "diagnostics"}:
        campaigns = [campaign]
    else:
        raise ValueError("Unreviewed stress campaign")
    return {
        "campaigns": campaigns,
        "intensities": ["normal", "heavy"] if intensity == "all" else [intensity],
    }


def campaign_partitions(
    campaign: str, intensity: str, *, release: bool = False
) -> tuple[str, ...]:
    if release and campaign == "feature-crossroads":
        return ("live-transition", "core")
    if campaign == "functions" and intensity == "heavy":
        return ("a", "b")
    return PYTHON_CAMPAIGN_PARTITIONS.get(campaign, ())


def python_matrix(plan: dict, *, scheduled: bool, release: bool = False) -> list[dict]:
    """Select Python jobs and partitions for the requested schedule or dispatch."""
    return [
        {"campaign": campaign, "intensity": intensity, "partition": partition}
        for campaign in plan["campaigns"]
        for intensity in plan["intensities"]
        if not (
            scheduled
            and (
                (campaign == "long-lifetime" and intensity == "heavy")
                or (campaign == "functions" and intensity == "normal")
            )
        )
        for partition in (
            ("reload", "uninterrupted")
            if campaign == "long-lifetime"
            else (campaign_partitions(campaign, intensity, release=release) or ("",))
        )
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", required=True)
    parser.add_argument("--schedule", default="")
    parser.add_argument("--campaign", default="all")
    parser.add_argument("--intensity", default="normal")
    args = parser.parse_args()
    plan = enhanced_plan(args.event, args.schedule, args.campaign, args.intensity)
    plan["python_matrix"] = python_matrix(
        plan, scheduled=args.event == "schedule", release=args.campaign == RELEASE_PROFILE
    )
    plan["persistence_matrix"] = [
        row for row in plan["python_matrix"] if row["campaign"] == "persistence"
    ]
    plan["lifetime_matrix"] = [
        row for row in plan["python_matrix"] if row["campaign"] == "long-lifetime"
    ]
    plan["python_matrix"] = [
        row
        for row in plan["python_matrix"]
        if row["campaign"] not in {"persistence", "long-lifetime"}
    ]
    # Offer the measured critical path first; actual starts still depend on
    # runner availability. Keep the original order of all other matrix rows.
    priority = {"large-installation": 0}
    plan["python_matrix"].sort(key=lambda row: priority.get(row["campaign"], 2))
    for key, value in plan.items():
        print(key + "=" + json.dumps(value, separators=(",", ":")))


if __name__ == "__main__":
    main()
