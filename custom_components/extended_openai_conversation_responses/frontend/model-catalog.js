import {captureActionFocus} from "./management-focus.js";
import {callMutation, mutationResponseError, processMutationResponse, requireMutationAcknowledgement} from "./mutation-response.js";
import {captureAuthentication} from "./authentication-presentation.js";

const catalogueOperations = new WeakMap();

export function modelDataOperationState(panel) {
  const owner = panel.hass?.connection || panel._hass?.connection || panel;
  let state = catalogueOperations.get(owner);
  if (!state) catalogueOperations.set(owner, state = {pending: null, recovery: null});
  if (panel.isConnected !== false) state.currentPanel = new WeakRef(panel);
  return state;
}

export function completeModelCatalogueStatus(result) {
  return Number.isInteger(result?.catalog_version) && result.catalog_version > 0
    && typeof result.update_available === "boolean";
}

// All model matching and capability choices come from the Python catalogue.
export function observeCatalogGeneration(panel, result = {}, forceInvalidate = false) {
  const generation = Number.isInteger(result.catalog_generation) ? result.catalog_generation : null;
  const version = Number.isInteger(result.catalog_version) ? result.catalog_version : null;
  const previousGeneration = panel._eocCatalogGeneration ?? panel._configData?.catalog_generation;
  const previousVersion = panel._eocCatalogVersion ?? panel._configData?.catalog_version ?? panel._modelCatalogData?.catalog_version;
  const changed = (generation !== null && generation !== previousGeneration)
    || (version !== null && previousVersion != null && version !== previousVersion);
  const staleBaseline = !panel._configDataStale && (
    (generation !== null && panel._configData?.catalog_generation != null && panel._configData.catalog_generation !== generation)
    || (version !== null && panel._configData?.catalog_version != null && panel._configData.catalog_version !== version)
  );
  if (generation !== null) panel._eocCatalogGeneration = generation;
  if (version !== null) panel._eocCatalogVersion = version;
  if (!changed && !staleBaseline && !forceInvalidate) return;
  if (forceInvalidate || staleBaseline || previousGeneration != null && changed || previousVersion != null && changed) {
    panel._eocModelCatalogueEpoch = (panel._eocModelCatalogueEpoch || 0) + 1;
    for (const key of panel._eocPendingRouteReads?.keys() || []) {
      if (key.endsWith("|overview") || key.endsWith("|usage-maintenance/retention")) panel._eocPendingRouteReads.delete(key);
    }
    refreshMountedOverview(panel);
  }
  panel._modelCatalogData = null;
  panel._eocDraftModelCapabilities = null;
  panel._cleanConfigSnapshots?.clear();
  panel._settingsSearchConfigRequest = null;
  if (panel._configData) panel._configDataStale = true;
  panel._eocCatalogValidation = null;
  for (const key of panel._sectionCache?.keys() || []) {
    if (key.endsWith("|overview")) {
      panel._sectionCache.delete(key);
      panel._eocSectionCacheTimes?.delete(key);
    }
  }
  panel._settingsSearchConfig = null;
  panel._settingsSearchConfigAgentId = null;
  panel._settingsSearchConfigError = null;
  panel._settingsSearchConfigErrorAgentId = null;
  panel._invalidateCleanConfiguration?.(panel._draftAgentId || panel._agentId);
}

export function modelProviderForPanel(panel, configuration = null) {
  const draft = panel._draftAgentId && panel._draftAgentId !== panel._agentId ? null : panel._draft;
  return draft?.api_provider || configuration?.api_provider || panel._result?.api_provider || panel._configData?.api_provider
    || panel._selectedAgent?.()?.provider?.toLowerCase()
    || (draft?.azure_model || panel._configData?.config?.azure_model ? "azure" : "openai");
}

export function capabilityModelForPanel(panel, config) {
  const binding = modelProviderForPanel(panel) === "azure" ? config?.azure_model : null;
  return String(binding || config?.chat_model || "");
}

function refreshMountedOverview(panel) {
  if (panel._viewKey?.() !== "overview" || panel.isConnected === false || panel._eocPresentationBlocked
      || panel._result?.catalogueEpoch == null || panel._result.refreshing) return;
  const visit = panel._loadToken;
  const authenticated = captureAuthentication(panel);
  // Let the mutation's acknowledgement settle before retiring the visit.
  setTimeout(() => {
    if (authenticated() && panel.isConnected !== false && panel._viewKey?.() === "overview" && panel._loadToken === visit
        && panel._result?.catalogueEpoch != null && panel._result.catalogueEpoch !== panel._eocModelCatalogueEpoch) {
      void panel._loadSectionData(true, {refreshOverview:true}).catch(error => console.error("Unable to refresh Overview for Model Data", error));
    }
  }, 0);
}

