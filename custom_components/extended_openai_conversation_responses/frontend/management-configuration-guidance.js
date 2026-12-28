import {CONFIG_OWNER_BY_KEY} from "./management-config-owners.js";
import {enhancementChanged} from "./management-enhancement-state.js";
import {MODEL_PARAMETERS} from "./management-model-parameters.js";
import {modelCapabilitiesForDraft} from "./agent-config-model-presentation.js";
import {storeRuntimeGuidance} from "./management-data-state.js";

function activeConfig(panel) {
  if (panel?._draft && panel._draftAgentId === panel._agentId) return panel._draft;
  return panel?._result?.config || panel?._configData?.config || panel?._settingsSearchConfig?.config || {};
}

function activeCapabilities(panel) {
  return panel?._result?.model_capabilities
    || panel?._configData?.model_capabilities
    || panel?._settingsSearchConfig?.model_capabilities
    || {};
}

function activeRuntimeGuidance(panel) {
  if (panel?._configurationGuidanceAgentId === panel?._agentId) return panel._configurationGuidance || {};
  return panel?._result?.configuration_guidance || panel?._configData?.configuration_guidance || {};
}

export function dependencyGuidance(parentKey, config = {}, localHandling = {}) {
  if (parentKey === "conversation_continuity" && config.conversation_continuity === "ha_default") {
    return {
      title: "Conversation timeout is inactive",
      text: "Home Assistant is managing conversation sessions. Choose Remember by voice device or Remember by user across devices to set an Extended OpenAI inactivity timeout.",
    };
  }
  if (parentKey === "web_search" && !config.web_search) {
    return {
      title: "Web search detail is inactive",
      text: "The saved detail level has no effect while Web search is off.",
    };
  }
  if (parentKey === "archive_enabled" && !config.archive_enabled) {
    return {
      title: "Conversation-history options are inactive",
      text: "These settings are retained but have no effect while Save conversation history is off.",
    };
  }
  if (parentKey === "speech_processing_enabled" && !config.speech_processing_enabled) {
    return {
      title: "Speech cleanup options are inactive",
      text: "These settings are retained but have no effect while Speech post-processing is off.",
    };
  }
  if (parentKey === "local_intents_enabled") {
    if (localHandling.supported === false) return null;
    if (!config.local_intents_enabled) {
      return {
        title: "Local-routing options are inactive",
        text: "These choices are retained but have no effect while Extended OpenAI local handling is off.",
      };
    }
  }
  return null;
}

export function apiModeConsequence(config = {}, guidance = {}) {
  if (config.api_mode !== "auto" || !guidance.effective_api_mode) return null;
  const resolved = guidance.effective_api_mode === "responses" ? "Responses API" : "Chat Completions API";
  return {
    kind: "info",
    title: "Automatic format resolved",
    text: `Auto currently resolves to ${resolved} for this model.`,
  };
}

const readOnlyPause = {
  kind:"dormant", title:"Inactive while read-only",
  text:"Your choice is kept for when the assistant can act again.",
};

export function cameraGuidance(config, runtime) {
  if (!config.camera_inspection) return null;
  if (config.read_only) return readOnlyPause;
  const models = runtime.camera_models;
  const mode = config.api_mode === "auto"
    ? runtime.camera_route_model === config.chat_model && runtime.effective_api_mode : config.api_mode;
  const [reason, key] = models?.length === 0 ? ["Inactive on this provider connection"]
    : Number(config.max_function_calls_per_conversation) === 0 ? ["Tool calls are off", "max_function_calls_per_conversation"]
    : models && !models.includes(config.chat_model) ? ["Inactive for this model", "chat_model"]
    : mode === "chat_completions" ? ["Responses API is required", "api_mode"] : [];
  const [page, subsection] = key ? CONFIG_OWNER_BY_KEY[key].split("/") : [];
  return {
    kind: reason ? "warning" : "info",
    title: reason || (models && mode === "responses" ? "Eligible camera route" : "Check the route in Request Preview"),
    text: "Requires a supported model on direct OpenAI Responses. Guest Mode blocks camera use. Request Rules and camera access can change availability.",
    action: key ? {
      label: key === "chat_model" ? "Review model" : "Review request settings",
      page, subsection, target: "config-" + key,
    } : null,
  };
}

