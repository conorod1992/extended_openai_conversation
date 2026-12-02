import {completeModelCatalogueStatus, lookupModelData, modelDataOperationState, modelDataStatusText} from "./model-catalog.js";
import {captureAuthentication} from "./authentication-presentation.js";
import {enhancementChanged} from "./management-enhancement-state.js";
import {captureOverviewFocus, restoreOverviewFocus} from "./overview-focus.js";
import {presentAcknowledgedMutation} from "./configuration-acknowledgement.js";

function overviewModel(panel) {
  const agent = panel._selectedAgent?.();
  const projection = panel._result?.agent;
  const snapshot = projection?.subentry_id === agent?.subentry_id && projection?.entry_id === agent?.entry_id
    ? projection : null;
  const provider = String(snapshot?.provider || agent?.provider || "").toLowerCase().includes("azure") ? "azure" : "openai";
  const config = !panel._configDataStale && panel._draftAgentId === agent?.subentry_id ? panel._configData?.config : null;
  const model = String((provider === "azure" && (config?.azure_model || snapshot?.azure_model || agent?.azure_model))
    || snapshot?.model || agent?.model || "");
  return {model, provider};
}

function captureModelVisit(panel) {
  const key = () => JSON.stringify([panel._loadToken, panel._selectedAgent?.()?.entry_id, panel._agentId, overviewModel(panel)]);
  const visit = key();
  const authenticated = captureAuthentication(panel);
  const current = () => authenticated() && panel.isConnected !== false && panel._page === "overview"
    && panel._data?.is_admin === true && key() === visit;
  return {visit, current, ...overviewModel(panel)};
}

function modelDataCardState(panel) {
  const {pending, recovery} = modelDataOperationState(panel);
  if (pending) return {
    status: "Model Data update in progress", detail: "Waiting for Home Assistant to respond.",
    tone: "neutral", action: "Applying…", mode: "pending",
  };
  if (recovery) return {
    status: recovery.outcome === "committed" ? "Model Data changed" : "Update outcome unknown",
    detail: "Refresh the saved catalogue status before making another change.",
    tone: "warning", action: "Refresh Model Data status", mode: "refresh",
  };
  const selection = overviewModel(panel);
  const stored = panel._modelCatalogData;
  const data = stored?.requested_model === selection.model && stored?.requested_provider === selection.provider ? stored : null;
  const failed = ["download", "validation", "saved_requests", "persistence"].includes(data?.check_outcome);
  const lookupError = panel._eocOverviewModelDataRead?.current() ? panel._eocOverviewModelDataRead.error : null;
  const error = lookupError || data?.last_error || data?.last_check_error || failed;
  if (error) {
    return {
      status: panel._eocOverviewModelDataRead?.errorAction === "apply" && lookupError ? "Apply failed" : "Check failed",
      detail: lookupError || (data?.last_error || data?.last_check_error ? modelDataStatusText(data)
        : "The current catalogue is still in use. Open Model Parameters to retry the check."),
      tone: "warning",
      action: lookupError ? "Refresh Model Data status" : "Review",
      mode: lookupError ? "refresh" : "navigate",
    };
  }
  if (!data) {
    return {
      status: "Loading…",
      detail: "Checking the current model capability data status.",
      tone: "neutral",
      action: "View",
      mode: "navigate",
    };
  }
  const current = Number(data.catalog_version);
  const available = Number(data.available_catalog_version);
  const currentLabel = Number.isInteger(current) ? `v${current}` : "current version";
  if (data.incompatible_catalog) {
    return {
      status: "Integration update required",
      detail: modelDataStatusText(data),
      tone: "warning",
      action: "Review",
      mode: "navigate",
    };
  }
  if (data.update_available) {
    const availableLabel = Number.isInteger(available) ? `v${available}` : "newer version";
    return {
      status: "Update available",
      detail: `${currentLabel} → ${availableLabel}. The newer catalogue is waiting for approval.`,
      tone: "warning",
      action: Number.isInteger(available) ? `Apply v${available}` : "Apply update",
      mode: "apply",
    };
  }
  if (data.check_outcome === "unchecked" && data.source !== "bundled") {
    return {
      status: "Check pending",
      detail: modelDataStatusText(data),
      tone: "neutral",
      action: "View",
      mode: "navigate",
    };
  }
  if (data.source === "bundled") {
    return {
      status: "Using the built-in model catalogue",
      detail: `Catalogue ${currentLabel} · checked daily for newer data.`,
      tone: "neutral",
      action: "View",
      mode: "navigate",
    };
  }
  return {
    status: "Current",
    detail: `Catalogue ${currentLabel} · checked daily for newer data.`,
    tone: "positive",
    action: "View",
    mode: "navigate",
  };
}

