# Model data catalogue

Extended OpenAI ships a JSON catalogue for OpenAI conversational and reasoning models and the provider capabilities this integration uses. Configuration, Request Rules, previews, and live requests use the same active capabilities. Catalogue apply/reset safeguards also resolve Azure deployments with each route’s fixed underlying model and provider profile. Request Rules use fixed model, underlying-model and reasoning choices; older captured routing choices [require repair before execution](request-rules.md#repair-rules-that-captured-a-routing-choice). This catalogue is deliberately narrower than OpenAI's full model and product directory.

## Updating and resetting

In **Assistant → Model & responses → Model parameters**, administrators can use **Check for updates**, review a compatible available revision and select **Apply vN update** to activate it. Checking alone does **not** change active capabilities. Under **Recovery options**, **Restore bundled data** makes the version shipped with the installed integration active again, subject to compatibility checks. These shared controls affect every agent in this Home Assistant installation. They do not change saved agent settings, send an OpenAI request, or require an API key. Loaded agents use newly applied capabilities without reloading the integration.

An hourly background timer checks whether 24 hours have elapsed since the last attempt. The first automatic check runs within an hour of integration setup; startup never waits for a network request. Attempt time and the latest check outcome are persisted across restarts. The status shows when data has yet to be checked and explains failed checks. A manual **Check for updates** bypasses the interval, but does not apply the result. **Restore bundled data** does not reset the existing check timer or necessarily discard a newer downloaded candidate and its ETag: a compatible revision can remain available to apply later. Automatic checks continue on their existing cadence.

If returning to bundled model data would invalidate a saved agent request or Request Rule, including API, tools, Web Search, output limits or reasoning choices, reset is blocked and the downloaded data remains active. This includes an Azure route that implicitly identifies its model using a downloaded-only catalogue entry: reset must preserve recognition for a fresh conversation. An explicit route binding can keep a custom deployment usable when its request settings are compatible with bundled data. Safeguards check fixed routing choices together with their effective request settings, including the processing tier. Model-only routes also preserve explicit reasoning inherited from the assistant or an enabled conversation-scoped rule when that combination is currently usable. Request-scoped routes are checked for compatibility with the settings they can use on a single request. Change the affected saved setting/rule first, or install a newer integration whose bundled catalogue supports it. This prevents an administrative reset from making durable configuration invalid.

The fixed HTTPS source is this repository's `develop` branch:

`custom_components/extended_openai_conversation_responses/model_catalog.json`

Updates are independent of an installed integration release: maintainers can publish a validated catalogue change to `develop` without users reinstalling the integration. A failed download (including a missing file) keeps the current metadata.

Downloaded data is stored in HA's `.storage/extended_openai_conversation_responses.model_catalog`. Files under `custom_components` are never overwritten. The bundled catalogue remains the fallback. Reloading an entry retains the shared catalogue; restarting HA validates and restores the stored override. An older downloaded version cannot override a newer bundled catalogue after an integration upgrade. If Home Assistant quarantines the catalogue store, **Restore bundled data** creates a healthy storage generation and retains the quarantined file for inspection.

The store records a fingerprint of an activated catalogue and its effective inherited metadata. Restart still validates the stored document and checks its version against the bundle. A matching fingerprint preserves a previously accepted generation when the transition policy changes. For an older active store without a fingerprint, the integration retains the valid document if bundled data would break or change a working saved request's API or output-token field, or remove a supported AI Task request capability. This check uses saved assistant settings. Staged updates go through the normal update checks.

## Data contract

The root has `schema_version`, `catalog_version`, `compatibility`, `defaults`, and `models`:

- `schema_version` is currently **8**. Increment it for any field or semantic change that needs new EOAI code. The validator also accepts schemas 5, 6, and 7 and migrates older persisted schemas where supported.
- `catalog_version` is a monotonically increasing factual revision. Increment it for a capability-data change within an already supported schema. Older versions and changed content with the same version are rejected against both the active catalogue and any staged revision. To withdraw an unapplied revision, publish the replacement contents with a `catalog_version` higher than the withdrawn revision.
- `compatibility.minimum_eoai_version` is the earliest integration release that understands this catalogue. A newer schema or minimum release is shown as an incompatible update; active and saved catalogues remain usable. Rejected data is never cached with an ETag, so a later compatible update can be discovered.
- `defaults` gives conservative metadata for unknown exact IDs.
- Each model has `id`, `display_name`, and `kind` (`alias` or `snapshot`). Full records declare the capability fields below. A snapshot with `alias_of` can instead declare only its actual overrides. Its parent must be an explicit catalogue ID; there is no family-name or date-pattern inference. Nested capability objects can override individual fields. The effective record is validated when the catalogue is loaded or applied.

Metadata fields:

| Field | Meaning |
| --- | --- |
| `api`, `function_calling` | API support and tool support, including effort-limited Chat tool calling |
| `reasoning`, `temperature`, `top_p` | Reasoning choices and effort-dependent sampling support |
| `limits`, `output_tokens`, `streaming` | Token ceilings, output-token parameters, and streaming support |
| `structured_outputs`, `responses_web_search` | Provider features EOAI currently uses |
| `service_tiers` | Provider-accepted request values; account entitlement is separate |
| `recommended_profile`, `auto_api` | EOAI application policy, rather than provider facts |
| `status`, `deprecated_at`, `shutdown_at`, `lifecycle_note` | Model lifecycle metadata. Dates are ISO `YYYY-MM-DD`; deprecated models remain usable until the provider rejects them. |
| `explicit_prompt_cache` | Whether EOAI uses its explicit cache-breakpoint optimization; `false` does not imply a lack of implicit provider caching |

The catalogue is compatibility knowledge for EOAI's current request paths, not an account-access guarantee. It does not mirror unrelated hosted tools or specialized audio, image, embedding, and moderation products.

Deprecated models are hidden from new model suggestions and retained for existing saved configurations. EOAI warns when a direct OpenAI assistant uses a deprecated model, including an inherited legacy default or an enabled Request Rule override. The integration also checks the model used when creating a new direct OpenAI assistant. A structured `shutdown_at` date drives warnings without blocking requests. After that date, a model-unavailable or model-not-found response from OpenAI produces an actionable Assist error and Home Assistant Repair. A successful request, a configuration change, or corrected catalogue metadata can clear the Repair.

### GPT-4 retirement on 14 January 2027

OpenAI's [14 October 2026 deprecation notice](https://developers.openai.com/api/docs/deprecations#2026-10-14-gpt-4-series-model-deprecations) retires `gpt-4o`, `gpt-4o-mini`, `gpt-4.1`, and `gpt-4.1-mini` on **14 January 2027**. Catalogue revision 15 records these dates for the aliases and the exact snapshots below:

| Alias | Snapshots retiring on 14 January 2027 |
| --- | --- |
| `gpt-4o` | `gpt-4o-2024-08-06`, `gpt-4o-2024-11-20` |
| `gpt-4o-mini` | `gpt-4o-mini-2024-07-18` |
| `gpt-4.1` | `gpt-4.1-2025-04-14` |
| `gpt-4.1-mini` | `gpt-4.1-mini-2025-04-14` |

The notice includes fine-tuned versions of these base models. EOAI does not infer capabilities or lifecycle dates from custom/fine-tuned ID prefixes; those IDs retain the existing unknown-model handling and provider errors. Owners of fine-tuned configurations must also plan migration.

The four newly documented snapshot IDs keep Responses as their no-tool Auto path, preserving the behavior they had as unknown exact IDs. Existing aliases and the already documented August 2024 snapshot keep their previous Auto routing.

Newly catalogued snapshots use the documented `max_completion_tokens` field for explicit Chat Completions requests. OpenAI and Azure already used that field for these IDs. Third-party endpoints exposing these exact OpenAI IDs must support it; custom unknown IDs keep their existing `max_tokens` fallback.

Follow the [GPT-6 migration guide](https://developers.openai.com/api/docs/guides/latest-model?model=gpt-6-astra): use **Responses** for function tools with reasoning. Luna's **Chat Completions** function calling requires `reasoning_effort: none`. Temperature and `top_p` are supported only with `none`; otherwise omit them. Luna supports a 1,050,000-token context and up to 128,000 output tokens, with `medium` as the provider's default reasoning effort. EOAI's existing Luna record already describes these constraints. Review the reasoning and sampling settings when changing models; this is not a drop-in rename for every saved request.

Similar names do not imply the same schedule. The [separate notices](https://developers.openai.com/api/docs/deprecations) retire `gpt-4o-2024-05-13` and `gpt-4.1-nano` (including its 2025-04-14 snapshot) on **23 October 2026**, with `gpt-5.6-sol` and `gpt-5.6-luna` as the respective replacements. Audio/realtime, transcription and TTS variants have their own notices and dates. They do not inherit the January 14 metadata. The older May GPT-4o snapshot is not added by inheriting the newer alias's capabilities: [Structured Outputs support](https://developers.openai.com/api/docs/guides/structured-outputs) differs. This update adds only the verified January 14 snapshots.

Exact IDs take precedence. Only snapshots that explicitly name a parent inherit capabilities. Unspecified IDs receive conservative unknown metadata. Parent chains are resolved once into an exact-ID index at catalogue activation; runtime requests never search or merge a family tree. Remote data cannot supply regexes, matching expressions, request templates, executable code, endpoints, tool/security rules, Guest Mode policy, or request-building instructions. Adding a new kind of capability requires a code/schema change.

Data-only catalogue updates preserve previously accepted durable request choices. Transition checks compare effective inherited capabilities, including reasoning and tool combinations on each API, Auto routing, output-token field names, sampling, service tiers, streaming, and output ceilings. A change to a recommended reasoning effort must preserve the API and tools available to requests that inherit it. Narrowing requires an integration release with an explicit compatibility or migration decision.

## Default model for new assistants

New Conversation and AI Task assistants on the direct OpenAI endpoint use [GPT-6.1 Terra](https://developers.openai.com/api/docs/models/gpt-6.1-terra) with the existing 500-token output cap. OpenAI lists standard rates of $1 per million uncached input tokens and $5 per million output tokens as of November 18, 2026. For a different model, open **Assistant → Basics** for the Conversation assistant or reconfigure the AI Task in **Devices & services**. Use a model your OpenAI project can access. Existing assistants keep their saved settings, and the legacy fallback for an omitted model remains `gpt-5-mini`. A provider-confirmed retirement asks you to select an available model.

## Failure handling and maintenance

Downloads have a 15-second timeout and a 256 KiB limit, use ETag/If-None-Match, and reject redirects. Validation rejects duplicate JSON keys, duplicate model IDs, unknown fields, invalid types, unsupported schemas, unsupported reasoning choices, and hot updates that would invalidate a previously accepted reasoning choice/capability. Updates and resets are serialized. HA Store persists the complete candidate before a single in-memory publication; HTTP, parsing, validation, and storage failures leave the previous catalogue active. No network request is made from synchronous model helpers or the conversation request path.

When publishing metadata, edit the single JSON feed and increment `catalog_version`. If the document contract changes, increment `schema_version`, update the supported validator declaration, and register the new semantic fingerprint in `ci/catalog_schema_contracts.json`. CI runs `ci/catalog_contract_guard.py` against the PR base to catch reused versions, removed model IDs, and changes to published effective capabilities. The guard also tests representative previous consumers and checks the current fresh-assistant default. Run `tests/test_model_catalog.py`, `tests/test_model_catalog_transitions.py`, and `tests/test_model_catalog_publication.py`, and review any intended differences from `tests/fixtures/model_capability_parity.json`. That fixture records behavior from the pre-migration helpers. Frontend tests exercise backend-supplied reasoning choices, and `tests_real_ha/test_model_catalog.py` covers the registered admin update/reset boundary and real HA storage.

For a deliberate integration migration that narrows a published model, review the configuration migration and its regression tests in the same release. Record the exact `model`, `from_catalog_version`, `to_catalog_version`, `before` and `after` effective-record digests, and the `reason` in `ci/catalog_capability_migrations.json`. Use `model_digest` in the guard to calculate the digests from resolved model records. Raise `minimum_eoai_version` above the base integration release so older installations decline the download. Each approval covers one declared effective record. Dependent snapshots, derived provider checks, model recognition, and fresh-assistant defaults still undergo their own checks. The approval registry is used by CI only.

Classify every catalogue capability leaf and tool-condition dimension in `ci/catalog_capability_consumers.json` as backend, frontend, both, or informational. Ordinary CI compares this registry with the complete bundled catalogue and the validator's accepted condition dimensions. The generated SDK wire matrix checks the current models against UI projection, backend validation, and actual OpenAI SDK JSON serialization. The small live canary selects six supported claims; its weekly schedule runs in plan-only mode. An authorized manual run with plan-only disabled can call OpenAI production. Its report contains case identities and failure classes, never prompts, responses, or credentials. The weekly SDK compatibility job runs the focused wire suite against selected versions across the manifest's supported 2.x/3.x range, plus a newer 3.x early-warning lane. That experimental lane does not expand the manifest's supported range.


### Output token limits for custom providers

Unknown models on a custom Chat Completions endpoint use `max_tokens` for the
configured output limit. Models listed in the catalog use their exact mapping;
OpenAI and Azure retain `max_completion_tokens`. Responses uses `max_output_tokens`.
Catalog schema 8 also permits a model to specify `chat_completions: max_tokens`
with `legacy_max_tokens: chat_completions_only`. Older schema catalogs remain readable.

### Implicit reasoning and provider-specific effort

Reasoning-token consumption is separate from an adjustable reasoning-effort parameter. Both OpenAI and Azure o3-pro use the reasoning summary budget, including the documented `o3-pro-2025-06-10` snapshot. Azure offers its documented `low`, `medium`, and `high` choices. OpenAI’s model-specific documentation does not establish that same adjustable enumeration, so EOAI retains its conservative effort controls for OpenAI while budgeting for implicit reasoning. These provider projections do not change the downloadable catalogue schema.


The catalogue also records the [June 11 deprecation notice](https://developers.openai.com/api/docs/deprecations) for `gpt-5`, `gpt-5-mini`, `gpt-5-nano`, `gpt-5-pro`, `o3` and `o3-pro`: OpenAI shutdown is December 11, 2026. `gpt-4-turbo` shut down October 23, 2026 following the April 22 notice. Recognized snapshots retain their existing inheritance behavior; Azure deployment retirement still depends on the provider's deployment, not just an OpenAI alias date.

The official model pages list Standard input/output prices per million tokens of [$0.10/$0.50 for Luna](https://developers.openai.com/api/docs/models/gpt-6-luna) and [$2/$10 for GPT-6.1 Sol](https://developers.openai.com/api/docs/models/gpt-6.1-sol), checked November 12, 2026. These are rates, not measured task costs. Mocked SDK tests verify requests, tool continuations and structured output, not real-world quality or latency. No live model comparison was available for this change. Reasoning consumes the same 500-token fresh cap; installations needing more headroom must choose a budget explicitly. Saved budgets are not increased.