export function webSearchConflict(config = {}, guidance = {}) {
  if (config.read_only && config.web_search) return readOnlyPause;
  const status = guidance.web_search || {};
  if (!config.web_search || status.available !== false) return null;
  if (status.reason === "requires_responses") {
    const [page, subsection] = CONFIG_OWNER_BY_KEY.api_mode.split("/");
    return {
      kind: "warning",
      title: "Web Search cannot run with the current API format",
      text: status.message || "Web Search requires the Responses API.",
      action: {
        label: "Review API format",
        page,
        subsection,
        target: "config-api_mode",
      },
    };
  }
  if (status.reason === "direct_openai_only") {
    return {
      kind: "warning",
      title: "Web Search is unavailable for this provider endpoint",
      text: status.message || "Hosted Web Search is available only through the direct OpenAI Responses endpoint. Azure and custom base URLs cannot use it.",
    };
  }
  return {
    kind: "warning",
    title: "Web Search is currently unavailable",
    text: status.message || "The current provider configuration cannot attach the hosted Web Search tool.",
  };
}

export function webSearchDetailConsequence(config = {}, guidance = {}) {
  if (config.read_only || !config.web_search || guidance.web_search?.available === false) return null;
  if (!["medium", "high"].includes(config.web_search_context)) return null;
  return {
    kind: "info",
    title: "More search detail adds context",
    text: "This level can return more supporting material than Low detail and can increase the amount of context supplied with a request.",
  };
}

export function skillLoaderConflict(config = {}, guidance = {}) {
  if (config.read_only && config.skills?.length) return readOnlyPause;
  const status = guidance.skills;
  if (!config.skills?.length || status?.available !== false) return null;
  return {
    kind: "warning",
    title: "Selected Skills are inactive",
    text: `${status.message || "The Skill loader is unavailable."} ${status.repair || "Review the load_skill Function Tool or clear the Skill selection."}`,
    action: {label:"Review Function Tools", page:"capabilities", subsection:"functions"},
  };
}

export function modelParameterGuidance(key, capabilities = {}) {
  const spec = MODEL_PARAMETERS.find((item) => item.key === key);
  if (!spec || capabilities[spec.capability] !== false) return null;
  return {
    kind: "unavailable",
    title: "Not used for the selected model",
    text: "Saved but inactive. Choose a compatible model to use this parameter.",
  };
}


function noteElement(guidance, key = "") {
  const note = document.createElement("div");
  note.dir = "auto";
  note.className = `eoc-guidance-note eoc-guidance-${guidance.kind || "dormant"}`;
  note.dataset.eocGuidanceGenerated = key || "true";
  const title = document.createElement("strong");
  title.textContent = guidance.title;
  const text = document.createElement("span");
  text.textContent = guidance.text;
  note.append(title, text);
  if (guidance.action) {
    const actions = document.createElement("div");
    actions.className = "eoc-guidance-actions";
    const button = document.createElement("button");
    button.type = "button";
    button.className = "secondary eoc-guidance-route";
    button.textContent = guidance.action.label;
    button.dataset.page = guidance.action.page;
    button.dataset.subsection = guidance.action.subsection;
    button.dataset.target = guidance.action.target || "";
    actions.append(button);
    note.append(actions);
  }
  return note;
}

const guidanceKeys = new WeakMap();
function placeGuidance(panel, target, position, guidance, key) {
  if (!target || !guidance) return;
  guidanceKeys.get(panel).add(key);
  const existing = panel.shadowRoot.querySelector(`[data-eoc-guidance-generated="${key}"]`);
  const signature = JSON.stringify(guidance);
  if (existing?._eocGuidance === signature) return;
  const note = noteElement(guidance, key);
  note._eocGuidance = signature;
  if (existing) existing.replaceWith(note);
  else target.insertAdjacentElement(position, note);
}

function decorateDependencies(panel) {
  const root = panel.shadowRoot;
  const config = activeConfig(panel);
  const localHandling = panel._result?.local_handling || panel._configData?.local_handling || {};
  root.querySelectorAll(".dependent[data-dependent]").forEach((container) => {
    const key = container.dataset.dependent;
    if (key === "local_intents_enabled" && localHandling.supported === false) {
      const parent = root.querySelector('[data-field="local_intents_enabled"] input');
      if (parent) parent.disabled = !config.local_intents_enabled;
      container.classList.add("is-disabled");
      container.querySelectorAll("input,select,textarea,button:not(.help-button)").forEach((control) => {
        control.disabled = true;
      });
      return;
    }
    const guidance = dependencyGuidance(key, config, localHandling);
    placeGuidance(panel, container, "afterbegin", guidance, `dependency-${key}`);
  });
}

