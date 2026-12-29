# Release certification

Run **Full Validation** in **full** mode and **Live OpenAI release models** on
the current `develop` SHA. After both succeed, dispatch **Release** from that
same `develop` commit with the intended `X.Y.Z` version. Full Validation selects its
[release checks](full-validation.md) from changes since the latest release.
It runs the heavy Enhanced release profile and both official Container
architectures. Android depends on the selected scope. iOS and long-lifetime
soaks run separately. Release verifies the selected evidence before preparing
a child commit that changes only the manifest and frontend version values. If the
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
job names alone are insufficient. The latest published release is always required. When
`ci/upgrade_policy.py` selects historical coverage, the run also needs
`6.8.3`, `6.8.2`, `6.7.0`, `6.5.0`, `6.3.1` and `6.2.0`. Each successful lane must publish exact-candidate evidence and the
actual released source version/commit. The existing 6.2.0 specialised Function
Tool omission remains documented in the workflow; its config-flow/Assist/browser
migration journeys remain mandatory.

The SDK checks always cover `2.21.0` and `3.60.0`. When `ci/release_scope.py`
selects intermediate versions, they also cover `2.45.0`, `3.10.0` and `3.26.0`.
Each selected version needs a successful job and an envelope identifying
the installed SDK and candidate commit. The tests use a compatible HA
release or pinned Core revision and enforce its dependency constraints.
They exercise the protocol offline.

The separate `ha-dev-sdk-early-warning` check is advisory. If HA pins an
incompatible SDK, its envelope records a skip and the pin conflict. A
skip provides no wire-test evidence. Other installation and test failures
fail the job. Review the workflow policy tests when changing SDK bounds,
tested versions or migration epochs. Missing or expired evidence requires
a new run on the exact candidate.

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

### Read the compatibility reports

Stable and development CI and the real HA public journeys load
`ci.pytest_ha_compatibility`. Download the `ha-compatibility.json` files
from the same revision, keeping each environment in a separate directory.
Compare them in upgrade order.

```bash
python ci/ha_surface.py oldest/ha-compatibility.json stable/ha-compatibility.json dev/ha-compatibility.json
```

For a local stable run from the repository root, use
`python -m pytest -p ci.pytest_ha_compatibility tests_real_ha/test_service_receipt_compatibility.py`.
Set `EOAI_HA_REPORT` to choose another output file. Use the dev runner with
its matching Core source for development checks. Its clean environment uses
Core's native fixtures exclusively. A prebuilt image without those fixtures
needs the live install path. Verify the environment again after the tests.

- **Source changes.** Compare imports and locations, callable signatures,
  declared fields, slots and the availability of the monitored names. Each
  change points to a real HA test file. A missing optional helper can be
  normal on older versions. Read the upstream change and rerun the affected
  tests. A signature comparison cannot detect changed behavior on its own.
  Check compiled English and German translations separately when the
  assertion depends on localized state text. Run
  `test_device_prompt_uses_real_cold_ha_translation_and_units` on a build
  with these files installed. Its prerequisite check reports missing files
  before comparing text. In `test_targeted_history_and_prompt.py` the
  separate `test_missing_translations_preserve_raw_state_and_units` checks
  the real loader on a bare development build and a failed cold load on
  a build that has translations.
- **SDK.** Check the installed version against the EOAI manifest, Core
  constraints and the built-in OpenAI Conversation manifest. A conflict
  fails the run. Review any missing constraint. At the maximum supported
  version, test the next pin in a clean environment with both installation
  orders and the SDK wire tests before changing the bound.
- **Warnings.** Reports group deprecations by reported site, category and
  expected removal version where available. They omit warning messages.
  Check the actual call chain, since the warning's stack level can point to
  the caller. A deprecation attributed to the component fails the run.
  There are no standing exceptions. Any proposed temporary exception should
  name the exact site, maintainer, follow-up and expiry, with a failing test
  at expiry. Keep dependency warnings visible for review.
- **Released behavior.** Test the last published tag and the candidate
  against the same updated Core in separate test homes. Record both SHAs
  and dependency sets. Check the actual data returned, on-disk files,
  service count and next turn, even when setup succeeds. If the released
  requirements cannot install, record that failure separately from any
  diagnostic run with substituted dependencies.

### Keep the compatibility tests representative

- `tests/fixtures/persistence/ha_2026_7/README.md` reproduces the older
  Store, Energy, Recorder, transfer and SDK examples. Run
  `tests_real_ha/test_historical_state_compatibility.py` against those
  unchanged files. When a format changes, add the new producer separately.
  Preserve recovery evidence for unreadable and newer files.
- Keep service registration details in `ha_service_compat.py`. Compare a
  normal HA call and a prepared call using the same selectors, permissions
  and starting state. Check recipients, raw service events, schema output,
  caller, scheduling, response and number of effects. Test unknown wrappers,
  exclusions and replacement while an authorization check is pending.
  A new handler cannot inherit another registration's permission. Replace
  the delegated switch service as well as the top-level service and repeat
  with a wrapper that preserves the callable name.
