import {captureAuthentication} from "./authentication-presentation.js";
import {copyTextToClipboard} from "./clipboard.js";
export {invalidateImportPreview} from "./assistant-configuration-actions.js";
import {searchTokens, matchesFunctionSearchTokens, cachedFunctionSearchTokens} from "./function-search.js";
export {matchesFunctionSearch} from "./function-search.js";
import {bindOwnedEvent} from "./management-owned-events.js";
import {ensureCompactChoiceStyle} from "./compact-choice-styles.js";
import {readConfigurationDraft as readConfig, readConfigurationPreview, recordReasoningChoice} from "./configuration-controls.js";
import {bindConfigurationInputs, updateConfigurationControl} from "./configuration-inputs.js";
import {renderShortcutSettings} from "./shortcut-settings.js";
import {modelFieldPresentation, modelFieldNotes, webSearchControlState, modelCapabilitiesForDraft, resetReasoningEffort} from "./agent-config-model-presentation.js";
import {friendlySettingLabel, friendlySettingValue, settingSearchAliases} from "./management-setting-metadata.js";
import {CONFIG_OWNER_BY_KEY} from "./management-config-owners.js";
import {settingBadgesMarkup} from "./management-decision-guidance.js";
import {bindSingleRequestSave} from "./management-actions.js";
import {saveBarMarkup, clone} from "./unsaved-state.js";
import {modelDataControls, bindModelDataControls} from "./model-catalog.js";
import {bindHelp, helpButton, helpPopover} from "./agent-config-help.js";
export {modelCapabilitiesForDraft} from "./agent-config-model-presentation.js";
export {modelDataControls} from "./model-catalog.js";
export {helpButton} from "./agent-config-help.js";

const bool = (value) => value ? "checked" : "";
export {skillNamesFromText} from "./configuration-controls.js";
export const option = (panel, value, selected, label = null, disabled = false) => `<option value="${panel._e(value)}" ${disabled ? "disabled" : ""} ${String(value) === String(selected) ? "selected" : ""}>${panel._e(label || panel._titleCase(value))}</option>`;
const CHOICE_LABELS = Object.freeze({
  conversation_continuity: Object.freeze({
    ha_default: "Use Home Assistant sessions",
    device: "Remember by voice device",
    user: "Remember by user across devices",
  }),
  voice_scope_policy: Object.freeze({
    unretained: "Don’t use saved personal data",
    shared: "Use shared household data",
    default_user: "Use the default user",
    device_mapping: "Use a device-to-user mapping",
  }),
  voice_unmapped_policy: Object.freeze({
    unretained: "Don’t use saved personal data",
    shared: "Use shared household data",
    default_user: "Use the default user",
    device_mapping: "Device mapping (no saved personal data)",
  }),
});
export const configurationChoiceLabel = (key, item) => friendlySettingValue(key, item.value) || CHOICE_LABELS[key]?.[item.value] || item.label;
export const settingSearch = (label, description, key) => `${label} ${description} ${key} ${settingSearchAliases(key)}`.toLowerCase();
export const labelRow = (panel, label, key, helpKey = null, strong = false, value = undefined, disabled = false) => {
  const text = panel._e(friendlySettingLabel(key) || label);
  return `<span class="setting-label-row"><label for="config-${key}">${strong ? `<strong>${text}</strong>` : text}</label>${helpKey ? helpButton(panel, helpKey) : ""}${settingBadgesMarkup(panel, key, value, disabled)}</span>`;
};
export const field = (panel, key, label, value, type = "text", description = "", disabled = false, helpKey = null, forceVisible = false) => {
  const replyLimit = key === "provider_timeout" || key === "satellite_provider_timeout";
  const savedBoolean = typeof value === "boolean";
  const damaged = type === "number" && (savedBoolean || typeof value === "string");
  if (key === "memory_auto_retrieve_limit") {
    label = "Automatically include memories";
    description = "Limit memories selected once per conversation. Enter 0 for on-demand retrieval.";
  }
  let presentation = modelFieldPresentation(panel, key, value);
  if (presentation.visible === false && !forceVisible) return "";
  if (presentation.visible === false) presentation = {};
  disabled = !damaged && (forceVisible || (presentation.disabled ?? disabled));
  const error = damaged ? (savedBoolean ? "Saved boolean; enter a number." : "Enter a number.") : "";
  let result = `<div class="setting eoc-scalar-field ${presentation.disabled || forceVisible ? "is-disabled eoc-unavailable-model-setting" : ""}" data-field="${key}" data-setting data-search="${panel._e(settingSearch(label, description, key, helpKey))}">${labelRow(panel, label, key, helpKey, false, value, disabled)}<input id="config-${key}" data-config="${key}" data-type="${type}" type="${type === "number" && !damaged ? "number" : "text"}" value="${panel._e(value ?? "")}" aria-describedby="detail-${key}" ${replyLimit ? 'min="5" max="3600" step="1" inputmode="numeric"' : ""} ${presentation.max ? `max="${presentation.max}"` : ""} ${presentation.models ? 'list="extended-openai-model-catalog"' : ""} ${disabled ? "disabled" : ""}><div class="eoc-field-detail" id="detail-${key}">${description ? `<small>${description}</small>` : ""}<span class="field-error" data-error="${key}">${error}</span>${modelFieldNotes(panel, presentation)}</div></div>`;
  if (key === "memory_auto_retrieve_limit") {
    const config = panel._draft || panel._result?.config || {};
    const choices = panel._result?.options?.memory_retrieval_mode || [];
    result += select(panel, "memory_retrieval_mode", "How memories are matched", config.memory_retrieval_mode, choices, "Keyword matching finds memories using similar words. Keyword + meaning can also find memories that use different wording but mean something similar. If meaning matching is unavailable, keyword matching is used.");
    result += field(panel, "memory_embedding_model", "Embedding model", config.memory_embedding_model || "text-embedding-3-small", "text", "Model used to compare memories by meaning. Only needed when Keyword + meaning matching is selected. Your provider must support this model.");
  }
  return result;
};
export const select = (panel, key, label, value, options, description = "", disabled = false, helpKey = null, forceVisible = false) => {
  let presentation = modelFieldPresentation(panel, key, value);
  if (presentation.visible === false && !forceVisible) return "";
  if (presentation.visible === false) presentation = {};
  disabled = !presentation.repairable && (forceVisible || disabled || presentation.disabled);
  value = presentation.value ?? value;
  options = presentation.options ?? options;
  const choiceValue = (item) => typeof item === "object" ? item.value : item;
  const invalid = panel._result?.configuration_repair?.[key] && !options.some(item => choiceValue(item) === value);
  const invalidOption = invalid ? '<option value="" selected disabled data-invalid-saved-value>Invalid saved value</option>' : "";
  // Numeric choices keep numeric draft values; DOM option values are strings.
  const numeric = options.length > 0 && options.every(item => typeof choiceValue(item) === "number");
  return `<div class="setting eoc-scalar-field ${forceVisible ? "is-disabled eoc-unavailable-model-setting" : ""}" data-field="${key}" data-setting data-search="${panel._e(settingSearch(label, description, key, helpKey))}">${labelRow(panel, label, key, helpKey, false, value, disabled)}<select id="config-${key}" data-config="${key}" ${key === "response_verbosity" ? 'aria-describedby="response-verbosity-help"' : ""} ${numeric ? 'data-type="number"' : ""} ${disabled ? "disabled" : ""}>${invalidOption}${options.map((item) => {
    const choice = choiceValue(item);
    return option(panel, choice, invalid ? undefined : value, friendlySettingValue(key, choice) || (typeof item === "string" ? null : item.label), presentation.disabledOption?.(choice));
  }).join("")}</select><div class="eoc-field-detail">${description ? `<small${key === "response_verbosity" ? ' id="response-verbosity-help"' : ""}>${description}</small>` : ""}<span class="field-error" data-error="${key}"></span>${modelFieldNotes(panel, presentation)}</div></div>`;
};
export const toggle = (panel, key, label, value, description = "", disabled = false, helpKey = null) => {
  const state = key === "web_search" ? webSearchControlState(panel) : {disabled:false, note:""};
  const inactive = disabled || state.disabled;
  return `<div class="config-toggle setting" data-field="${key}" data-setting data-search="${panel._e(settingSearch(label, description, key, helpKey))}"><span class="setting-copy">${labelRow(panel, label, key, helpKey, true, value, inactive)}${description ? `<small id="detail-${key}">${description}${key === "read_only" ? ' <strong id="read-only-status" role="status"></strong>' : ""}</small>` : ""}${state.note ? `<small class="capability-note">${panel._e(state.note)}</small>` : ""}</span><span class="switch-control"><input id="config-${key}" data-config="${key}" data-type="boolean" type="checkbox" role="switch" ${description ? `aria-describedby="detail-${key}"` : ""} ${bool(value)} ${inactive ? "disabled" : ""}><span class="switch-track" aria-hidden="true"></span></span></div>`;
};

