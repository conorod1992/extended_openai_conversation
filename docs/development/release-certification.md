# Release certification

Run **Full Validation** in **full** mode and **Live OpenAI release models** on
the current `develop` SHA. After both succeed, dispatch **Release** from that
same `develop` commit with the intended `X.Y.Z` version. Full Validation runs
all non-live acceptance workflows, complete historical upgrades, supported SDKs,
heavy Enhanced campaigns, native mobile journeys, and both architectures, then
certifies that cohort. The Enhanced evidence records the shorter Full Validation
soak profile and the timing and cleanup results from both partitions. Release
verifies that evidence before preparing a child
commit that changes only the manifest and frontend version values. If the
requested version is already tracked, Release tests the certified commit itself.
It runs Firefox/WebKit, upgrade, packaged-install, and cold-restart checks on
the final candidate and tags that commit. The bump lives on the release tag.
`develop` must still point to the certified source immediately before publishing.

**Live OpenAI release models** is independently dispatchable on protected
`develop` by the repository maintainer using the repository's `OPENAI_API_KEY`
secret. Certification needs both model jobs and all five journeys to pass in
one workflow attempt. If evidence expires or a provider outage leaves a result
inconclusive, dispatch again on the same candidate or rerun **all jobs** in the
live workflow. Evidence must come from the exact `develop` SHA used as the
release source.

If GitHub release creation fails after the tag is pushed, retry Release from
the same certified `develop` SHA with the same version. The workflow recreates
the same release commit and reuses the tag if it points to that commit and
GitHub has no release for the version.

For Scheduled Actions, retain the Real HA minimum and current compatibility
results, the process-restart cases, and the native HA whole-installation backup
restore result from that Full Validation cohort. The native action plan tests
cover both provider APIs, ambiguous write acknowledgements, authorization scope,
and the V1 queue reader's refusal of V2 storage. Preserve the `.storage` snapshot
before any integration rollback. A V1 reader leaves a V2 queue intact and
unavailable. Reinstall a V2-capable version to resume its pending work, or restore
the pre-upgrade HA snapshot if the rollback must run the V1 queue.

`ci/release_certification.py` requires a successful exact-source Full Validation
parent in full mode on `develop` and rechecks its recorded child run IDs and attempts. Children
must have succeeded on that parent's temporary candidate ref. The programme
certificate must refer to those same runs and pass environment and execution
checks. Cleanup of the temporary ref does not invalidate the recorded evidence.
A different candidate, missing workflow, expired artifact, or stale child attempt
fails closed. Certification uses the full-mode programme certificate and its
recorded child runs.

The gate also downloads and rechecks the enhanced final certificate, including
source-bound case ledgers, reviewed mandatory cases and semantic minimums. Green
job names alone are insufficient. Required upgrade lanes are `latest`, `6.8.2`,
`6.7.0`, `6.5.0`, `6.3.1` and `6.2.0`, using the existing released-payload migration
journeys. Each successful lane must publish exact-candidate evidence and the
actual released source version/commit. The existing 6.2.0 specialised Function
Tool omission remains documented in the workflow; its config-flow/Assist/browser
migration journeys remain mandatory.

Supported SDK lanes are `2.21.0`, `2.45.0`, `3.10.0`, `3.26.0` and `3.60.0`; these match the manifest's
reviewed floor and ceiling. Each needs a successful job and an envelope recording
that actual installed SDK on the candidate SHA. `ha-dev-sdk-early-warning` remains
advisory beyond that ceiling and cannot replace a supported lane. Each SDK lane selects a supported HA release whose Core constraints admit
that SDK; all SDK installs enforce those constraints. The advisory lane can
report "not run" when HA's exact SDK pin excludes its newer 3.x range. Its envelope
records `status: skipped` and the pin conflict, never a wire-test pass. Other dependency
or test failures still fail the advisory job. Supported lanes remain mandatory. These are offline
protocol tests; no live OpenAI calls are required. Workflow policy unit tests require
review when migration epochs, supported SDK lanes or manifest bounds change.
Expired/missing artifacts fail closed and require a fresh exact-source run.

Official Home Assistant Container certification is architecture-bound. The amd64
lane runs daily and the native ARM64 lane runs weekly; a manual dispatch runs
both. Release certification requires successful amd64 and ARM64 jobs plus their
separate exact-source evidence artifacts on the certified source SHA, so a recent run on
another commit or only one architecture cannot certify a release.

## Checking Home Assistant changes

The stable and development checks exercise three boundaries that a successful
startup alone cannot verify. Keep the following probes when changing HA fixtures.

- Read a synthetic Energy 1.5 file through HA's Energy manager. Check the
  migrated file and the owner, restricted and guest results separately. An
  empty result can mean that the reader no longer recognises the layout.
- Check both immediate Store overrides on disk after each write. HA can
  return a pending value on a subsequent load. For release testing also add
  a Memory and a Request Rule through management, stop HA and check them
  again on a fresh process. Try both orders of updating HA and EOAI.
- Interrupt a Responses stream between a completed call and the terminal
  event. Check the next SDK request in the same conversation. Core can
  queue deltas, so only check retained history after the consumer settles.
  A retained call needs its matching result. Discard incomplete provider
  identifiers and verify that no service ran for an unfinished round.

The fast development selection in `ci/run_ha_dev_compat_tests.sh` includes the
file and replay probes. Keep the release and HA upgrade workflows as separate
checks of populated installations.

# Performance regression contracts

The browser suite checks Overview, configuration load, and save with 1 and 50
agents. It limits management round trips, duplicate asset requests, and
unrelated validation or agent refresh work. The Python management catalog test
uses 50 agents and asserts zero Store loads and tool validations during initial
navigation. The frontend build reports the production JS, CSS, and entry sizes
and fails only after roughly 25–35% growth above the 2026-09-27 baseline.
These structural checks avoid shared-runner wall-clock gates; the existing
large-installation nightly records setup, population, backup, and per-Assist
timings and asserts one model handler call per public turn through its tool and
Request Rule-heavy fixture.

# Production incident regression rule

Every reproducible user-reported production defect should, where practical,
become a permanent anonymized regression test. Reproduce the original
configuration, HA state, action sequence, and user-visible failure first;
strip private data from the fixture; verify the test fails on the buggy behavior;
then fix production code and retain the test. Prefer a realistic public journey
over a narrowly mocked unit case when feasible.