function decorateMemory(panel) {
  const root = panel.shadowRoot;
  const config = activeConfig(panel);
  const retrieval = root.querySelector('[data-field="memory_retrieval_mode"]');
  const embedding = root.querySelector('[data-field="memory_embedding_model"]');
  if (!retrieval && !embedding) return;

  const description = embedding?.querySelector(":scope > small");
  if (description) {
    description.textContent = config.memory_retrieval_mode === "hybrid"
      ? "Your provider must support this model. If meaning matching fails or is unavailable, keyword matching is used."
      : "Saved but inactive with Keyword matching; used only for Keyword + meaning.";
  }
}

function decorateProviderGuidance(panel) {
  const root = panel.shadowRoot;
  const config = activeConfig(panel);
  const runtime = activeRuntimeGuidance(panel);

  for (const [field, key, guidance] of [
    ["read_only", "read-only", config.read_only && {
      kind:"info",
      title:config.exposed_entities_enabled ? "Exposed entity context is on" : "Exposed entity context is off",
      text:config.exposed_entities_enabled
        ? "Your provider can receive exposed device states. Preview the request to check what is included."
        : "For device questions, review which names and states you want to send to your provider.",
      action:{label:"Review device context", page:"assistant", subsection:"prompt-context", target:"config-exposed_entities_enabled"},
    }],
    ["camera_inspection", "camera", cameraGuidance(config, runtime)],
    ["voice_scope_policy", "voice-repeat", (config.repeat_last_response ?? true) && {
      kind:"info",
      title:"Sharing a satellite?",
      text:"With Repeat last response on, anyone at the same satellite can ask to hear an eligible reply for two minutes. A device assignment cannot identify the speaker.",
      action:{label:"Review repeat setting", page:"capabilities", subsection:"home-assistant", target:"config-repeat_last_response"},
    }],
  ]) {
    const setting = root.querySelector(`[data-field="${field}"]`);
    if (!setting) continue;
    placeGuidance(panel, setting, "afterend", guidance, key);
    const control = setting.querySelector(`[data-config="${field}"]`);
    if (!control) continue;
    const descriptions = new Set((control.getAttribute("aria-describedby") || "").split(/\s+/).filter(Boolean));
    const id = key + "-guidance";
    descriptions.delete(id);
    if (guidance) {
      const note = root.querySelector(`[data-eoc-guidance-generated="${key}"]`);
      note.id = id;
      note.setAttribute("role", "status");
      descriptions.add(note.id);
    }
    if (descriptions.size) control.setAttribute("aria-describedby", [...descriptions].join(" "));
    else control.removeAttribute("aria-describedby");
  }

  const apiMode = root.querySelector('[data-field="api_mode"]');
  const auto = apiModeConsequence(config, runtime);
  placeGuidance(panel, apiMode, "beforeend", auto, "api-mode-auto");

  const webSearch = root.querySelector('[data-field="web_search"]');
  const conflict = webSearchConflict(config, runtime);
  placeGuidance(panel, webSearch, "afterend", conflict, "web-search-conflict");

  const webDetail = root.querySelector('[data-field="web_search_context"]');
  const consequence = webSearchDetailConsequence(config, runtime);
  placeGuidance(panel, webDetail, "beforeend", consequence, "web-search-detail");
  placeGuidance(panel, root.querySelector('[data-field="skills"]'), "beforeend",
    skillLoaderConflict(config, runtime), "skills-loader-conflict");
}

function decorateModelParameters(panel, capabilities) {
  const root = panel.shadowRoot;
  for (const spec of MODEL_PARAMETERS) {
    const field = root.querySelector(`#config-model [data-field="${spec.key}"]`);
    if (field?.querySelector(".capability-note")) continue;
    placeGuidance(
      panel,
      field,
      "beforeend",
      modelParameterGuidance(spec.key, capabilities),
      `model-${spec.key}`,
    );
  }
}