export {copyTextToClipboard} from "./clipboard.js";

export function section(panel, id, title, description, keywords, body, includeHeading = true) {
  if (panel._configSectionFilter && !panel._configSectionFilter.has(id)) return "";
  const content = typeof body === "function" ? body() : body;
  if (id === "capabilities" && panel._viewKey?.() === "capabilities/web-skills") includeHeading = false;
  if (panel._viewKey?.()?.startsWith("assistant/") && panel._configSections?.[0] === id && id !== "model") includeHeading = false;
  return `<section id="config-${id}" class="config-section" data-config-section data-search="${panel._e(`${title} ${description} ${keywords}`.toLowerCase())}">${includeHeading ? `<div class="config-section-heading"><h2 class="eyebrow">${title}</h2><p>${description}</p></div>` : ""}${content}</section>`;
}

export function renderLocalHandling(panel, config) {
  const failure = panel._eocLiveMetadataErrors?.get("local_handling");
  const unavailable = failure?.activeToken === panel._loadToken && failure?.agentId === panel._agentId
    && failure?.epoch === (panel._eocLiveMetadataEpoch || 0) && failure?.revision === panel._configData?.revision;
  const known = panel._eocLiveMetadataCache?.get("local_handling");
  const current = !panel._loadConfigurationLiveMetadata || known?.activeToken === panel._loadToken
    && known?.agentId === panel._agentId && known?.revision === panel._configData?.revision
    && known?.epoch === (panel._eocLiveMetadataEpoch || 0);
  const state = current && !unavailable ? panel._result?.local_handling || {} : {};
  const intents = state.intents || [];
  const excluded = new Set(config.local_intent_exclusions || []);
  const savedExclusionCount = excluded.size;
  const savedExclusionSummary = savedExclusionCount
    ? `${savedExclusionCount} command type${savedExclusionCount === 1 ? " is" : "s are"} set to continue to AI when Local Handling is enabled.`
    : "No command exclusions are currently saved.";
  const conflicts = state.pipeline_conflicts || [];
  const conflictNames = conflicts.map((item) => item.name).filter(Boolean);
  const pipelineNames = conflictNames.length ? panel._e(conflictNames.join(", ")) : "an Assist pipeline";
  return `<div class="config-stack local-handling-layout">
    ${renderShortcutSettings(panel, config, select, toggle)}
    ${toggle(panel,"repeat_last_response","Repeat last response",config.repeat_last_response ?? true,"Anyone at the same Assist satellite can say “repeat that” within two minutes. EOAI repeats the last conversation answer locally if available. Otherwise, normal handling applies. Guest Mode and incoming broadcasts are excluded.")}
    ${unavailable ? '<p role="status">Home Assistant command types are unavailable. <button type="button" class="secondary" id="retry-local-handling">Retry command list</button></p>' : ""}
    ${toggle(panel,"local_intents_enabled","Use Extended OpenAI local handling",config.local_intents_enabled,"Request Rules run first, then built-in commands. Unmatched or excluded commands continue to Function Tools or the AI model.",state.supported === false)}
    ${state.supported === false ? `<div class="notice warning local-handling-warning" role="status"><div class="local-handling-warning-title"><ha-icon icon="mdi:alert-outline" aria-hidden="true"></ha-icon><strong>Local handling is not available</strong></div><p>This Home Assistant version does not provide the local command interface this feature needs. Extended OpenAI will continue to use the AI path normally.</p></div>` : ""}
    ${conflicts.length ? `<div class="notice warning local-handling-warning" role="status"><div class="local-handling-warning-title"><ha-icon icon="mdi:alert-outline" aria-hidden="true"></ha-icon><strong>Home Assistant may handle commands first</strong></div><p><strong>Prefer handling commands locally</strong> is on for ${pipelineNames}. Home Assistant can complete commands before this assistant receives them. To route those commands here, turn off that option in the Assist pipeline. Check sentence triggers separately.</p></div>` : ""}
    ${toggle(panel,"local_intent_delayed_commands_to_ai","Send delayed actions to Function Tools",config.local_intent_delayed_commands_to_ai,"Route delayed commands to a Function Tool that accepts a delay. Ordinary Home Assistant timers still work. This applies even when Extended OpenAI local handling is off.")}
    <details class="local-handling-help">
      <summary>What's the difference from Home Assistant's “Prefer handling commands locally”?</summary>
      <div class="local-handling-help-body"><p>Home Assistant's own option runs before a request reaches Extended OpenAI. That is simple and fast, but Extended OpenAI cannot then apply Request Rules or choose a Function Tool for that command.</p><p><strong>Extended OpenAI local handling</strong> runs after Request Rules, so built-in commands can still stay fast while selected command types continue to Function Tools or the AI model.</p><p><strong>Example:</strong> “Turn on the kitchen light” can stay local, while “turn off the kitchen light in 20 minutes” can continue to a deferred-action Function Tool.</p></div>
    </details>
    <div class="dependent local-handling-dependent ${config.local_intents_enabled ? "" : "is-disabled"}" data-dependent="local_intents_enabled">
      <div class="local-handling-saved-summary" ${config.local_intents_enabled ? "hidden" : ""}>
        <h3>Saved Local Handling choices</h3>
        <p>${savedExclusionSummary}${excluded.has("HassBroadcast") ? " The legacy Broadcast opt-out also applies while local handling is off." : ""}</p>
      </div>
      <details class="local-handling-review" ${config.local_intents_enabled ? "open" : ""}>
        <summary>Command types sent to AI</summary>
        <div class="local-handling-review-content">
          <div class="setting-group" data-setting data-search="local handling exceptions always send command types ai home assistant intents">
            <div class="subheading"><h3>Choose exceptions to local handling</h3><p>Choose any commands that should skip local handling and continue to your Function Tools or AI model.</p></div>
            ${intents.length ? `<label class="tool-search"><span class="sr-only">Find a command type</span><input id="local-intent-search" type="search" placeholder="Find a command type..." aria-label="Find a command type" ${config.local_intents_enabled ? "" : "disabled"}></label><div id="local-intent-list" class="group-function-choices">${intents.map((item) => `<label class="group-function-choice ${item.available === false ? "is-disabled" : ""}" data-local-intent-choice data-choice-search="${panel._e(`${item.label} ${item.intent}`.toLowerCase())}"><input type="checkbox" data-local-intent-exclusion value="${panel._e(item.intent)}" ${excluded.has(item.intent) ? "checked" : ""} ${config.local_intents_enabled ? "" : "disabled"}><span><strong>${panel._e(item.label)}</strong><small><code>${panel._e(item.intent)}</code>${item.intent === "HassBroadcast" ? " · Legacy Broadcast shortcut opt-out; EOAI never delegates this HA intent." : item.available === false ? " · Not currently available in Home Assistant" : ""}</small></span></label>`).join("")}</div><div id="local-intents-empty" class="empty" hidden>No command types match this search. <button type="button" class="secondary compact-button" id="local-intents-clear">Clear search</button></div>` : unavailable ? "" : `<p class="help">${Array.isArray(state.intents) ? "No Home Assistant command types are currently registered." : "Loading Home Assistant command types…"}</p>`}
            <span class="field-error" data-error="local_intent_exclusions"></span>
          </div>
        <p class="help">While Guest Mode is active, requests use its safeguards instead of this local shortcut.</p>
        </div>
      </details>
    </div>
  </div>`;
}

