# Troubleshooting

Start with the simplest possible conversation-agent configuration, confirm it works, then enable advanced features one at a time.

## Management stops loading after a HACS update

Restart Home Assistant to finish the update, then reopen Management. If the
page was already open, reload it. Avoid changing settings until the restart
finishes. On older releases, a fresh visit can fail because Home Assistant
still requests a file that HACS replaced.

Starting with this update, Extended OpenAI keeps an in-memory copy of the
panel files from startup, including sections you open later. A running
older release cannot use this safeguard until you restart. If a section
cannot safely load with the versions currently in memory, you may see a
request to restart Home Assistant.

## Management asks me to update my browser

Home Assistant can open in some older browsers that lack features Management uses.
Update your browser or Android System WebView, then reload Home Assistant. On a
device that cannot be updated, open Management in a current Chrome, Firefox or
Safari on another device. Your saved settings stay in Home Assistant.

## The integration does not appear after installation

Check that the folder is exactly:

```text
<config>/custom_components/extended_openai_conversation_responses/
```

and contains the integration's `manifest.json`.

Then restart Home Assistant and check the logs for component-loading errors.

## The assistant cannot see or control an entity

First check Assist exposure and the requesting user's access:

1. open **Settings > Voice assistants > Expose**
2. confirm the entity is exposed
3. retry a simple request using that entity's normal friendly name

Then check the agent's Home Assistant access settings, enabled Function Tools, and Guest Mode. Voice Identity selects retained-data scope; mapping a satellite to an administrator does not grant that administrator's action permissions. See [Home Assistant access](features/home-assistant-access.md).

You do not need a custom function for ordinary exposed-entity control.

## API authentication fails

Confirm that:

- the API key belongs to the provider configured in the integration
- the key has not been revoked
- the account/project has the required API access
- **Base URL** is correct

