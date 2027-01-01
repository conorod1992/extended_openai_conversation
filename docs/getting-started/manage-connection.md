# Change or remove a provider connection

One provider entry can serve several conversation assistants and AI Tasks.
Check the entry name and the assistants listed under it before making a change.

## Change just the key

Open **Extended OpenAI → Usage & Maintenance → Diagnostics** for one of the
assistants and choose **Change API key**. This changes the shared key while
keeping the endpoint. If Home Assistant asks you to reauthenticate, you can
also use that prompt. If the connection changed while the page was open,
refresh it and check the provider before entering the key again.

## Custom HTTP headers

If a gateway requires extra credentials or routing information, open
**Settings → Devices & services → Extended OpenAI Conversation (Responses)**
and choose **Configure → Custom HTTP headers** on its provider entry.
Only active administrators can edit these settings. Static headers apply to every
assistant and AI Task sharing this connection, including model checks,
embeddings and image generation.

1. Check the destination. Use HTTPS for secrets. HTTP sends values in clear
   text. If your gateway requires headers before it will list models, use
   **Skip the model list check** during initial setup and return here before
   using the connection.
2. Choose **Add header** for each pair, for example `X-Title` and
   `Home Assistant`. Use a fixed value. Templates are not evaluated. You can
   reveal a value during entry. To rotate a saved value choose **Replace value**.
   Names are visible, so keep secrets in the value only. To return to the draft
   without adding or replacing a header, clear the inputs and submit.
3. Review any account override. `Authorization`, `api-key`, `Cookie`,
   `OpenAI-Organization` and `OpenAI-Project` require separate approval.
   A custom field replaces the matching field. Other fields can still be sent.
   If a header supplies the active credential, replace its value here.
   **Change API key**, reauthentication and key updates through `change_config`
   stop when the SDK key is hidden by `Authorization` (OpenAI and Azure v1)
   or `api-key` (dated Azure). Remove that override before rotating the key.
4. Choose **Test connection** to send the draft with a model-list request.
   This is optional and can fail on a working gateway without model listing.
   It does not check every model or permission. To go back without sending,
   submit with the switch off.
5. Check the header names and overrides, then select **Save changes** and
   confirm. This reloads the connection. Closing the flow loses unsaved edits.
   To stop sending a header, choose **Remove from draft** and save.

The limit is 32 headers and 16 KiB in total. Names are case-insensitive HTTP
tokens up to 128 characters. Values must be 1–8192 printable ASCII characters
without leading or trailing spaces. HTTP routing, proxy authentication,
framing and content transport fields such as `Host`, `Content-Type` and
`Content-Length` are reserved.

EOAI binds headers to the approved scheme, host and effective port. Use the
final address because redirects are blocked. To switch destinations or
recover after an environment address changed, choose **Reconfigure** and
select **Clear custom HTTP headers**. Enter a key for the new destination.
The connection check omits the old headers. Saving removes them from the
connection. Add them again only after checking the new provider. A path change on the same origin can reach a different application.
Review headers before changing paths too.

Home Assistant stores these values in the connection entry alongside the API
key. Protect access to its configuration files and system backups. EOAI omits
the entire provider connection from private exports while custom headers are
set. Keep a separate secure copy. Avoid putting values into prompts, names or
other exported fields. Provider and proxy logs are outside EOAI's control.