export function saveBar(panel) {
  if (!panel._configDirty) return "";
  return saveBarMarkup({configuration: true, pending: Boolean(panel._configurationSaving)});
}


export function renderConfiguration(panel, {voiceIdentity = null, renderExposedAttributes = null, renderBackup = null} = {}) {
  const view = panel._viewKey?.();
  const webSkillsOnly = view === "capabilities/web-skills";
  const config = panel._draft || panel._result?.config || {};
  const capabilities = modelCapabilitiesForDraft(panel);
  const defaults = panel._result?.defaults || {};
  const regexRules = config.speech_regex_replacements || [];
  const archive = config.archive_enabled;
  const speech = config.speech_processing_enabled;
  const choices = (key) => (key === "service_tier" ? (capabilities.service_tier_options || []).map(value => ({value, label:value})) : panel._result?.options?.[key] || []).map((item) => ({...item, label: configurationChoiceLabel(key, item)}));
  const cleanOnly = panel._configDirty ? "disabled title=\"Save or revert the shared draft first\"" : "";
  const continuity = config.conversation_continuity !== "ha_default";
  const timeoutChoices = choices("conversation_timeout_minutes");
  const timeoutPreset = timeoutChoices.some((item) => String(item.value) === String(config.conversation_timeout_minutes)) ? String(config.conversation_timeout_minutes) : "custom";
  const timeoutControl = `<div class="setting" data-field="conversation_timeout_minutes" data-setting data-search="${panel._e(settingSearch("Resume recent context for", "Starts with fresh model context after this much inactivity.", "conversation_timeout_minutes", "conversation_timeout"))}">${labelRow(panel,"Resume recent context for","conversation_timeout_minutes","conversation_timeout")}<select aria-label="Resume recent context for preset" id="conversation-timeout-preset" ${continuity ? "" : "disabled"}>${timeoutChoices.map((item) => option(panel,String(item.value),timeoutPreset,item.label)).join("")}${option(panel,"custom",timeoutPreset,"Custom")}</select><input id="config-conversation_timeout_minutes" data-config="conversation_timeout_minutes" data-type="number" type="number" min="1" max="1440" value="${panel._e(config.conversation_timeout_minutes)}" ${continuity && timeoutPreset === "custom" ? "" : "hidden"} ${continuity ? "" : "disabled"}><small>Starts with fresh model context after this much inactivity.</small><span class="field-error" data-error="conversation_timeout_minutes"></span></div>`;
  const jumps = [["general","General"],["conversation","Conversation"],["local","Local handling"],["prompt","Prompt"],["capabilities","Capabilities"],["archive","Archive"],["voice","Voice"],["speech","Speech"],["context","Context"],["model","Model"],["retention","Retention"],["backup","Backup & Restore"]];
  panel._configSectionFilter = new Set(panel._configSections || jumps.map(([id]) => id));
  if (panel._configSectionFilter.has("conversation") && view !== "assistant/conversation") panel._configSectionFilter.add("local");
  const capabilityField = (capability, renderer) => capabilities[capability] === true ? renderer(false) : capabilities[capability] === false ? renderer(true) : "";
  return `<div class="content-card config-surface">
      ${section(panel,"general","General","Name the assistant and set response limits.","model api tokens function calls continue read only control",() => `<div class="config-stack">${toggle(panel,"read_only","Read-only assistant",config.read_only,"Answer questions without running actions, scripts or external tools. Home Assistant can act before a request reaches this assistant.")}</div><div class="form-grid general-grid">${field(panel,"__title","Assistant name",panel._draftTitle ?? panel._result?.title ?? "")}${field(panel,"max_tokens","Maximum response length (tokens)",config.max_tokens,"number","Sets the most tokens the model may use in one response.")}${toggle(panel,"camera_inspection","Enable camera inspection",config.camera_inspection,"This assistant can send one still from a camera exposed to Assist to OpenAI when needed to answer a question.")}</div><button type="button" class="quiet inline-route" data-page="assistant" data-subsection="model-responses">Model & provider</button><details class="eoc-details-base general-advanced" data-setting data-search="advanced request settings provider api format tool call limit safe tool error recovery reply timeout voice satellite"><summary>Advanced request settings</summary><p class="help">Change these only when your provider or tool setup needs different request behaviour.</p><div class="form-grid">${field(panel,"provider_timeout","Model reply limit (seconds)",config.provider_timeout ?? 180,"number","Allow 5 to 3600 seconds across model replies and tools. Applies when Assist supplies no satellite ID. Commands already running can finish.")}${field(panel,"satellite_provider_timeout","Satellite reply limit (seconds)",config.satellite_provider_timeout ?? 90,"number","Allow 5 to 3600 seconds for an identified Assist satellite. Home Assistant may stop listening sooner.")}${field(panel,"max_function_calls_per_conversation","Tool-call limit per request",config.max_function_calls_per_conversation,"number","Limits tool calls within each request (conversation turn). The budget resets on the next turn.")}${toggle(panel,"function_tool_error_recovery","Correct safe tool-call errors automatically",config.function_tool_error_recovery,"Lets the assistant correct and retry mistakes only when no action could already have started. Other failed actions are never retried automatically.")}</div></details>`)}
      ${section(panel,"conversation","Conversation","Control how conversations continue between separate Assist requests.","conversation continue resume cross-device timeout",() => `<div class="form-grid">${select(panel,"conversation_continuity","Remember recent conversation",config.conversation_continuity,choices("conversation_continuity"),"",false,"conversation_continuity")}<div class="dependent ${continuity ? "" : "is-disabled"}" data-dependent="conversation_continuity">${timeoutControl}</div></div>`)}
      ${section(panel,"local","Local handling","Choose which commands can be handled without an AI call.","local home assistant intents exceptions request rules delayed commands ai",() => renderLocalHandling(panel,config))}
      ${section(panel,"prompt","Prompt & context","Instructions and live Home Assistant context used by this agent.","template instructions preview effective request date time exposed devices",() => `<div class="setting prompt-setting" data-setting data-search="prompt system instructions template"><span class="setting-label-row"><label for="prompt-editor"><strong>System prompt</strong></label></span><textarea id="prompt-editor" data-config="prompt" class="prompt-editor" spellcheck="false">\n${panel._e(config.prompt || "")}</textarea></div><div class="editor-meta"><span id="prompt-count">${(config.prompt || "").length.toLocaleString()} characters</span><span class="editor-meta-actions"><button type="button" class="secondary compact-button" id="preview-request">Preview effective request</button><button type="button" class="secondary compact-button" id="reset-prompt">Reset to default</button></span></div><span class="field-error" data-error="prompt"></span><div class="config-stack context-toggles">${toggle(panel,"current_datetime_enabled","Include current date & time",config.current_datetime_enabled,"Adds Home Assistant’s local date and time to the model context.")}${toggle(panel,"exposed_entities_enabled","Include exposed entity context",config.exposed_entities_enabled,"Adds the names and current states of Assist-exposed entities.")}${renderExposedAttributes ? renderExposedAttributes(panel) : ""}</div><details class="advanced-context-formatting eoc-details-base" data-setting data-search="advanced context formatting custom templates date devices"><summary>Advanced context formatting</summary><p class="help">Customize how date, time and device information is added to the prompt. Leave a field blank to use the default.</p><div class="config-stack"><label class="setting"><span class="setting-label-row"><span>Current date/time format</span><button type="button" class="secondary compact-button reset-context-template" data-template-key="current_datetime_template">Reset to default</button></span><textarea id="config-current_datetime_template" data-config="current_datetime_template" class="short-textarea" spellcheck="false" placeholder="Default integration-managed format">\n${panel._e(config.current_datetime_template || "")}</textarea><span class="field-error" data-error="current_datetime_template"></span></label><label class="setting"><span class="setting-label-row"><span>Exposed entity context format</span><button type="button" class="secondary compact-button reset-context-template" data-template-key="exposed_entities_template">Reset to default</button></span><textarea id="config-exposed_entities_template" data-config="exposed_entities_template" class="short-textarea" spellcheck="false" placeholder="Default integration-managed format">\n${panel._e(config.exposed_entities_template || "")}</textarea><span class="field-error" data-error="exposed_entities_template"></span></label></div></details>`)}
      ${section(panel,"capabilities",webSkillsOnly ? "Web search & Skills" : "Capabilities",webSkillsOnly ? "Choose optional online information and installed instruction sets the assistant may load when needed." : "Choose which information sources and memory features the assistant can use.","web search skills knowledge memory temporary ephemeral short-term eager",() => `<div class="config-stack">${toggle(panel,"web_search","Web search",config.web_search,"")}<div class="dependent ${config.web_search ? "" : "is-disabled"}" data-dependent="web_search">${select(panel,"web_search_context","Web search detail",config.web_search_context,choices("web_search_context"),"Choose how much information is returned with search results.",!config.web_search,"web_search_context")}</div>${webSkillsOnly ? "" : `${toggle(panel,"knowledge_enabled","Knowledge Library",config.knowledge_enabled,"Allow the assistant to search your Knowledge Library when useful.",false,"knowledge_library")}${select(panel,"memory_mode","Long-term memory",config.memory_mode,choices("memory_mode"),"Choose whether the assistant can save durable facts for future conversations.",false,"memory_mode")}${select(panel,"temporary_memory","Short-term memory",config.temporary_memory,choices("temporary_memory"),"Choose how readily the assistant remembers useful temporary details until they expire.",false,"temporary_memory")}`}<div class="setting" data-field="skills" data-setting data-search="${panel._e(settingSearch("Skills", "Installed instruction sets the assistant may load when needed.", "skills"))}">${labelRow(panel,"Skills","skills")}<textarea id="config-skills" data-config="skills" aria-describedby="skills-help" class="short-textarea" spellcheck="false">${panel._e((config.skills || []).join("\n"))}</textarea><small id="skills-help">Enter one installed skill name per line. Commas are preserved as part of a skill name.</small><span class="field-error" data-error="skills"></span></div><details id="skill-catalogue"><summary>Installed Skills</summary><p role="status"></p><button type="button" class="secondary">Reload Skills</button></details></div>`)}
      ${section(panel,"archive","Conversation archive","Manage saved conversation history and search.","retention shared session timeout model search",() => `<div class="config-stack">${toggle(panel,"archive_enabled","Save conversation history",archive,"")}<div class="dependent ${archive ? "" : "is-disabled"}" data-dependent="archive_enabled"><div class="form-grid">${select(panel,"archive_retention_days","Keep archived conversations for",config.archive_retention_days,choices("archive_retention_days"),"Choose how long saved conversations remain available before they are deleted automatically.",!archive)}${field(panel,"archive_session_timeout_minutes","Start a new saved conversation after (minutes)",config.archive_session_timeout_minutes,"number","After this much inactivity, the next message normally starts a new archive session. Private mode persists while the live conversation continues.",!archive,"archive_session_timeout")}</div>${toggle(panel,"archive_model_search_enabled","Let the assistant search the archive",config.archive_model_search_enabled,"Lets the assistant search saved conversations when an earlier discussion may help answer you.",!archive,"archive_model_search")}${toggle(panel,"shared_archive_enabled","Save shared-household conversations",config.shared_archive_enabled,"Also saves eligible conversations assigned to the shared household; private user archives stay private.",!archive,"shared_archive")}</div></div>`)}
      ${section(panel,"voice","Voice & identity","Decide whose memories and conversation history should be used for requests from each voice device.","unidentified unmapped default owner shared memory satellite device mappings",() => voiceIdentity ? voiceIdentity(panel) : `<div class="form-grid">${select(panel,"voice_scope_policy","When the speaker is not identified",config.voice_scope_policy,choices("voice_scope_policy"),"",false,"voice_scope_policy")}${select(panel,"voice_unmapped_policy","When a device has no mapping",config.voice_unmapped_policy,choices("voice_unmapped_policy"),"",false,"voice_unmapped_policy")}${field(panel,"voice_default_user_id","Default Home Assistant user ID",config.voice_default_user_id || "","text","Enter the user ID whose memories and history are used when a policy selects the default user.")}${select(panel,"shared_memory_mode","Shared household memory",config.shared_memory_mode,choices("shared_memory_mode"),"Choose whether the assistant can save long-term memories shared by everyone in the household.",false,"shared_memory_mode")}</div><div class="setting mappings-setting" data-setting data-search="${panel._e(settingSearch("Voice device assignments", "Assigns voice satellites and devices to a specific user or shared household data.", "voice_device_mappings", "voice_device_mappings"))}"><span class="setting-label-row"><label for="voice-mappings">Voice device assignments (JSON)</label>${helpButton(panel,"voice_device_mappings")}</span><textarea id="voice-mappings" class="yaml-editor mappings-editor" spellcheck="false">${panel._e(JSON.stringify(config.voice_device_mappings || {}, null, 2))}</textarea><small>Assign each satellite or device ID to a Home Assistant user, shared household data, or no retained data.</small><span class="field-error" data-error="voice_device_mappings"></span></div>`, !voiceIdentity)}
      ${section(panel,"speech","Spoken response","Adjust text before it is spoken without changing the saved assistant response.","tts markdown url regex replacements preview",() => `<div class="config-stack">${select(panel,"continue_conversation","Listen for a follow-up",config.continue_conversation,choices("continue_conversation"),"Choose whether Home Assistant keeps listening for an immediate reply after the assistant responds.",false,"continue_conversation")}<button type="button" class="quiet inline-route" data-page="assistant" data-subsection="voice">Voice & identity</button>${toggle(panel,"speech_processing_enabled","Clean responses for speech",speech,"")}<div class="dependent ${speech ? "" : "is-disabled"}" data-dependent="speech_processing_enabled">${toggle(panel,"speech_strip_markdown","Remove Markdown formatting",config.speech_strip_markdown,"Removes formatting and link destinations. A short tool request on its own gets a spoken notice.",!speech)}${toggle(panel,"speech_skip_struck","Skip crossed-out words",config.speech_skip_struck ?? true,"With Remove Markdown formatting on, skip short crossed-out phrases so only the correction is spoken. Code stays readable.",!speech || !config.speech_strip_markdown)}${toggle(panel,"speech_strip_urls","Remove bare URLs",config.speech_strip_urls,"Prevents raw web addresses from being spoken, including during progressive speech.",!speech)}<div class="setting-group" data-setting data-search="${panel._e(settingSearch("Custom replacements", "Rules run on the completed response and affect spoken output only.", "speech_regex_replacements", "custom_replacements"))}"><div class="subheading"><span class="setting-label-row"><h2>Custom replacements</h2>${helpButton(panel,"custom_replacements")}</span><p>Replace words or patterns in spoken responses. Streaming speech is disabled while custom replacements are active.</p></div><div class="rule-headings" aria-hidden="true"><span>Pattern</span><span>Replacement</span><span>Actions</span></div><div id="regex-rules" class="rule-list">${regexRules.map((rule,index)=>regexRow(panel,rule,index,!speech)).join("")}</div><button type="button" class="secondary add-regex" id="add-regex" ${speech ? "" : "disabled"}>+ Add rule</button></div><div class="preview-grid setting-group" data-setting data-search="spoken text preview sample assistant"><label>Sample assistant text<textarea id="speech-sample" class="short-textarea" placeholder="Paste a response containing links or abbreviations" ${speech ? "" : "disabled"}></textarea></label><label>Preview spoken text<textarea id="speech-output" class="short-textarea" readonly></textarea></label></div><button type="button" class="secondary preview-button" id="preview-speech" ${speech ? "" : "disabled"}>Preview spoken text</button></div></div>`)}
      ${section(panel,"context","Conversation history limits","Choose how older conversation history is reduced when it becomes too large.","threshold truncate summarize recent clear",() => `<div class="form-grid">${field(panel,"context_threshold","Trim history after (input tokens)",config.context_threshold,"number","When history reaches this size, use the trimming method below.",false,"context_threshold")}${select(panel,"context_truncate_strategy","Conversation history trimming",config.context_truncate_strategy,choices("context_truncate_strategy"),"Choose whether to keep recent messages, clear the history, or summarize older messages when the limit is reached.",false,"context_truncation")}</div>`)}
      ${section(panel,"model","Model parameters","Fine-tune supported model behaviour. Inactive settings keep their saved values and are not sent to the provider.","temperature top p reasoning effort service tier tool id memory retrieve",() => `<div class="form-grid">${field(panel,"chat_model","Chat model",config.chat_model)}${field(panel,"azure_model","Azure underlying model",config.azure_model || "","text","For a custom Azure deployment name, enter its underlying model ID to select capabilities. Leave blank for other providers.")}${select(panel,"api_mode","Provider API format",config.api_mode,choices("api_mode"),"Choose how requests are formatted for the provider. Auto is recommended unless your provider requires a specific API.",false,"api_mode")}${capabilityField("supports_temperature", (disabled) => field(panel,"temperature","Response creativity (temperature)",config.temperature,"number","Higher values increase variety. Leave blank to use the provider default.",disabled,null,disabled))}${capabilityField("supports_top_p", (disabled) => field(panel,"top_p","Response diversity (Top P)",config.top_p,"number","Adjusts how widely the model samples possible words. Leave blank to use the provider default.",disabled,null,disabled))}${capabilityField("supports_reasoning_effort", (disabled) => select(panel,"reasoning_effort","Reasoning effort",config.reasoning_effort || "low",choices("reasoning_effort"),"Choose how much work the model spends on difficult tasks; higher settings may be slower and cost more.",disabled,"reasoning_effort",disabled))}${choices("response_verbosity").length ? select(panel,"response_verbosity","Response verbosity",config.response_verbosity || "default",choices("response_verbosity"),"Prefer shorter or fuller answers. The answer can still vary in length.") : ""}${view === "assistant/model-responses" ? "" : field(panel,"memory_auto_retrieve_limit","Memories included per request",config.memory_auto_retrieve_limit,"number","Sets the maximum number of relevant long-term memories added to each request; it does not limit stored memories.")}</div><details class="eoc-details-base" data-keep-disclosure="provider-options"><summary>Advanced provider options</summary><div class="form-grid">${select(panel,"service_tier","Processing tier",config.service_tier || "default",choices("service_tier"),"Choose the provider's service tier, which can affect request priority, availability, or cost.",false,"service_tier")}${toggle(panel,"shorten_tool_call_id","Use shorter tool-call IDs",config.shorten_tool_call_id,"Enable only when your provider rejects the default tool-call identifiers.")}</div></details><button type="button" class="secondary compact-button section-reset" id="${view === "assistant/model-responses" ? "reset-model-parameters" : "reset-advanced"}">Reset model parameters</button>${modelDataControls(panel)}`)}
      ${section(panel,"retention","Usage history retention","Choose how long detailed usage records are kept. Saving Disabled immediately deletes existing details of that type; aggregate totals are kept.","usage request run details totals",() => `<div class="form-grid">${select(panel,"usage_request_retention_days","Keep request details for",config.usage_request_retention_days,choices("usage_request_retention_days"),"Individual provider calls within a conversation turn.")}${select(panel,"usage_run_retention_days","Keep run details for",config.usage_run_retention_days,choices("usage_run_retention_days"),"Completed conversation turns, including their combined usage and timing.")}</div>`)}
      ${section(panel,"backup","Export, Backup, Import & Restore","Back up, restore, or move your assistant setup and saved data.","disaster recovery migration memories knowledge usage private",() => renderBackup ? renderBackup(Boolean(panel._configDirty)) : "")}
      ${saveBar(panel)}<span id="save-bar-anchor" class="sr-only" data-defaults="${panel._e(JSON.stringify(defaults))}"></span>
    </div>`;
}

