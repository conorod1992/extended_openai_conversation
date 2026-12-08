# Full validation

Manual validation defaults to **quick**. It runs the ordinary workflows and
heavy Enhanced campaigns, excluding long-lifetime soaks, generator proofs
and release certification. Use this mode while iterating. A successful quick
run cannot certify a release.

Select **full** explicitly for a settled release candidate. It runs both
long-lifetime partitions and the full generator proofs.
After all 27 test workflows pass, programme certification checks both official
Container architectures and the complete candidate-bound execution evidence.
The stable HA version comes from this cohort's Enhanced certification artifact.
HA dev is resolved once and passed to every dev consumer as an immutable SHA.

```sh
gh workflow run full-validation.yml -f mode=quick
gh workflow run full-validation.yml -f mode=full -f seed=42 -f ha_dev_sha=FULL_SHA
```

## Overall result

The **Full validation result** job creates an isolated
`full-validation-RUN-ATTEMPT` branch, dispatches all selected children and waits
for their terminal results. The parent remains running while tests run. It
turns green only when every selected workflow succeeds, including programme
certification in full mode. Failed launches, failed tests, cancellations and
unavailable child status fail the parent. Its summary links every child and
lists intentional quick-mode exclusions. The parent has a six-hour deadline;
a timeout cannot be mistaken for a passing validation.

The parent uploads the completed `full-validation-cohort` proof used by release
certification. Temporary refs are removed after completed cohorts. The hourly
cleanup workflow also removes refs from cancelled attempts once the cancellation
is at least an hour old and every workflow on the branch has finished. It verifies
the ref still points to the cancelled attempt's commit. Quick runs never authorize
a release.

Full mode dispatches Enhanced first, then gives both heavy lifetime
partitions up to ten minutes to start before dispatching the shorter workflows.
Enhanced likewise uses a separate lifetime matrix and a start observer before
releasing its remaining jobs. The observer waits for starts, not successful
completion. The 10–12 minute reload and uninterrupted soaks run concurrently
with the rest of validation. Quick, daily, and browser-only selections retain
their existing inventories and do not wait for unselected lifetime work.

This head start is a scheduling hint only. An unavailable status API or bounded
wait expiry releases all remaining tests. Reads use the recorded attempt and
candidate SHA. Completed failures also release the fan-out, while the existing
job-result, execution-inventory, environment, duration, and final certification
checks continue to reject missing or failed lifetime coverage. The legacy
asynchronous dispatcher leaves this scheduling hint to Enhanced itself.

Both lifetime variants retain nine resource windows, at least 41 workload rounds,
and the reload, cancellation, recovery, maintenance, and health checks. The
`full-validation` profile requires at least 630 elapsed seconds and 500 idle
seconds per process. A controlled clock advances the transfer scheduler to the
production 15-minute upload deadline in the penultimate window. The scheduled
callback must reclaim the upload before a fresh transfer and the final healthy
window. Certification records the profile and checks measurements from both
processes. The weekly Enhanced run still crosses the deadline in real time.

Fixture metadata is read in batches of eight while newest-compatible selection
and metadata-error handling remain ordered. Programme certification collects up
to four independent workflows concurrently and retains all evidence checks.
The coordinator polls final programme certification every five seconds, retaining
30-second polling for test workflows and after status-read errors. This avoids
extra API traffic while long test workflows, including cold native builds, run.

`full-validation-collect.yml` remains available to recover older asynchronous
cohorts. It identifies the parent by its workflow path, since a generated run
title is not the workflow name. Recovery publishes the **Full validation
results** check, a result table and a terminal artifact; unsuccessful validation
also fails the collector job. The listener must be on the default branch for
automatic completion callbacks. Missed callbacks can be recovered manually:

```sh
gh workflow run full-validation-collect.yml -f parent_run_id=DISPATCH_RUN_ID
```

Rerunning a child changes its provenance. Dispatch a new cohort instead of
silently replacing a recorded attempt.

## Test ownership and cadence

Daily Enhanced coverage retains generated configurations exercised through real
HA and the SDK, plus the cheap field/enum classification smoke test. The full
fixed-seed generator completeness/reproducibility proofs run weekly, on PRs
that change their inputs, on explicit dispatch, and in full candidate validation.
They run once, independently of the normal/heavy campaign multiplier.

`ci/campaign_owners.json` assigns overlapping files to one same-environment
campaign. The reviewed execution contract assigns their semantic counters to
that owner too. Standalone campaigns run their owned cases; consult this map
when selecting specialists (for example, restore recovery belongs to
`persistence`, process-kill restart tests to `process-chaos`).

The programme coverage guard preserves the pre-consolidation union of mandatory
cases and all semantic minimums. Different HA versions, browser engines, and
reload/uninterrupted lifetime processes remain separate coverage boundaries.
Long-lifetime partitions remain scheduled weekly. Enhanced runs functions at
normal intensity on Monday through Saturday and runs the two heavy functions
partitions on Sunday. Manual Enhanced runs keep their requested intensity.
**iOS Companion app acceptance** runs Mondays at 05:35 UTC on GitHub's
standard `xcode-27` runner and can also be dispatched manually. Build-only
warming remains available there with `warm_only=true`. **iOS Fast Avrea** is
a separate manual workflow using `avrea-macos-27-8-vcpu` and Avrea's exact
native bundle cache. Both workflows run the same iOS journey independently of
Full Validation and release certification.

Live OpenAI workflows remain separate because they call paid external providers.
See [Actions execution policy](actions-policy.md) for PR selection and cadence.
