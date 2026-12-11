// Generated from SETTINGS_INDEX by scripts/generate-management-owners.mjs.
export const SETTING_LOOKUP = Object.freeze({
  "__title": {
    "label": "Agent name",
    "aliases": "agent name name shown for this conversation agent. title assistant __title"
  },
  "chat_model": {
    "label": "Chat model",
    "aliases": "chat model provider model used for responses. model provider chat_model"
  },
  "azure_model": {
    "label": "Azure underlying model",
    "aliases": "azure underlying model underlying model id used to select capabilities for a custom azure deployment name. azure deployment capabilities underlying model azure_model"
  },
  "api_mode": {
    "label": "Provider API format",
    "aliases": "provider api format how requests are formatted for the configured provider. api responses chat completions auto provider format api_mode"
  },
  "max_tokens": {
    "label": "Maximum response length",
    "aliases": "maximum response length maximum tokens the model may use in one response. tokens max output response length max_tokens"
  },
  "max_function_calls_per_conversation": {
    "label": "Maximum tool calls per request",
    "aliases": "maximum tool calls per request limits tool calls within each request (conversation turn); resets on the next turn. function tools calls budget conversation max_function_calls_per_conversation"
  },
  "function_tool_error_recovery": {
    "label": "Correct safe tool-call errors automatically",
    "aliases": "correct safe tool-call errors automatically lets the assistant correct and retry safe tool-call mistakes when no action could already have started. tool function error recovery retry safe function_tool_error_recovery"
  },
  "camera_inspection": {
    "label": "Enable camera inspection",
    "aliases": "enable camera inspection allows the assistant to send a still from a camera exposed to assist to openai. camera inspection still snapshot parcel door vision assist camera_inspection"
  },
  "continue_conversation": {
    "label": "Listen for a follow-up",
    "aliases": "listen for a follow-up whether home assistant keeps listening after a response. continue conversation follow up voice continue_conversation"
  },
  "response_verbosity": {
    "label": "Response verbosity",
    "aliases": "response verbosity prefer shorter or fuller answers on supported models. verbose concise detail answer length response_verbosity"
  },
  "temperature": {
    "label": "Response creativity (temperature)",
    "aliases": "response creativity (temperature) controls how varied supported model responses may be. temperature creative predictable temperature"
  },
  "top_p": {
    "label": "Response diversity (Top P)",
    "aliases": "response diversity (top p) controls how widely a supported model samples possible words. top p diversity sampling top_p"
  },
  "reasoning_effort": {
    "label": "Reasoning effort",
    "aliases": "reasoning effort how much work a supported model spends on difficult tasks. reasoning thinking effort reasoning_effort"
  },
  "service_tier": {
    "label": "Processing tier",
    "aliases": "processing tier provider service tier used for requests when supported. service tier flex priority processing service_tier"
  },
  "shorten_tool_call_id": {
    "label": "Use shorter tool-call IDs",
    "aliases": "use shorter tool-call ids compatibility option for providers that reject normal tool-call identifiers. short tool call id compatibility provider shorten_tool_call_id"
  },
  "conversation_continuity": {
    "label": "Remember recent conversation",
    "aliases": "remember recent conversation how a new assist request resumes recent context. conversation continuity resume device user session conversation_continuity"
  },
  "conversation_timeout_minutes": {
    "label": "Conversation timeout",
    "aliases": "conversation timeout starts a fresh conversation after this much inactivity. timeout inactivity fresh session minutes conversation_timeout_minutes"
  },
  "context_threshold": {
    "label": "Trim history after",
    "aliases": "trim history after input-token threshold that triggers conversation-history reduction. context threshold tokens truncate history context_threshold"
  },
  "context_truncate_strategy": {
    "label": "Conversation history trimming",
    "aliases": "conversation history trimming strategy used when recent context becomes too large. truncate summarize clear recent strategy context context_truncate_strategy"
  },
  "current_datetime_enabled": {
    "label": "Include current date & time",
    "aliases": "include current date & time adds the home assistant-local date and time to the model context. date time current context prompt current_datetime_enabled"
  },
  "exposed_entities_enabled": {
    "label": "Include exposed devices",
    "aliases": "include exposed devices adds exposed entity names and current states to the model context. devices entities exposed states context prompt exposed_entities_enabled"
  },
  "current_datetime_template": {
    "label": "Current date/time format",
    "aliases": "current date/time format optional custom prompt template for current date and time. advanced context template datetime format current_datetime_template"
  },
  "exposed_entities_template": {
    "label": "Device context format",
    "aliases": "device context format optional custom prompt template for exposed entity context. advanced context template devices entities format exposed_entities_template"
  },
  "prompt": {
    "label": "System prompt",
    "aliases": "system prompt instructions supplied to the assistant on each request. prompt instructions system template prompt"
  },
  "voice_scope_policy": {
    "label": "Unidentified voice requests",
    "aliases": "unidentified voice requests choose which retained-data scope is used for voice requests without an authenticated home assistant user. voice unidentified speaker scope household user voice_scope_policy"
  },
  "voice_unmapped_policy": {
    "label": "When a voice device is not assigned",
    "aliases": "when a voice device is not assigned choose the unassigned-device fallback when a request has no usable assignment. voice unmapped satellite device fallback scope unmapped-device fallback voice_unmapped_policy"
  },
  "voice_default_user_id": {
    "label": "Default voice user",
    "aliases": "default voice user home assistant user whose retained data is used when a voice policy selects the default user. voice default user identity home assistant voice_default_user_id"
  },
  "voice_device_mappings": {
    "label": "Voice device assignments",
    "aliases": "voice device assignments assign source voice devices to users, shared household data, or no saved personal data. voice mappings satellite devices assignments users household voice_device_mappings"
  },
  "speech_processing_enabled": {
    "label": "Speech post-processing",
    "aliases": "speech post-processing cleans text before it is spoken while keeping the original response. speech tts processing speech_processing_enabled"
  },
  "speech_strip_markdown": {
    "label": "Remove Markdown links and formatting",
    "aliases": "remove markdown links and formatting prevents markdown formatting from being spoken. speech markdown links formatting tts speech_strip_markdown"
  },
  "speech_strip_urls": {
    "label": "Remove bare URLs",
    "aliases": "remove bare urls prevents raw web addresses from being spoken. speech urls web addresses tts speech_strip_urls"
  },
  "speech_regex_replacements": {
    "label": "Custom speech replacements",
    "aliases": "custom speech replacements completed-response replacement rules used for spoken output only. speech regex custom replacements rules speech_regex_replacements"
  },
  "shortcut_creation": {
    "label": "Who can create shortcuts?",
    "aliases": "who can create shortcuts? choose who may save spoken shortcuts as request rules. shortcut voice satellite creation shortcut_creation"
  },
  "shortcut_creators": {
    "label": "Selected shortcut creators",
    "aliases": "selected shortcut creators allow selected signed-in home assistant users to create shortcuts. shortcut users access shortcut_creators"
  },
  "shortcut_creation_in_guest_mode": {
    "label": "Allow shortcut creation during Guest Mode",
    "aliases": "allow shortcut creation during guest mode apply guest mode restrictions when eligible requests save shortcuts. shortcut guest mode shortcut_creation_in_guest_mode"
  },
  "local_intents_enabled": {
    "label": "Use Extended OpenAI local handling",
    "aliases": "use extended openai local handling try home assistant's built-in commands after request rules and before ai. local home assistant intents prefer handling local_intents_enabled"
  },
  "local_intent_delayed_commands_to_ai": {
    "label": "Use EOAI for delayed actions",
    "aliases": "use eoai for delayed actions use delay-capable function tools for delayed commands and keep ordinary home assistant timers. local delayed scheduled deferred commands ai local_intent_delayed_commands_to_ai"
  },
  "local_intent_exclusions": {
    "label": "Command types sent to AI",
    "aliases": "command types sent to ai home assistant intent types excluded from extended openai local handling. local exclusions intents command types ai local_intent_exclusions"
  },
  "web_search": {
    "label": "Web search",
    "aliases": "web search lets the assistant search the web for current information. web current search internet web_search"
  },
  "web_search_context": {
    "label": "Web search detail",
    "aliases": "web search detail how much supporting material the provider returns for web searches. web search context detail web_search_context"
  },
  "skills": {
    "label": "Skills",
    "aliases": "skills installed instruction sets the assistant may load when needed. skills instruction sets installed capability skills"
  },
  "memory_mode": {
    "label": "Long-term memory",
    "aliases": "long-term memory whether long-term memories are disabled, explicit-only, or automatic. memory persistent durable automatic manual memory_mode"
  },
  "temporary_memory": {
    "label": "Short-term memory",
    "aliases": "short-term memory how readily temporary details are remembered until they expire. memory temporary short term eager balanced temporary_memory"
  },
  "memory_auto_retrieve_limit": {
    "label": "Automatically include memories",
    "aliases": "automatically include memories maximum relevant memories automatically supplied to a new conversation. memory automatic include retrieve limit memory_auto_retrieve_limit"
  },
  "memory_retrieval_mode": {
    "label": "How memories are matched",
    "aliases": "how memories are matched choose keyword matching or compare memories by meaning as well. memory retrieval lexical hybrid semantic memory_retrieval_mode"
  },
  "memory_embedding_model": {
    "label": "Embedding model",
    "aliases": "embedding model model used to compare memories by meaning. only needed when keyword + meaning matching is selected. memory embeddings semantic hybrid model memory_embedding_model"
  },
  "shared_memory_mode": {
    "label": "Shared household memory",
    "aliases": "shared household memory whether household-wide durable memories may be used and saved. memory shared household explicit automatic shared_memory_mode"
  },
  "knowledge_enabled": {
    "label": "Knowledge Library access",
    "aliases": "knowledge library access whether stored knowledge sources are available to the assistant. knowledge library sources enable access knowledge_enabled"
  },
  "archive_enabled": {
    "label": "Save conversation history",
    "aliases": "save conversation history stores conversations locally for later review and optional search. archive history save retain conversations archive_enabled"
  },
  "archive_retention_days": {
    "label": "Keep archived conversations for",
    "aliases": "keep archived conversations for how long saved conversations remain available. archive retention days history archive_retention_days"
  },
  "archive_session_timeout_minutes": {
    "label": "Start a new archive after",
    "aliases": "start a new archive after inactivity interval that starts a new archived conversation. archive session timeout inactivity archive_session_timeout_minutes"
  },
  "archive_model_search_enabled": {
    "label": "Let the assistant search the archive",
    "aliases": "let the assistant search the archive allows model search across retained conversations. archive model search conversations archive_model_search_enabled"
  },
  "shared_archive_enabled": {
    "label": "Save shared-household conversations",
    "aliases": "save shared-household conversations also archives eligible conversations assigned to the shared household. archive shared household conversations shared_archive_enabled"
  },
  "usage_request_retention_days": {
    "label": "Request details retention",
    "aliases": "request details retention how long detailed per-request usage records are retained. usage request details retention days usage_request_retention_days"
  },
  "usage_run_retention_days": {
    "label": "Run details retention",
    "aliases": "run details retention how long detailed run records are retained. usage run details retention days usage_run_retention_days"
  }
});
