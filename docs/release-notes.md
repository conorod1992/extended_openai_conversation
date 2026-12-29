# Release notes

## Unreleased

### Breaking change for provider-switching automations

Review scripts and automations that call `extended_openai_conversation_responses.change_config`.
Changing the scheme, host or effective port now requires a different API key
or explicit approval to reuse the saved key for the exact trusted origin.
Skipping model-list validation does not bypass this check. Remove custom HTTP
headers before switching origins. See the [connection update instructions](services.md#update-provider-settings).

### Assistants sharing a connection

Older pipelines and automations that use a connection ID now select the last
available assistant in saved order. Previously, startup timing could change
which assistant answered. To keep the same assistant and permissions when
others are added or disabled, [select its conversation entity](troubleshooting.md#a-shared-connection-or-tool-needs-review).

### Downgrading with custom HTTP headers

If you keep custom HTTP headers saved when returning to 7.0.0 or 7.0.2,
those versions can include their values in private backups. Review the
[backup precautions](features/backup-restore.md#before-downgrading-with-custom-http-headers)
before downgrading.

### Evaluate state and look up prices or recipes

- [AI Task evaluation](features/ai-task.md#evaluate-state-or-images) can return probabilities for yes/no, choice and score questions about text, structured state or images. It requires Home Assistant 2026.11 or later, native OpenAI with `gpt-6-luna` and Decisions support.
- Administrators can [configure dedicated Mealie and Nord Pool tools](functions/native-details.md#read-prices-or-recipes-without-an-entity-target) for immediate lookups outside Guest Mode. Each tool must specify one service and one connection.

### When Assist starts speaking

If your assistant offers tools, ordinary replies can take longer to start
speaking. With Chat Completions, Assist waits until the model finishes the
round so it does not read out a progress update or announce success before
an action runs. Responses can still stream speech when the provider marks
text as the final answer. [Speech settings](configuration.md)

## 7.0.0

These notes cover the changes since 6.8.3.

### New features

- **Scheduled Actions** gives administrators a queue for reviewing and
  cancelling pending EOAI Function Tools. Assist can list and cancel actions
  for the current caller or identifiable unsigned voice origin. A successful
  scheduling reply includes the action ID and due time. New jobs expire 15
  minutes after they are due unless the Function Tool opts into catch-up.
  [Scheduled Actions](features/delayed-function-tools.md#review-and-cancel-pending-actions)
- **One-off action timing** lets one **Execute services** card run a command
  now, after a delay, or at a specific Home Assistant local date and time. The
  new preset opts in. To enable it on an existing card, add
  `action_timing: true` in the YAML editor. Existing Request Rules still use the
  authored tool schema. Exact-time jobs are saved at a fixed instant.
  [Set up the tool and try a one-off satellite alarm](features/delayed-function-tools.md)
- **Quiet Hours** can lower Assist satellite volume at the start of a daily
  window and optionally change wake-word sound on supported devices. It
  respects independent adjustments and retains pending restorations when
  controls are unavailable. [Quiet Hours](features/quiet-hours.md)
- **Additional entity attributes** can include selected live attributes of
  entities already exposed to Assist.
  [Exposed entity attributes](features/exposed-entity-attributes.md)
- **Refreshable model data** keeps model capability and lifecycle information
  current independently of integration releases.
  [Model data](features/model-data.md)

### Significant improvements

- **Request Rules** can run native Home Assistant actions locally, send
  original, captured or custom input to AI, or change the settings for the
  current conversation. Native conditions, response variables and rule groups
  support more complex rules. [Request Rules](features/request-rules.md)
- **Configuration** lives in the **Extended OpenAI** sidebar for conversation
  assistants. Related settings share a draft and dedicated editors keep their
  own save controls. AI Task retains its Home Assistant options flow.
  [Configuration](configuration.md)
- **New assistants** on the direct OpenAI endpoint start with
  `gpt-6.1-terra` and the existing 500-token output cap. Existing direct
  OpenAI assistants that inherited the old default receive Terra when it
  supports their settings. Tool-enabled Chat Completions can use GPT-5.2
  when it preserves the saved request. Incompatible settings need a manual
  model selection. [Inherited OpenAI models](migration.md#inherited-openai-models)
- **Voice Identity** makes device assignments and fallback behaviour easier
  to review. Administrators confirm changes that grant access to personal
  retained data. Authenticated Home Assistant identity still takes precedence.
  [Voice Identity](features/voice-identity.md)
- **Private backups** support selected sections, user mapping, and preview
  warnings about replacements, retention and privacy. A shared connection
  restore is part of the same recoverable transaction as the agent restore.
  Private exports can include credentials and are unencrypted.
  [Backup & Restore](features/backup-restore.md)
- **Function Tools** can optionally ask the model to correct invalid arguments
  before dispatch. **Correct safe tool-call errors automatically** defaults
  off and permits up to two corrections per request. Calls in a batch execute
  sequentially. **Execute services** is the current built-in preset. Existing
  single-service implementations still work.
  [Function Tools](functions/index.md#tool-call-limits-and-error-correction)

### Changes to review before upgrading from 6.8.3

- **OpenAI model retirements:** Review saved models and Request Rule routes
  before the December 2026 and April 2027 shutdowns. OpenAI recommends GPT-6.2
  Sol with `reasoning.mode: pro` in Responses for GPT-5 Pro and o3-pro users.
  This release supports standard Sol. Selecting it does not reproduce the
  provider’s Pro configuration.
  [Retirement dates and model choices](features/model-data.md#upcoming-openai-model-retirements)

- **Voice commands:** Request Rule fuzzy matching is retired. The old
  targeted Broadcast parser is replaced by a queued whole-home
  `Broadcast {message}` shortcut. Targeted requests use Request Rules or AI.
  EOAI's delayed-command preference now also covers model routing, and
  previously queued calls without a verified tool definition need to be
  rescheduled. Ordinary Home Assistant timers are separate.
- **Memory and privacy:** Persistent and Temporary Memory accept sensitive
  content that earlier releases filtered. Eligible data can be sent in prompts,
  used in Persistent Memory embedding requests, or included in private backups
  and debug captures. Review Guest policies and Voice Identity assignments on
  shared devices before relying on them.
- **Usage and events:** Today and This month keep their entity IDs but stop
  producing new long-term statistics. Lifetime Usage remains the cumulative
  statistics entity. The conversation-finished event contains completion
  metadata in place of transcript content.
- **Function responses:** Update Home Assistant templates that read the older
  nested JSON result. `call_function` now provides the returned value under a
  single `result` key.
- **Image and Memory automations:** Default direct-OpenAI `query_image` calls
  change API and token budget. Personal Memory actions no longer fall back
  to anonymous records when called without a user.
  [Automation upgrade checklist](migration.md#check-behaviour-that-changes-from-683)
- **Transfers and Skills:** The public configuration export command and the
  built-in Skill downloader are retired. Existing configuration export files
  import, and installed Skills carry over.

If you used an intermediate 7.0.0 build, also check the migration notes for
retired **Continue matching**, Function response aliases, captured AI routing
settings, Shareable Setup, Rule Packs and legacy Quiet Hours ownership.

### Reliability, security and performance

- **Storage and Management:** Stronger validation preserves damaged data for
  repair. Readable Knowledge can remain available in a read-only view. Saves
  and restores recover committed outcomes after some lost acknowledgements.
  Check the saved state if an outcome remains uncertain.
- **Permissions and execution:** Guest policy repair preserves recoverable
  selectors and blocks guest access while saved restrictions are malformed.
  Delayed actions recheck authorization when due. Recovery protects against
  automatically repeating tool work after an uncertain dispatch.
- **Provider requests and history:** Stream and context handling preserve
  available usage and tool results across more failure paths. Usage keeps
  accounting separate from local estimates, with background checkpoint and
  retention recovery. Request debugging distinguishes incomplete captures
  from failed assistant turns.
- **Optional features:** Knowledge lookup, retained history, and Management
  operations reduce work on busy or resource-constrained systems. Quiet Hours
  retains restoration obligations across restarts.

### Upgrade instructions

Before upgrading to 7.0.0, use Home Assistant **2026.7.0 or newer** and make a
complete Home Assistant backup. Follow the [6.8.3 upgrade
checklist](migration.md#upgrading-this-fork-to-700) before updating. It covers
settings, automation changes, pending actions and rollback precautions. Refresh
the frontend after restarting Home Assistant if it still shows the old panel.

For migration from the original integration, see [Migration](migration.md).
Published release summaries are available in [GitHub Releases](https://github.com/conorod1992/extended_openai_conversation/releases).