// Production routes load one cohesive section family alongside the editor
// shell. Keep the draft, save bar and section visibility in this shared core.
export function prepareConfigurationSections(panel) {
  const view = panel._viewKey?.();
  panel._configSectionFilter = new Set(panel._configSections || []);
  if (panel._configSectionFilter.has("conversation") && view !== "assistant/conversation") {
    panel._configSectionFilter.add("local");
  }
}

export function renderConfigurationShell(panel, sections) {
  const defaults = panel._result?.defaults || {};
  const repairs = Object.entries(panel._result?.configuration_repair || {})
    .filter(([field]) => CONFIG_OWNER_BY_KEY[field] === panel._viewKey?.());
  const repairNotice = repairs.length ? `<div class="notice warning" role="status" data-configuration-repair><strong>Saved settings need repair</strong><ul>${repairs.map(([field, message]) => `<li><strong>${panel._e(friendlySettingLabel(field))}</strong> ${panel._e(message)}</li>`).join("")}</ul></div>` : "";
  const intro = panel._viewKey?.() === "capabilities/web-skills"
    ? '<section class="page-intro"><h1>Web search & Skills</h1><p>Choose optional online information and installed instruction sets the assistant may load when needed.</p></section>'
    : "";
  return `${intro}<div class="content-card config-surface">${repairNotice}${sections}${saveBar(panel)}<span id="save-bar-anchor" class="sr-only" data-defaults="${panel._e(JSON.stringify(defaults))}"></span></div>`;
}

