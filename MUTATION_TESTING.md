# Targeted mutation testing

Run these focused checks when changing tool permissions, action limits, Request Rules or Function Groups. The weekly workflow also checks whether the tests detect four deliberate failures. Each campaign uses an isolated checkout with synthetic data.

## Campaigns

The five campaigns cover these parts of EOAI. Use **all** in Actions to run them together with the separate contract checks.

| Campaign | Mutations selected | What the tests check |
| --- | --- | --- |
| `function-tools` | All generated mutations in `function_call_budget.py`, `function_tool_resolution.py`, `function_tool_recovery.py` and `function_tool_policy.py` | Execution limits, live settings, read-only access, identity of generated tools and recovery after malformed arguments. Each test has a ten-second timeout. Mutmut 3.10.0 includes methods on the decorated `FunctionCallBudget` class that 3.7.0 omitted. |
| `guest-security` | `resolve_guest_policy()` in `guest_mode.py` | Missing or inactive Guest Mode, current and legacy policies and the device list available to the request. The [Guest Mode tests](tests/test_guest_mode.py) also check separate read and control permissions and tool membership. The mutation selector covers only the resolver. |
| `ha-permissions` | `filter_entities_for_active_user()`, `async_require_control_permission()` and `require_user_control_permission()` in `ha_permissions.py` | Which entities an authenticated user can see and whether that user may control every resolved target. Advanced tools and indirect target resolution have separate tests. |
| `request-rules` | `RequestRules.match()`, `RequestRules._sort_and_compile()` and `_deterministic_match()` in `request_rules.py` | Selection in saved order, eligible rules, matching settings, phrase boundaries, sentence results and retired fuzzy settings. This selection excludes the sentence grammar engine, action dispatch and the panel. |
| `function-groups` | `_available_group_sets()`, `assemble_function_tools()` and `load_function_groups()` in `function_groups.py` | Which tools are offered now or on demand, how a session handles partial or invalid requests, and which groups fit in a provider request. Includes the [group tests](tests/test_function_groups_mutation.py) and [round admission tests](tests/test_function_group_round_admission.py). |

The [campaign definitions](pyproject.toml) list the exact source files, selectors and tests. Mutmut changes the selected code in a disposable copy. It runs the tests that reach each change. The normal unit, property and real Home Assistant suites cover the wider integration.

## Run locally

Mutmut requires an operating system with `fork` support. On Windows, run it through WSL.

