import {apiPathSelectable, capabilityModelForPanel, modelProviderForPanel, parameterControlState} from "./model-catalog.js";

export function reasoningEffortOptionsForResult(result = {}) {
  const values = result?.model_capabilities?.reasoning_effort_options;
  return (Array.isArray(values) ? values : []).map((value) => ({value, label: String(value).charAt(0).toUpperCase() + String(value).slice(1)}));
}


export function webSearchControlState(panel) {
  const config = panel?._draft || panel?._result?.config || {};
  const providerSupported = panel?._result?.hosted_web_search_provider_supported
    ?? panel?._configData?.hosted_web_search_provider_supported;
  if (providerSupported === false || (panel && modelProviderForPanel(panel) === "azure")) {
    return {
      disabled:!config.web_search,
      note:"Hosted Web Search requires a direct OpenAI connection.",
    };
  }
  const metadata = modelCapabilitiesForDraft(panel);
  if (!metadata?.evaluations) return {disabled:false, note:""};
  const effort = config.reasoning_effort ?? metadata.recommended_profile?.reasoning_effort ?? null;
  const functions = toolsRequired(config);
  const api = config.api_mode === "auto"
    ? metadata.auto_paths?.[`${effort}:${Number(functions)}:1`] : config.api_mode;
  const allowed = api && metadata.evaluations?.[api]?.[String(effort)]?.web_search;
  return allowed ? {disabled:false, note:""} : {
    disabled:!config.web_search,
    note:`Web Search is unavailable for this API and reasoning effort${config.web_search ? "; the saved setting is retained. Choose a compatible effort or disable Web Search before sending." : "."}`,
  };
}

function toolsRequired(config) {
  return Number(config.max_function_calls_per_conversation ?? 10) !== 0
    || config.continue_conversation === "conditional";
}

export function modelCapabilitiesForDraft(panel) {
  const config = panel?._draft || panel?._result?.config || {};
  const model = capabilityModelForPanel(panel, config);
  const catalog = panel?._modelCatalogData;
  const provider = modelProviderForPanel(panel);
  const validated = panel?._eocDraftModelCapabilities;
  const savedResult = panel?._result?.config ? panel._result : panel?._configData || panel?._result;
  const saved = savedResult?.config;
  const fallback = (saved && capabilityModelForPanel(panel, saved) !== model)
    || (savedResult?.api_provider && savedResult.api_provider !== provider)
    ? {} : savedResult?.model_capabilities || {};
  const draftCapabilities = validated && validated.draft === panel._draft
    && validated.model === model && validated.provider === provider ? validated.capabilities : null;
  if (catalog?.requested_model !== model || (catalog.requested_provider && catalog.requested_provider !== provider)) return draftCapabilities || fallback;
  if (catalog.model_capabilities) return catalog.model_capabilities;
  // Older catalogue envelopes expose metadata separately from the legacy
  // support flags. Reuse those flags only when they belong to this same model.
  return Object.keys(fallback).length ? {...fallback, ...catalog.model_metadata} : catalog.model_metadata || {};
}

export function resetReasoningEffort(panel, fallback) {
  const config = panel._draft;
  const metadata = modelCapabilitiesForDraft(panel);
  const efforts = metadata.reasoning?.efforts || [];
  if (!efforts.length) return metadata.reasoning?.supported === false ? fallback : config.reasoning_effort;
  const compatible = efforts.filter(effort => apiPathSelectable(
    metadata, config.api_mode, toolsRequired(config), effort, Boolean(config.web_search),
  ));
  return [fallback, metadata.recommended_profile?.reasoning_effort, ...compatible]
    .find(effort => compatible.includes(effort)) ?? config.reasoning_effort;
}