export function regexRow(panel, rule, index, disabled = false) {
  return `<article class="rule-row" data-regex-index="${index}"><label><span class="mobile-label">Pattern</span><textarea aria-label="Speech replacement ${index + 1} Pattern" class="regex-pattern" rows="2" spellcheck="false" ${disabled ? "disabled" : ""}>
${panel._e(rule.pattern || "")}</textarea><span class="field-error" data-error="speech_regex_replacements[${index}].pattern"></span></label><label><span class="mobile-label">Replacement</span><textarea aria-label="Speech replacement ${index + 1} Replacement" class="regex-replacement" rows="2" spellcheck="false" ${disabled ? "disabled" : ""}>
${panel._e(rule.replacement || "")}</textarea><span class="field-error" data-error="speech_regex_replacements[${index}].replacement"></span></label><div class="rule-actions"><button type="button" class="secondary move-regex" data-direction="-1" aria-label="Move rule up" ${disabled || index === 0 ? "disabled" : ""}>&uarr;</button><button type="button" class="secondary move-regex" data-direction="1" aria-label="Move rule down" ${disabled || index === (panel._draft || panel._result?.config || {}).speech_regex_replacements?.length - 1 ? "disabled" : ""}>&darr;</button><button type="button" class="danger delete-regex" ${disabled ? "disabled" : ""}>Delete</button></div></article>`;
}