function notifyModelDataSurface(state, source, invalidate) {
  const panel = state.currentPanel?.deref();
  if (!panel || panel.isConnected === false) return;
  try {
    if (invalidate && panel !== source) observeCatalogGeneration(panel, {}, true);
    if (!panel._eocPresentationBlocked && panel._data?.is_admin === true
        && ["overview", "assistant/model-responses"].includes(panel._viewKey?.())) panel._render?.();
  } catch (error) { console.error("Unable to refresh Model Data controls", error); }
}

export async function lookupModelData(panel, model = "", action = "lookup", isCurrent = () => true,
  {provider = modelProviderForPanel(panel)} = {}) {
  const request = {type:"extended_openai_conversation_responses/model_catalog", action, model};
  if (provider === "azure") request.provider = "azure";
  const send = async () => {
    try { return await panel._hass.callWS(request); }
    catch (error) {
      // Older backends reject an unknown field before dispatch.
      if (!request.provider || error?.code !== "invalid_format" || !String(error.message).includes("provider") || !isCurrent()) throw error;
      const {provider: _provider, ...legacy} = request;
      return panel._hass.callWS(legacy);
    }
  };
  const mutation = ["apply", "reset"].includes(action);
  const state = modelDataOperationState(panel);
  const recovery = state.recovery;
  const epoch = panel._eocModelCatalogueEpoch || 0;
  let result;
  if (mutation) {
    if (state.pending || recovery || !isCurrent() || panel._data?.is_admin === false) {
      throw new Error(state.pending ? "A Model Data operation is already in progress." : "Refresh the current Model Data status before applying changes.");
    }
    const operation = {action};
    let acknowledged = false;
    state.pending = operation;
    try {
      result = await callMutation(send);
      if (result?.last_error) {
        const responseError = {code:result.storage_error_code || "eoai_mutation_rejected", message:result.last_error};
        await callMutation(() => Promise.reject(responseError));
      }
      requireMutationAcknowledgement(completeModelCatalogueStatus(result), "updating model data");
      acknowledged = true;
    } catch (error) {
      if (["uncertain", "committed"].includes(error?.mutationOutcome)) {
        state.recovery = {outcome:error.mutationOutcome};
        observeCatalogGeneration(panel, {}, true);
      }
      throw error;
    } finally {
      if (state.pending === operation) state.pending = null;
      if (!acknowledged) notifyModelDataSurface(state, panel, Boolean(state.recovery));
    }
  } else result = await send();

  const sameEpoch = epoch === (panel._eocModelCatalogueEpoch || 0);
  const current = isCurrent() && sameEpoch && panel.isConnected !== false;
  // Acknowledged mutations always invalidate global data. A retired result
  // cannot replace newer catalogue identity or assistant-specific capabilities.
  const publish = () => {
    if (mutation) {
      observeCatalogGeneration(panel, sameEpoch ? result : {}, true);
    } else if (current && result && !result.last_error) observeCatalogGeneration(panel, result);
    if (current && result) {
      panel._modelCatalogData = {...result, requested_model: String(model || ""), requested_provider: provider};
      if (action === "lookup" && recovery && state.recovery === recovery && !state.pending
          && completeModelCatalogueStatus(result) && !result.storage_error_code) state.recovery = null;
    }
  };
  if (mutation) {
    try { return processMutationResponse(result, publish); }
    finally { notifyModelDataSurface(state, panel, true); }
  }
  publish();
  return result;
}

export function parameterControlState(capability = {}, effort = null, configuredValue = null) {
  const support = capability?.support || "undocumented";
  const configured = configuredValue !== undefined && configuredValue !== null && configuredValue !== "";
  if (support === "always") return {visible: true, enabled: true, inactive: false, reason: ""};
  if (support === "conditional") {
    const allowed = Array.isArray(capability.allowed_reasoning_efforts) ? capability.allowed_reasoning_efforts : [];
    if (allowed.includes(effort)) return {visible: true, enabled: true, inactive: false, reason: ""};
    return {
      visible: configured,
      enabled: false,
      inactive: configured,
      reason: configured
        ? `This saved value is inactive at reasoning effort “${effort || "unset"}” and will not be sent.`
        : "",
    };
  }
  return {
    visible: configured,
    enabled: false,
    inactive: configured,
    reason: configured
      ? `${support === "never" ? "This parameter is not supported by the selected model." : "Current model-specific documentation does not establish support for this parameter."} The saved value is inactive and will not be sent.`
      : "",
  };
}