- Keep receipt interpretation in `effect_summary.py`. The caller decides
  which effects count, including whether lookups belong in speech. The
  summary counts recorded outcomes. It grants no permission to dispatch,
  infer a physical result or repeat an action. Preserve separate checks for
  cancellation, partial and unconfirmed effects and for no recorded effects.

### Release compatibility card

Include a short card in the release notes using evidence from the exact
candidate. Distinguish emulator checks from physical device checks.
Mark missing combinations as untested.

| Field | What to include |
| --- | --- |
| Build | Public tag, tested source SHA, packaged SHA and link to checks |
| Home Assistant | Minimum and stable releases exercised, intermediate versions, development SHA and frontend versions |
| Provider | Supported SDK range, installed pins, tested API formats and unsupported endpoints or features |
| Mobile | Android and iOS app versions or commits, OS and device type, navigation and save results |
| Visible changes | Previous and current control labels, defaults that changed and where to find the setting |
| Data and rollback | Files converted by Core or EOAI, last compatible reader, backup needed before upgrading and how to resume pending work |

The development manifest can trail the published version. Check the target
against the latest published release before preparing a candidate. The
Release workflow rejects an equal or older public version. A development
branch test alone cannot certify a release.

### Optional local beta notes

Participants can record these measurements locally without sharing prompts,
images or raw diagnostics. Use one row per test mode and version. Include a
test count, the failure stage and the number of incomplete attempts. Use the
same start and stop points before and after the change.

| Measure | Record |
| --- | --- |
| First working reply | Time from starting setup to a usable answer, successful setups and attempts |
| Tool setup | Supported tools configured without editing YAML out of supported tools attempted |
| First useful speech | Time from the end of the spoken request to the first useful audible words, speech successes and attempts |
| Unclear writes | Unconfirmed or ambiguous results out of requested writes, with the last known step |
| Upgrades | Upgrades requiring manual recovery out of attempted upgrades, with the recovery needed |

Count unintended repeat actions separately. The acceptance target is zero.
Stop the experiment and preserve the sequence if one occurs. For a support
request, review the limited preview in **Diagnostics** before copying it.

## Performance regression contracts

The browser suite checks Overview, configuration load, and save with 1 and 50
agents. It limits management round trips, duplicate asset requests, and
unrelated validation or agent refresh work. The Python management catalog test
uses 50 agents and asserts zero Store loads and tool validations during initial
navigation. The frontend build checks the production JS, CSS and entry sizes.
`ci/check_frontend_bundle.py` also verifies each gzip file, counts resources
and follows the management entry's static imports and each lazy import.
Measure cold page loads separately with the same route checks on both builds.
Compare both run orders and keep the sample count and failures. Shared
runners can vary in speed. The large-installation nightly records setup,
population, backup and per-Assist
timings and asserts one model handler call per public turn through its tool and
Request Rule-heavy fixture.

## Production incident regression rule

Every reproducible user-reported production defect should, where practical,
become a permanent anonymized regression test. Reproduce the original
configuration, HA state, action sequence, and user-visible failure first;
strip private data from the fixture; verify the test fails on the buggy behavior;
then fix production code and retain the test. Prefer a realistic public journey
over a narrowly mocked unit case when feasible.

## Publish and verify the two guides

Announce the [provider action migration](../services.md) during the preview
period. Allow automation owners to test replacement credentials on their
current version. For intentional key reuse, pause the automation before
upgrading, add the approved origin after installing the update and test
before re-enabling it. Older versions do not recognize the approval field.
Do not publish while affected installations are relying on silent reuse.

Before tagging, check that the tag matches the packaged manifest, include upgrade
and backup instructions, and test that important settings survive a restart.
Keep the documentation workflow on the default branch and the preview on
`develop`. The Release workflow requests a Documentation run on `develop`
after either automated or manual stable publication. The GitHub Pages
environment can remain restricted to `develop`.

1. After publishing a stable release, open **Actions → Documentation**.
   Confirm that the run resolves the intended GitHub latest release. It uses
   the tagged pages and navigation at the root and builds the development
   preview from `develop`. Prereleases do not replace the stable guide.
2. If the event did not start a build, publication was blocked, or a release
   changed during the build, select **Run workflow**, choose **develop** and
   enable **Refresh both public guides**. Leave it off for a test build.
   This also covers releases made by automation that cannot trigger a new run.
3. Check that the deployment succeeded. Open the Pages URL in the run summary.
   Verify the release number, follow **Open the development preview**, check
   the preview label and follow the link back to the release. Repeat on a
   shared topic. Record the run and both URLs in the release checklist.
4. If the labels are wrong, check the latest release, manifest and Pages
   permissions before repeating the refresh. Keep the release checklist open
   until both guides match. Do not edit the deployed HTML directly.