function dirty(panel) {
  readConfig(panel);
  panel._setConfigDirty(true);
  refreshSaveBar(panel);
}

function refreshSaveBar(panel) {
  if (!panel.shadowRoot.querySelector(".save-bar")) {
    panel.shadowRoot.querySelector("#save-bar-anchor")?.insertAdjacentHTML("beforebegin", saveBar(panel));
    bindSaveBar(panel);
  }
}

function showErrors(panel, errors = {}) {
  panel.shadowRoot.querySelectorAll(".field-error").forEach((item) => item.textContent = "");
  Object.entries(errors).forEach(([key, message]) => {
    const target = panel.shadowRoot.querySelector(`[data-error="${CSS.escape(key)}"]`) || panel.shadowRoot.querySelector(`[data-error="${CSS.escape(key.split("[")[0])}"]`);
    if (target) target.textContent = message;
  });
}

function renderRegexRules(panel, focusIndex = null) {
  const list = panel.shadowRoot.querySelector("#regex-rules");
  if (!list) return;
  const disabled = !panel._draft.speech_processing_enabled;
  list.innerHTML = panel._draft.speech_regex_replacements.map((rule,index) => regexRow(panel,rule,index,disabled)).join("");
  bindRegexRules(panel);
  if (focusIndex !== null) {
    const input = list.querySelector(`[data-regex-index="${focusIndex}"] .regex-pattern`);
    input?.focus();
    input?.scrollIntoView({block:"nearest"});
  }
}

function bindRegexRules(panel) {
  const root = panel.shadowRoot;
  root.querySelectorAll(".delete-regex").forEach((button) => button.addEventListener("click", () => {
    const index = Number(button.closest(".rule-row").dataset.regexIndex);
    readConfig(panel);
    panel._draft.speech_regex_replacements.splice(index, 1);
    panel._setConfigDirty(true);
    refreshSaveBar(panel);
    renderRegexRules(panel, Math.min(index, panel._draft.speech_regex_replacements.length - 1));
  }));
  root.querySelectorAll(".move-regex").forEach((button) => button.addEventListener("click", () => {
    const index = Number(button.closest(".rule-row").dataset.regexIndex);
    const target = index + Number(button.dataset.direction);
    readConfig(panel);
    if (target < 0 || target >= panel._draft.speech_regex_replacements.length) return;
    [panel._draft.speech_regex_replacements[index], panel._draft.speech_regex_replacements[target]] = [panel._draft.speech_regex_replacements[target], panel._draft.speech_regex_replacements[index]];
    panel._setConfigDirty(true);
    refreshSaveBar(panel);
    renderRegexRules(panel, target);
  }));
}

function bindSaveBar(panel) {
  const root=panel.shadowRoot;
  bindSingleRequestSave(panel);

}

