# Request debugging

Open **Extended OpenAI → Usage & Maintenance → Request debugging** to inspect a recent turn handled by Extended OpenAI, including any requests it sent to the AI provider.

This is mainly a troubleshooting tool. Captured requests can contain private Home Assistant context or conversation content, so treat them as sensitive diagnostic data.

This is separate from Home Assistant's **Enable debug logging**, which records integration operational logs. Neither switch enables the other. For ordinary troubleshooting, start with [HA debug logging](../reference/logging.md).

## Preview effective request vs request debugging

Under **Assistant → Prompt & context**, **Preview effective request** shows the instructions, context, available tools and request settings for a brand-new message. It runs locally without calling the provider or saving changes. Review anything you copy because it can include private instructions or Home Assistant entity state.

For camera inspection and [Request Rule creation](request-rules.md#create-a-request-rule-in-conversation), the preview reflects your signed-in account and current settings. An unsigned satellite request or a Request Rule override can have different tools. Previewing does not fetch a camera frame, create a rule or run a device action.

Because it is only a preview, it cannot include details that exist only during a real conversation, such as the actual user message, previous conversation/tool-call history, memories chosen for that request, credentials, or provider-only framing.

**Request debugging** captures actual turns. A turn handled locally by Extended OpenAI can include its input and result with zero provider calls. When a turn does call the provider, the capture helps explain what was sent and how the provider responded.

For satellite-specific tools, Memory ownership, or local-handling precedence,
enable capture and reproduce the request on the affected satellite. Management
tests do not reproduce its unsigned identity or device context. If Home
Assistant handles the command before it reaches EOAI, EOAI has no turn to
capture. Check the Assist pipeline's own trace in that case.

An incomplete capture means the recorder could not retain some diagnostic data. The turn can still succeed. Token totals use the settled provider counts used by Usage, including provider calls whose detailed capture was omitted. The view distinguishes reported zero, partial usage and unavailable usage. A capture can show preparation time or an early failure before a Usage run ID exists.

**Cached** shows cached input tokens reported for model calls, including calls whose detail was omitted. A dash means the provider did not supply a cache count. A partial value means some calls lacked a cache count or a comparable input total. The cache ratio uses only calls with both counts. Embedding calls are excluded from model cache statistics.

## What to check

When diagnosing a request, look at:

- the system prompt and generated Home Assistant context
- which Function Tools and hosted tools were actually available
- the selected model/API mode and request parameters
- conversation and tool-call history relevant to the request
- whether memory, Knowledge or archive retrieval added context
- which decisions were made, including Request Rules, tool validation, recovery and speech preparation
- whether tool handlers returned, whether preparing their results failed or was cancelled, and which effects the integration confirmed, rejected, scheduled or could not confirm

Refresh the page to see active captures, elapsed time and the current execution phase. **Reply ready** measures when the final speech text was prepared. Compare the raw provider output with the final reply prepared for Assist. Raw output can include text before a tool call, while the final reply reflects the selected answer and any speech processing. Provider timing fields distinguish diagnostic preparation, dispatch, response arrival or stream opening, consumption and validation.

The first-text and first-action fields report the first raw text or tool activity the recorder observes. Once it skips an event at the scan limit, an unobserved timing is marked scan-limited. If the terminal response later shows that signal, its arrival time is reported separately as an estimate. The **Session handling** column reflects the admitted conversation and whether history was reused. A replacement Home Assistant conversation ID with no reused history is a new session.

For token and request totals rather than request contents, use [Usage statistics](usage-statistics.md). For provider connectivity and general agent health checks, use **Usage & Maintenance → Diagnostics**.

### Reading the reply time limit

In a captured provider request, `remaining_reply_ms` shows how much time was
left at dispatch. A true `after_tool` marks a follow-up round. Compare that
round's `response_received_ms` and `duration_ms` to see how long the provider
took to start and finish replying. A missing timing means the recorder could
not observe that stage.

`sdk_submissions` counts entries into the SDK request method during capture.
Automatic SDK retries and their backoff are disabled on Extended OpenAI's
provider clients. A prepared request can fail before submission. A missing
count means no measurement is available. The count cannot establish how a
proxy handled a request, whether a provider billed it or how many physical
actions took place. Usage keeps its separate logical request and token totals.

## Privacy and retention

Only administrators can enable or inspect captures. Capture is off by default and records future runs for the selected agent. The default capture limit is **10 runs**; choose **5**, **10**, **25**, or **50** under **Capture limit**. This is a maximum. Large captures can cause older captures to be removed sooner to stay within the memory limit.

Captures are held in memory. Restarting Home Assistant clears them, turns capture off and resets the limit to 10. Turning capture off prevents new captures. **Clear captures** removes retained runs and stops recording active captures for the selected assistant. The underlying assistant requests continue. New requests can start captures when capture is still enabled. Integration-wide limits also cap concurrent and retained captures across assistants. The **Usage data retention** settings apply to content-free Usage records.

Use **Browse run** or **Browse request** to read retained fields and provider events a page at a time. Use **Download retained capture** to save all retained data in a single JSON file with schema, integration, Home Assistant and SDK versions. Home Assistant streams the download from memory. **Copy visible page** copies the current preview or inspection page. Review files and copied material before sharing because prompts, arguments, results and retrieved context can contain private text.

The recorder checks a bounded prefix of the configured connection credential and its standard URL-encoded variants. It also checks for credentials split within a supported Responses string delta or Chat Completions text or function delta stream. When checking for split credentials, it masks captured Chat tool names and argument fragments whenever the choice or tool-call index is missing or unusable. It uses bounded histories and may mask extra fragments at the limit. Arbitrary encodings, unsupported event fields and fragments spread across unrelated output items or fields may escape detection. Review every capture before sharing.

The run outcome describes the assistant request. The JSON reports capture loss, deliberate credential redaction, intentionally omitted embedding vectors, and unavailable measurements separately. **Management view truncated** means some retained data did not fit in the preview. **Capture incomplete** means some data was unavailable during capture. The download includes the material that survived capture limits and redaction.

Provider payload character counts and digests describe credential-redacted JSON. A missing measurement means the recorder could not measure that value within its limits. Token estimates use characters divided by four. Input and tool breakdowns based on partial payloads are marked partial. Usage from the provider remains separate.

## Camera frames

For [camera inspection](home-assistant-access.md#camera-inspection-in-assist), Request Debugging shows the selected camera, retrieval time, prepared dimensions, image detail, and acquisition or send outcome. The general request payload and its digests use the text receipt. The camera continuation omits generic raw provider events.

Turn on **Capture camera frames** before reproducing a turn to retain the exact prepared JPEG sent to OpenAI. This option is off by default and camera inspection works with it off. Frames are held in memory for up to 15 minutes under the same capture limits. **Clear captures**, turning off **Capture camera frames**, and restarting Home Assistant remove them.

In the debug run, **Preview camera frame** shows the submitted image when your account still has read access to the original camera. The download normally contains only the diagnostic data. Select **Include camera frame in download** to include the exact JPEG as Base64 in the JSON file. Home Assistant checks permissions again when serving the preview or download. A downloaded file is outside Home Assistant access controls.

If you request a frame and it expires or becomes unavailable, the download fails. To save only the remaining diagnostic data, clear **Include camera frame in download** and download again. The assistant never takes a new picture to replace a missing frame.
