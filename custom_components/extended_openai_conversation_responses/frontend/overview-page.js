import {broadcastShortcut, overviewTitle, updateBroadcastShortcut} from "./overview-destination.js";
import {showFrontendAssetFailure} from "./frontend-assets-ui.js";
import {captureAuthentication, ownAuthenticationRead} from "./authentication-presentation.js";
import {cacheOverviewSnapshot, OVERVIEW_DETAILS, overviewDetailPatch, overviewIssue, settleOverviewDetail} from "./overview-snapshot.js";

let implementation = null;
let loadPromise = null;
let healthClarityModule = null;
let healthClarityPromise = null;
let onboardingModule = null;
let onboardingPromise = null;
const broadcastVisits = new WeakMap();

const WS_MANAGEMENT = "extended_openai_conversation_responses/management";
const WS_BROADCAST = "extended_openai_conversation_responses/broadcast";

export async function ensureOverviewModule() {
  if (implementation) return implementation;
  if (!loadPromise) {
    loadPromise = import("./overview-page-impl.js")
      .then((module) => {
        implementation = module;
        return module;
      })
      .finally(() => { loadPromise = null; });
  }
  return loadPromise;
}

export function startOverviewBroadcastSnapshot(panel) {
  return ownAuthenticationRead(panel, panel._hass.callWS({type: WS_BROADCAST, action: "snapshot", revision: ""}));
}

function queueRender(panel) {
  // The snapshot's implementation may finish after its route or assistant retires.
  const assetToken = panel._eocViewAssetToken;
  const agentId = panel._agentId;
  const render = (...failure) => {
    if (panel._viewKey?.() !== "overview" || panel._eocViewAssetToken !== assetToken
        || panel._agentId !== agentId) return;
    if (failure.length) {
      const [err] = failure;
      panel._error = `Unable to load Overview: ${err?.message || String(err)}`;
      panel._eocFrontendFailure = {view:"overview", message:panel._error};
    }
    panel._render?.();
  };
  void ensureOverviewModule().then(() => render()).catch(render);
}

function overviewMemoryStatus(agent) {
  const memory = agent?.feature_status?.memory;
  const knowledge = agent?.feature_status?.knowledge;
  const memoryLabel = memory?.label || agent.memory_mode || "status unavailable";
  const labels = [`Long-term memory ${memoryLabel.replaceAll("_", " ").toLowerCase()}`];
  if (knowledge?.label) labels.push(`Knowledge ${knowledge.label.toLowerCase()}`);
  return labels.join(" · ");
}

function snapshotCard(panel, title, status, detail, pageName, section, action) {
  return `<article class="dashboard-card eoc-overview-snapshot-card"><div><h3>${panel._e(title)}</h3><strong>${panel._e(String(status))}</strong><p>${panel._e(detail)}</p></div>${panel._canAccessView?.(pageName, section) === false ? "" : `<button type="button" class="secondary dashboard-action" data-overview-focus="dashboard:${section}" data-page="${pageName}" data-subsection="${section}">${action}</button>`}</article>`;
}

export function renderOverviewSnapshot(panel, agent) {
  if (!agent) return panel._loading();
  const guest = agent?.guest_mode || {};
  const guestState = panel._titleCase?.(String(guest.state || "unavailable").replaceAll("_", " ")) || String(guest.state || "unavailable");
  return `<section class="page-intro overview-page-intro eoc-overview-snapshot-intro">${overviewTitle}<small role="status">Detailed health, usage, and stored-data counts are still loading.</small>${broadcastShortcut}</section>
    <section class="content-card configuration-health"><div class="section-heading"><h2>Configuration & health</h2></div><section class="dashboard-grid eoc-overview-snapshot" aria-label="Assistant overview" aria-busy="true">
      ${snapshotCard(panel, "Assistant", agent.title, "Detailed configuration is loading.", "assistant", "basics", "Configure")}
      ${snapshotCard(panel, "Capabilities", `${agent?.effective_function_count == null
        ? (agent?.function_count == null ? "Loading…" : `${Number(agent.function_count).toLocaleString()} individually enabled`)
        : `${Number(agent.effective_function_count).toLocaleString()} available function${agent.effective_function_count === 1 ? "" : "s"}`} · ${agent?.function_group_count == null ? "Unknown" : Number(agent.function_group_count).toLocaleString()} group${agent.function_group_count === 1 ? "" : "s"}`, "Home Assistant access, custom functions, and visitor restrictions.", "capabilities", "home-assistant", "Manage")}
      ${snapshotCard(panel, "Memory & Knowledge", overviewMemoryStatus(agent), "Stored memory and Knowledge counts are loading.", "data-memory", "memories", "Manage")}
      ${snapshotCard(panel, "Conversation history", agent?.archive_enabled ? "Archive enabled" : "Archive disabled", "Retention details are loading.", "data-memory", "conversations", "View")}
      ${snapshotCard(panel, "Guest Mode", guestState, "Integration-enforced visitor access and data restrictions.", "capabilities", "guest-mode", "Configure")}
      ${snapshotCard(panel, "Usage", "Loading usage…", "Today's and monthly token totals are loading.", "usage-maintenance", "usage", "View")}
    </section></section>`;
}

