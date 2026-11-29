# Request debugging

Open **Extended OpenAI → Usage & Maintenance → Request debugging** to inspect a recent turn handled by Extended OpenAI, including any requests it sent to the AI provider.

This is mainly a troubleshooting tool. Captured requests can contain private Home Assistant context or conversation content, so treat them as sensitive diagnostic data.

This is separate from Home Assistant's **Enable debug logging**, which records integration operational logs. Neither switch enables the other. For ordinary troubleshooting, start with [HA debug logging](../reference/logging.md).

## Preview effective request vs request debugging

Under **Assistant → Prompt & context**, **Preview effective request** shows the instructions, context, available tools and request settings for a brand-new message. It runs locally without calling the provider or saving changes. Review anything you copy because it can include private instructions or Home Assistant entity state.

Because it is only a preview, it cannot include details that exist only during a real conversation, such as the actual user message, previous conversation/tool-call history, memories chosen for that request, credentials, or provider-only framing.

**Request debugging** captures actual turns. A turn handled locally by Extended OpenAI can include its input and result with zero provider calls. When a turn does call the provider, the capture helps explain what was sent and how the provider responded.

An incomplete capture means some diagnostic data could not be collected. The capture can still show a successful turn and provider-reported token totals from Usage accounting. Usage run IDs are assigned after Home Assistant admits the conversation and the assistant sets up the turn. A capture can include preparation time or an early failure before a Usage run exists.

## What to check

When diagnosing a request, look at:

- the system prompt and generated Home Assistant context
- which Function Tools and hosted tools were actually available
- the selected model/API mode and request parameters
- conversation and tool-call history relevant to the request
- whether memory, Knowledge or archive retrieval added context
- any provider error or malformed response shown with the request/run

For token and request totals rather than request contents, use [Usage statistics](usage-statistics.md). For provider connectivity and general agent health checks, use **Usage & Maintenance → Diagnostics**.

## Privacy and retention

Only administrators can enable or inspect captures. Capture is off by default and records future runs for the selected agent. The default capture limit is **10 runs**; choose **5**, **10**, **25**, or **50** under **Capture limit**. This is a maximum. Large captures can cause older captures to be removed sooner to stay within the memory limit.

Captures are held in memory. Restarting Home Assistant clears them, turns capture off and resets the limit to 10. Turning capture off prevents new turns from starting a capture. A turn already being captured can still appear when it finishes, even after you clear the list. To remove all captures for the selected assistant, turn capture off, wait for active turns to finish, then select **Clear captures**. The **Usage data retention** settings apply to content-free Usage records, not these captures.

The management view pages through provider requests and bounds large fields. Copying a visible page or the first page does not export every provider request or guarantee an untruncated provider payload. Review copied material before sharing: private text can appear inside prompts, tool arguments, results, or retrieved context even when connection credentials are excluded from request settings.

The run outcome describes the request itself. A separate capture indicator reports lost data or unavailable measurements. In the JSON, `capture_fields` describes capture attempts for user input, the system prompt, retrieved memories, and the final result. An absent entry for one of those fields means no capture was attempted. `truncated` marks capture loss and `redacted` marks deliberate credential removal. Provider request and response metadata similarly identify capture loss and redaction. Management field limits and provider pagination have separate metadata.

Provider payload character counts and digests describe credential-redacted JSON. A missing measurement means the recorder could not measure that value within its limits. Token estimates use characters divided by four. Input and tool breakdowns based on partial payloads are marked partial. Usage from the provider remains separate.
