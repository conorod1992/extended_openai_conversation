# Model catalogue maintainer reference

[Model Data walkthrough](../features/model-data.md)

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

Exact IDs take precedence. Only snapshots that explicitly name a parent inherit capabilities. Unspecified IDs receive conservative unknown metadata. Parent chains are resolved once into an exact-ID index at catalogue activation; runtime requests never search or merge a family tree. Remote data cannot supply regexes, matching expressions, request templates, executable code, endpoints, tool/security rules, Guest Mode policy, or request-building instructions. Adding a new kind of capability requires a code/schema change.

Data-only catalogue updates preserve previously accepted durable request choices. Transition checks compare effective inherited capabilities, including reasoning and tool combinations on each API, Auto routing, output-token field names, sampling, service tiers, streaming, and output ceilings. A change to a recommended reasoning effort must preserve the API and tools available to requests that inherit it. Narrowing requires an integration release with an explicit compatibility or migration decision.

## Catalogue storage and publication

The fixed HTTPS source is this repository's `develop` branch:

`custom_components/extended_openai_conversation_responses/model_catalog.json`

Updates are independent of an installed integration release: maintainers can publish a validated catalogue change to `develop` without users reinstalling the integration. A failed download (including a missing file) keeps the current metadata.

Downloaded data is stored in HA's `.storage/extended_openai_conversation_responses.model_catalog`. Files under `custom_components` are never overwritten. The bundled catalogue remains the fallback. Reloading an entry retains the shared catalogue; restarting HA validates and restores the stored override. An older downloaded version cannot override a newer bundled catalogue after an integration upgrade. If Home Assistant quarantines the catalogue store, **Restore bundled data** creates a healthy storage generation and retains the quarantined file for inspection.

The store records a fingerprint of an activated catalogue and its effective inherited metadata. Restart still validates the stored document and checks its version against the bundle. A matching fingerprint preserves a previously accepted generation when the transition policy changes. For an older active store without a fingerprint, the integration retains the valid document if bundled data would break or change a working saved request's API or output-token field, or remove a supported AI Task request capability. This check uses saved assistant settings. Staged updates go through the normal update checks.

Downloads have a 15-second timeout and a 256 KiB limit, use ETag/If-None-Match, and reject redirects. Validation rejects duplicate JSON keys, duplicate model IDs, unknown fields, invalid types, unsupported schemas, unsupported reasoning choices, and hot updates that would invalidate a previously accepted reasoning choice/capability. Updates and resets are serialized. HA Store persists the complete candidate before a single in-memory publication; HTTP, parsing, validation, and storage failures leave the previous catalogue active. No network request is made from synchronous model helpers or the conversation request path.

When publishing metadata, edit the single JSON feed and increment `catalog_version`. If the document contract changes, increment `schema_version`, update the supported validator declaration, and register the new semantic fingerprint in `ci/catalog_schema_contracts.json`. CI runs `ci/catalog_contract_guard.py` against the PR base to catch reused versions, removed model IDs, and changes to published effective capabilities. The guard also tests representative previous consumers and checks the current fresh-assistant default. Run `tests/test_model_catalog.py`, `tests/test_model_catalog_transitions.py`, and `tests/test_model_catalog_publication.py`, and review any intended differences from `tests/fixtures/model_capability_parity.json`. That fixture records behavior from the pre-migration helpers. Frontend tests exercise backend-supplied reasoning choices, and `tests_real_ha/test_model_catalog.py` covers the registered admin update/reset boundary and real HA storage.

For a deliberate integration migration that narrows a published model, review the configuration migration and its regression tests in the same release. Record the exact `model`, `from_catalog_version`, `to_catalog_version`, `before` and `after` effective-record digests, and the `reason` in `ci/catalog_capability_migrations.json`. Use `model_digest` in the guard to calculate the digests from resolved model records. Raise `minimum_eoai_version` above the base integration release so older installations decline the download. Each approval covers one declared effective record. Dependent snapshots, derived provider checks, model recognition, and fresh-assistant defaults still undergo their own checks. The approval registry is used by CI only.

Classify every catalogue capability leaf and tool-condition dimension in `ci/catalog_capability_consumers.json` as backend, frontend, both, or informational. Ordinary CI compares this registry with the complete bundled catalogue and the validator's accepted condition dimensions. The generated SDK wire matrix checks the current models against UI projection, backend validation, and actual OpenAI SDK JSON serialization. The small live canary selects six supported claims; its weekly schedule runs in plan-only mode. An authorized manual run with plan-only disabled can call OpenAI production. Its report contains case identities and failure classes, never prompts, responses, or credentials. The weekly SDK compatibility job runs the focused wire suite against selected versions across the manifest's supported 2.x/3.x range, plus a newer 3.x early-warning lane. That experimental lane does not expand the manifest's supported range.
