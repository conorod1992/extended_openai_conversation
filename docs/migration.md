# Migrating from the original integration

Extended OpenAI Conversation (Responses) began as a fork of `jekalmin/extended_openai_conversation`, but Home Assistant treats the two projects as separate integrations.

## Upgrading this fork to 7.0.0

Use this checklist to upgrade **Extended OpenAI Conversation (Responses)**
from 6.8.3 to 7.0.0.
For installations of the original project, see [Side-by-side
installation](#side-by-side-installation).

### Before upgrading

1. Check that Home Assistant is **2026.7.0 or newer**. Take a complete Home
   Assistant backup for rollback. An agent export is useful for selected
   saved data, but excludes Scheduled Actions, global Broadcast and Quiet Hours
   settings, installed Skill files and external Home Assistant dependencies.
2. Note which delayed commands are still needed. Pending 6.8.3 calls lack a tool
   definition fingerprint, and calls from earlier development builds can have
   an incompatible fingerprint. 7.0.0 discards these calls at expiry or during
   due-time validation. After upgrading, cancel obsolete entries that are still
   listed and reschedule only the actions you still need.
   [Delayed Function Tools](features/delayed-function-tools.md#what-if-the-tool-or-configuration-changes)
3. Check automations listening for
   `extended_openai_conversation_responses.conversation.finished`. It now
   sends completion metadata such as `conversation_id`, `agent_id` and
   `status`. Remove dependencies on the former `user_input` and `messages`
   fields. Upgrading leaves older Recorder events in place.
   [Completion notifications and Recorder](features/credential-security.md#completion-notifications-and-recorder)

### Install and review each assistant

1. When the release is available, update through HACS or replace the complete
   integration directory for a manual installation, then restart Home
   Assistant. Reload the browser or Companion App if it still shows the old
   panel.
2. Open **Extended OpenAI** in the sidebar and select each conversation agent.
   **Data & Memory** holds Memory settings, and **Capabilities** holds **Web
   search & Skills** and **Home Assistant & local handling**. Home Assistant's
   native integration screen still manages the provider connection, assistant
   lifecycle and AI Task options.
3. If your panel shows **Basics** (7.0.2), review the model there. On a panel
   with **General**, use **Assistant → Model & provider**. Also check
   **Assistant → Prompt & context**. Saved model
   choices and custom prompts carry over. Exact historical stock prompts
   adopt the current default. Agents predating the separate date/time and
   exposed-device controls keep those blocks off on migration. Check custom
   prompts before enabling either block to avoid duplicate context. Exact stock
   Function Tool schemas receive compatibility fixes. The historical
   unsupported `gpt-5-mini`/`flex` default changes to the `default` service
   tier. [Review an inherited OpenAI model](#inherited-openai-models)
4. Use **Usage & Maintenance → Diagnostics → Test assistant → Run diagnostics**
   to test the provider. Test a representative local rule, delayed Function
   Tool and Assist follow-up with the users and devices that normally use them.
   Settings pages share a draft. Dedicated collection and policy editors have
   their own save controls.

If you also upgrade Home Assistant to **2026.12**, review saved imports of its
Broadcast tool. [Broadcast upgrade note](features/broadcast.md#upgrading-home-assistant-to-202612)

### Inherited OpenAI models

New direct OpenAI Conversation and AI Task assistants start with GPT-6.1
Terra. During startup migration, a saved direct OpenAI assistant with no
model choice receives Terra if it supports the saved request settings.
An explicit Chat Completions configuration that needs function calling can
receive GPT-5.2 instead. EOAI checks the saved API format, reasoning, tool
and Web Search requirements, and request limits. For AI Task, it also checks
support for caller-supplied tools and Structured Outputs. Saved API and
reasoning choices carry over.

If neither applicable model fits, the assistant keeps its inherited
`gpt-5-mini`. Check for a compatible replacement. The scheduled retirement
date was **11 December 2026**. For Conversation, check **Run diagnostics** and select
the replacement in **Assistant → Model & provider**. For AI Task, check the
integration diagnostics and open the task’s **Reconfigure** flow in
**Settings → Devices & services**.

Explicit model choices, Azure deployments, and custom-provider defaults
carry over. If an earlier 7.0.0 build already saved Terra on a Chat
Completions assistant that uses tools, select a compatible model in that
assistant’s settings.

For GPT-6 Astra, GPT-6.1 Sol, GPT-6.2 Astra, and GPT-6.2 Sol, **Max**
reasoning requires **Responses**. If an assistant uses Max with Chat
Completions, choose **Responses** to keep Max or select **XHigh** to keep
using Chat Completions.

### Check behaviour that changes from 6.8.3

| If you use… | What to review |
| --- | --- |
| Request Rule fuzzy matching | Add explicit wording alternatives for important phrases that relied on fuzzy matching. Legacy enablement and sensitivity are discarded. Rules retain their triggers and still match deterministically. [Matching modes](features/request-rules.md#matching-modes) |
| Function results in Home Assistant templates | Review scripts and rules that read a `call_function` response. 6.8.3 returned a nested `result` containing JSON text. The current action exposes the Function value directly under one `result`. Update paths and remove any now-unnecessary `from_json`. [Updating Function result templates](features/request-rules.md#repair-rules-from-earlier-versions) |
| Image analysis automations | With direct OpenAI, `query_image` with no model and **Auto** API mode now uses GPT-6 Luna over Responses instead of GPT-4.1 mini over Chat Completions. Review templates that read the raw response and set an explicit `max_tokens` if you need to keep the old budget. [Image analysis upgrade details](#query_image) |
| Automations that list, delete, or clear Memory | `memory_list`, `memory_delete`, and `memory_clear` no longer fall back to anonymous Memory. Calls need an active, non-system Home Assistant user and use only that user's Personal scope. Review automations that run without a user. Administrators can manage or reassign **Legacy anonymous** records in Management. [Memory actions](services.md) · [Managing memories](features/persistent-memory.md#management-safety-backup-and-limits) |
| The old delayed device command preference | Review **Send delayed actions to Function Tools** in **Home Assistant & local handling**. It now covers the model path, including when EOAI local handling is off. Ordinary HA timers stay separate. Use a tool with `action_timing: true` or a compatible legacy `delay` schema and confirm a test command appears in **Scheduled Actions**. [Set up and test Scheduled Actions](features/delayed-function-tools.md) |
| Usage sensors in automations or statistics cards | **Usage today** and **Usage this month** retain their IDs and live state history, but stop contributing new long-term statistics. Use **Lifetime usage** for cumulative statistics. It uses `total` rather than the old `total_increasing`. Use the `period_start` date for calendar buckets. If a development build exposed `last_reset`, update those references. [Period sensors and rollback](features/usage-statistics.md#upgrading-period-sensors) |
| Targeted Broadcast voice phrases | The automatic free-form targeted parser gives way to the `Broadcast {message}` shortcut, which queues a whole-home announcement. The existing master setting and saved per-agent `HassBroadcast` exclusions are preserved. **Built-in voice command** defaults on. Use a Request Rule or AI for targeted phrases and check whether HA's own local handling intercepts them first. [Broadcast upgrade details](features/broadcast.md#upgrading-from-683) |
| Persistent or Temporary Memory | Content filtering has been removed. Review retained values and any automatic modes, shared access, provider retrieval, backups and debug captures. Automatic retention depends on the LLM's interpretation. Turning Memory off leaves saved records in place. [Persistent Memory](features/persistent-memory.md) · [Temporary Memory](features/temporary-memory.md) |
| Guest policies or unattended voice devices | Check the handling of an actual unsigned request on each shared device. Voice Identity uses no retained data by default when HA supplies no authenticated user. Review device assignments, the fallback and personal-data confirmation. Existing Guest allow-lists remain enforced until explicitly replaced. Use the policy review or repair controls when shown and check current exposure before saving. [Voice Identity](features/voice-identity.md) · [Guest Mode](features/guest-mode.md) |
| Portable configuration exports or the Skill downloader | **Export configuration** is retired. Use **Custom (private)** to transfer selected sections. Old configuration exports still import. Replace calls to `extended_openai_conversation_responses.download_skill` with a workflow that [copies complete Skill folders and reloads Skills](skills/discover-skills.md). Installed files and saved selections carry over. [Backup & Restore](features/backup-restore.md) |

### If you ran an intermediate 7.0.0 development build

- **Continue matching** has been retired. Combine steps that must run together
  in one rule, or use **Continue to AI** for a handoff after eligible local
  completion. Review and save affected rules.
  [Repairing rules that used Continue matching](features/request-rules.md#repairing-rules-that-used-continue-matching)
- **Function response aliases and older captured responses** need review before
  affected rules can run. Remove `result_alias` and `step_id`, use a native
  `response_variable` and put result-dependent replies in **Set conversation
  response**. Remove the extra integration wrapper from saved paths, while
  keeping any `result` key returned by the tool itself. Also check separate HA
  scripts that call the service.
  [Repair rules from earlier versions](features/request-rules.md#repair-rules-from-earlier-versions)
- **Captured AI routing settings** require explicit repair. Replace captured
  model, Azure binding or reasoning values with fixed choices, or explicitly
  reset the settings. Captures can still be used to form the input sent to AI.
  [Repair rules that captured a routing choice](features/request-rules.md#repair-rules-that-captured-a-routing-choice)
- **Shareable Setup and Rule Pack transfers** have been retired. Shareable Setup
  files still import. Move saved rules using the **Request Rules** section of a
  **Custom (private)** backup. Restoring it replaces the destination rule set
  and preserves saved enabled states, subject to validation. Review those states
  and dependency references before restoring.
  [Moving Request Rules](features/request-rules.md#moving-request-rules-between-installations)
- If Quiet Hours reports an unresolved legacy ownership record, follow its
  [recovery instructions](features/quiet-hours.md#legacy-ownership-recovery)
  before re-enabling control.

### Recovery and rollback

**To roll back to 6.8.3, restore the complete Home Assistant backup you took
before upgrading.** Reinstalling 6.8.3 through HACS or replacing the integration
files does not roll back its saved data. A 7.0.0 **Full Backup (private)** is an
agent export, not a Home Assistant backup, and 6.8.3 cannot import it. Private
agent files can contain provider credentials and retained data. Keep them
private.

- **Request Rules:** 6.8.3 cannot read the newer format after 7.0.0 migrates or
  saves the rules. Because 6.8.3 loads those rules during assistant startup, a
  files-only downgrade can prevent that assistant from starting.
- **Knowledge:** 6.8.3 cannot open the store once 7.0.0 has written it in the
  newer format.
- **Persistent Memory:** older releases may reject newly accepted sensitive
  values on restore or purge them on startup.
- **Temporary Memory:** 6.8.3 cannot open the upgraded store and leaves it on
  disk. Returning to the newer integration makes those records available again
  with their original expiry.
- **Usage:** see the [period sensor precautions](features/usage-statistics.md#upgrading-period-sensors)
  before rolling back without restoring Recorder. Saving Usage in 6.8.3 can
  also remove newer completed-run attribution.
- **Scheduled Actions:** after a newer version writes the version 2 queue,
  6.8.3 cannot open it and leaves the file intact. Cancelling every action
  still leaves a version 2 file. Restore a complete pre-upgrade Home Assistant
  backup to roll back to 6.8.3. If you already downgraded in place, reinstall
  a version that supports the version 2 queue, such as 7.0.0, to recover
  access to the saved queue. Pending actions still follow their saved due
  times, expiry, and current authorization checks.

If Home Assistant reports damaged storage or an uncertain save or restore,
preserve the affected files and follow the reported recovery steps. See
[Troubleshooting](troubleshooting.md) and
[Interrupted restore or uncertain result](features/backup-restore.md#interrupted-restore-or-uncertain-result).

## Side-by-side installation

This fork uses:

```text
extended_openai_conversation_responses
```

The original integration uses:

```text
extended_openai_conversation
```

Because the domains differ, both integrations can be installed at the same time.

They do not share:

- config entries
- conversation agents
- services/actions
- events
- workspace files
- per-agent storage

This makes it possible to test the fork without immediately removing the original integration.

EOAI binds its own helpers in conversation prompts, Guest Request Rule effects,
and the [documented Read file Skill syntax](functions/file-tools.md#read-a-file).
Plain Home Assistant automations and scripts that use the legacy `extended_openai`
global still share that name across integrations.
If removing the original leaves the global unavailable to an automation, reload
EOAI if only one EOAI config entry is loaded. If multiple EOAI entries are
loaded, restart Home Assistant. Reloading just one entry leaves the shared
template manager running and does not register the global again.

## Config entries are not migrated automatically

Add **Extended OpenAI Conversation (Responses)** as a new integration and configure its conversation agents separately.

A practical migration sequence is:

1. install this fork alongside the original
2. create a new conversation-agent entry
3. copy or recreate the model/provider settings you still want
4. expose the appropriate Home Assistant entities
5. test basic conversation and tool use
6. enable fork-specific features such as Responses, Web Search, memory, or conditional follow-ups
7. update automations/scripts that should call the fork's service namespace
8. remove the original integration only after you no longer need it

## Workspace files

If you use skills or other files stored under the original integration's workspace, copy the files you still need from:

```text
/config/extended_openai_conversation/
```

to:

```text
/config/extended_openai_conversation_responses/
```

Review copied files rather than blindly moving everything, especially if your upstream configuration contains old examples or tools you no longer use.

## Services and events

Automations and scripts that explicitly reference the original namespace will continue targeting the original integration until you change them.

For this fork, use the `extended_openai_conversation_responses` service/event namespace where applicable.

## Legacy entry migration inside this fork

Very early installations of this fork used a single legacy config-entry layout. When one of those genuine legacy entries is upgraded, its existing settings become the Conversation subentry and the migration also creates the default AI Task subentry that a fresh installation receives.

This compatibility step applies only while converting that original legacy layout. It does not add a missing AI Task to modern entries, so an AI Task that was deliberately removed later is not recreated.

## Memory migration inside this fork

When upgrading older versions of this fork, legacy memory settings migrate to **Off**, **Manual**, or **Automatic** without deleting existing memories.

Turning memory Off does not delete stored memory records.

## Context strategy migration

Existing agents without a stored context strategy retain the legacy clear-history fallback. New agents default to **Keep recent messages**.

You can change the context strategy under **Extended OpenAI → Assistant → Conversation**.

## `query_image`

With a direct OpenAI connection, omitting `model` and leaving `api_mode`
omitted or set to `auto` now uses GPT-6 Luna over Responses. In 6.8.3 the same
call used GPT-4.1 mini over Chat Completions.

- **Response templates:** the action returns the raw provider response.
  Chat Completions templates that read `choices[0].message.content` will not
  work with Responses. Read text from the Responses `output` items, or
  explicitly select a compatible vision model and Chat Completions if you
  need to keep the old response shape.
- **Token budget:** with no `max_tokens`, the new default call uses an output
  budget of 8,192 tokens instead of 300. Reasoning and visible text share that
  budget. Set `max_tokens` explicitly if you need a tighter limit, then test
  that the model can complete within it.

See [Request image analysis](services.md#request-image-analysis).
