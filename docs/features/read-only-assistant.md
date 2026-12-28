# Read-only assistant

Use **Read-only assistant** to answer questions without letting that conversation assistant run actions. The switch is off by default. It applies to requests that reach Extended OpenAI (EOAI).

**Check your voice pipeline first.** Home Assistant can act before a request reaches EOAI. Review **Prefer handling commands locally**, [sentence triggers](https://www.home-assistant.io/docs/automation/trigger/#sentence-trigger) and any other automations that respond to speech. For a shared speaker, check [Voice Identity](voice-identity.md) and [Repeat last response](local-handling.md#repeat-last-response) too.

Requests normally handled by EOAI’s local commands may reach the configured provider instead. Your saved history, usage, debugging and retention settings still apply. Review which information you want to share before enabling device context or automatic recall.

## Set up an assistant for questions

1. Select the conversation assistant in **Extended OpenAI**. In each voice pipeline and automation, choose that assistant’s conversation entity (for example, `conversation.kitchen_questions`). When assistants share a connection, an older reference to the shared connection ID can reach a different assistant after reload. A copy has its own entity and can have different permissions.
2. Open **Capabilities → Scheduled Actions**. Let any pending actions finish or review and cancel them. Enabling read-only requires an empty, verifiable queue. If the queue is unavailable, restore access to it first.
3. Go to **Assistant → General** and turn on **Read-only assistant**. For questions about the current state of your devices, choose **Review device context**. Decide whether to turn on **Include exposed entity context** under **Assistant → Prompt & context**. This sends readable, exposed device information in the prompt. Only expose entities you want the assistant to know about.
4. Choose **Save changes**, check the assistant name and the warning, then choose **Save and turn on read-only**. Check the saved setting before using it. If saving was interrupted, choose **Refresh settings** and verify the result.
5. Test the selected assistant in Assist. Start with a question such as “Which downstairs lights are on?” Compare the answer with Home Assistant. Missing context or a model mistake can still produce an incorrect reply.

To test a refused command, use a test pipeline with local handling and related triggers disabled and a harmless test helper. Verify the helper’s state and history independently of the answer. A model can claim an action happened even when it had no way to perform it.

## What changes during conversation

| Capability | With read-only on |
| --- | --- |
| Current device states | Available through [exposed entity context](home-assistant-access.md), subject to access and prompt settings. Turning on read-only does not enable this context. |
| Built-in reads | Eligible history, energy, statistics, state history and user lookups can still run when configured. Tool budgets, group membership and access checks still apply. |
| Memory, Knowledge, archive and scheduled actions | Permitted lookups and automatic recall can continue. The assistant cannot add, change or remove memories, manage archive privacy, start a fresh session by tool, schedule an action or cancel one. |
| Commands and Request Rules | EOAI skips its own general local intent handling. Broadcast and local action rules cannot carry out commands. Rules that shape the AI input can still apply. Creating shortcuts by conversation is blocked. |
| Other tools | Script, service, custom template, file, network and external Home Assistant tools, including MCP, stay inactive. So do camera inspection, Skills and provider Web Search. Tools with scheduling options are excluded even if the underlying operation usually reads data. |

EOAI filters what it offers to the model and checks again before dispatch. Giving a custom tool the name of a built-in read cannot grant permission. On-demand groups can only make eligible reads available. Existing [Guest Mode](guest-mode.md) restrictions still apply.

## What stays under your control

- You can still manage saved settings, data, tools and rules from the panel with your usual permissions. This switch does not change other assistants, [AI Tasks](ai-task.md), independent service calls, automations or the provider’s own data handling.
- EOAI keeps existing settings for later. Review those settings, including any tools or rules added while read-only was active, before turning it off. Choose **Save and turn off read-only** only when those capabilities should apply again.
- A configuration import or [restore](backup-restore.md) cannot silently turn off read-only on the selected assistant. Use a protected configuration or deliberately change the switch first. Review any new assistant separately before assigning it to a pipeline.
- The switch does not undo a command already sent to Home Assistant or another service. Inspect the target before repeating an interrupted action.