export function bindConfiguration(panel) {
  const root = panel.shadowRoot;
  const skills = root.querySelector("#skill-catalogue");
  if (skills) {
    const selection = root.querySelector("#config-skills");
    const status = skills.querySelector("p");
    const reload = skills.querySelector("button");
    const choices = document.createElement("div");
    choices.className = "group-function-choices";
    choices.hidden = true;
    status.after(choices);
    let catalogue;
    let installed = [];
    const show = () => {
      if (!catalogue?.available || !Array.isArray(catalogue.installed)) {
        choices.hidden = true;
        status.textContent = "Installed Skills are unavailable. You can still enter names manually.";
        return;
      }
      const selected = selection.value.split("\n").map(name => name.trim()).filter(Boolean);
      const missing = selected.filter(name => !installed.includes(name));
      choices.hidden = !installed.length;
      for (const control of choices.querySelectorAll("input")) control.checked = selected.includes(control.value);
      status.textContent = [
        installed.length ? "Select installed Skills, then save your changes." : "No installed Skills found.",
        missing.length ? `Saved names not found: ${missing.join(", ")}. These are kept.` : null,
        selected.length && catalogue.loader_available === false ? "Saved settings cannot load Skills. Review the load_skill Function Tool." : null,
      ].filter(Boolean).join(" · ");
    };
    const load = async (action) => {
      if (reload.disabled) return;
      reload.disabled = true;
      const current = captureAuthentication(panel);
      const agent = panel._agentId;
      try { catalogue = await panel._call("configuration", action); }
      catch { catalogue = null; }
      finally { reload.disabled = false; }
      if (!current() || !skills.isConnected || panel._agentId !== agent) return;
      installed = catalogue?.available && Array.isArray(catalogue.installed)
        ? [...new Set(catalogue.installed.filter(name => typeof name === "string" && name))] : [];
      choices.innerHTML = installed.map(name => `<label class="group-function-choice"><input type="checkbox" value="${panel._e(name)}"><span>${panel._e(name)}</span></label>`).join("");
      show();
    };
    choices.addEventListener("change", ({target}) => {
      const selected = selection.value.split("\n");
      selection.value = (target.checked ? [...selected.filter(Boolean), target.value]
        : selected.filter(name => name.trim() !== target.value)).join("\n");
      selection.dispatchEvent(new Event("input", {bubbles:true}));
    });
    bindOwnedEvent(skills, "toggle", "skill-catalogue", () => {
      if (skills.open) void load("skills_catalogue");
    });
    bindOwnedEvent(reload, "click", "skill-catalogue", () => load("skills_reload"));
    bindOwnedEvent(selection, "input", "skill-catalogue", () => { if (catalogue) show(); });
  }
  if (skills || root.querySelector("#local-intent-list")) ensureCompactChoiceStyle(panel);
  bindModelDataControls(panel, async (message, action) => {
    readConfig(panel);
    if (["apply", "reset"].includes(action)) {
      // The catalogue callback invalidates the effective baseline. Refresh it
      // through the normal draft merger, retaining unrelated unsaved edits.
      await panel._loadConfigDraft?.();
    }
    panel._eocPendingModelPreparation?.resumeIfIdle?.({retry:true});
    panel._render();
    panel._toast(message);
  });
  bindHelp(panel);
  bindSaveBar(panel);
  bindConfigurationInputs(panel);
  root.querySelector("#local-intent-search")?.addEventListener("input", (event) => {
    const query = event.target.value;
    const queryTokens = searchTokens(query);
    const choices = [...root.querySelectorAll("[data-local-intent-choice]")];
    choices.forEach((choice) => {
      choice.hidden = !matchesFunctionSearchTokens(queryTokens, cachedFunctionSearchTokens(choice, choice.dataset.choiceSearch), 1);
    });
    root.querySelector("#local-intents-empty").hidden = !query.trim() || choices.some(choice => !choice.hidden);
  });
  bindOwnedEvent(root.querySelector("#local-intents-clear"), "click", "local-search", () => {
    const search = root.querySelector("#local-intent-search");
    search.value = "";
    search.dispatchEvent(new Event("input", {bubbles: true}));
    search.focus();
  });
  bindRegexRules(panel);
  root.querySelectorAll("[data-jump]").forEach((link) => link.addEventListener("click", (event) => { event.preventDefault(); root.querySelector(`#${link.dataset.jump}`)?.scrollIntoView({behavior:"smooth",block:"start"}); }));
  root.querySelector("#conversation-timeout-preset")?.addEventListener("change", (event) => {
    const input = root.querySelector('[data-config="conversation_timeout_minutes"]');
    const custom = event.target.value === "custom";
    input.hidden = !custom;
    if (!custom) input.value = event.target.value;
    updateConfigurationControl(panel, input);
    if (custom) input.focus();
  });
  root.querySelector("#reset-prompt")?.addEventListener("click", () => {
    for (const key of ["prompt", "current_datetime_enabled", "exposed_entities_enabled", "current_datetime_template", "exposed_entities_template"]) {
      const input = root.querySelector(`[data-config="${key}"]`);
      if (!input) continue;
      if (input.type === "checkbox") input.checked = true;
      else input.value = key === "prompt" ? panel._result.defaults.prompt : "";
      updateConfigurationControl(panel, input, "reset");
    }
    root.querySelector("#prompt-editor").focus();
  });
  root.querySelectorAll(".reset-context-template").forEach((button)=>button.addEventListener("click",()=>{const input=root.querySelector(`[data-config="${button.dataset.templateKey}"]`);if(input){input.value="";updateConfigurationControl(panel,input,"reset");input.focus();}}));
  root.querySelector("#preview-request")?.addEventListener("click", async () => {
    const dialog=root.querySelector("#prompt-preview-dialog");
    const status=root.querySelector("#prompt-preview-status");
    const sections=root.querySelector("#request-preview-sections");
    const notes=root.querySelector("#prompt-preview-notes");
    const copyButton=root.querySelector("#copy-prompt-preview");
    const token=(panel._eocRequestPreviewToken||0)+1;
    panel._eocRequestPreviewToken=token;
    const agentId=panel._agentId, view=panel._viewKey?.();
    const current=()=>panel._eocRequestPreviewToken===token
      && panel._agentId===agentId && panel._viewKey?.()===view
      && root.querySelector("#prompt-preview-dialog")===dialog;
    root.querySelector("#request-footprint").textContent="Calculating..."; root.querySelector("#function-group-savings").textContent=""; sections.innerHTML=""; notes.innerHTML=""; status.textContent="Assembling current Home Assistant request..."; status.className="validation"; copyButton.disabled=true; dialog.showModal();
    try {
      const result=await panel._call("configuration","request_preview",{config:readConfigurationPreview(panel)});
      if(!current())return;
      panel._effectiveRequestPreview=result;
      root.querySelector("#request-footprint").textContent=`Previewed Request Content: ${Number(result.total_character_count||0).toLocaleString()} characters`;
      const savings=result.function_group_savings||{};
      root.querySelector("#function-group-savings").textContent=`Saved by Function Groups: ${Number(savings.characters||0).toLocaleString()} characters (${Number(savings.percent||0)}%)`;
      sections.innerHTML=(result.sections||[]).map((section,index)=>`<details class="request-preview-section eoc-details-base" ${index===0?"open":""}><summary><span>${panel._e(section.label)}</span><span class="request-section-meta">${Number(section.character_count||0).toLocaleString()} characters <button type="button" class="secondary compact-button copy-request-section" data-section-index="${index}">Copy section</button></span></summary><textarea class="yaml-editor request-preview-output" readonly spellcheck="false">${panel._e(section.content||"")}</textarea></details>`).join("");
      root.querySelectorAll(".copy-request-section").forEach((button)=>button.addEventListener("click",async(event)=>{event.preventDefault();event.stopPropagation();const section=result.sections[Number(button.dataset.sectionIndex)];try{await copyTextToClipboard(section.content||"",undefined,undefined,captureAuthentication(panel));panel._toast(`${section.label} copied`);}catch(err){panel._toast(`Unable to copy section: ${err.message||String(err)}`,true);}}));
      notes.innerHTML=(result.notes||[]).map((note)=>`<li>${panel._e(note)}</li>`).join("");
      status.textContent="Resolved using current Home Assistant state and production request assembly";
      status.className="validation valid";
      copyButton.disabled=false;
    } catch(err) {
      if(!current())return;
      status.textContent=err.message||String(err);
      status.className="validation invalid";
      root.querySelector("#request-footprint").textContent="Preview unavailable";
    }
  });
  root.querySelector("#prompt-preview-close")?.addEventListener("click",()=>root.querySelector("#prompt-preview-dialog").close());
  root.querySelector("#copy-prompt-preview")?.addEventListener("click",async()=>{try{const text=(panel._effectiveRequestPreview?.sections||[]).map((section)=>`## ${section.label}\n${section.content}`).join("\n\n");await copyTextToClipboard(text,undefined,undefined,captureAuthentication(panel));panel._toast("Effective request copied");}catch(err){panel._toast(`Unable to copy request: ${err.message||String(err)}`,true);}});
  for (const selector of ["#reset-advanced", "#reset-model-parameters"]) {
    root.querySelector(selector)?.addEventListener("click", () => {
      recordReasoningChoice(panel);
      for (const key of ["temperature", "top_p", "reasoning_effort", "service_tier", "shorten_tool_call_id", "response_verbosity"]) {
        const fallback = panel._result.defaults[key];
        const value = key === "reasoning_effort" ? resetReasoningEffort(panel, fallback) : fallback;
        if (value === undefined) continue;
        panel._draft[key] = clone(value);
        const input = root.querySelector(`[data-config="${key}"]`);
        if (input?.dataset.type === "boolean") input.checked = value;
        else if (input) input.value = value;
      }
      dirty(panel);
    });
  }
  root.querySelector("#add-regex")?.addEventListener("click", () => { readConfig(panel); panel._draft.speech_regex_replacements.push({pattern:"",replacement:""}); panel._setConfigDirty(true); renderRegexRules(panel,panel._draft.speech_regex_replacements.length-1); });
  root.querySelector("#preview-speech")?.addEventListener("click", async () => { const token=(panel._eocSpeechPreviewToken||0)+1;panel._eocSpeechPreviewToken=token;const agentId=panel._agentId,view=panel._viewKey?.(),output=root.querySelector("#speech-output");output.value="";const current=()=>panel._eocSpeechPreviewToken===token&&panel._agentId===agentId&&panel._viewKey?.()===view&&root.querySelector("#speech-output")===output;try { const response=await panel._call("configuration","speech_preview",{config:readConfig(panel),sample_text:root.querySelector("#speech-sample").value});if(current()){output.value=response.speech_text;if(response.warning)panel._toast(response.warning,true);} } catch(err){if(current())panel._toast(`Unable to preview speech: ${err.message||String(err)}`,true);} });
  if (panel._configRestoreFocus) { const selector=panel._configRestoreFocus; panel._configRestoreFocus=null; requestAnimationFrame(()=>root.querySelector(selector)?.focus({preventScroll:true})); }
}