function bindSnapshotOverview(panel) {
  panel.shadowRoot?.querySelectorAll?.(".eoc-overview-snapshot .dashboard-action").forEach((button) => {
    button.addEventListener("click", () => panel._navigate(button.dataset.page, button.dataset.subsection));
  });
}

function ensureOnboardingModule() {
  if (onboardingModule) return Promise.resolve(onboardingModule);
  if (!onboardingPromise) {
    onboardingPromise = import("./overview-onboarding.js")
      .then((module) => {
        onboardingModule = module;
        return module;
      });
  }
  return onboardingPromise;
}

function ensureOverviewHealthClarityModule() {
  if (healthClarityModule) return Promise.resolve(healthClarityModule);
  if (!healthClarityPromise) {
    healthClarityPromise = import("./management-overview-health-clarity.js")
      .then((module) => {
        healthClarityModule = module;
        return module;
      });
  }
  return healthClarityPromise;
}

export function renderOverview(panel, agent) {
  if (implementation) {
    return implementation.renderOverview(panel, agent);
  }
  queueRender(panel);
  return renderOverviewSnapshot(panel, agent);
}

export function reconcileOverviewAssistant(panel, submission) {
  if (panel._viewKey?.() !== "overview" || panel._busy) return;
  if (submission.fields.length || submission.writesTitle) {
    // All configuration-owned facts and outstanding reads belong to the old revision.
    // Usage is independent of it and may remain visible during the refresh.
    void panel._loadSectionData(true, {refreshOverview: true, configurationChanged: true});
  }
}

export function bindOverviewBroadcast(panel) {
  if (!implementation || panel._busy || panel._error) return;
  // The agent snapshot and summary are the first useful Overview. Broadcast
  // starts after the summary is mounted so its request cannot contend for it.
  const card = panel.shadowRoot?.querySelector?.("#broadcast-card");
  if (!card || (panel._selectedAgent?.() && !panel._result)) return;
  const token = panel._loadToken;
  if (broadcastVisits.has(card) && broadcastVisits.get(card) === token) {
    // Detail renders may replace the intro link while retaining the card.
    if (panel._eocBroadcastSnapshotIsCurrent?.()) updateBroadcastShortcut(panel, panel._eocBroadcastSnapshot);
    else card.restoreBroadcastShortcut?.();
    return;
  }
  broadcastVisits.set(card, token);
  const settingsRevision = panel._eocBroadcastSettingsRevision;
  const current = () => panel.isConnected !== false && panel._viewKey?.() === "overview" && panel._loadToken === token
    && panel._eocBroadcastSettingsRevision === settingsRevision
    && panel.shadowRoot.querySelector("#broadcast-card") === card;
  card.restoreBroadcastShortcut = card.openBroadcast = null;
  if (globalThis.matchMedia?.("(max-width: 800px)").matches && window.location.hash !== "#broadcast"
      && !panel._eocBroadcastSnapshotIsCurrent?.() && !panel._broadcastAttempt) {
    implementation.watchBroadcastShortcut(panel, card, current, WS_BROADCAST);
    return;
  }
  // Keep the eager snapshot for ordinary visits. An explicit refresh starts
  // its read inside Broadcast, where it can capture any uncertain setting.
  const snapshot = panel._eocOverviewBroadcastRefreshVisit === token
    ? null : startOverviewBroadcastSnapshot(panel);
  implementation.bindOverviewBroadcast(panel, snapshot, current);
}

export function bindOverview(panel) {
  if (!implementation) {
    bindSnapshotOverview(panel);
    return;
  }
  implementation.bindOverview(panel, refreshOverview);
  if (!panel._selectedAgent?.()) return;
  void ensureOnboardingModule()
    .then((module) => {
      if (panel?._viewKey?.() === "overview") module.bindGettingStarted(panel);
    })
    .catch(() => {
      if (panel?._viewKey?.() === "overview") showFrontendAssetFailure(panel, "onboarding", "Getting Started could not load.");
    });
}

export function enhanceOverviewHealthClarity(panel) {
  if (!implementation || panel?._viewKey?.() !== "overview") return;
  void ensureOverviewHealthClarityModule()
    .then((module) => {
      if (panel?._viewKey?.() === "overview") module.enhanceOverviewHealthClarity(panel);
    })
    .catch(() => {
      if (panel?._viewKey?.() === "overview") showFrontendAssetFailure(panel, "model-data", "The Model Data card could not load.");
    });
}


