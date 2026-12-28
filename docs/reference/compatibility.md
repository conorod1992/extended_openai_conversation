# Compatibility

**Home Assistant 2026.7.0 or newer is required.** Earlier releases have incompatible
dependency constraints. CI checks requirement installation and runtime behaviour
against the minimum supported Home Assistant version.

Feature availability depends on the configured provider, endpoint, and model.

## Languages

The integration supplies Home Assistant text for English, French, German,
Greek, Hungarian, Italian, Korean, Dutch, Polish, Portuguese and Brazilian
Portuguese. Your Home Assistant profile language applies to setup forms,
connection and agent settings in Home Assistant, action descriptions and
repair notices.

The **Extended OpenAI** sidebar panel, diagnostic details and some runtime
messages use English. The examples in this guide use English control names.
You can still write prompts, names and replies in your own language. What the
model understands and what your voice pipeline can recognise and speak depend
on the selected services. Changing the interface language does not translate
saved [Request Rules](../features/request-rules.md) or add new
[local repeat phrases](../features/local-handling.md).

## Capability matrix

| Capability | Direct OpenAI | Custom OpenAI-compatible provider | Azure OpenAI |
| --- | :---: | :---: | :---: |
| Chat Completions | ✓ | If implemented | ✓ |
| Responses API | ✓ | If implemented | Provider/deployment-dependent |
| Home Assistant functions | ✓ | If tool calling is compatible | ✓ where tool calling is supported |
| Web Search | ✓, Responses only | — | — in this integration |
| Reasoning effort | Model-dependent | Provider/model-dependent | Provider/model-dependent |
| Service tier | Account/model-dependent | Provider-dependent | Provider-dependent |
| Image input | Model/API-dependent | Provider/model-dependent | Provider/deployment-dependent |
| PDF input | Responses/model-dependent | Compatible Responses required | Provider/deployment-dependent |
| Persistent memory | ✓ | Compatible model/tools required | Compatible model/tools required |
| Voice follow-ups | Compatible voice client required | Compatible voice client required | Compatible voice client required |
| Skills | Tool-capable model required | Compatible model/tools required | Compatible model/tools required |

The last three features are implemented primarily by the Home Assistant integration rather than by a special hosted OpenAI endpoint, although selected memory/skill context is sent to the configured model when used. Conditional voice follow-ups also need model tool calling; Always and HA Default do not require a model continuation decision.

## Model IDs and API selection

The integration looks up exact model IDs in its catalogue. A provider can implement an endpoint while the selected model still lacks a compatible tool, reasoning, streaming or output-token contract.

