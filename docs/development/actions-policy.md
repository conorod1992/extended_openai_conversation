# GitHub Actions execution policy

The PR workflow creates the **PR validation** aggregate check. A reviewed path
policy in `ci/pr_workflows.json` selects reusable workflows; the aggregate requires
all selected workflows to succeed and all excluded workflows to be skipped.
Missing, failed, cancelled, or unexpected dependencies fail the check. Changes
to the selector or its policy run every lane. Checkouts validate GitHub's simulated
merge commit. The final check also rejects a base branch that advanced during the run.

Specialist rules can reference flat `dependency-groups` from
`ci/pr_dependency_groups.json` alongside lane-specific `paths`. Both sets of paths
are alternatives; branch restrictions and `paths-ignore` still apply. Unknown or
malformed groups reject selection. Editing the shared groups is a selector change
and therefore runs every lane, just like editing `pr_workflows.json`.

| Shared production dependencies | Specialist PR coverage |
| --- | --- |
| Frontend assets/build inputs and Management configuration/data contracts | Frontend/backend version skew |
| Integration Python, schemas and test environment | HA version upgrade; EOAI release upgrade |
| Integration package, HACS metadata and release tooling | HACS install/update |
| Provider clients, request processing and REST transport | IPv6-only networking |
| Frontend and integration runtime | Native HA browser compatibility |

Each specialist also selects changes to its own acceptance tests and supporting
harness. General collection does not substitute for these lanes: they supply the
environment flags and released/HA-version runtimes needed to execute the scenarios.
Documentation-only and unrelated unit-test diffs do not select these specialists.
`tests/test_pr_specialist_selection.py` exercises representative changed-file lists,
negative cases, branch filters and dependency-group validation. Update the reviewed
groups and these cases when introducing a new transport or UI/backend contract.

## Repository setting after rollout

Once this workflow is merged and **PR validation** has appeared in Actions, open
**Settings > Rules > Rulesets**, edit the ruleset targeting `develop`, enable
**Require status checks to pass**, add **PR validation**, and enable
**Require branches to be up to date before merging**. Save the ruleset. Replace
old individually required contexts with this aggregate; reusable workflow job
names have a caller prefix and irrelevant lanes intentionally skip. An already
green check cannot invalidate itself when the base advances after completion;
the up-to-date setting is therefore necessary. This policy uses strict status
checks; a merge queue would additionally require `merge_group` workflow support.

The small stable post-merge smoke remains enabled. Documentation deployment and
CI image publication retain their necessary push triggers; broad PR acceptance
suites no longer repeat on every merge into `develop`.

## Cadence

| Coverage | Routine checks | Full Validation |
| --- | --- | --- |
| Enhanced feature campaigns | Sundays at 03:15 UTC | Heavy release selection |
| Long-lifetime and large installations | Weekly and manual | Separate |
| Frontend latency, mutation and race amplification | Weekly and manual | Separate |
| Latest released version upgrade | Nightly and relevant PRs | Always |
| Historical upgrade versions | Weekly | When selected by the migration policy |
| Real HA acceptance | Daily and relevant PRs | Always, with focused or full upcoming coverage |
| Native HA browser | Stable and dev Chromium daily, wider matrix weekly | Chromium on minimum, stable and dev, with conditional cross-engine handoff |
| Static cross-browser, recovery, IPv6, architecture, VM, resource constraints and version skew | Weekly and relevant PRs | Conditional |
| HA version upgrade and HACS lifecycle | Weekly and relevant PRs | Always |
| Android Companion | Relevant PRs and weekly | Conditional |
| iOS Companion | Weekly and manual on GitHub, manual on Avrea | Separate |
| Generator proofs | Weekly and relevant PRs | Separate |
| SDK versions | Daily with a wider Sunday matrix | Minimum and maximum, plus intermediate versions when selected |
| Official HA Container | amd64 daily, both architectures weekly | Both architectures |

Python management changes can select native HA frontend acceptance. Frontend
and harness changes can also select the fixture-backed browser suite.
Stable CI image builds track the image inputs. The Real HA public-journey
matrix on backend PRs runs the two minimum-HA shards. Scheduled and manual
runs add stable and dev. The dedicated stable acceptance job remains separate.

## Validation modes

The **quick** default and **full** both select checks from the changes since
the latest release. Full mode adds programme certification. The coordinator
waits for the selected children. The completion listener remains available
for older asynchronous runs. See [Full validation](full-validation.md) for
selection rules, additional campaigns and recovery steps.