**Before downgrading**, read the [private backup warning](../features/backup-restore.md#before-downgrading-with-custom-http-headers).
EOAI 7.0.0 and 7.0.2 can export saved header values with the provider connection.

Request Debugging checks for header values and individual cookie values in
captured text. Simple `X-Title` values (including hyphenated titles), two-letter
`X-Region` codes and numeric header values may appear as dots in ordinary text.
A match in a field containing a URL or authentication text can hide the whole
field. If a long cookie list would exceed the redaction limit, EOAI
skips that debug trace. If a redaction could cover only the beginning of a
long credential, EOAI stops saving the contents of later events in that
response stream. The assistant still receives the response and EOAI can
still record its completion status. Treat traces as private because a provider
can transform or echo parts of a credential.

### Group requests by conversation

If you use a gateway to track cost or trace tool calls, open **Configure →
Custom HTTP headers → Conversation ID header**. This option starts off.
Check the destination, enable **Send an opaque ID**, then choose **Save
changes** and confirm. Use HTTPS. Anyone who sees the header can link
requests, including those in Guest Mode. A gateway may log the value or
forward it upstream.

The default name is `X-Conversation-Id`. For a gateway with a different
convention, choose an unused `X-` name. The name counts towards the header
limits above. Remove any static header with the same name first. With
[LiteLLM](https://docs.litellm.ai/docs/proxy/cache_aware_routing), try
`x-litellm-session-id`. Check whether your proxy already supplies
`x-litellm-trace-id`, which can take precedence. If your reverse proxy maps
`X-Conversation-Id` to OpenTelemetry baggage, keep the name that mapping
expects. Check trace attributes and spend records separately.

EOAI sends an opaque value such as `eoai-` followed by 32 hexadecimal
characters. It uses a fresh random key each time Home Assistant starts.
The header contains no raw conversation, user, assistant or guest ID.
Changing the approved provider address also changes the ID. Separate
assistants, user scopes and Guest Mode have separate groups.
Grouping follows conversation continuity. With Home Assistant's default
behaviour, separate voice commands may start separate conversations.

- Both Chat Completions and Responses include the header on conversation
  requests, tool rounds, supported camera follow-ups and context summaries.
- Standalone AI Tasks, embeddings, image query actions, model checks and
  assistant tests omit it. Grouped costs can therefore exclude some usage.
- **Test connection** checks model listing only. To verify grouping, send two
  messages in one Assist chat, then start a new chat. At the gateway, expect
  the same value twice and a different value in the new chat. EOAI keeps the
  header value out of Request Debugging. Existing chat details can still
  contain Home Assistant's own conversation ID.
- To stop grouping, turn off **Send an opaque ID** and save. Changing the
  provider address, including its path, requires fresh approval. Redirects
  are blocked. EOAI private exports omit this permission. Using this option
  alone still allows the provider connection to be exported.

## Change provider or endpoint

!!! warning "Check who will receive your data"
    Changing this connection changes where requests from every assistant and
    AI Task on the entry can go. Depending on the features you use, requests
    can include conversation history, saved memories, Knowledge excerpts or
    images. Check the destination and its data practices before continuing.
    If you want an independent assistant, add a separate provider entry.

1. In **Settings → Devices & services**, open **Extended OpenAI Conversation
   (Responses)**. From the menu beside the **provider entry**, choose
   **Reconfigure**.
2. Enter the complete connection settings. Supply the full base URL, including
   its path. For direct OpenAI, use `https://api.openai.com/v1`. If you used
   an environment override, explicitly enter the intended endpoint here.
   Blank organization and API version fields clear those saved overrides.
   See [provider compatibility](../reference/compatibility.md#base-url).
3. Review the destination. The confirmation shows the origin, omitting paths
   and query parameters. Enter a key for that destination and confirm.
   To cancel, close the dialog before submitting.
4. Check that the entry loads. Run **Diagnostics** for the affected assistants
   and review model names, Azure deployments and provider-specific features.
   A disabled entry needs to be enabled before you can test it.

EOAI normally asks the destination for a model list using the entered key.
**Skip the model list check** omits that probe for gateways that cannot list
models. Requests can still send the key. EOAI also checks saved assistant,
AI Task and enabled model-routing settings for known incompatibilities. These
checks do not establish that each model, tool or deployment will work.

For a compatible server, **Use complete replies** applies to all agents on the connection. Turn it on if the server rejects streaming or expects a text field alongside Chat tool calls. Use `local-no-key` when reconfiguring a server that accepts a placeholder key.

New compatible and Azure setups use credentials specific to that connection. They exclude automatic OpenAI organization, project and custom headers from the Home Assistant process. Older entries can inherit these headers. To migrate one, choose **Reconfigure** on that entry. On the review screen check the destination and enable **Use only this connection’s account headers** if offered. For older entries the switch starts on when moving to a new origin. Turning it off can send inherited account or authorization headers to that destination. Leave the model check enabled and enter the intended key and organization. Confirmation tests the candidate before saving. A failed check can mean the connection needs inherited settings. Check the provider before retrying. Connections already using isolated headers keep that protection. This does not change the process environment or other connections. A new dated Azure connection stops before contacting the server if `AZURE_OPENAI_AD_TOKEN` could override the chosen credentials. Check whether your Azure deployment supports the v1 endpoint before changing environment settings shared with other integrations.

The update targets the existing entry and keeps its assistant IDs and settings.
If validation fails, correct the settings and retry. If Home Assistant cannot
confirm the update or the entry fails to load, check the entry status before
retrying. A reload failure does not establish that the old settings are active.

## Before deleting anything

If you want a temporary pause, use **Disable** on the entry. Disabling an
entry is not a request to erase its data. Review any
[Scheduled Actions](../features/delayed-function-tools.md#review-and-cancel-pending-actions)
and cancel unwanted ones before making changes.

If you need to keep data, review [Backup & Restore](../features/backup-restore.md)
and save a private backup for **each** conversation assistant you want to keep.
Check what the backup includes. Private exports can contain credentials and
are unencrypted. Keep them somewhere protected.

## Remove one assistant

In **Settings → Devices & services**, open the integration and find the
assistant under its provider entry. Use the **assistant's** menu to delete it.
Check the name in the confirmation. Deleting the parent entry affects its other
assistants too.

Removing a conversation assistant triggers cleanup of its local EOAI stores,
including persistent and temporary memories, Knowledge, retained conversations,
Usage, Guest Mode settings and Request Rules. Cleanup can be delayed by storage
errors or pending recovery. Recreating the same name is not a restore procedure.

## Remove the integration

1. While EOAI is still installed, use the menu beside the provider entry and
   select **Delete**. This removes the entry and its assistants and AI Tasks.
   Repeat for other entries only if you intend to remove them too. See
   [Home Assistant's removal steps](https://www.home-assistant.io/common-tasks/general/integrations/#removing-an-integration-instance).
2. Check for cleanup or recovery errors before removing the integration files.
   If you installed through HACS, find the repository in HACS and choose
   **Remove** from its menu. Follow any restart prompt.
   [Removing the HACS download](https://www.hacs.xyz/docs/use/repositories/dashboard/#removing-a-repository)
   is separate from deleting an entry.

Deleting an entry starts cleanup of its assistants' local stores. It does not
confirm erasure of every copy. Review exported files, Home Assistant backups,
logs and provider records separately. If a key should no longer work, revoke
it with the provider after checking whether another application uses it.
