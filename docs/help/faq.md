# FAQ and help

## Why does the agent not control an entity?

Expose the entity to Assist in Home Assistant and confirm that the relevant user has permission. Ordinary exposed-entity control uses the built-in Home Assistant path; a custom Function Tool is not required. See [Home Assistant access](../features/home-assistant-access.md) and [exposed entity attributes](../features/exposed-entity-attributes.md).

## Why did a Function Tool not run?

In **Extended OpenAI → Capabilities → Function Tools**, check that the individual Function Tool is enabled and that its Function Group is enabled. A **Load when needed** group is initially represented by a compact catalogue entry; the model must load it before calling one of its functions. Inspect [Request debugging](../features/request-debugging.md) for the effective tool set and errors.

For service calls, use valid Home Assistant action names and target entities that are exposed and authorized. Test the underlying action in Home Assistant first, then use a small Function Tool wrapper. See [Function Tools](../functions/index.md).

## How should I troubleshoot provider errors?

Confirm the API key, selected provider, and Base URL. Then check whether the provider supports the selected model and API mode. “OpenAI compatible” does not guarantee support for the Responses API or every tool feature; select **Chat Completions** when the configured provider does not implement `/v1/responses`. If the model ID is unknown and you only need text, follow the [text-only setup in Compatibility](../reference/compatibility.md#model-ids-and-api-selection), including setting **Tool-call limit per request** to `0`.

For direct OpenAI Web Search, use API mode **Responses**, a direct OpenAI Base URL, and a model that supports the hosted tool. Web Search is not a custom Google-search Function Tool requirement. See [Web Search](../features/web-search.md).

## Why is a local model not calling tools?

Tool calling depends on the model and provider's support for structured tool calls. Check the request diagnostics and provider documentation. Try a model with explicit tool support and confirm the function is available in the effective request.

Unknown model IDs use conservative catalogue metadata and are not assumed to support tools. Choosing Chat Completions alone does not override that check. Azure deployments can supply their actual **Azure underlying model** separately from the deployment name. See [Compatibility](../reference/compatibility.md).

## Why is context being shortened?

Check **Assistant → Conversation → Trim history after (input tokens)** and **Conversation history trimming**. The integration uses provider-reported input usage when available and a conservative local estimate when it is missing. Local estimates help bound history but are not recorded as provider Usage tokens. The configured strategy can keep recent turns, clear older context, or summarize older turns. See [Context management](../features/context-management.md).

## Why are token totals incomplete?

Usage depends on metadata returned by the provider. Some compatible providers omit token counters. The integration records request outcomes while unavailable token counters remain unknown. Token totals are not a monetary-cost estimate. See [Usage](../features/usage-statistics.md).

## Where can I find errors?

For operational logs, use **Settings → Devices & services → Extended OpenAI Conversation → Enable debug logging**. Reproduce the issue, then disable debug logging to download the log. Review it before sharing; automatic redaction is not guaranteed. **Extended OpenAI → Usage & Maintenance → Request debugging** separately enables deeper per-request capture; neither enables the other. See [Logging](../reference/logging.md).

## Still stuck?

Start from [Troubleshooting](../troubleshooting.md), then search or open an issue in the [GitHub repository](https://github.com/conorod1992/extended_openai_conversation/issues).