export function toolsRequired(config) {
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

export function draftApiPath(config, metadata) {
  const effort = config.reasoning_effort ?? metadata.recommended_profile?.reasoning_effort ?? "null";
  return config.api_mode === "auto"
    ? metadata.auto_paths?.[`${effort}:${Number(toolsRequired(config))}:${Number(Boolean(config.web_search))}`]
    : config.api_mode;
}

export function draftTokenLimits(panel, metadata = modelCapabilitiesForDraft(panel)) {
  const config = panel?._draft || panel?._result?.config || {};
  const min = draftApiPath(config, metadata) === "responses" ? 16 : 1;
  const max = Number(metadata.limits?.max_output_tokens);
  return Number.isSafeInteger(max) && max > 0 ? {min, max} : {min};
}

export function apiPathSelectable(metadata = {}, api, toolsRequired = false, effort = null, webSearch = false) {
  if (api === "auto") {
    const key = `${effort == null ? "null" : effort}:${Number(Boolean(toolsRequired))}:${Number(Boolean(webSearch))}`;
    return metadata?.auto_paths ? Boolean(metadata.auto_paths[key]) : true;
  }
  if (!metadata?.api?.[api]) return false;
  if (metadata?.evaluations) {
    const evaluated = metadata.evaluations[api]?.[String(effort ?? null)];
    return Boolean(evaluated?.reasoning && (!toolsRequired || evaluated.function) && (!webSearch || evaluated.web_search));
  }
  // Older fixtures and cached catalogue responses retain the v4 projection.
  if (webSearch && (api !== "responses" || !metadata.responses_web_search)) return false;
  if (!toolsRequired) return true;
  const support = metadata?.function_calling?.[api];
  return typeof support === "boolean" ? support : support?.allowed_reasoning_efforts?.includes(effort) || false;
}

export function pickerModels(result = {}, selectedModel = "") {
  const selected = String(selectedModel || "");
  const models = Array.isArray(result.catalog_models) ? result.catalog_models : [];
  return models.filter((item) => item?.status === "current" || item?.id === selected);
}

export function modelDataStatusText(result = {}) {
  if (result.storage_error_code && result.last_error) return result.last_error;
  if (result.last_check_error) return result.last_check_error;
  if (result.last_error) return result.last_error;
  if (result.incompatible_catalog) {
    return "A newer model catalogue is available, but it requires a newer version of Extended OpenAI Conversation.";
  }
  const active = Number(result.catalog_version);
  const available = Number(result.available_catalog_version);
  const activeLabel = Number.isInteger(active) ? `v${active}` : "the current version";
  if (result.update_available && Number.isInteger(available)) {
    return `Update available: ${activeLabel} → v${available}. The newer catalogue will not be used until you apply it.`;
  }
  if (result.check_outcome === "unchecked") return `Model data ${activeLabel}. No update check has completed.`;
  return `Up to date — model data ${activeLabel}`;
}

export function modelDataControls(panel) {
  const data = panel?._modelCatalogData || {};
  const available = Boolean(data.update_available);
  const applyLabel = available && Number.isInteger(Number(data.available_catalog_version)) ? `Apply v${Number(data.available_catalog_version)} update` : "Apply update";
  const action = (name, label, hidden = false) => `<span class="eoc-model-data-action" ${hidden ? "hidden" : ""}><button type="button" class="secondary" data-model-data="${name}" ${hidden ? "hidden disabled" : ""}>${label}</button></span>`;
  const status = data.catalog_version !== undefined ? modelDataStatusText(data) : "Loading model data status…";
  const escape = panel?._e || ((value) => String(value).replace(/[&<>"']/g, (char) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[char]));
  return `<div class="eoc-model-data-panel" data-eoc-model-data-panel><div class="eoc-model-data-heading"><h3>Model capability data</h3><p>Shared by all assistants. Checked daily; updates take effect only when you apply them.</p></div><p class="eoc-model-data-status" data-model-data-status role="status">${escape(status)}</p><div class="eoc-model-data-actions">${action("check", "Check for updates")}${action("apply", applyLabel, !available)}</div><details class="eoc-details-base"><summary>Recovery options</summary><p class="help">Restore the data bundled with this integration for all assistants. Future checks will not replace it automatically.</p>${action("reset", "Restore bundled data")}</details></div>`;
}

function syncModelDataControls(panel, result = panel?._modelCatalogData || {}) {
  const root = panel?.shadowRoot;
  if (!root) return;
  const apply = root.querySelector('[data-model-data="apply"]');
  if (apply) {
    apply.hidden = !result.update_available;
    const card = apply.closest?.(".eoc-model-data-action");
    if (card) card.hidden = !result.update_available;
    apply.disabled = !result.update_available;
    if (result.update_available && Number.isInteger(Number(result.available_catalog_version))) {
      apply.textContent = `Apply v${Number(result.available_catalog_version)} update`;
    } else {
      apply.textContent = "Apply update";
    }
  }
  const status = root.querySelector("[data-model-data-status]");
  if (status && result.catalog_version !== undefined) status.textContent = modelDataStatusText(result);
}

export function bindModelDataControls(panel, onUpdated = () => {}) {
  const root = panel.shadowRoot;
  const buttons = root.querySelectorAll("[data-model-data]");
  modelDataOperationState(panel);
  buttons.forEach((button) => button.addEventListener("click", async () => {
    const operation = modelDataOperationState(panel);
    if (operation.pending || panel._data?.is_admin === false) return;
    const restore = captureActionFocus(panel, button);
    buttons.forEach((item) => { item.disabled = true; });
    const status = root.querySelector("[data-model-data-status]");
    const agentId = panel._agentId;
    const entryId = panel._selectedAgent?.()?.entry_id, userId = panel.hass?.user?.id;
    const view = panel._viewKey?.();
    const loadToken = panel._loadToken;
    const cacheGeneration = panel._cacheGeneration;
    const draft = panel._draft;
    const token = (panel._eocModelDataActionToken || 0) + 1;
    panel._eocModelDataActionToken = token;
    const capabilityModel = () => {
      const config = panel._draft || panel._result?.config || {};
      const azure = panel.shadowRoot?.querySelector('[data-config="azure_model"]');
      const chat = panel.shadowRoot?.querySelector('[data-config="chat_model"]');
      return capabilityModelForPanel(panel, {
        azure_model: azure ? azure.value : config.azure_model,
        chat_model: chat ? chat.value : config.chat_model,
      });
    };
    const model = capabilityModel();
    const ownsControls = () => panel._eocModelDataActionToken === token
      && panel._agentId === agentId && panel._viewKey?.() === view
      && panel._selectedAgent?.()?.entry_id === entryId && panel.hass?.user?.id === userId
      && panel._loadToken === loadToken && panel.shadowRoot === root;
    const ownsAction = () => ownsControls() && panel._cacheGeneration === cacheGeneration;
    const current = () => ownsAction() && panel._draft === draft
      && capabilityModel() === model;
    let catalogueSucceeded = false;
    try {
      const recovering = Boolean(operation.recovery);
      const result = await lookupModelData(panel, model, recovering ? "lookup" : button.dataset.modelData, current);
      if (!current()) return;
      if (status) status.textContent = recovering
        ? operation.recovery ? "Model Data status is unavailable. Try again before applying changes." : "Model Data status refreshed. Review it before applying changes."
        : modelDataStatusText(result);
      syncModelDataControls(panel, result);
      if (!recovering && !result.last_error) {
        catalogueSucceeded = true;
        const publicationError = mutationResponseError(result);
        if (publicationError) throw publicationError;
        const action = button.dataset.modelData;
        const message = action === "apply" ? "Model data update applied."
          : action === "reset" ? "Bundled model data restored."
          : status?.textContent || "Model data checked.";
        await onUpdated(message, action);
      }
    } catch (err) {
      if (!(catalogueSucceeded ? ownsAction() : current()) || !status) return;
      if (catalogueSucceeded) {
        status.textContent = `Model data updated, but assistant settings could not be refreshed: ${err.message || String(err)}. Your unsaved edits are retained. Leave this section and return to retry loading the settings.`;
        panel._toast?.(status.textContent, true);
      } else if (operation.recovery) {
        status.textContent = operation.recovery.outcome === "committed"
          ? "Model Data changed. Refresh its status before making another change."
          : "The Model Data outcome is unknown. Refresh its status before trying again.";
      } else if (button.dataset.modelData === "check") {
        const actionable = err?.code === "model_catalog_check_failed" || err?.code?.startsWith?.("eoai_mutation_");
        status.textContent = actionable && err.message ? err.message
          : "Unable to check for model data updates. The existing model data is still in use. Retry in Model & provider.";
      } else if (button.dataset.modelData === "apply") {
        status.textContent = `Unable to apply the model data update: ${err.message || String(err)}`;
      } else {
        status.textContent = `Unable to restore bundled model data: ${err.message || String(err)}`;
      }
    } finally {
      // Draft reads and unrelated invalidations can reject returned data while
      // this operation still owns the same mounted controls to release.
      if (ownsControls()) {
        const mounted = new Set(root.querySelectorAll("[data-model-data]"));
        buttons.forEach((item) => {
          if (!mounted.has(item)) return;
          if (item.dataset.modelData === "apply") item.disabled = !panel?._modelCatalogData?.update_available;
          else item.disabled = false;
        });
      }
      // Publishing the catalogue can replace the whole editor, including Check.
      const currentButton = ownsControls() && [...root.querySelectorAll("[data-model-data]")]
        .find(item => item.dataset.modelData === button.dataset.modelData && !item.disabled);
      restore(currentButton);
    }
  }));
}