// Presentation only: the catalogue and backend still own capability semantics.
// Both browser and standalone renderers consume the same decisions before HTML.
export function modelFieldPresentation(panel, key, value) {
  if (key === "azure_model") return {visible:modelProviderForPanel(panel) === "azure"};
  const config = panel?._draft || panel?._result?.config || {};
  const catalog = panel?._modelCatalogData;
  const data = catalog?.requested_model === capabilityModelForPanel(panel, config)
    && (!catalog.requested_provider || catalog.requested_provider === modelProviderForPanel(panel)) ? catalog : null;
  const metadata = modelCapabilitiesForDraft(panel);
  if (key === "response_verbosity" || key === "service_tier") {
    const effort = config.reasoning_effort ?? metadata.recommended_profile?.reasoning_effort ?? "null";
    const route = config.api_mode === "auto"
      ? metadata.auto_paths?.[`${effort}:${Number(toolsRequired(config))}:${Number(Boolean(config.web_search))}`]
      : config.api_mode;
    if (key === "service_tier") {
      const native = panel?._result?.direct_openai ?? panel?._configData?.direct_openai;
      const available = native && metadata.openai_service_tiers
        ? metadata.openai_service_tiers[route] || []
        : metadata.service_tier_options || metadata.service_tiers || [];
      const tiers = [...new Set(["default", ...available])];
      const selected = String(value || "default");
      const unsupported = !tiers.includes(selected);
      return {
        options:[...tiers, ...(unsupported ? [selected] : [])].map(value => ({value, label:String(value)})),
        disabledOption: choice => unsupported && choice === selected,
        note:unsupported ? `The saved processing tier ${selected} is unsupported by this model and API. Choose a supported tier before saving.` : "",
      };
    }
    const direct = panel?._result?.hosted_web_search_provider_supported
      ?? panel?._configData?.hosted_web_search_provider_supported;
    const supported = direct === true
      && metadata.supports_response_verbosity === true && route === "responses";
    return supported ? {} : {
      disabled: true,
      note: "Available on supported models using direct OpenAI Responses. Your saved preference is kept.",
    };
  }
  if (key === "chat_model" && data) {
    const note = metadata.status === "deprecated"
      ? `Deprecated model. It remains selected for this existing configuration and will not be changed automatically.${metadata.lifecycle_note ? ` ${metadata.lifecycle_note}` : ""}`
      : metadata.status === "unknown" && config.chat_model !== undefined && config.chat_model !== null && config.chat_model !== ""
        ? "Custom or unknown model. Extended OpenAI will use conservative capabilities until explicit metadata is available."
        : "";
    return {models:data.catalog_models || [], note, noteClass:"model-lifecycle-note"};
  }
  if (key === "max_tokens") {
    const max = Number(metadata.limits?.max_output_tokens);
    const effort = config.reasoning_effort ?? metadata.recommended_profile?.reasoning_effort ?? "null";
    const route = config.api_mode === "auto"
      ? metadata.auto_paths?.[`${effort}:${Number(toolsRequired(config))}:${Number(Boolean(config.web_search))}`]
      : config.api_mode;
    const min = route === "responses" ? 16 : 1;
    return Number.isSafeInteger(max) && max > 0
      ? {min, max, note:`Selected model maximum output: ${max.toLocaleString()} tokens.`} : {min};
  }
  if (key === "reasoning_effort") {
    const reasoning = metadata.reasoning || {};
    const savedResult = panel?._result?.config ? panel._result : panel?._configData;
    const authored = Object.hasOwn(config, "reasoning_effort") ? config.reasoning_effort
      : savedResult?.config && capabilityModelForPanel(panel, savedResult.config) === capabilityModelForPanel(panel, config)
        ? savedResult.inactive_reasoning_effort : null;
    const selected = String(authored ?? metadata.recommended_profile?.reasoning_effort ?? "");
    const clearingSavedEffort = Object.hasOwn(config, "reasoning_effort") && config.reasoning_effort === null && !reasoning.supported;
    const functions = toolsRequired(config);
    const key = `${selected || "null"}:${Number(functions)}:${Number(Boolean(config.web_search))}`;
    const api = config.api_mode === "auto" ? metadata.auto_paths?.[key] : config.api_mode;
    const efforts = reasoning.by_api?.[api]?.efforts || reasoning.efforts || [];
    const options = efforts.map((effort) => ({value:effort, label:String(effort).replace(/_/g, " ").replace(/\b\w/g, (char) => char.toUpperCase())}));
    const unsupported = Boolean(authored && !efforts.includes(selected));
    if (clearingSavedEffort || (unsupported && !reasoning.supported)) options.push({value:"", label:"Model default"});
    if (unsupported) {
      options.push({value:selected, label:`${selected} (inactive)`});
    }
    return {visible:Boolean(reasoning.supported || unsupported || clearingSavedEffort), value:selected, options, efforts,
      repairable:clearingSavedEffort || (unsupported && !reasoning.supported),
      note:unsupported ? "Choose a supported value to replace the saved reasoning effort." : ""};
  }
  if (key === "temperature" || key === "top_p") {
    const state = parameterControlState(metadata[key], config.reasoning_effort, config[key]);
    return {visible:state.visible, disabled:!state.enabled, note:state.enabled ? "" : state.reason};
  }
  if (key === "api_mode") {
    const needsTools = toolsRequired(config);
    const effort = config.reasoning_effort ?? metadata.recommended_profile?.reasoning_effort ?? null;
    const disabledOption = (api) => !apiPathSelectable(metadata, api, needsTools, effort, Boolean(config.web_search));
    // A select with no matching configured value selects its first option.
    const options = panel?._result?.options?.api_mode || [];
    const selected = options.some((item) => item.value === value) ? value : options[0]?.value;
    const note = selected !== undefined && disabledOption(selected)
      ? needsTools
        ? "This API path cannot be used with the currently enabled tools for this model. Choose Auto or a supported path before saving."
        : "This API path is not supported by the selected model."
      : "";
    return {disabledOption, note};
  }
  return {};
}

export function modelFieldNotes(panel, presentation) {
  const {note, noteClass = "capability-note", models} = presentation;
  const list = models ? `<datalist id="extended-openai-model-catalog">${models.map((item) => `<option value="${panel._e(item.id)}" label="${panel._e(`${item.display_name || item.id}${item.status === "deprecated" ? " — Deprecated" : ""}`)}"></option>`).join("")}</datalist>` : "";
  return `${list}${note ? `<small class="${noteClass}">${panel._e(note)}</small>` : ""}`;
}

