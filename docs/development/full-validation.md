# Full validation

Use **quick** for a preflight. Use **full** when you need programme
certification. Both modes select the same tests for the same changes. A
quick run can take almost as long as a full run. Only full mode dispatches
`nightly-programme.yml` after the selected tests succeed.

```sh
gh workflow run full-validation.yml --ref BRANCH -f mode=quick
gh workflow run full-validation.yml --ref BRANCH -f mode=full -f seed=42 -f ha_dev_sha=FULL_SHA
```

Replace `BRANCH` with the branch to test. For a release, select `develop`.
Omit `ha_dev_sha` to resolve Home Assistant Core dev once for the run, or
supply its full commit ID to reproduce a result. The seed controls the
Enhanced stress inputs. The stable HA version used for certification comes
from the Enhanced certification artifact for this run.

## What runs

The parent selects **15 to 23 test workflows**. The result summary shows
the chosen upgrade and SDK coverage, conditional checks inside and outside
this run, and links to the children. Selection compares the candidate
with the latest published release. A PR has its own comparison and
[selection policy](actions-policy.md).

- `ci/validation_inventory.py` lists the test workflows. Eight depend on
  the changed paths. The scheduled mutation workflow runs separately.
- `ci/release_scope.py` selects those eight workflows and controls external
  Recorder databases, cross-engine handoff, the breadth of process recovery
  and upcoming HA coverage, and intermediate SDK versions.
- `ci/upgrade_policy.py` selects the latest release alone or adds the
  historical migration versions. If the file comparison reaches GitHub's
  300-file limit, the parent includes all conditional checks, historical
  upgrades and intermediate SDKs.
- Enhanced uses the heavy `release` selection in `ci/actions_schedule.py`.
  It includes the live-transition and core parts of feature-crossroads.
  The two planner proofs, large installations and long-lifetime processes
  have separate coverage.

## Running additional checks

To check both the reload and uninterrupted processes through the real
upload deadline, use the weekly timing profile. To stress a populated
system, run the large-installation campaign on the same commit.

```sh
gh workflow run enhanced-stress.yml --ref BRANCH -f campaign=long-lifetime -f intensity=heavy -f lifetime_profile=weekly -f seed=42
gh workflow run enhanced-stress.yml --ref BRANCH -f campaign=large-installation -f intensity=heavy -f seed=42
```

The shorter `full-validation` **timing profile** belongs to the manual
Enhanced workflow. It advances the upload scheduler clock for one cleanup
check. Neither Full Validation mode dispatches the lifetime tests. See
[Enhanced acceptance](enhanced-stress.md) for timings and assertions.

Generator proofs, latency diagnostics, race amplification, mutation and
iOS Companion acceptance run independently. Live OpenAI acceptance calls
paid external providers and requires its own separate run. See
[Release certification](release-certification.md) for the other release
requirements.

## Overall result

The **Full validation result** job creates an isolated
`full-validation-RUN-ATTEMPT` branch, dispatches all selected children and waits
for their terminal results. The parent remains running while tests run. It
turns green only when every selected workflow succeeds, including programme
certification in full mode. Failed launches, failed tests, cancellations and
unavailable child status fail the parent. Its summary links every child and
shows the selected scope. The parent fails if it exceeds six hours.

The parent uploads the completed `full-validation-cohort` proof used by release
certification. Temporary refs are removed after completed cohorts. The hourly
cleanup workflow also removes refs from cancelled attempts once the cancellation
is at least an hour old and every workflow on the branch has finished. It verifies
the ref still points to the cancelled attempt's commit. Quick runs never authorize
a release.

Fixture metadata is read in batches of eight while newest-compatible selection
and metadata-error handling remain ordered. Programme certification collects up
to four independent workflows concurrently and retains all evidence checks.
The coordinator polls final programme certification every five seconds, retaining
30-second polling for test workflows and after status-read errors. This avoids
extra API traffic while long test workflows, including cold native builds, run.

`full-validation-collect.yml` remains available to recover older asynchronous
cohorts. It identifies the parent by its workflow path, since a generated run
title is not the workflow name. Recovery publishes the **Full validation
results** check, a result table and a terminal artifact. Unsuccessful validation
also fails the collector job. The listener must be on the default branch for
automatic completion callbacks. Use the dispatch run ID to recover a missing result.

```sh
gh workflow run full-validation-collect.yml -f parent_run_id=DISPATCH_RUN_ID
```

## Recovering from transient setup failures

Leave the parent running. In both modes it retries transient GitHub reads,
and the fixture and HA OS resolvers retry temporary network failures. The
HA OS image download also retries rate limits before disk preparation.

If the stable test version lookup for side-by-side isolation, HA OS release
lookup or HA OS image download still reports a transient failure, the
parent can request **one more attempt of that child**. It checks the
first attempt for a single failed job, the specific setup step and a
successful transient-failure marker. Other children keep their results.
The summary links both attempts and the cohort records the exact attempt
used for certification.

Test failures, cancellations, missing evidence and unexpected attempts
do not qualify. If the parent finishes red, inspect the failed step and
start a new cohort after resolving the cause. Do not manually rerun
children or combine results across cohorts. A manual rerun changes the
recorded provenance.

## Test ownership and cadence

Weekly Enhanced coverage retains generated configurations exercised through real
HA and the SDK, plus the cheap field/enum classification smoke test. The full
fixed-seed generator completeness/reproducibility proofs run weekly, on PRs
that change their inputs, and on explicit dispatch.
They run once, independently of the normal/heavy campaign multiplier.

`ci/campaign_owners.json` assigns overlapping files to one same-environment
campaign. The reviewed execution contract assigns their semantic counters to
that owner too. Consult the map before running a specialist. For example, restore
recovery belongs to `persistence` and process-kill restart tests belong to
`process-chaos`.

The programme coverage guard preserves the pre-consolidation union of mandatory
cases and all semantic minimums. Different HA versions, browser engines, and
reload/uninterrupted lifetime processes remain separate coverage boundaries.
The Sunday Enhanced run includes both scheduled long-lifetime partitions and
runs the two heavy functions partitions. Manual Enhanced runs keep their
requested intensity. Targeted HA stable and dev compatibility runs daily.
**iOS Companion app acceptance** runs Mondays at 05:35 UTC on GitHub's
standard `xcode-27` runner and can also be dispatched manually. Build-only
warming remains available there with `warm_only=true`. **iOS Fast Avrea** is
a separate manual workflow using `avrea-macos-27-8-vcpu` and Avrea's exact
native bundle cache. Both workflows run the same iOS journey independently of
Full Validation and release certification.