For an unknown ID, text-only Auto requests use Responses. [Compatible setup](../getting-started/setup.md#connect-a-compatible-model) starts with Chat Completions selected explicitly. Unknown IDs have no verified support for Function Tools, Skills or hosted Web Search. For a text-only custom endpoint that implements only Chat Completions, select that format explicitly, set **Tool-call limit per request** to `0`, and turn off tool-dependent capabilities, including selected Skills and Conditional follow-ups. A positive limit requires tool support even when no custom Function Tools are configured. For tool use, confirm that both the active catalogue metadata and the provider support the exact model and request format. Changing the API format alone cannot add tool support.

For Azure, enter the deployment name as **Chat model**. When that is not a catalogued model ID, set **Azure underlying model** under **Assistant → Model & provider** to the actual model ID. This selects capability metadata without replacing the deployment name sent to Azure. Leave this field blank for other providers.

Azure resource URLs ending in `/openai/v1/` use the Azure GA API. Leave **API version** blank for these URLs. For legacy Azure resource endpoints, enter a dated **API version** or omit the field if `OPENAI_API_VERSION` is set in the Home Assistant process environment.

See [Model data](../features/model-data.md) for catalogue updates and [Responses API](../features/responses-api.md) for API selection. Auto chooses a supported path before sending; it does not probe a provider or retry an error through the other API.

### What a successful check means

The setup checks confirm a specific short answer or a complete synthetic tool exchange, including a usable call ID and the result returned to the model. They do not test streaming, structured AI Task output, attachments, other model routes or real actions. Diagnostics can show a historical note for the same model, API format and catalogue metadata. Changing connection settings or the key clears that note.

The **Model Test Bench** in Diagnostics uses direct OpenAI Responses. A passing trial requires one completed call with a usable ID, the expected tool and exactly the target argument. It sends a fictional scenario and stops after the proposed call. No tool runs and no result is sent back. Each trial can be billed even if the answer fails validation.

## Base URL

A blank **Base URL** uses `OPENAI_BASE_URL` when it is set in the Home Assistant process. Otherwise, it uses the global OpenAI endpoint. To select the global endpoint explicitly, enter `https://api.openai.com/v1`.

Set **Base URL** when using an official OpenAI regional endpoint or when your compatible provider requires a different endpoint. See [Web Search](#web-search) below for the recognised OpenAI endpoints.

A provider calling itself “OpenAI-compatible” may support only part of the OpenAI API. In particular, support for `/v1/chat/completions` does not imply support for `/v1/responses`.

## Recommended troubleshooting order

When a provider does not work:

1. confirm the provider's documented model name
2. start with **Chat Completions** if Responses compatibility is uncertain
3. disable optional hosted features such as Web Search
4. test the agent from the integration UI
5. inspect Home Assistant logs
6. only then add model-specific advanced settings

## Web Search

The integration's hosted Web Search tool requires the direct OpenAI Responses API. EOAI recognises:

- the global endpoint, `https://api.openai.com/v1`;
- regional endpoints, `https://<region>.api.openai.com/v1`, where `<region>` is `ae`, `au`, `ca`, `eu`, `gb`, `in`, `jp`, `kr`, `sg`, or `us`.

Model and project availability still apply. Use the HTTPS `/v1` endpoint, with an optional trailing slash, without URL credentials, query parameters or a fragment. The default HTTPS port or explicit port `443` is accepted. A recognised regional Base URL remains a direct OpenAI connection; Azure, third-party endpoints and proxies do not support this hosted tool in EOAI.

## Short tool-call IDs

Some compatible providers have stricter tool-call identifier requirements. **Use shorter tool-call IDs** under **Assistant → Model & provider → Advanced provider options** creates 9-character IDs for those deployments.

Leave it disabled for OpenAI unless you have a concrete compatibility reason to change it.

## Streamed tool identities

Chat Completions tool calls are accumulated by their `index`. Nonempty `id` and
`function.name` deltas are appended literally, just like argument fragments;
repeated or overlapping fragments are preserved even after the arguments form
complete JSON. Providers that send a full identity normally send it once, as in
[OpenAI's streaming function-call examples](https://developers.openai.com/api/docs/guides/function-calling#streaming).

Cumulative snapshots or repeated full identities on later chunks cannot be
reliably distinguished from legitimate fragments. Compatible endpoints must
emit identity deltas rather than such snapshots; the integration does not guess
or deduplicate them. Responses API identity events retain their separate rules.

## Optional Home Assistant integrations

EOAI can start without Recorder, History, Energy, REST, Scrape or custom panel
YAML. If an integration fails to load, its data or services may be unavailable.
For example, history queries need a working Recorder. Check Home Assistant's
configuration errors if a tool cannot retrieve that data.

## Python SDK requirement

The SDK range is `openai>=2.21.0,<4`. Required SDK lanes pair 2.21.0
with HA 2026.7.0, 2.45.0 with 2026.8.0, 3.10.0 with 2026.10.0, and 3.26.0
with 2026.11.3. The 3.60.0 lane uses HA Core commit
`8f8659bb9b8809725b2659718ffdbe836d4a808d`, whose constraints pin that SDK.
The required lane checks the installed Core commit and runs SDK wire and native
HA tests with the fixtures from the same Core source.

The daily early-warning lane resolves HA dev once, reads the SDK pin from that
commit, and tests both together. Full Validation can supply its own immutable
Core commit. The advisory lane uses a temporary test manifest with Core's SDK
pin and keeps Core's constraints and the other integration requirements in
effect. Required lanes validate the shipped manifest. The version range allows
later 3.x releases before each one has a dedicated test lane.

The daily **Published EOAI on Home Assistant dev** workflow checks the latest
stable EOAI tag separately. It installs the release's dependencies under Core
dev's constraints and runs selected storage, Energy, conversation and speech
tests from that tag. A failure can affect installed copies even when the PR
checks pass. The workflow summary identifies the tag and Core commit.