function updateCapabilityNote(control, field, text) {
  let note = field.querySelector(".capability-note");
  if (!note && !text) return;
  const ids = new Set((control.getAttribute("aria-describedby") || "").split(/\s+/).filter(Boolean));
  if (text) {
    if (!note) {
      note = control.ownerDocument.createElement("small");
      note.className = "capability-note";
      (field.querySelector(".eoc-field-detail") || field).append(note);
    }
    note.id ||= `${control.id}-capability`;
    ids.add(note.id);
    note.textContent = text;
  } else {
    ids.delete(note.id);
    note.remove();
  }
  if (ids.size) control.setAttribute("aria-describedby", [...ids].join(" "));
  else control.removeAttribute("aria-describedby");
}

// Keep mounted inputs and their values intact while the full render waits
// for blur. As in field/select, malformed values must remain repairable.
export function refreshMountedParameters(panel) {
  const metadata = modelCapabilitiesForDraft(panel);
  const tokens = panel.shadowRoot.querySelector('[data-config="max_tokens"]');
  if (tokens) {
    const {min, max} = modelFieldPresentation(panel, "max_tokens");
    tokens.dataset.min = String(min);
    if (max == null) delete tokens.dataset.max;
    else tokens.dataset.max = String(max);
  }
  for (const key of ["temperature", "top_p", "reasoning_effort"]) {
    const control = panel.shadowRoot.querySelector(`[data-config="${key}"]`);
    const supported = metadata[`supports_${key}`];
    if (!control || typeof supported !== "boolean") continue;
    const field = control.closest("[data-setting]");
    const state = modelFieldPresentation(panel, key, panel._draft?.[key]);
    const unavailable = !supported || state.visible === false || Boolean(state.disabled);
    const repairable = key === "reasoning_effort" ? state.repairable
      : ["string", "boolean"].includes(typeof panel._draft?.[key]);
    const disabled = unavailable && !repairable;
    // A cold lookup can enable a selector still showing fallback choices.
    // Leave authored selections and invalid saved-value placeholders alone.
    if (key === "reasoning_effort" && control.disabled && supported && state.options.length
        && !control.querySelector("[data-invalid-saved-value]")) {
      refreshReasoningEffortPresentation(panel);
    }
    field.classList.toggle("is-disabled", unavailable);
    field.classList.toggle("eoc-unavailable-model-setting", unavailable);
    updateCapabilityNote(control, field, state.note);
    if (disabled && panel.shadowRoot.activeElement === control) {
      field.tabIndex = -1;
      field.focus({preventScroll:true});
    }
    control.disabled = disabled;
  }
}

// Catalogue work can finish after focus moves to another editable field. Keep
// the mounted API selector current without replacing controls or moving focus.
export function refreshApiModePresentation(panel) {
  const tier = panel.shadowRoot?.querySelector?.('[data-config="service_tier"]');
  if (tier) {
    const value = panel._draft?.service_tier ?? tier.value;
    const state = modelFieldPresentation(panel, "service_tier", value);
    tier.replaceChildren(...state.options.map(choice => {
      const option = tier.ownerDocument.createElement("option");
      option.value = choice.value;
      option.textContent = choice.label;
      option.disabled = state.disabledOption(choice.value);
      return option;
    }));
    tier.value = value;
    updateCapabilityNote(tier, tier.closest("[data-setting]"), state.note);
  }
  const verbosity = panel.shadowRoot?.querySelector?.('[data-config="response_verbosity"]');
  if (verbosity) {
    const state = modelFieldPresentation(panel, "response_verbosity", verbosity.value);
    verbosity.disabled = Boolean(state.disabled);
    updateCapabilityNote(verbosity, verbosity.closest("[data-setting]"), state.note);
  }
  const control = panel.shadowRoot?.querySelector?.('[data-config="api_mode"]');
  if (!control) return;
  const presentation = modelFieldPresentation(panel, "api_mode", control.value);
  for (const option of control.options) option.disabled = presentation.disabledOption(option.value);
  const field = control.closest('[data-field="api_mode"]');
  if (field) updateCapabilityNote(control, field, presentation.note);
}

// A model recommendation changes the draft without a native input event. Keep
// an already-mounted selector in sync before actions read the complete form.
export function refreshReasoningEffortPresentation(panel) {
  const control = panel.shadowRoot?.querySelector?.('[data-config="reasoning_effort"]');
  if (!control) return;
  const presentation = modelFieldPresentation(panel, "reasoning_effort", panel._draft?.reasoning_effort);
  const options = presentation.options.map(({value, label}) => {
    const option = control.ownerDocument.createElement("option");
    option.value = value;
    option.textContent = label;
    return option;
  });
  control.replaceChildren(...options);
  control.value = presentation.value;
}