export function resumeOverviewDetails(panel) {
  const previous = panel._eocOverviewDetailState;
  if (previous?.remaining.size && previous.token === panel._loadToken
      && previous.agentId === panel._agentId && previous.generation !== panel._cacheGeneration) {
    void startOverviewDetailReads(panel, {kinds: [...previous.remaining]});
  }
}

function refreshOverview(panel, kind, {live = false} = {}) {
  if (panel._result?.refreshing || (kind && panel._result?.loading?.[kind])) return;
  if (kind && Object.hasOwn(OVERVIEW_DETAILS, kind)) {
    return startOverviewDetailReads(panel, {kinds: [kind], showLoading: !live, live});
  } else {
    void panel._loadSectionData(true, {refreshOverview: true});
  }
}

export function startOverviewDetailReads(panel, {loadToken, cacheGeneration, kinds = Object.keys(OVERVIEW_DETAILS), showLoading = false, live = false} = {}) {
  const agent = panel._selectedAgent?.();
  if (!agent || panel._viewKey?.() !== "overview" || panel._eocPresentationBlocked) return null;
  const agentId = agent.subentry_id;
  const entryId = agent.entry_id;
  const token = loadToken ?? panel._loadToken;
  const generation = cacheGeneration ?? panel._cacheGeneration;
  const authenticated = captureAuthentication(panel);
  const catalogueEpoch = panel._result?.catalogueEpoch ?? (panel._eocModelCatalogueEpoch || 0);
  if (catalogueEpoch !== (panel._eocModelCatalogueEpoch || 0)) return null;
  const previous = panel._eocOverviewDetailState;
  const state = (showLoading || live) && previous?.token === token && previous.generation === generation
    && previous.agentId === agentId ? previous : {agentId, token, generation, remaining: new Set()};
  kinds = kinds.filter(kind => !state.remaining.has(kind));
  for (const kind of kinds) state.remaining.add(kind);
  panel._eocOverviewDetailState = state;
  const current = () => panel._eocOverviewDetailState === state && authenticated()
    && panel.isConnected !== false && panel._agentId === agentId
    && panel._selectedAgent?.()?.entry_id === entryId
    && panel._viewKey?.() === "overview" && panel._loadToken === token
    && panel._cacheGeneration === generation && catalogueEpoch === (panel._eocModelCatalogueEpoch || 0);

  if (showLoading && current()) {
    const loading = {...panel._result?.loading};
    for (const kind of kinds) loading[kind] = true;
    panel._result = {...panel._result, loading};
  }

  const read = async kind => {
    let patch;
    let failure;
    try {
      const value = await panel._hass.callWS({
        type: WS_MANAGEMENT, section: "overview", action: "detail", kind,
        entry_id: entryId, subentry_id: agentId,
      });
      if (current()) patch = overviewDetailPatch(kind, value, panel._result?.setup_health);
    } catch (reason) {
      failure = reason || new Error("Status is unavailable");
    }
    try {
      if (!current()) return;
      const previous = panel._result || {};
      panel._result = settleOverviewDetail(previous, kind, patch, failure);
      if (kind === "guest_mode") {
        panel._selectedAgent().guest_mode = panel._result.agent.guest_mode;
      }
      if (kind === "setup_health" && patch) {
        const selected = panel._selectedAgent();
        if (patch.agent.configuration_issue) selected.configuration_issue = patch.agent.configuration_issue;
        else if (selected.configuration_issue?.field === "functions") delete selected.configuration_issue;
      }
      // Publish facts immediately, then render once for replies already
      // queued together. A delayed detail never holds up a settled sibling.
      if (!state.renderQueued) {
        state.renderQueued = true;
        await Promise.resolve();
        state.renderQueued = false;
        if (current()) panel._render?.();
      }
    } catch (reason) {
      console.error("Unable to publish Overview detail", kind, reason);
      if (current()) {
        // Preserve the accepted facts if rendering failed. Offer the section retry.
        panel._result = {...panel._result, load_errors: [
          ...(panel._result?.load_errors || []).filter(issue => issue.key !== kind), overviewIssue(kind, reason),
        ]};
        try { panel._render?.(); }
        catch (error) { console.error("Unable to show Overview detail error", kind, error); }
      }
    } finally {
      // A newer generation may explicitly restart these reads before they settle.
      if (current() || catalogueEpoch !== (panel._eocModelCatalogueEpoch || 0)) state.remaining.delete(kind);
      if (current() && !state.remaining.size) {
        try { cacheOverviewSnapshot(panel, panel._result); }
        catch (error) { console.error("Unable to cache Overview", error); }
      }
    }
  };
  const pending = Promise.allSettled(kinds.map(read));
  if (showLoading && current()) {
    try { panel._render?.(); }
    catch (error) { console.error("Unable to show Overview refresh", error); }
  }
  return pending;
}
