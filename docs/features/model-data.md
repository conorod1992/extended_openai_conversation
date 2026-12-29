# Model data catalogue

## Check, apply or reset model data {#updating-and-resetting}

In **Assistant → Model & provider**, administrators can manage the shared catalogue for this Home Assistant installation.

1. Select **Check for updates** to fetch and review a compatible revision. The active catalogue stays in use during the check.
2. Select **Apply vN update** to activate the revision for loaded agents. Saved settings carry over and agents can use the changes without a reload.
3. To return to the catalogue shipped with your installed version, open **Recovery options → Restore bundled data**. This may leave a compatible downloaded revision available to apply later.

Automatic catalogue checks run in the background. They look for updates about once a day. The status shows the last attempt and any error. A manual check is available at any time.

If returning to bundled model data would invalidate a saved agent request or Request Rule, including API, tools, Web Search, output limits or reasoning choices, reset is blocked and the downloaded data remains active. This includes an Azure route that implicitly identifies its model using a downloaded-only catalogue entry: reset must preserve recognition for a fresh conversation. An explicit route binding can keep a custom deployment usable when its request settings are compatible with bundled data. Safeguards check fixed routing choices together with their effective request settings, including the processing tier. Model-only routes also preserve explicit reasoning inherited from the assistant or an enabled conversation-scoped rule when that combination is currently usable. Request-scoped routes are checked for compatibility with the settings they can use on a single request. Change the affected saved setting/rule first, or install a newer integration whose bundled catalogue supports it. This prevents an administrative reset from making durable configuration invalid.

A failed check keeps the active metadata. Downloaded data is shared across assistants and survives a restart.

## Upcoming OpenAI model retirements

Deprecated models are hidden from new model suggestions and retained for existing saved configurations. EOAI warns when a direct OpenAI assistant uses a deprecated model, including an inherited legacy default or an enabled Request Rule override. The integration also checks the model used when creating a new direct OpenAI assistant. A structured `shutdown_at` date drives warnings without blocking requests. After that date, a model-unavailable or model-not-found response from OpenAI produces an actionable Assist error and Home Assistant Repair. A successful request, a configuration change, or corrected catalogue metadata can clear the Repair.

### December 2026 and April 2027

Check the saved model for each Conversation and AI Task assistant and the models selected by enabled Request Rule routes. The catalogue includes the aliases and exact IDs below. Azure deployment availability follows Azure’s own schedule.

| Shutdown | Model and exact snapshot | OpenAI guidance |
| --- | --- | --- |
| 11 December 2026 | `gpt-5`, `gpt-5-2025-08-07` | GPT-6.2 Sol |
| 11 December 2026 | `gpt-5-mini`, `gpt-5-mini-2025-08-07` | GPT-6.1 Terra |
| 11 December 2026 | `gpt-5-nano`, `gpt-5-nano-2025-08-07` | GPT-6 Luna |
| 11 December 2026 | `gpt-5-pro`, `gpt-5-pro-2025-10-06` | GPT-6.2 Sol Pro configuration |
| 11 December 2026 | `o3`, `o3-2025-04-16` | GPT-6.2 Sol |
| 11 December 2026 | `o3-pro`, `o3-pro-2025-06-10` | GPT-6.2 Sol Pro configuration |
| 1 April 2027 | `gpt-5.4-nano`, `gpt-5.4-nano-2026-03-17` | GPT-6 Luna |
| 1 April 2027 | `gpt-5.1`, `gpt-5.1-2025-11-13` | GPT-6.2 Sol |

OpenAI recommends GPT-6.2 Sol in **Responses** with `reasoning.mode: pro` for GPT-5 Pro and o3-pro users. EOAI supports standard Sol in this release. Selecting it does not reproduce the provider’s Pro configuration. [OpenAI deprecations](https://developers.openai.com/api/docs/deprecations)

For GPT-6 Astra and GPT-6.1 Sol, choose **Responses** to use [Ultrafast](https://developers.openai.com/api/docs/guides/ultrafast-mode). This optional tier has separate rate limits and costs more than Standard.

GPT-6.2 Sol and Astra need **Responses** for Function Tools, Web Search, and Ultrafast processing. Both models support streaming and Structured Outputs. OpenAI lists a 1,050,000-token context window, up to 922,000 input tokens, and up to 128,000 output tokens. Use **Low** or higher reasoning. EOAI omits temperature and top-p for these models. Standard and Fast processing are available subject to your provider account. OpenAI does not offer Flex for these models. [OpenAI GPT-6.2 migration guide](https://developers.openai.com/api/docs/guides/latest-model)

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

## Default model for new assistants

New Conversation and AI Task assistants on the direct OpenAI endpoint use [GPT-6.1 Terra](https://developers.openai.com/api/docs/models/gpt-6.1-terra) with the existing 500-token output cap. OpenAI lists standard rates of $1 per million uncached input tokens and $5 per million output tokens as of November 18, 2026. For a different model, open **Assistant → Model & provider** for the Conversation assistant or reconfigure the AI Task in **Devices & services**. Use a model your OpenAI project can access. On upgrade, direct OpenAI assistants that inherited the retiring default receive Terra only if it supports their saved request. Tool-enabled Chat Completions can use GPT-5.2 when it preserves the saved settings. Diagnostics prompts for manual model selection when the upgrade cannot find a compatible replacement. [Inherited OpenAI models](../migration.md#inherited-openai-models)

## Advanced request settings

### Output token limits for custom providers

Unknown models on a custom Chat Completions endpoint use `max_tokens` for the
configured output limit. Models listed in the catalog use their exact mapping;
OpenAI and Azure retain `max_completion_tokens`. Responses uses `max_output_tokens`.
Catalog schema 8 also permits a model to specify `chat_completions: max_tokens`
with `legacy_max_tokens: chat_completions_only`. Older schema catalogs remain readable.

### Implicit reasoning and provider-specific effort

Reasoning-token consumption is separate from an adjustable reasoning-effort parameter. Both OpenAI and Azure o3-pro use the reasoning summary budget, including the documented `o3-pro-2025-06-10` snapshot. Azure offers its documented `low`, `medium`, and `high` choices. OpenAI’s model-specific documentation does not establish that same adjustable enumeration, so EOAI retains its conservative effort controls for OpenAI while budgeting for implicit reasoning. These provider projections do not change the downloadable catalogue schema.


The `gpt-4-turbo` shutdown was 23 October 2026. [OpenAI deprecations](https://developers.openai.com/api/docs/deprecations)

See the [maintainer reference](../development/model-catalogue-maintenance.md) for the catalogue schema, publication safeguards and CI checks.
