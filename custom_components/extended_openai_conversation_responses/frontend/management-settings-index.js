const settingsFor = (page, section, entries) => entries.map(
  ([label, description, terms, configKey = null, metadata = {}]) => {
    const {target = configKey ? `config-${configKey}` : null, ...extra} = metadata;
    return {label, description, terms, page, section, configKey, target, ...extra};
  },
);

export const SETTINGS_INDEX = [
  ...settingsFor("assistant", "basics", [
    ["Assistant name", "Name shown for this assistant.", "agent name title basics general", "__title", {format:"text"}],
    ["Maximum response length", "Maximum tokens the model may use in one response.", "tokens max output response length", "max_tokens", {suffix:" tokens"}],
    ["Model reply limit (seconds)", "Default time for the model to reply.", "wait timeout", "provider_timeout", {suffix:" seconds"}],
    ["Satellite reply limit (seconds)", "Time for a reply on an identified Assist satellite.", "voice timeout", "satellite_provider_timeout", {suffix:" seconds"}],
    ["Tool-call limit per request", "Limits tool calls within each request (conversation turn); resets on the next turn.", "function tools calls budget conversation maximum tool calls per request", "max_function_calls_per_conversation"],
    ["Correct safe tool-call errors automatically", "Lets the assistant correct and retry safe tool-call mistakes when no action could already have started.", "tool function error recovery retry safe", "function_tool_error_recovery", {format:"boolean"}],
    ["Enable camera inspection", "Allows the assistant to send a still from a camera exposed to Assist to OpenAI.", "camera inspection still snapshot parcel door vision assist", "camera_inspection", {format:"boolean"}],
  ]),

  ...settingsFor("assistant", "model-responses", [
    ["Change API key", "Replace the key for this provider connection.", "credentials authentication provider options", null, {target:"eoc-change-api-key"}],
    ["Chat model", "Provider model used for responses.", "model provider model responses model parameters basics", "chat_model", {format:"text"}],
    ["Azure underlying model", "Underlying model ID used to select capabilities for a custom Azure deployment name.", "azure deployment capabilities underlying model", "azure_model", {format:"text"}],
    ["Provider API format", "How requests are formatted for the configured provider.", "api responses chat completions auto provider format", "api_mode"],
    ["Response verbosity", "Prefer shorter or fuller answers on supported models.", "verbose concise detail answer length", "response_verbosity"],
    ["Response creativity (temperature)", "Controls how varied supported model responses may be.", "temperature creative predictable", "temperature", {capability:"supports_temperature"}],
    ["Response diversity (Top P)", "Controls how widely a supported model samples possible words.", "top p diversity sampling", "top_p", {capability:"supports_top_p"}],
    ["Reasoning effort", "How much work a supported model spends on difficult tasks.", "reasoning thinking effort", "reasoning_effort", {capability:"supports_reasoning_effort"}],
    ["Processing tier", "Provider service tier used for requests when supported.", "service tier flex priority processing", "service_tier", {capability:"supports_service_tier"}],
    ["Use shorter tool-call IDs", "Compatibility option for providers that reject normal tool-call identifiers.", "short tool call id compatibility provider", "shorten_tool_call_id", {format:"boolean"}],
  ]),

  ...settingsFor("assistant", "conversation", [
    ["Remember recent conversation", "How a new Assist request resumes recent context.", "conversation continuity resume device user session", "conversation_continuity"],
    ["Resume recent context for", "Starts with fresh model context after this much inactivity.", "conversation timeout inactivity fresh session minutes", "conversation_timeout_minutes", {suffix:" min"}],
    ["Trim history after", "Input-token threshold that triggers conversation-history reduction.", "context threshold tokens truncate history", "context_threshold", {suffix:" input tokens"}],
    ["Conversation history trimming", "Strategy used when recent context becomes too large.", "truncate summarize clear recent strategy context", "context_truncate_strategy"],
  ]),

  ...settingsFor("assistant", "prompt-context", [
    ["Include current date & time", "Adds the Home Assistant-local date and time to the model context.", "date time current context prompt", "current_datetime_enabled", {format:"boolean"}],
    ["Include exposed entity context", "Adds exposed entity names and current states to the model context.", "devices entities exposed states context prompt", "exposed_entities_enabled", {format:"boolean"}],
    ["Current date/time format", "Optional custom prompt template for current date and time.", "advanced context template datetime format", "current_datetime_template", {format:"template"}],
    ["Exposed entity context format", "Optional custom prompt template for exposed entity context.", "device context format advanced context template devices entities format", "exposed_entities_template", {format:"template"}],
    ["System prompt", "Instructions supplied to the assistant on each request.", "prompt instructions system template", "prompt", {target:"prompt-editor", format:"prompt"}],
  ]),

  ...settingsFor("assistant", "voice", [
    ["Unidentified voice requests", "Choose which retained-data scope is used for voice requests without an authenticated Home Assistant user.", "voice unidentified speaker scope household user", "voice_scope_policy"],
    ["When a voice device is not assigned", "Choose the unassigned-device fallback when a request has no usable assignment.", "voice unmapped satellite device fallback scope unmapped-device fallback", "voice_unmapped_policy"],
    ["Default voice user", "Home Assistant user whose retained data is used when a voice policy selects the default user.", "voice default user identity home assistant", "voice_default_user_id", {format:"text"}],
    ["Voice device assignments", "Assign source voice devices to users, shared household data, or no saved personal data.", "voice mappings satellite devices assignments users household", "voice_device_mappings", {target:"voice-mappings", format:"mapping"}],
  ]),

  ...settingsFor("assistant", "speech", [
    ["Listen for a follow-up", "Whether Home Assistant keeps listening after a response.", "continue conversation follow up voice", "continue_conversation"],
    ["Clean responses for speech", "Cleans text before it is spoken while keeping the original response.", "speech tts post-processing", "speech_processing_enabled", {format:"boolean"}],
    ["Remove Markdown links and formatting", "Prevents Markdown formatting from being spoken.", "speech markdown links formatting tts", "speech_strip_markdown", {format:"boolean"}],
    ["Skip crossed-out words", "Omit short crossed-out phrases during Markdown cleanup.", "speech strikethrough corrections", "speech_skip_struck", {format:"boolean"}],
    ["Remove bare URLs", "Prevents raw web addresses from being spoken.", "speech urls web addresses tts", "speech_strip_urls", {format:"boolean"}],
    ["Custom speech replacements", "Completed-response replacement rules used for spoken output only.", "speech regex custom replacements rules", "speech_regex_replacements", {target:"regex-rules", format:"count", singular:"rule", plural:"rules"}],
  ]),

  ...settingsFor("capabilities", "home-assistant", [
    ["Creation mode", "Create Request Rules on request or allow occasional suggestions.", "request rule creation proactive disabled conversation", "shortcut_creation_mode"],
    ["Who can create Request Rules?", "Choose who can save rules in conversation.", "voice satellite creation", "shortcut_creation"],
    ["Selected Request Rule creators", "Allow selected signed-in Home Assistant users to create Request Rules.", "rule users access", "shortcut_creators", {target:"shortcut-user-picker", format:"count", singular:"user", plural:"users"}],
    ["Allow Request Rule creation in Guest Mode", "Apply Guest Mode restrictions to creation.", "rules guest mode", "shortcut_creation_in_guest_mode", {format:"boolean"}],
    ["Repeat last response", "Replay a recent answer on the same Assist satellite.", "repeat that say again last answer satellite", "repeat_last_response", {format:"boolean"}],
    ["Use Extended OpenAI local handling", "Try Home Assistant's built-in commands after Request Rules and before AI.", "local home assistant intents prefer handling", "local_intents_enabled", {target:"config-local", format:"boolean"}],
    ["Send delayed actions to Function Tools", "Use delay-capable Function Tools for delayed commands and keep ordinary Home Assistant timers.", "local delayed scheduled deferred commands ai", "local_intent_delayed_commands_to_ai", {target:"config-local", format:"boolean"}],
    ["Command types sent to AI", "Home Assistant intent types excluded from Extended OpenAI local handling.", "local exclusions intents command types ai", "local_intent_exclusions", {target:"config-local", format:"count", singular:"command type", plural:"command types"}],
  ]),

  ...settingsFor("capabilities", "web-skills", [
    ["Web search", "Lets the assistant search the web for current information.", "web current search internet", "web_search", {format:"boolean"}],
    ["Web search detail", "How much supporting material the provider returns for web searches.", "web search context detail", "web_search_context"],
    ["Skills", "Installed instruction sets the assistant may load when needed.", "skills instruction sets installed capability", "skills", {format:"count", singular:"skill", plural:"skills"}],
  ]),

  ...settingsFor("capabilities", "request-rules", [
    ["Request Rules", "Fast local commands and model-routing rules.", "phrases synonyms local commands model routing"],
  ]),

  ...settingsFor("capabilities", "functions", [
    ["Function Tools & Groups", "Custom functions and on-demand loading groups.", "tools functions groups yaml"],
  ]),

  ...settingsFor("capabilities", "guest-mode", [
    ["Guest Mode", "Visitor restrictions, schedules, and access policy.", "guest visitors restrictions schedule privacy", null, {source:"guest-mode"}],
  ]),

  ...settingsFor("data-memory", "memory-settings", [
    ["Long-term memory", "Whether long-term memories are disabled, explicit-only, or automatic.", "memory persistent durable automatic manual", "memory_mode"],
    ["Short-term memory", "How readily temporary details are remembered until they expire.", "memory temporary short term eager balanced", "temporary_memory"],
    ["Automatically include memories", "Maximum relevant memories automatically supplied to a new conversation.", "memory automatic include retrieve limit", "memory_auto_retrieve_limit"],
    ["How memories are matched", "Choose keyword matching or compare memories by meaning as well.", "memory retrieval lexical hybrid semantic", "memory_retrieval_mode"],
    ["Embedding model", "Model used to compare memories by meaning. Only needed when Keyword + meaning matching is selected.", "memory embeddings semantic hybrid model", "memory_embedding_model", {format:"text"}],
    ["Shared household memory", "Whether household-wide durable memories may be used and saved.", "memory shared household explicit automatic", "shared_memory_mode"],
  ]),

  ...settingsFor("data-memory", "knowledge", [
    ["Knowledge Library access", "Whether stored Knowledge sources are available to the assistant.", "knowledge library sources enable access", "knowledge_enabled", {target:"knowledge-enabled-toggle", format:"boolean"}],
  ]),

  ...settingsFor("data-memory", "memories", [
    ["Stored memories", "Review, add, edit, reassign, or remove saved memories.", "memory stored records manage"],
  ]),

  ...settingsFor("data-memory", "conversations", [
    ["Save conversation history", "Stores conversations locally for later review and optional search.", "archive history save retain conversations", "archive_enabled", {format:"boolean"}],
    ["Keep archived conversations for", "How long saved conversations remain available.", "archive retention days history", "archive_retention_days", {suffix:" days"}],
    ["Start a new saved conversation after", "Groups later turns into a new saved conversation without changing live model context.", "start a new archive after archive session timeout inactivity", "archive_session_timeout_minutes", {suffix:" min"}],
    ["Let the assistant search the archive", "Allows model search across retained conversations.", "archive model search conversations", "archive_model_search_enabled", {format:"boolean"}],
    ["Save shared-household conversations", "Also archives eligible conversations assigned to the shared household.", "archive shared household conversations", "shared_archive_enabled", {format:"boolean"}],
  ]),

  ...settingsFor("usage-maintenance", "retention", [
    ["Request details retention", "How long detailed per-request usage records are retained.", "usage request details retention days", "usage_request_retention_days", {suffix:" days"}],
    ["Run details retention", "How long detailed run records are retained.", "usage run details retention days", "usage_run_retention_days", {suffix:" days"}],
  ]),

  ...settingsFor("usage-maintenance", "request-debug", [
    ["Request debugging", "Capture and inspect complete recent provider requests.", "debug request prompt cache timing logs diagnostics"],
  ]),

  ...settingsFor("usage-maintenance", "backup-restore", [
    ["Backup & Restore", "Create or restore a full private agent backup.", "backup export import disaster recovery"],
  ]),

  ...settingsFor("usage-maintenance", "diagnostics", [
    ["Diagnostics", "Test the provider and inspect the selected agent.", "diagnostics provider connection test"],
  ]),

  ...settingsFor("capabilities", "quiet-hours", [
    ["Quiet Hours", "Set quieter speaker volume and wake-word sound behaviour for a daily time window.", "quiet hours night mode satellite speaker volume wake word sound chime", null, {source:"quiet-hours"}],
  ]),
];

export function searchSettings(query) {
  const normalized = String(query || "").trim().toLowerCase();
  const terms = normalized.split(/\s+/).filter(Boolean);
  if (!terms.length) return [];
  return SETTINGS_INDEX
    .map((item, index) => {
      const haystack = `${item.label} ${item.description} ${item.terms} ${item.configKey || ""}`.toLowerCase();
      if (!terms.every((term) => haystack.includes(term))) return null;
      const label = item.label.toLowerCase();
      const score = label === normalized ? 0 : label.startsWith(normalized) ? 1 : label.includes(normalized) ? 2 : 3;
      return {item, index, score};
    })
    .filter(Boolean)
    .sort((a, b) => a.score - b.score || a.index - b.index)
    .map(({item}) => item);
}
