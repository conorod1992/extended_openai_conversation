"""Reviewed complete, non-live release candidate validation inventory."""

# These workflows own their environments and test selection. Keep this list in
# sync with test-bearing workflow_dispatch workflows; live API acceptance,
# release publishing, image publishing, supplementary race amplification,
# iOS acceptance, and maintenance are separate from this validation run.
TEST_WORKFLOWS = (
    # Dispatch the measured critical paths before spending time discovering
    # shorter child runs. Preserve all lanes and their existing inputs.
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
OPTIONAL_RELEASE_PLATFORMS = frozenset({
    "android-companion-app.yml", "haos-supervisor-vm-acceptance.yml",
})


def release_workflow_names(workflows, platforms):
    return set(workflows) - (OPTIONAL_RELEASE_PLATFORMS - set(platforms))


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