A ChatGPT subscription does not itself provide an API key. Eligible subscriptions may offer [claimable API credits](https://developers.openai.com/api/docs/guides/chatgpt-api-credits); check the linked API organisation's credits or billing.

Home Assistant can still show a reauthentication form after a later request
succeeds. Check the affected assistant with [Test agent](#use-test-agent)
before replacing a shared key. An error that mentions the **previous provider
connection** tells you that the old connection failed. The replacement may work.

## A provider request failed

If the request involved an action, check what happened before repeating it.
The action may have run before the assistant lost the provider's reply.

“Home Assistant accepted the command” means a service handler returned
successfully. Check the device or the automation trace for the actual result.
For a batch, the assistant can report how many commands Home Assistant
accepted and how many it could not confirm. A generic error alone does not
prove that no action took place.

If a similar request is blocked because the provider never acknowledged
an earlier result, verify the state first. A fresh conversation or restart
can lose the protection against repeating a toggle, notification or script.

- **Model reply timed out** — Check provider health and the [reply limits](configuration.md#reply-limits).
  Check the satellite setting if Home Assistant supplied a satellite ID.

- **Connection lost or service unavailable** — Check the network and provider
  status. Once service returns, use **Test agent** to check the connection.
- **Rate limit** — Wait for the limit to clear. For a **quota or billing
  limit**, check the provider account's balance and project spending limit.
- **Model unavailable** — Check the model or Azure deployment name and your
  account's access. If Home Assistant reports a retired model, change it in
  **Assistant → Model & provider** or use **Reconfigure** on the AI Task agent.
  If a Request Rule selected the model, update that rule's override.
- **Repeated request stopped** — The AI service reused an identifier from a
  previous action. Check the result in Home Assistant before repeating it.
  If this recurs, check the provider or proxy for repeated responses.
- **Action unavailable** — Check the assistant's enabled tools, device
  availability and access permissions. Automatic correction does not grant
  access to a device or override a refusal.
- **Empty or interrupted reply** — Check the provider and any proxy between
  Home Assistant and the provider. Confirm the proxy supports streaming. Check
  the action result before repeating a command.
- **Setup continued without verifying the model list** — The initial check
  failed. Local features may still work. Run the live test in Diagnostics to
  check whether the selected model can answer.

For a conversation assistant, repeated matching connection, rate limit or
availability failures can share a warning for five minutes. Grouping warnings
does not suppress Assist error responses. Enable integration debug logging to inspect
the provider status, request stage and model when available. Request debugging
is a separate opt-in feature. Review any captured data before sharing it.

## An Overview check could not load

When Memory, Knowledge Library or Guest Mode status cannot be read, check
Home Assistant storage permissions, available space and device health.
Keep the existing files. After resolving the issue, refresh Overview or
use the retry button for that check. Missing status does not establish
whether Guest Mode restrictions are active.

## A model works in Chat Completions but not Responses

Your provider or selected model may not implement a compatible `/v1/responses` endpoint.

In **Assistant → Model & provider**, set **Provider API format** to **Chat Completions** and test again. For an unknown text-only model, see [Compatibility](reference/compatibility.md#model-ids-and-api-selection) for the other settings to check.

For direct OpenAI, confirm the selected model supports the feature you are trying to use. For custom providers, consult the provider's API documentation rather than assuming that “OpenAI-compatible” includes Responses.

## Web Search does not work

Web Search in this integration requires direct OpenAI Responses usage.

Check that:

- the Base URL is the global OpenAI endpoint or a [recognised official regional endpoint](reference/compatibility.md#web-search)
- API mode resolves to Responses
- Web Search is enabled
- the selected model supports the hosted Web Search tool

It is not available through Chat Completions, third-party endpoints or proxies, or Azure OpenAI in the current implementation.

## Voice follow-ups do not happen

Check **Assistant → Spoken response → Listen for a follow-up** and the voice client.

Set the mode temporarily to **Always**:

- if Always works but Conditional does not, investigate the model/response behavior
- if Always also does not work, the voice client may not support Home Assistant's `continue_conversation` signal

## Memory does not remember something

Check that memory is not Off. Test as an authenticated Home Assistant user, or check the source device's retained-data scope under **Assistant → Voice & identity**. Unidentified voice requests are unretained by default and cannot save or retrieve persistent memories. Household scope also requires Shared Memory to be enabled, with a mode that permits the intended operation. See [Voice Identity](features/voice-identity.md) and [Persistent memory](features/persistent-memory.md).

In **Manual** mode, explicitly say something like:

> Remember that I prefer temperatures in Celsius.

Then start a separate conversation and ask for the fact.

If **Automatically include memories** is `0`, the model must use memory tools to retrieve stored information rather than receiving local matches automatically.

You can inspect stored records from **Extended OpenAI → Data & Memory → Memories**.

## A voice device uses someone's memory unexpectedly

In **Assistant → Voice & identity**, first check whether Home Assistant
attached a signed-in user. That identity takes precedence. For an unsigned
request, inspect the device and any legacy satellite assignment, then check
**Unassigned-device fallback**. On a shared device, choose shared household
data or an explicit no-retained-data assignment if appropriate. Review
**Behaviour with these settings** and confirm any new personal-data access
when saving. [Voice Identity](features/voice-identity.md)

## A delayed command runs immediately or does not appear in Scheduled Actions

1. Turn off **Prefer handling commands locally** in the Home Assistant Assist pipeline for this test so the phrase reaches EOAI. Choose a phrase that does not match an EOAI Request Rule.
2. In **Capabilities → Home Assistant & local handling**, enable **Send delayed actions to Function Tools** and save. This routes delayed commands that reach EOAI. Turn off EOAI’s general local handling during the test to isolate the Function Tool path.
3. Enable the **Execute services** preset, which accepts relative delays and clock times. Existing compatible cards can opt in with `action_timing: true`. The object-shaped `delay` input is the legacy method for relative delays.
4. Ask “Turn off the kitchen light in twenty minutes.” Look for an action ID and due time, then verify the entry under **Scheduled Actions**. Home Assistant manages its ordinary timers and native scheduled commands separately.

If a confirmed action disappears without running, check its deadline, tool availability, and current authorization. By default an action expires 15 minutes after its due time. For a satellite alarm, check both timer dispatch and the audible ring. [Scheduled Actions walkthrough](features/delayed-function-tools.md)

## Guest Mode says the policy needs repair

In **Capabilities → Guest Mode**, choose **Review repair**, inspect the
recovered selectors and replace damaged choices. **Save changes** applies the
reviewed policy. If the page says **Unavailable**, also check the reported
storage status before assuming access has returned. A legacy allow-list can
be reviewed separately through **Review converted settings**.
[Guest policy repair](features/guest-mode.md#repair-a-malformed-policy)

## A custom function fails

Reduce the function to the smallest failing example.

Check:

- the `spec` name and parameter schema
- required fields
- Home Assistant service/action names
- entity IDs
- Jinja templates
- whether the underlying Home Assistant action works outside the model

Where possible, test the Home Assistant script/action independently first. Then expose a thin model-facing wrapper around known-working logic.

## The conversation loses old context

Check **Assistant → Conversation → Trim history after** and the selected history strategy.

If the conversation exceeded the threshold, older turns may have been removed, summarized, or cleared according to the configured strategy.

Persistent memory is separate from conversation history: a remembered fact can survive context truncation, but ordinary chat history does not become persistent memory automatically unless Automatic memory chooses to store an appropriate fact.

Automatic persistent-memory ranking selects a bundle on the first eligible model-handled turn of a logical conversation, using its effective AI input. Local-only commands do not select it. If the topic changes, ask the assistant to use `memory_search`; the initial bundle is intentionally stable. In hybrid semantic mode, an unsupported embedding endpoint/model or request failure is logged and retrieval continues lexically. Verify the configured OpenAI-compatible provider supports the selected embedding model. Hybrid mode adds no LLM/classifier call, exports no raw embeddings, and does not guarantee perfect semantic matches.

## The assistant does not use a Knowledge source

Open **Extended OpenAI → Data & Memory → Knowledge Library** and select the conversation agent you are using. Check **Allow the assistant to use Knowledge** and confirm that at least one source is marked **Available to assistant**. The tools are absent when the feature is off or no enabled sources remain. Guest Mode can restrict the permitted sources further.

Search matches words and phrases. Add likely search terms to the source title or description and split unrelated material into focused sources. Saved edits take effect without restarting Home Assistant. [Knowledge search behaviour](features/knowledge-library.md#search-behaviour-and-limitations)

## Knowledge Library is read-only

If Home Assistant reports a storage repair, copy any readable sources you
need and preserve the original files. You can turn off **Allow the assistant
to use Knowledge** during repair. If a valid backup cannot be restored into
the affected assistant, restore it into a clean one.
[Knowledge recovery](features/knowledge-library.md#manage-knowledge-sources)

## Usage values look incomplete

Compare like periods in **Usage & Maintenance → Usage**. A local EOAI turn
can count as one run with zero provider requests. A turn that uses tools can
make several requests. A provider can omit token metadata, and **All
available** reports stored daily history, which can differ from lifetime
totals. Usage displays tokens and counts without monetary estimates.

If the page reports temporary accounting or incomplete storage, inspect that
status before clearing anything. **Clear recent details** can recover loaded
request or run history while preserving healthy aggregates. Unreadable
stores and damaged aggregates require separate recovery.
[Usage accounting and retention](features/usage-statistics.md)

## Quiet Hours is active but a satellite did not change

The Quiet Hours entity reports the scheduled window. In **Capabilities →
Quiet Hours**, check the satellite's selected speaker or wake-sound control and
look for a pending adjustment, an unavailable control or **Manual selection
required**. A speaker already within its starting limit can stay unchanged.
A later manual or automation adjustment is respected. Pending restoration
can continue after the window ends.
[Quiet Hours device status and restoration](features/quiet-hours.md#retrying-restoration)

## I need to change a provider connection

For a new key on the same connection, use **Change API key** in **Diagnostics**.
For a different provider or endpoint, use **Reconfigure** on the parent entry
in **Settings → Devices & services**. Both changes affect every assistant and
AI Task on that entry. [Review the steps before changing the connection](getting-started/manage-connection.md).

If Home Assistant cannot confirm an update, check whether the entry loaded
and run diagnostics before retrying. A successful model list check does not
confirm access to an individual model.

## Prepare a support report

As an administrator, choose the affected Conversation assistant under
**Extended OpenAI → Usage & Maintenance → Diagnostics**. Find **Prepare a support
report**. Previewing reads saved settings in Home Assistant. It makes no
provider request and posts nothing.

1. Choose **What changed recently?** or leave **Not sure** selected.
2. Leave **Include latest debug summary** off unless you want to add the
   outcome, last recorded step and tool receipt from this assistant’s latest
   finished Request Debugging capture. It may describe a different turn.
   The switch does not start a capture. An unconfirmed receipt means the
   action may already have run. Check the device or service before trying again.
3. Choose **Preview report**. Check the versions, provider category, saved
   and resolved API, read-only setting and tool count. This count includes
   disabled definitions. A Request Rule can change the API for one turn.
   The report withholds model names, addresses, keys, messages and images.
4. If you want to share the text, choose **Copy report**. If your device
   blocks clipboard access, use its Copy command on the selected text.
   Paste only what you want to share, with the steps you took, what you
   expected and what happened. Use fictional names and examples.
5. **Clear preview** removes the text from this view. The clipboard and
   any retained debug captures are separate.

## Check an assistant without sending a test request

Download the integration diagnostics from **Settings → Devices & services**. For each conversation assistant, check the effective provider API format, camera inspection settings and route compatibility, shortcut creation policy, and whether the satellite repeat runtime is loaded. A `null` compatibility result means the check could not be made. These checks do not capture an image, verify access to a particular camera or satellite, or test a Request Rule override. Guest Mode and caller permissions still apply.

Request Rule counts reflect the loaded, saved configuration. Rules with diagnostics can also count as enabled or disabled. Missing counts mean the rules are unavailable or have not loaded. These summaries omit rule text, selected user IDs, satellite replies and camera images. Review the full download before sharing it, as it includes model names and assistant identifiers.

## Use Test agent

Select the conversation agent under **Extended OpenAI → Usage & Maintenance → Diagnostics**, then choose **Run diagnostics** in **Test assistant**. Conversation-agent reconfiguration in **Settings → Devices & services** directs you to this panel.

The test checks local configuration plus at most one minimal model request. It does not execute Home Assistant device or service actions.

The separate **Run live request** feature runs the normal request pipeline and can perform real actions, write memories, or consume API usage. Use harmless wording and test devices when checking Request Rules or tools.

## A save reports a conflict or its result is uncertain

The management UI checks that an editor is still based on the current saved configuration. If another tab or automation changes it, load the latest saved version and review your edits before saving again. **Save changes** applies the shared settings draft; Function Tool, Group, Rule, Knowledge, and policy editors have their own save actions.

If a connection drops while saving, the change may already have been committed. Let the panel reconnect and read the current saved state before retrying. Recovered unsaved edits are a browser convenience, not a backup; restarting Home Assistant or changing browsers is not a reliable way to preserve a draft.

If Home Assistant reports a storage problem, check available space and write access. Refresh the affected list and check whether your change is already there before adding the same memory or rule again. If the list cannot load, preserve your backups and check **Settings → System → Repairs**.

If a native **AI Task** form reports that the task changed, note your edits before closing the form. Reopen the task and compare its current settings with your notes. Saving from the stale form is blocked.

If **Restore outcome is unknown** appears, refresh the selected assistant
and inspect the saved sections and connection before retrying. When recovery
is pending, preserve the journal and follow the restart or storage guidance
shown by Home Assistant. [Interrupted restores](features/backup-restore.md#interrupted-restore-or-uncertain-result)

## Retained data or settings cannot be loaded

EOAI can block access to damaged retained data. Check Home Assistant Repairs and the integration's diagnostic message. A warning can be delayed if Home Assistant cannot update Repairs. If a restore journal still affects a shared provider, the warning can remain after you remove the assistant that started the restore.

Keep a Home Assistant backup and any existing private agent backup before attempting recovery. Preserve the files in `.storage` even if a warning disappears.

For recovery into a clean assistant when the affected assistant cannot initialize, see [Backup & Restore](features/backup-restore.md). An agent backup restores only the sections it contains; it cannot replace a full Home Assistant backup.

Download the integration diagnostics from its entry in **Settings → Devices & services**. Each conversation assistant includes a `storage_recovery` report with counts of active stores, preserved corruption files, unavailable stores and whether a local restore journal is present. This part of the report inspects file names and types without opening or modifying their contents, and omits private file names and paths. Known quarantined stores and stores blocked by pending restore recovery are not initialized to collect their statistics; healthy sections remain available.

`content_validated: false` is deliberate: the report cannot establish that an existing file or journal is usable. Preserved corruption files may remain after a successful repair; they are not alone evidence of a current failure. Missing files without preserved evidence may simply mean a feature has never been used. A failed directory inspection is reported separately rather than treated as an empty, healthy store.

Preserve the original files, any local recovery journal and your backups. If no usable journal exists, diagnostics cannot reconstruct missing records or authorize replacing a damaged store. Recover a known-good private backup into a clean assistant and verify its selected sections before moving use to it. If no suitable backup exists, seek administrator repair with Home Assistant stopped and retain a private copy of the original data. Do not copy a journal from another assistant or delete corruption files to bypass the repair barrier.

## Enable debug logging

Use **Settings → Devices & services → Extended OpenAI Conversation → Enable debug logging**, reproduce the issue, then disable debug logging to download the log. Review it before sharing; Home Assistant does not guarantee automatic redaction.

This captures operational logs. EOAI's separate **Request debugging** feature captures deeper per-request details; neither switch enables the other. See [Logging](reference/logging.md) for details and privacy precautions.

When reporting an issue, include the smallest relevant log excerpt and redact credentials, private URLs, entity data, and conversation text as necessary.

## What to check when a warning appears

| Log or status | Where to investigate |
| --- | --- |
| Provider authentication, model, or API format | Check **Chat model** and **Provider API format** in **Assistant → Model & provider**. Use **Usage & Maintenance → Diagnostics → Run diagnostics** to test the connection. |
| Provider response limit or rejected parameter | Check **Maximum response length (tokens)** in **Assistant → General**. Review the model parameters in **Assistant → Model & provider**. |
| Function Tool or Request Rule failure | Open its editor. Check the Home Assistant trace and verify the actual outcome before repeating an action that may have taken effect. |
| Speech regex worker or replacement failure | Use **Preview spoken text** in **Assistant → Spoken response**. If a custom replacement fails, speech uses the text from before custom replacements. |
| Store needs repair or restore recovery is pending | Preserve the files and consult [Backup & Restore](features/backup-restore.md). Restart Home Assistant if the warning says it can resume a saved transaction. |
| Scheduled Action abandoned | Check the assistant, Function Tool and due time in the warning before rescheduling. |

## A shared connection or tool needs review

Check **Settings → System → Repairs**. If multiple assistants share a connection,
the legacy connection ID selects the last available assistant in saved order.
Adding, disabling or removing an assistant can change that selection. In each
listed Assist pipeline or automation, select the intended `conversation.*`
entity. Check templated IDs, scripts and external callers yourself. EOAI checks
loaded pipelines and literal `agent_id` fields in loaded automations. It does
not rewrite them. Review **Prefer handling commands locally** separately.
Home Assistant may execute matching commands before a read-only assistant
receives the request. Reload the integration to recheck the selections.

If a selected MCP server was removed or replaced, verify the server and its
permissions. For each affected assistant open **Function Tools**, remove the
old selection and select the intended tool again. Reusing the application
name does not transfer a grant to a different installation.

If Home Assistant cannot confirm that a user account is active, EOAI blocks
the affected user access. Check the account and Home Assistant version, then
update the integration and retry. A system request has separate permissions.

## A repeated action was held

Under **Settings → Devices & services → Extended OpenAI Conversation
(Responses) → Configure → Repeat protection**, enable the actions to guard on
this connection. Saving reloads the connection. The choices apply to live
native service tools calling `lock.unlock`, `cover.open_cover` and
`script.turn_on`. They require a signed-in caller and specific targets.
Protection is off by default.

For 60 seconds from dispatch, another matching operation for the same caller,
assistant and target set is held, even in a new conversation. Check the actual
result before retrying. For a request with just entity targets an administrator
can open **Configure → Review repeated action**, check the assistant, caller,
targets and time remaining, and allow one matching retry. Listing the same
entities in another order within one service call still matches. Separate
actions keep their original sequence. Approval does not run
anything. The caller must retry before the original window ends. Permissions
still apply. If a target's registry entry or device changes, the approval
cannot be used for the replacement. For entities without a registry entry,
EOAI can only compare entity IDs. If additional arguments are present, wait
for the window to end.

Records are temporary and cleared on unload. This cannot identify the person
speaking through a shared device. It does not cover local Home Assistant
handling, separate script services, scheduled jobs, overlapping groups or
other tools that can perform the same physical action.