Use the same Home Assistant release and test fixtures as the [weekly workflow](.github/workflows/mutation.yml). Install the pinned runner in that environment. Mutmut 3.7.0 could pass the baseline and then fail during statistics collection on pytest 9.2. The [Mutmut changelog](https://github.com/boxed/mutmut/blob/main/HISTORY.rst) describes the fix in 3.8.1. The repository checks the CLI and selectors with 3.10.0.

```bash
python -m pip install mutmut==3.10.0
python -m pip check
```

The default configuration in `pyproject.toml` selects Function Tools. Start each campaign from a disposable checkout. A full run clears the generated `mutants/` directory and temporarily changes `pyproject.toml`. Use a separate checkout for each concurrent run.

All five campaigns use the same runner locally and in Actions:

```bash
python scripts/run_mutation_campaign.py request-rules
python scripts/run_mutation_campaign.py guest-security
python scripts/run_mutation_campaign.py ha-permissions
python scripts/run_mutation_campaign.py function-tools
python scripts/run_mutation_campaign.py function-groups
```

Run from the repository root. The runner temporarily replaces only `[tool.mutmut]` with the selected campaign's source module(s) and focused tests, then restores the original file even on failure. It clears generated `mutants/` state before each mutation run so switching campaigns cannot reuse stale results. The checked-in default remains the Function Tool configuration; there is no union of campaign modules or tests.

Use `--baseline-only` for pytest without mutation, or `--target 'MUTMUT_GLOB_OR_NAME'` to override default selectors within the selected module scope. Targets are passed as one literal CLI argument without shell expansion. Mutmut 3.10.0 selectors are checked against actual generated results. The runner prints selected counts and every survivor diff, rejects selectors that match nothing and incomplete results, and does not impose a mutation-score gate. Unselected `not checked` entries are not campaign survivors.

On Windows without WSL, use the existing manual Actions workflow for actual Mutmut execution:

```bash
gh workflow run mutation.yml --ref YOUR_BRANCH -f campaign=function-groups
```

The Request Rules selectors use verified generated `xǁRequestRulesǁmethod__mutmut_*` names; Python qualified method names do not select those mutants.

The workflow also accepts an optional Mutmut target override for narrower investigation within the selected campaign.

The `mutants/` directory is Mutmut's generated working state and can be removed to force a completely fresh campaign.

## CI

The **Targeted mutation testing** workflow runs weekly on the default branch. For a manual run, open **Actions → Targeted mutation testing → Run workflow** and select a branch.

- Choose **all** for all five campaigns and the separate contract checks. Leave **Optional Mutmut target override** empty for the usual coverage.
- Choose **function-tools**, **guest-security**, **ha-permissions**, **request-rules** or **function-groups** to run a single campaign. You can enter a target from that campaign to investigate one function. A target that matches nothing fails the run.
- Choose **contract-sensitivity** to check authorisation, request validation, failure reporting and Quiet Hours restoration using deliberate faults. This option ignores the target field.

Each job installs the current stable Home Assistant release, matching test fixtures and Mutmut 3.10.0. It verifies the installed versions and dependencies before testing. The five mutation jobs run their selected baseline tests, then report each result and show each surviving change. The Function Groups selection includes provider capacity and delayed requests. Use the job artifacts to inspect the results.

Different manual campaign choices can run concurrently. Starting the same choice again on the same ref can cancel the earlier manual run. These checks are independent of normal pull request CI and Full Validation.

## Reviewing survivors

Do not treat mutation score as a merge target. Review surviving mutants individually and classify them as one of:

1. a real missing behavioural assertion — add a normal pytest regression test;
2. an equivalent mutant — the mutation cannot change observable behaviour;
3. irrelevant/non-contract behaviour — for example wording that is intentionally not asserted exactly;
4. a mutation-tool artefact.

Only the first category requires a new test. Do not refactor production behaviour merely to make a mutation disappear, and keep any exclusions narrow and justified.

## Request Rules campaign review (2026-09-10)

The runs below record the initial review before rebasing onto PR #256. The current multi-campaign runner configures only the selected campaign; the PR records validation runs on the rebased head. `tests/test_mutation_campaign_runner.py` checks campaign isolation, restoration after failure (including Windows line endings), selector/override validation and incomplete-result rejection.

The [first run](https://github.com/conorod1992/extended_openai_conversation/actions/runs/34426831096) killed 211 of 274 mutants, with 63 survivors. Reviewing every surviving diff led to 12 additional cases and stronger existing assertions for effective settings, custom wording groups, fuzzy candidate fall-through/position/ties, returned match metadata, sparse saved order, inactive-pattern fall-through, and sentence variants. These assert observable matching behaviour rather than cache internals or mocked scores.

The [second run](https://github.com/conorod1992/extended_openai_conversation/actions/runs/34427259763), on code commit `ea32639`, passed the 74-test campaign baseline and executed all 274 selected mutants: **242 killed, 32 survived**, with no timeouts, errors, or unchecked selected mutants. Every remaining survivor was inspected with `mutmut show`:

| Function / mutant suffix numbers | Classification and reason to leave them |
| --- | --- |
| `match`: 54, 85; `_sort_and_compile`: 46, 59 | Equivalent: changing the first argument to `typing.cast` has no runtime effect. |
| `match`: 5, 30; `_sort_and_compile`: 23, 66, 67, 89, 90 | Outside scope: aggregate sentence work budgets and compiled-state activation limits. These are meaningful resource-safety behaviours, not equivalent mutants; this matching/precedence campaign does not certify them. Existing bounds tests remain ordinary regression coverage. |
| `_sort_and_compile`: 9, 10, 14, 16, 17, 18, 19 | Outside scope: persistence dirty flags and canonical index bookkeeping. Relative winner order remains intact for the tested valid configurations; exact saved indices/save counts are not assertions of this campaign. These are not claimed globally equivalent. |
| `_sort_and_compile`: 52, 53 | Outside scope: rechecking mismatched capture names in malformed stored sentence variants. Public creation validates variant capture names separately; storage repair validation is not targeted. |
| `_sort_and_compile`: 54, 55, 56, 68, 69, 70, 71, 72, 76, 77, 81, 82 | Incidental/outside scope: diagnostic payloads and logging. Rule selection does not promise exact diagnostic content; management diagnostics are not certified here. |

Suffix numbers refer to `__mutmut_N` in the pinned version and source, not permanent exclusions. No pragmas suppress these mutants. All 23 `_deterministic_match` mutants were killed. A future change should re-review survivors rather than treating this list as an allowlist.

Local Windows validation also passed all 213 Request Rules tests and the original 85-test Function Tool baseline, using Python 3.14, HA 2026.8.0b3, and pytest-asyncio with the Linux-only HA pytest plugin disabled. Ruff lint/format and whitespace checks passed. A broader local run before the final 12 cases had 1,687 passed, 2 skipped and 16 unrelated failures: 15 reproduced on unchanged `develop`; an existing file-edit concurrency test failed in the working checkout but passed in the comparison checkout. Those failures were not fixed or hidden by this campaign. These were pre-rebase local results only. On final head `24c92a4`, normal GitHub CI subsequently passed lint/type checks and **1,756 tests on both HA stable and HA dev**, while **Real HA Acceptance passed all 55 tests**; HACS and version metadata also passed. The final-head validation is therefore green while the historical local Windows limitations above remain documented for context.

## Function Groups campaign review (2026-09-10)

The initial focused run exposed meaningful gaps in otherwise-valid Function Groups tests, particularly around unavailable configured members not suppressing later viable tools and around idempotent/already-available load behaviour. Reliable behavioural cases were added for those contracts rather than asserting implementation details.

The [strengthened run](https://github.com/conorod1992/extended_openai_conversation/actions/runs/34465849452), on code/test commit `f2d902e`, passed the **18-test** focused baseline and executed all **202** selected mutants: **187 killed, 15 survived**, with no timeout, error, suspicious or unchecked selected mutants. Every survivor was inspected:

| Function / mutant suffix numbers | Classification and reason to leave them |
| --- | --- |
| `_available_group_sets`: 11, 13 | Outside scope: differences in the fallback used when an internal group mapping omits its expected `functions` key. This campaign does not define malformed stored-group repair semantics. |
| `assemble_function_tools`: 53, 59, 60, 66, 68, 69, 70, 71, 72 | Incidental/outside scope: assembly diagnostics and count/character metadata. Tool visibility and loader behaviour are unchanged; exact diagnostic metadata is not a contract of this campaign. |
| `load_function_groups`: 27, 28, 29 | Incidental: exact validation error wording/capitalisation. The error result and no-state-change behaviour are asserted without freezing prose. |
| `load_function_groups`: 49 | Outside scope: the precise `time.monotonic()` activity timestamp update. Runtime expiry/timing is deliberately excluded from this campaign. |

Suffix numbers refer to `__mutmut_N` for Mutmut 3.7.0 and the reviewed source revision, not permanent exclusions. No pragmas suppress these mutants. Future source changes should re-run and re-review survivors rather than treating this table as an allowlist.
