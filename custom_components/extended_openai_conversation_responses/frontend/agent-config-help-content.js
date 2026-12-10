const DOCS_ROOT = "https://github.com/conorod1992/extended_openai_conversation/blob/develop/docs";

export const HELP_METADATA = Object.freeze({
  api_mode: Object.freeze({
    title: "Provider API format",
    paragraphs: ["Auto uses model capabilities, tools and reasoning settings. Unknown models default to Responses for text-only requests. Select the API explicitly for providers supporting only one style."],
    items: [
      { term: "Auto", text: "Lets the integration choose using its model compatibility rules." },
      { term: "Responses", text: "Uses the newer Responses API style." },
      { term: "Chat Completions", text: "Uses the widely supported Chat Completions API style." },
    ],
    keywords: "provider compatible endpoint responses chat completions auto",
    href: `${DOCS_ROOT}/features/responses-api.md`,
  }),
  continue_conversation: Object.freeze({
    title: "Listen for a follow-up",
    items: [
      { term: "HA Default", text: "Uses Home Assistant's normal continuation behaviour." },
      { term: "Always", text: "Keeps listening after successful responses. A recognised Nevermind command ends listening." },
      { term: "Conditional", text: "Lets the model decide whether an immediate reply is expected, using the integration's continuation tool." },
    ],
    keywords: "follow-up follow up keep listening immediate turn home assistant default conditional",
    href: `${DOCS_ROOT}/features/voice-followups.md`,
  }),
  conversation_continuity: Object.freeze({
    title: "Remember recent conversation",
    paragraphs: ["This is separate from immediate follow-up listening. It lets a new wake-word or Assist request continue a recent conversation. It does not identify speakers."],
    items: [
      { term: "Use Home Assistant sessions", text: "Starts or continues conversations using Home Assistant's normal session handling." },
      { term: "Remember by voice device", text: "Requests from the same Assist device can continue a recent conversation until the timeout expires." },
      { term: "Remember by user across devices", text: "Mapped voice devices for one user can share a recent conversation. Signed-in requests have separate live conversations and may access the same eligible retained data." },
    ],
    keywords: "conversation continuity resume separate Assist invocation cross-device satellite user device speaker recognition",
    href: `${DOCS_ROOT}/features/conversation-continuity.md`,
  }),
  conversation_timeout: Object.freeze({
    title: "Conversation timeout",
    paragraphs: ["This inactivity timeout applies only to active model context. Every successful turn resets it. It is separate from archive retention and archive session timeout."],
    keywords: "inactivity timeout fresh conversation reset context archive separate",
    href: `${DOCS_ROOT}/features/conversation-continuity.md`,
  }),
  web_search_context: Object.freeze({
    title: "Web search detail",
    paragraphs: ["Low, Medium, and High ask the provider for progressively more search context. More context can improve coverage, but may increase the amount of material sent back with a search."],
    keywords: "web current provider low medium high amount coverage",
    href: `${DOCS_ROOT}/features/web-search.md`,
  }),
  knowledge_library: Object.freeze({
    title: "Knowledge, memory, and archive",
    paragraphs: ["Knowledge sources are reference information deliberately maintained in the local Knowledge Library. The agent can search them when relevant."],
    items: [
      { term: "Knowledge", text: "Maintained reference sources and documents." },
      { term: "Memory", text: "Durable facts remembered for later conversations." },
      { term: "Archive", text: "Retained conversation history." },
    ],
    keywords: "local reference sources documents maintained searchable separate persistent memory history",
    href: `${DOCS_ROOT}/features/knowledge-library.md`,
  }),
  memory_mode: Object.freeze({
    title: "Persistent memory modes",
    paragraphs: ["Durable facts persist across conversations, separate from archive/history.", "Credentials and sensitive facts are allowed within modes and permissions. Values may enter prompts/embeddings, private exports and opt-in debugging. Memory is not a secrets vault."],
    items: [
      { term: "Off", text: "Persistent memory is disabled for this agent." },
      { term: "Manual", text: "The assistant changes personal memories only when you ask. You can also manage them in Memories. This request-only rule is called Explicit for shared household memories." },
      { term: "Automatic", text: "The agent may also save useful durable facts automatically, within the configured mode and access permissions." },
    ],
    keywords: "persistent remembered durable facts across conversations manual automatic safety history archive",
    href: `${DOCS_ROOT}/features/persistent-memory.md`,
  }),
  temporary_memory: Object.freeze({
    title: "Short-term memory",
    paragraphs: ["Temporary facts are owner-scoped and expire in local time. Sensitive content may enter prompts, private exports and opt-in debugging."],
    items: [
      { term: "Off", text: "No temporary facts are automatically created or injected." },
      { term: "Balanced", text: "Remembers clearly useful temporary context and infers reasonable expiry times." },
      { term: "Eager", text: "More readily preserves plausible near-term context while still avoiding trivial conversational details." },
    ],
    example: "My parents are visiting this weekend → remembered until the end of Sunday without asking for an exact departure time.",
    keywords: "temporary ephemeral short-term memory automatic silent expiry balanced eager today weekend",
    href: `${DOCS_ROOT}/features/temporary-memory.md`,
  }),
  archive_model_search: Object.freeze({
    title: "Model archive search",
    paragraphs: ["When enabled, the agent receives a bounded search tool for retained conversations in the current data scope. This is useful when an earlier discussion may answer the current request."],
    keywords: "prior discussions retained conversations model search current scope lexical history",
    href: `${DOCS_ROOT}/features/conversation-archive.md`,
  }),
  shared_archive: Object.freeze({
    title: "Shared-household archive",
    paragraphs: ["Allows eligible conversations assigned to the shared household scope to be retained. It does not make private user-scoped archives shared."],
    keywords: "shared household eligible scope privacy retained conversations",
    href: `${DOCS_ROOT}/features/conversation-archive.md`,
  }),
  archive_session_timeout: Object.freeze({
    title: "Archive session timeout",
    paragraphs: ["After this much inactivity, the next turn normally starts a new archive session. Private mode persists while the live conversation continues."],
    keywords: "inactivity new conversation archive session minutes split",
    href: `${DOCS_ROOT}/features/conversation-archive.md`,
  }),
  voice_scope_policy: Object.freeze({
    title: "Unidentified voice requests",
    paragraphs: ["These policies apply when the request has no authenticated Home Assistant user."],
    items: [
      { term: "Don’t use saved personal data", text: "Uses no personal owner, so long-term memory and conversation archiving are unavailable for the request." },
      { term: "Use shared household data", text: "Uses memories and history shared by the household." },
      { term: "Use the default user", text: "Uses the configured Home Assistant user's memories and history." },
      { term: "Use a device assignment", text: "Uses the saved assignment for the Home Assistant device. A legacy Assist satellite assignment can apply when the device has no assignment. The same assignment applies to anyone speaking through the device." },
    ],
    keywords: "speaker unidentified owner unretained shared default user device mapping satellite scope",
    href: `${DOCS_ROOT}/features/voice-identity.md`,
  }),
  voice_unmapped_policy: Object.freeze({
    title: "Unassigned-device fallback",
    paragraphs: ["Used when an assignment is missing, malformed, or belongs to a user Home Assistant confirms is unavailable. An explicit no-retained-data assignment takes precedence."],
    items: [
      { term: "Don’t use saved personal data", text: "Uses no personal memories or archived conversation history." },
      { term: "Use shared household data", text: "Uses memories and history shared by the household." },
      { term: "Use the default user", text: "Uses the configured default user's memories and history." },
    ],
    keywords: "speaker unresolved unknown device satellite fallback owner mapping unretained shared",
    href: `${DOCS_ROOT}/features/voice-identity.md`,
  }),
  shared_memory_mode: Object.freeze({
    title: "Shared household memory",
    items: [
      { term: "Disabled", text: "Persistent memory is unavailable in the shared household scope." },
      { term: "Explicit", text: "The assistant changes shared memories only when you ask. You can also manage them in Memories. This matches the request-only rule in personal Manual mode." },
      { term: "Automatic", text: "The agent may also save durable shared facts automatically when the agent's Memory mode permits it." },
    ],
    keywords: "household persistent memory disabled explicit automatic shared facts",
    href: `${DOCS_ROOT}/features/persistent-memory.md`,
  }),
  voice_device_mappings: Object.freeze({
    title: "Voice device assignments",
    paragraphs: ["Select an Assist satellite to assign its device to a Home Assistant user, shared household data, or no retained data. Review the unassigned-device fallback before removing an assignment."],
    keywords: "voice satellite source device id user owner shared unretained json mapping",
    href: `${DOCS_ROOT}/features/voice-identity.md`,
  }),
  custom_replacements: Object.freeze({
    title: "Custom spoken replacements",
    paragraphs: ["Built-in Markdown and bare-URL cleanup runs first. Custom rules then use Python regular expressions from top to bottom on the cleaned response and change spoken output only. For example, turn off Remove bare URLs if a custom rule needs to replace a URL. An empty replacement removes matching text; capture groups are supported. Because arbitrary regex can depend on future text, progressive TTS is disabled while custom rules are configured. Invalid rules are rejected during validation."],
    example: String.raw`\bHA\b → Home Assistant`,
    keywords: "python regex regular expression capture groups ordered remove validation tts spoken",
  }),
  context_threshold: Object.freeze({
    title: "Conversation history token limit",
    paragraphs: ["This threshold uses provider input tokens or a local estimate when unavailable, not a message count. Higher values preserve more history but can use more context and tokens. What is retained depends on the truncation strategy."],
    keywords: "tokens context size message count threshold history limit",
    href: `${DOCS_ROOT}/features/context-management.md`,
  }),
  context_truncation: Object.freeze({
    title: "Conversation history trimming",
    items: [
      { term: "Keep recent messages", text: "Drops the oldest complete turns while preserving the system prompt and newest conversation turns." },
      { term: "Clear all messages", text: "Clears prior conversation content when the threshold is exceeded." },
      { term: "Summarize older messages", text: "Summarizes older turns with a bounded request and keeps recent raw turns. Output-token exhaustion allows one bounded retry; failure falls back to Keep recent." },
    ],
    keywords: "truncate clear summarize recent older messages context history strategy",
    href: `${DOCS_ROOT}/features/context-management.md`,
  }),
  reasoning_effort: Object.freeze({
    title: "Reasoning effort",
    paragraphs: ["Choose the amount of reasoning requested from supported models. The practical difference depends on the selected model."],
    items: [
      { term: "Low", text: "Favours quicker, lighter reasoning for straightforward tasks." },
      { term: "Medium", text: "Balances reasoning depth with response time." },
      { term: "High", text: "Requests more reasoning for difficult tasks and may take longer or use more billed tokens." },
    ],
    keywords: "thinking latency cost performance low medium high hard tasks",
  }),
  service_tier: Object.freeze({
    title: "Processing tier",
    paragraphs: ["This is called Service Tier in OpenAI and some provider documentation. It can affect request priority, availability, billing, and response time depending on your provider and account."],
    items: [
      { term: "Auto", text: "Lets the provider choose the tier." },
      { term: "Default", text: "Requests the provider's standard tier." },
      { term: "Flex", text: "Requests Flex processing." },
      { term: "Priority", text: "Requests Priority processing." },
    ],
    keywords: "provider processing billing latency auto default flex priority",
  }),
  function_tools: Object.freeze({
    title: "Function tools and groups",
    paragraphs: ["Function groups are optional. Existing ungrouped functions remain always available when enabled. An on-demand group sends only its compact name and description until the model decides the current task needs it.", "Built-in Functions are editable presets for native capabilities implemented directly by Extended OpenAI Conversation. Disabled tools remain configured and grouped, but their schemas are not sent to the model and calls are rejected."],
    items: [
      { term: "Always available", text: "Sends full definitions on every request, matching existing behaviour." },
      { term: "Load when needed", text: "Withholds full definitions until the model requests the group; loaded groups remain available for the active conversation." },
      { term: "Function YAML", text: "spec describes the model-facing schema and function tells Extended OpenAI how to execute it. Grouping does not change this format or its validation." },
      { term: "Enabled", text: "Uses the same saved state in the Functions page and Home Assistant enable/disable actions. Disabled is a capability boundary, not a prompt preference." },
    ],
    keywords: "group on demand load when needed tokens catalogue yaml spec schema validate execute built in enabled disabled",
    href: `${DOCS_ROOT}/functions/index.md`,
  }),
});


export function renderHelpContent(panel, key) {
  const entry = HELP_METADATA[key];
  if (!entry) return null;
  const paragraphs = (entry.paragraphs || []).map((value) => `<p>${panel._e(value)}</p>`).join("");
  const items = entry.items?.length ? `<dl>${entry.items.map((item) => `<div><dt>${panel._e(item.term)}</dt><dd>${panel._e(item.text)}</dd></div>`).join("")}</dl>` : "";
  const example = entry.example ? `<pre><code>${panel._e(entry.example)}</code></pre>` : "";
  const link = entry.href ? `<a class="help-link" href="${panel._e(entry.href)}" target="_blank" rel="noopener noreferrer">Learn more<span class="sr-only"> (opens in a new tab)</span></a>` : "";
  return {title: entry.title, html: `${paragraphs}${items}${example}${link}`};
}