export function configurationDialogs(panel) {
  const view = panel._viewKey?.();
  return [
    (!view || view === "assistant/prompt-context") ? `<dialog id="prompt-preview-dialog" class="editor-dialog wide prompt-preview-dialog" aria-labelledby="prompt-preview-title"><div class="dialog-header"><div><h2 id="prompt-preview-title">Preview effective request</h2><p class="dialog-meta">Locally assembled fresh-request content</p></div></div><div class="dialog-body prompt-preview-body"><div class="notice"><strong>Current request preview</strong><p>Shows locally assembled content that would accompany a brand-new message now. Current templates and Home Assistant context are resolved. User input and conversation history are excluded.</p><p>This may contain private entity state, memory data, Knowledge context, user instructions, and Function Tool schemas. Provider-internal framing and hidden server-side content cannot be inspected.</p></div><div class="request-preview-metrics"><strong id="request-footprint">Calculating...</strong><span id="function-group-savings"></span></div><div id="request-preview-sections" class="request-preview-sections"></div><ul id="prompt-preview-notes" class="prompt-preview-notes"></ul><div id="prompt-preview-status" class="validation" role="status" aria-live="polite"></div></div><div class="dialog-actions"><button type="button" class="secondary" id="prompt-preview-close">Close</button><button type="button" id="copy-prompt-preview" disabled>Copy all</button></div></dialog>` : "",
    (!view || view === "capabilities/functions") ? `<dialog id="tool-dialog" class="editor-dialog tool-dialog" aria-labelledby="tool-dialog-title"><div class="dialog-header"><div><span class="setting-label-row"><h2 id="tool-dialog-title">Function Tool</h2>${helpButton(panel,"function_tools")}</span><p id="tool-dialog-meta" class="dialog-meta">YAML</p></div></div><div class="dialog-body tool-dialog-body"><div id="built-in-picker" class="built-in-picker"><label for="built-in-function">Insert Built-in Function</label><select id="built-in-function"><option value="">Insert Built-in Function…</option></select><small>Selecting a preset inserts editable Function Tool YAML. Use Execute services for one or more Home Assistant service calls.</small></div><label class="tool-editor-label"><span class="sr-only">Function Tool YAML</span><textarea data-native-yaml-fallback id="tool-yaml" class="yaml-editor tool-yaml-editor" spellcheck="false" wrap="off" aria-describedby="tool-error"></textarea><ha-yaml-editor id="tool-yaml-native" role="group" class="tool-yaml-native-editor" hidden in-dialog aria-label="Function Tool YAML" aria-describedby="tool-error"></ha-yaml-editor></label><div id="tool-error" class="validation" role="status" aria-live="polite"></div></div><div class="dialog-actions"><button type="button" class="secondary" id="tool-cancel">Cancel</button><button type="button" class="secondary" id="tool-validate">Validate</button><button type="button" id="tool-save">Save</button></div></dialog>` : "",
    (!view || view === "capabilities/functions") ? `<dialog id="group-dialog" class="editor-dialog group-dialog" aria-labelledby="group-dialog-title"><div class="dialog-header"><div><h2 id="group-dialog-title">Function group</h2><p>Choose Always available to send full schemas immediately, or Load when needed to send a compact catalogue first.</p></div></div><div class="dialog-body group-dialog-body"><div class="form-grid"><label>Group name<input id="group-name" maxlength="100" autocomplete="off" placeholder="Reminders"></label><label>Group ID<input id="group-id" maxlength="64" autocomplete="off" spellcheck="false" placeholder="reminders"><small>Stable lowercase ID used by the model. Advanced users may edit it.</small></label></div><label>Description<textarea id="group-description" class="short-textarea" maxlength="500" placeholder="Create and manage scheduled, recurring, and triggered reminders."></textarea><small>Keep this concise. On-demand groups send it in the compact catalogue; Always available groups send their full tool schemas.</small></label><label>Availability<select id="group-loading-mode"><option value="on_demand">Load when needed</option><option value="always">Always available</option></select><small>On-demand groups add one model round-trip the first time they are needed in an active conversation.</small></label><fieldset class="group-functions-fieldset"><legend>Functions</legend><input id="group-function-search" type="search" placeholder="Search functions..." aria-label="Search functions to assign"><small>Selecting a function moves it from any other group. Guest availability is managed centrally on the Guest page.</small><div id="group-functions" class="group-function-choices"></div><div id="group-functions-empty" class="empty" hidden>No functions match this search. <button type="button" class="secondary compact-button" id="group-function-clear">Clear search</button></div></fieldset><div id="group-error" class="validation invalid" role="alert"></div></div><div class="dialog-actions"><button type="button" class="secondary" id="group-cancel">Cancel</button><button type="button" id="group-save">Save</button></div></dialog>` : "",
    helpPopover(),
  ].join("");
}