function decorateSearchAvailability(panel) {
  const root = panel.shadowRoot;
  const capabilities = activeCapabilities(panel);
  for (const spec of MODEL_PARAMETERS) {
    if (capabilities[spec.capability] !== false) continue;
    const current = root.querySelector(`.settings-result[data-target="config-${spec.key}"] .settings-current`);
    if (!current) continue;
    const prefix = current.textContent.includes(":") ? current.textContent.split(":", 1)[0] : "Current";
    current.textContent = `${prefix}: Not used for current model`;
  }
}

function bindGuidanceRoutes(panel) {
  const root = panel.shadowRoot;
  if (root.__eocGuidanceRoutesBound) return;
  root.__eocGuidanceRoutesBound = true;
  root.addEventListener("click", async (event) => {
    const button = event.target?.closest?.(".eoc-guidance-route");
    if (!button) return;
    await panel._navigate(button.dataset.page, button.dataset.subsection, {focus:button.dataset.target});
  });
}

export {storeRuntimeGuidance};

const groupKeys = new WeakMap();
function enhanceGroup(panel, name, dependencies, enhance) {
  if (!enhancementChanged(panel, `guidance-${name}`, [panel._agentId, JSON.stringify(dependencies)])) return;
  let groups = groupKeys.get(panel);
  if (!groups) groupKeys.set(panel, groups = new Map());
  const desired = new Set();
  guidanceKeys.set(panel, desired);
  enhance(panel);
  for (const key of groups.get(name) || []) {
    if (!desired.has(key)) panel.shadowRoot.querySelector(`[data-eoc-guidance-generated="${key}"]`)?.remove();
  }
  groups.set(name, desired);
}

export function refreshModelGuidance(panel) {
  const config = activeConfig(panel);
  const capabilities = modelCapabilitiesForDraft(panel);
  enhanceGroup(panel, "model", [MODEL_PARAMETERS.map((spec) => config[spec.key]), capabilities, panel._result?.options || panel._configData?.options],
    () => decorateModelParameters(panel, capabilities));
}

export function enhanceConfigurationGuidance(panel) {
  if (!panel.shadowRoot) return;
  const config = activeConfig(panel);
  const capabilities = activeCapabilities(panel);
  refreshModelGuidance(panel);
  enhanceGroup(panel, "dependencies", [config.conversation_continuity, config.web_search, config.archive_enabled, config.speech_processing_enabled, config.local_intents_enabled, panel._result?.local_handling || panel._configData?.local_handling], decorateDependencies);
  enhanceGroup(panel, "memory", [config.memory_retrieval_mode], decorateMemory);
  enhanceGroup(panel, "provider", [config.repeat_last_response, config.read_only, config.exposed_entities_enabled, config.camera_inspection, config.chat_model, config.max_function_calls_per_conversation, config.api_mode, config.web_search, config.web_search_context, config.skills, activeRuntimeGuidance(panel)], decorateProviderGuidance);
  enhanceGroup(panel, "search", [capabilities, panel._eocSearchResultsRevision], decorateSearchAvailability);
  bindGuidanceRoutes(panel);
}

function queueEnhance(panel) {
  if (panel._eocGuidanceEnhanceQueued) return;
  panel._eocGuidanceEnhanceQueued = true;
  queueMicrotask(() => {
    panel._eocGuidanceEnhanceQueued = false;
    enhanceConfigurationGuidance(panel);
  });
}

function refreshRuntimeGuidance(panel) {
  const agentId = panel._agentId;
  if (!agentId) return;
  const config = JSON.parse(JSON.stringify(activeConfig(panel)));
  void panel._call("configuration", "validate", {config})
    .catch(() => null)
    .finally(() => {
      if (panel._agentId === agentId) queueEnhance(panel);
    });
}

export function configurationGuidanceChanged(panel, key, committed = false) {
  if (["read_only", "exposed_entities_enabled", "camera_inspection", "chat_model", "max_function_calls_per_conversation", "conversation_continuity", "web_search", "archive_enabled", "speech_processing_enabled", "local_intents_enabled", "memory_retrieval_mode", "api_mode", "web_search_context", "skills", ...MODEL_PARAMETERS.map((spec) => spec.key)].includes(key)) queueEnhance(panel);
  if (key === "api_mode" && committed) refreshRuntimeGuidance(panel);
}

export {MODEL_PARAMETERS};