export function renderOverviewModelDataCard(panel) {
  const grid = panel?.shadowRoot?.querySelector?.(".dashboard-grid");
  if (!grid || panel?._data?.is_admin !== true) return false;
  const previous = grid.querySelector("[data-eoc-model-data-card]");
  const state = modelDataCardState(panel);
  const stamp = JSON.stringify(state);
  if (previous?.__eocModelDataState === stamp) return true;
  captureOverviewFocus(panel, previous);
  previous?.remove();
  const article = document.createElement("article");
  article.__eocModelDataState = stamp;
  article.className = `dashboard-card dashboard-tone-${state.tone}`;
  article.dataset.eocModelDataCard = "";
  article.innerHTML = `<div class="dashboard-card-main"><span class="dashboard-icon" aria-hidden="true"><ha-icon icon="mdi:database-sync-outline"></ha-icon></span><div><h3>Model Data</h3><strong>${panel._e(state.status)}</strong><p role="status">${panel._e(state.detail)}</p></div></div><button type="button" class="secondary dashboard-action" data-overview-focus="model-data:action" data-eoc-model-data-action="${state.mode}" ${state.mode === "pending" ? "aria-disabled=true" : ""}>${panel._e(state.action)}</button>`;
  grid.append(article);
  if (panel._eocOverviewFocus?.key.startsWith("model-data:")) restoreOverviewFocus(panel, grid, true);
  article.querySelector('[data-eoc-model-data-action="navigate"]')?.addEventListener("click", () => {
    void panel._navigate("assistant", "model-responses");
  });
  article.querySelector('[data-eoc-model-data-action="refresh"]')?.addEventListener("click", () => {
    ensureOverviewModelData(panel, true);
  });
  article.querySelector('[data-eoc-model-data-action="apply"]')?.addEventListener("click", () => {
    void applyOverviewModelData(panel);
  });
  return true;
}

async function applyOverviewModelData(panel) {
  const state = modelDataOperationState(panel);
  const {model, provider, current} = captureModelVisit(panel);
  if (!current() || state.pending || state.recovery) return;
  let result;
  try {
    const pending = lookupModelData(panel, model, "apply", current, {provider});
    try { renderOverviewModelDataCard(panel); }
    catch (error) { console.error("Unable to show pending Model Data operation", error); }
    result = await pending;
  } catch (error) {
    if (current()) {
      if (!state.recovery && panel._eocOverviewModelDataRead) {
        panel._eocOverviewModelDataRead.error = error.message || String(error);
        panel._eocOverviewModelDataRead.errorAction = "apply";
      }
      panel._toast?.(state.recovery?.outcome === "committed" ? "Model Data changed. Refresh its status before making another change."
        : state.recovery ? "Model Data update outcome unknown. Refresh its status before retrying."
          : `Unable to apply the model data update: ${error.message || String(error)}`, true);
    }
    return;
  } finally {
    if (panel._page === "overview" && panel.isConnected !== false && !panel._eocPresentationBlocked) {
      try { renderOverviewModelDataCard(panel); }
      catch (error) { console.error("Unable to show Model Data operation result", error); }
    }
  }
  if (!current()) return;
  if (panel._eocOverviewModelDataRead) panel._eocOverviewModelDataRead.error = null;
  await presentAcknowledgedMutation(panel, current, "Model data update applied", null, result);
  if (!current()) return;
  const authenticated = captureAuthentication(panel);
  const agentId = panel._agentId;
  const entryId = panel._selectedAgent?.()?.entry_id;
  try { await panel._loadSectionData?.(true, {refreshOverview:true}); }
  catch (error) {
    if (authenticated() && panel.isConnected !== false && panel._page === "overview"
        && panel._agentId === agentId && panel._selectedAgent?.()?.entry_id === entryId
        && overviewModel(panel).model === model) {
      panel._toast?.(`Model data update applied. Overview could not be refreshed: ${error.message || String(error)}`, true);
    }
  }
}

function ensureOverviewModelData(panel, retry = false) {
  if (panel?._data?.is_admin !== true || panel?._page !== "overview" || modelDataOperationState(panel).pending) return;
  const owner = captureModelVisit(panel);
  const previous = panel._eocOverviewModelDataRead;
  const epoch = panel._eocModelCatalogueEpoch || 0;
  if (previous?.current() && (previous.pending || !retry && previous.epoch === epoch)) return;
  const read = {...owner, epoch, pending:true, error:null};
  panel._eocOverviewModelDataRead = read;
  const current = () => owner.current() && panel._eocOverviewModelDataRead === read;
  const {model, provider} = read;
  void lookupModelData(panel, model, "lookup", current, {provider})
    .then(result => {
      if (!completeModelCatalogueStatus(result)) throw new Error("The server returned incomplete Model Data status.");
      if (current()) read.epoch = panel._eocModelCatalogueEpoch || 0;
    })
    .catch(error => { if (current()) read.error = error.message || String(error); })
    .finally(() => {
      read.pending = false;
      if (current()) renderOverviewModelDataCard(panel);
    })
    .catch(error => console.error("Unable to publish Model Data status", error));
}

export function enhanceOverviewHealthClarity(panel) {
  if (panel._page !== "overview" || !panel.shadowRoot || panel._eocPresentationBlocked) return;
  ensureOverviewModelData(panel);
  const {pending, recovery} = modelDataOperationState(panel);
  if (!enhancementChanged(panel, "overview-health", [
    panel._agentId, panel._data?.is_admin, panel._modelCatalogData, panel._eocOverviewModelDataRead?.error, pending, recovery,
  ])) return;
  renderOverviewModelDataCard(panel);
}
