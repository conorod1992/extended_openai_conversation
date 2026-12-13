"""Reviewed non-live validation inventory and release selection rules."""

# These workflows own their environments and test selection. Keep this list in
# sync with test-bearing workflow_dispatch workflows; live API acceptance,
# release publishing, image publishing, supplementary race amplification,
# iOS acceptance, and maintenance are separate from this validation run.
TEST_WORKFLOWS = (
    # Dispatch the measured critical paths before spending time discovering
    # shorter child runs. Release scope selects from this broader inventory.
    ("enhanced-stress.yml", {"campaign": "release", "intensity": "heavy"}),
    ("ci.yml", {}),
    ("frontend.yml", {}),
    ("real-ha.yml", {}),
    ("release-smoke.yml", {}),
    ("cross-browser-smoke.yml", {}),
    ("upgrade-acceptance.yml", {"from_version": "latest"}),
    ("frontend-backend-version-skew.yml", {}),
    ("ha-version-upgrade-acceptance.yml", {}),
    ("hacs-install-update-acceptance.yml", {}),
    ("deployment-recovery.yml", {}),
    ("side-by-side-isolation.yml", {}),
    ("ipv6-only-networking-acceptance.yml", {}),
    ("ha-browser-compatibility.yml", {"release_profile": True}),
    ("android-companion-app.yml", {}),
    ("mutation.yml", {"campaign": "contract-sensitivity"}),
    ("hacs.yaml", {}),
    ("haos-supervisor-vm-acceptance.yml", {}),
    ("official-ha-container.yml", {}),
    ("resource-constrained.yml", {}),
    ("deployment-architecture.yml", {}),
    ("docs.yml", {}),
    ("openai-sdk-compatibility.yml", {"release_profile": True}),
    ("version-check.yml", {}),
)
OPTIONAL_RELEASE_WORKFLOWS = frozenset({
    "android-companion-app.yml", "haos-supervisor-vm-acceptance.yml",
    "cross-browser-smoke.yml", "frontend-backend-version-skew.yml",
    "deployment-recovery.yml", "deployment-architecture.yml",
    "ipv6-only-networking-acceptance.yml", "resource-constrained.yml",
})
WEEKLY_ONLY_WORKFLOWS = frozenset({"mutation.yml"})

EXTERNAL_RECORDER = "external-recorder"
CROSS_ENGINE_HANDOFF = "cross-engine-handoff"
FULL_PROCESS_RECOVERY = "full-process-recovery"
FULL_UPCOMING_HA = "full-upcoming-ha"
OPTIONAL_RELEASE_CHECKS = OPTIONAL_RELEASE_WORKFLOWS | {
    EXTERNAL_RECORDER, CROSS_ENGINE_HANDOFF, FULL_PROCESS_RECOVERY, FULL_UPCOMING_HA,
}


def release_workflow_names(workflows, checks):
    return set(workflows) - WEEKLY_ONLY_WORKFLOWS - (OPTIONAL_RELEASE_WORKFLOWS - set(checks))


CERTIFICATION_WORKFLOW = "nightly-programme.yml"

# Every dispatched workflow that reads the moving HA Core dev branch must accept
# the same immutable source selected by Full Validation before dispatch begins.
HA_DEV_WORKFLOWS = frozenset(
    {
        "ci.yml",
        "real-ha.yml",
        "enhanced-stress.yml",
        "ha-browser-compatibility.yml",
        "openai-sdk-compatibility.yml",
    }
)
