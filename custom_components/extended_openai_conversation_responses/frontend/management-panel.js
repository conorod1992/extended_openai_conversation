import {codePointLength} from "./character-count.js";
import {syncOverviewBroadcastDestination} from "./overview-destination.js";
import {MANAGEMENT_THEME} from "./management-theme.js";
import {setProseDirection} from "./prose-direction.js";
import {globalManagementView, mobileDestinations, mobileReviews, mobileScopeMarkup} from "./management-mobile-shell.js";
import {showFrontendAssetFailure} from "./frontend-assets-ui.js";
import {functionUncertainty, requireFunctionAcknowledgement, markFunctionUncertainty, settleFunctionRead} from "./function-acknowledgement.js";
import {clearRequestRuleUncertainty, requestRuleUncertainty, requireRequestRuleAcknowledgement, markUncertainRuleMutation} from "./request-rule-acknowledgement.js";
import {mutationEffects} from "./management-mutation-effects.js";
import {clearVoiceMappingDraft} from "./voice-mapping-draft.js";
import {observeCatalogGeneration} from "./model-catalog.js";
import {scheduleWallTime} from "./schedule-time.js";
import {beginOperation} from "./operation-ownership.js";
import {captureAuthentication, updateAuthenticationPresentation} from "./authentication-presentation.js";
import {stopLiveStatus, pauseLiveStatus, resumeLiveStatus, watchTimedFeatureStatus} from "./management-live-status.js";
import {bindConfigurationClarity, enhanceConfigurationClarity} from "./management-draft-navigation.js";
import {formatManagementTimestamp, prepareMemoryBrowser, ensureTemporaryScope, storeRuntimeGuidance} from "./management-data-state.js";
import {enhanceConfirmationScope, prepareConfirmationDetails} from "./management-confirmation-scope.js";
import {settleSecondaryRead, trackSecondaryRead, publishSecondaryResult} from "./management-secondary-reads.js";
import {configurationDestinations} from "./management-config-destinations.js";
import {
  bindPageDrafts,
  emptyGuestMetrics,
  guestDetailsForStatus,
  guestPolicyNeedsReview,
  initializePageDraft,
  refreshPageSaveBar,
  savePageChanges,
} from "./management-page-drafts.js";
import {invalidateUsageWindows, cacheTimestampIsFresh, readSectionCache, writeSectionCache, pruneCacheTimes, SCOPE_CACHE_TTL_MS, CLEAN_CONFIG_TTL_MS} from "./management-cache.js";
import {bindPanelDialogs, knowledgeSourceAvailabilityControl, updateDialogs, setDialogBaseline, dialogState} from "./management-dialogs.js";
import {knowledgeSourcesReadOnly} from "./knowledge-presentation.js";
import {agentPickerState, bindManagementNavigation, observeTable, renderMemoriesIntro, renderManagement, renderManagementRoute, showPendingDestination, reconcileHistoryConfiguration, revealActiveSubsection} from "./management-renderer.js";
import {renderConfigurationActions} from "./assistant-actions-menu.js";
import {bindSingleRequestSave, bindFrontendCorrectness, normalizeGuestModeTimestamp, syncAgentPicker, refreshConfigurationErrors, syncSharedConfigurationBar} from "./management-actions.js";
import {callMutation, captureConfigurationOwner, configurationSubmissionIsCurrent, configurationReadOvertookSubmission, mergeConfigurationRead, presentAcknowledgedMutation, processMutationResponse, requireMutationAcknowledgement, USAGE_RETENTION_FIELDS, uncertainConfigurationSave, settleConfigurationSaveRecovery} from "./configuration-acknowledgement.js";
import {captureCatalogLoad, catalogFailureIsCurrent, catalogMayPublish} from "./management-catalog-ownership.js";
import {capturePageRead, acceptPageRead, hasPendingPageSaveRead, retryPageSaveReadsOnTransport} from "./page-save-acknowledgement.js";
import {loadAgentsWithOverviewPrefetch, loadRoute, syncConversationSearchOwner, bindRequestRuleSearch, applyRequestRuleSearch, warmRouteAsset, prefetchIntentRead, consumeIntentRead, consumeStoredConfigurationPrefetch, discardStoredConfigurationPrefetch, markConfigurationRead, measureConfigurationRead, performanceApi, startMeasure, finishMeasure, trackAsync} from "./management-route.js";
import {getConfigurationEditor, getConfigurationTools, getRouteFeature, routeAssetKind, routeFeaturesReady, isRestrictedManagementView, nonAdminOverviewKnowledgeSnapshot} from "./management-route.js";
import {NAVIGATION, pageMetadata, routeFromPath, routePath, focusManagementSetting} from "./frontend-navigation.js";
import {clone, same, mergeAcknowledgedDraft} from "./unsaved-state.js";
import {dismissRecoveryCopy, retainPanelDrafts, retainRecoveryCopy, restorePanelDrafts, stopDraftRecovery, visibleRecoveryCopies} from "./management-draft-lifecycle.js";
import {bindGuide, renderGuide} from "./guide-page.js";
import {bindOverview, bindOverviewBroadcast, renderOverview, enhanceOverviewHealthClarity, startOverviewDetailReads} from "./overview-page.js";
import {isConfigurationSnapshot} from "./configuration-response.js";
import {planConfigurationRecovery} from "./configuration-draft-recovery.js";
import {overviewSnapshotMatches, reconcileOverviewCatalogue, startOverviewSnapshot} from "./overview-snapshot.js";
import {formatUsageNumber} from "./usage-format.js";
import {usageDaysMatchWindow} from "./usage-calendar.js";
import {
  bindStateSafety,
  cleanupStateSafety,
  confirmDialogClose,
  confirmStateSafeNavigation,
  openDialogBaseline,
  rebuildConfigDirtyKeys,
} from "./management-state-safety.js";

const WS_TYPE = "extended_openai_conversation_responses/management";
const REQUEST_RULE_CACHE_KEY = "capabilities/request-rules";

const KNOWLEDGE_TITLE_LIMIT = 120;
const KNOWLEDGE_DESCRIPTION_LIMIT = 500;
// Python includes the four information separators in its Unicode whitespace.
const KNOWLEDGE_SPACE = /[\p{White_Space}\x1c-\x1f]+/u;
const KNOWLEDGE_SPACE_RUNS = new RegExp(KNOWLEDGE_SPACE, "gu");

function normalizedKnowledgeContent(value) {
  const normalized = value.replace(/\r\n?/g, "\n").replace(/[ \t]+/g, (spaces, offset, text) => {
    const next = text[offset + spaces.length];
    return next === "\n" || next === undefined ? "" : spaces;
  });
  let first = 0, last = normalized.length;
  while (first < last && KNOWLEDGE_SPACE.test(normalized[first])) first++;
  while (last > first && KNOWLEDGE_SPACE.test(normalized[last - 1])) last--;
  return normalized.slice(first, last);
}

function normalizedKnowledgeLine(value) {
  return value.replace(KNOWLEDGE_SPACE_RUNS, " ").replace(/^ | $/g, "");
}
const KNOWLEDGE_LIMIT = 100000;
const NAVIGATION_MARK_PREFIX = "extended-openai:navigation";
const LOAD_MARK_PREFIX = "extended-openai:load-section";
const RENDER_MARK_PREFIX = "extended-openai:render";
const COLD_MARK_PREFIX = "extended-openai:cold";
let functionMutationSequence = 0;
const functionMutationResults = new WeakMap();
let navigationSearchModule = null;
let navigationSearchPromise = null;
let navigationSearchFailed = false;

function settingsSearchShellMarkup(panel) {
  const query = panel._settingsSearchQuery || "";
  return `<div class="global-search eoc-global-search"><label><span class="search-label">Find a setting</span><input id="settings-search" type="search" value="${panel._e(query)}" placeholder="Search settings by name or purpose" aria-label="Search all settings" autocomplete="off"></label><div class="search-results" role="listbox" aria-label="Settings search results" ${query ? "" : "hidden"}></div></div>`;
}

function ensureNavigationSearchModule(panel) {
  if (navigationSearchFailed) {
    showFrontendAssetFailure(panel, "search", "Settings Search could not load.");
    return Promise.resolve(null);
  }
  if (navigationSearchModule) {
    navigationSearchModule.enhanceNavigationSearch(panel);
    return Promise.resolve(navigationSearchModule);
  }
  if (!navigationSearchPromise) {
    navigationSearchPromise = import("./management-navigation-search.js")
      .then((module) => {
        navigationSearchModule = module;
        return module;
      })
      .finally(() => { navigationSearchPromise = null; });
  }
  return navigationSearchPromise.then((module) => {
    module.enhanceNavigationSearch(panel);
    return module;
  }, () => {
    navigationSearchFailed = true;
    showFrontendAssetFailure(panel, "search", "Settings Search could not load.");
    return null;
  });
}

try {
  globalThis.performance?.mark?.(`${COLD_MARK_PREFIX}:module-evaluated`);
} catch (_err) {
  // Cold-start instrumentation must never affect panel startup.
}
const MANAGEMENT_STYLESHEET_URL = new URL("./management.css?no-inline", import.meta.url).href;
// Keep this deliberately small and geometry-identical to management.css: it exists
// only to prevent FOUC/layout shift while the external stylesheet is still pending.
const CRITICAL_STYLE = `${MANAGEMENT_THEME}
  :host{display:block;min-height:100%;padding:28px;color:var(--primary-text-color);font-family:var(--paper-font-body1_-_font-family,system-ui);font-size:14px;line-height:1.45;box-sizing:border-box;background:color-mix(in srgb,var(--secondary-background-color) 42%,var(--primary-background-color))}
  *{box-sizing:border-box}
  [hidden]{display:none!important}
  .page-shell{max-width:1380px;margin-inline:auto}
  header{display:flex;justify-content:space-between;gap:36px;align-items:end;margin-bottom:28px}
  .page-heading .product-title{margin:0;font-size:30px;font-weight:500}
  .page-heading p{margin:6px 0 0;color:var(--eoc-muted-text);line-height:1.5}
  header .global-search.eoc-global-search{width:min(380px,100%);max-width:100%;min-width:280px;margin:0;align-self:end;position:relative}
  header .eoc-global-search>label{display:block}
  header .eoc-global-search .search-label{display:none}
  label{display:grid;gap:7px;font-size:14px;color:var(--eoc-muted-text)}
  input,select,textarea,button{font:inherit}
  input,select,textarea{width:100%;min-height:42px;color:var(--primary-text-color);background:var(--card-background-color);border:1px solid var(--divider-color);border-radius:9px;padding:10px 12px}
  button{min-height:42px;border:0;border-radius:9px;padding:9px 16px;cursor:pointer;background:var(--eoc-action-background,var(--primary-color));color:var(--eoc-action-text,var(--card-background-color))}
  .mobile-review,.mobile-destinations,.mobile-search-toggle,.mobile-product-title,[data-mobile-scope]{display:none}
  .agent-picker[data-pending]{visibility:hidden}
  .agent-picker[data-pending]::after{content:"\\00a0";font-size:smaller}
  .eoc-agent-context-row{display:flex;align-items:end;gap:12px;margin:0 0 14px}
  .eoc-agent-context-row .agent-picker{width:min(390px,100%);min-width:0;margin:0}
  .eoc-agent-context-row .agent-picker.eoc-agent-context{min-width:0;padding:0;border:0;border-radius:0;background:transparent;box-shadow:none}
  .agent-picker.eoc-agent-context>span{font-size:11px;font-weight:700;letter-spacing:.05em;text-transform:uppercase;color:var(--eoc-muted-text)}
  .agent-picker.eoc-agent-context select{font-weight:700;font-size:15px}
  .eoc-agent-actions{display:grid;justify-items:end;gap:5px;margin-left:auto}
  .top-nav{display:flex;flex-wrap:wrap;overflow:visible;border-bottom:1px solid var(--divider-color);margin-bottom:28px}
  .header-navigation,.ha-sidebar-control,.ha-sidebar-control ha-menu-button:not(:defined),
  .ha-sidebar-control ha-menu-button:defined+button{display:none}
  :host([data-ha-sidebar]) .header-navigation{display:flex;align-items:center}
  :host([data-ha-sidebar]) .ha-sidebar-control{display:block}
  nav button{background:transparent;color:var(--eoc-muted-text);border-radius:0;padding:13px 18px;white-space:nowrap}
  nav button.active{color:var(--eoc-accent-text);border-bottom:3px solid var(--primary-color)}
  .subsection-nav{display:flex;gap:8px;flex-wrap:wrap;overflow:visible;border:0;margin:0 0 12px;padding:0}
  .subsection-nav button{min-height:38px;padding:8px 13px;border:1px solid var(--divider-color);border-radius:999px;background:var(--card-background-color);color:var(--eoc-muted-text)}
  .subsection-nav button.active{border-color:var(--primary-color);background:color-mix(in srgb,var(--primary-color) 10%,var(--card-background-color));color:var(--eoc-accent-text)}
  .section-layout{display:block}
  main{display:grid;gap:var(--eoc-page-gap,24px)}
  .memories-intro{margin-bottom:var(--eoc-page-gap)}
  .page-intro{display:grid;gap:7px;max-width:780px}
  .page-intro h1,.page-intro p{margin:0}
  .page-intro h1{font-size:24px;font-weight:600;line-height:1.25}
  .page-intro p{color:var(--eoc-muted-text);line-height:1.5}
  .dashboard-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:var(--eoc-peer-gap)}
  .dashboard-card{display:flex;justify-content:space-between;align-items:end;gap:18px;padding:22px;background:var(--card-background-color);border:1px solid var(--divider-color);border-radius:13px}
  .dashboard-card h2,.dashboard-card p{margin:0}
  .dashboard-card strong{display:block;margin-top:12px;font-size:18px}
  .dashboard-card p{margin-top:7px;color:var(--eoc-muted-text);line-height:1.45}
  @media (min-width:680px) and (max-width:1100px){.dashboard-grid{grid-template-columns:1fr}}
  .loading{display:flex;align-items:center;justify-content:center;gap:10px;min-height:130px;color:var(--eoc-muted-text)}
  .spinner{width:20px;height:20px;border:2px solid var(--divider-color);border-top-color:var(--primary-color);border-radius:50%}
  @media (800px < width <= 1050px){
    .page-shell>header{gap:16px;margin-bottom:16px}
    .top-nav{margin-bottom:16px}
    .subsection-nav{flex-wrap:nowrap;overflow-x:auto;padding-block:4px}
    .subsection-nav button{flex:none}
  }
  @media (max-width:800px){
    header{display:grid;grid-template-columns:auto minmax(0,1fr) auto;gap:8px;align-items:center;margin-bottom:12px}
    .header-navigation{display:flex;align-items:center;gap:4px}
    .mobile-destinations,.mobile-search-toggle,.mobile-product-title,[data-mobile-scope]{display:block}
    .page-heading{text-align:center}
    .page-heading .product-title,.eoc-agent-context-row>.agent-picker,.top-nav,.subsection-nav,
    header:not([data-mobile-search-open]) .eoc-global-search{display:none}
    header .global-search.eoc-global-search{grid-column:1/-1;width:100%;min-width:0}
    .eoc-agent-context-row{align-items:center;margin-bottom:12px}
    :host{padding:12px}
  }
  @media (max-width:760px){
    .dashboard-grid{grid-template-columns:1fr}
    .dashboard-card{align-items:stretch;flex-direction:column}
    .dashboard-card button{width:100%}
    .top-nav{display:none}
    }
`;


function performanceNow() {
  const api = globalThis.performance;
  return typeof api?.now === "function" ? api.now() : Date.now();
}

function settledSectionResult(entries, settled) {
  const result = {};
  const load_errors = [];
  entries.forEach(([key, label], index) => {
    const item = settled[index];
    if (item.status === "fulfilled") result[key] = item.value;
    else load_errors.push({key, label, message: item.reason?.message || String(item.reason || "Unknown error")});
  });
  return {...result, load_errors};
}

export class ExtendedOpenAIManagementPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    // The URL is known at construction. Start its request before agent data and
    // route code settle, and keep the same link connected through shell renders.
    if (typeof document !== "undefined") {
      const criticalStyle = document.createElement("style");
      criticalStyle.dataset.eocCriticalStyles = "";
      criticalStyle.textContent = CRITICAL_STYLE;
      const stylesheet = document.createElement("link");
      stylesheet.rel = "stylesheet";
      stylesheet.href = MANAGEMENT_STYLESHEET_URL;
      stylesheet.dataset.eocPersistentStyles = "";
      stylesheet.addEventListener("error", () => showFrontendAssetFailure(this, "styles",
        "The panel stylesheet could not load. The panel remains usable with limited styling."));
      this.shadowRoot.append(criticalStyle, stylesheet);
    }
    this._eocColdLifecycleMarks = new Set();
    this._markColdLifecycle("constructed");
    const route = routeFromPath(window.location.pathname);
    this._page = route.page;
    this._subsection = route.section;
    this._data = null;
    this._result = null;
    this._busy = false;
    this._query = "";
    this._memoryKind = "persistent";
    this._showEmptyScopes = false;
    this._confirmResolver = null;
    this._configDirty = false;
    this._configData = null;
    this._draft = null;
    this._cleanConfigSnapshots = new Map();
    this._draftTitle = null;
    this._draftAgentId = null;
    this._sectionCache = new Map();
    this._eocSectionCacheTimes = new Map();
    this._scopeCatalogCache = new Map();
    this._scopeCatalogVisitKey = null;
    this._baseScopes = [];
    this._serviceCatalog = null;
    this._serviceCatalogPromise = null;
    this._loadToken = 0;
    this._cacheGeneration = 0;
    this._eocScopeCatalogTimes = new Map();
    this._eocInPlaceRequestRuleSearch = true;
    this._configSearchQuery = "";
    this._settingsSearchQuery = "";
    this._guideQuery = "";

  }

  _markColdLifecycle(name, detail = null) {
    const api = performanceApi();
    if (!api || !name || this._eocColdLifecycleMarks?.has(name)) return false;
    this._eocColdLifecycleMarks ||= new Set();
    this._eocColdLifecycleMarks.add(name);
    try {
      const mark = `${COLD_MARK_PREFIX}:${name}`;
      if (detail == null) api.mark(mark);
      else api.mark(mark, {detail});
      return true;
    } catch (_err) {
      return false;
    }
  }

  get hass() { return this._hass; }

  get narrow() { return this._narrow ?? false; }

  set narrow(value) {
    this._narrow = value;
    this._syncHaSidebar();
  }

  _syncHaSidebar() {
    const hass = this._hass;
    this.toggleAttribute?.("data-ha-sidebar", Boolean(hass && !hass.kioskMode
      && !hass.auth?.external?.config?.hasSidebar && (this.narrow || hass.dockedSidebar === "always_hidden")));
  }

  get _eocAuthenticationGeneration() { return this._eocAuthentication?.generation || 0; }

  set hass(value) {
    const userId = value.user?.id;
    const previousUser = this._eocAuthentication ? this._eocAuthentication.userId : this._hass?.user?.id;
    const changed = previousUser != null && previousUser !== userId;
    const previousAdmin = this._eocObservedAdmin;
    const observedAdmin = value.user?.is_admin;
    if (changed || typeof observedAdmin === "boolean") this._eocObservedAdmin = observedAdmin;
    if (!this._eocAuthentication || previousUser !== userId) {
      // Keep the observed identity with its generation: HA payloads can reuse
      // and mutate the same user object before invoking this setter again.
      this._eocAuthentication = {userId, generation:this._eocAuthenticationGeneration + (changed ? 1 : 0)};
    }
    if (changed) {
      // Retire outstanding reads and model preparation as well as mutations.
      // These are operation lifetimes; keep authored drafts and their recovery
      // baselines intact across a temporary authentication transition.
      this._eocInterruptedCatalogue ||= Boolean(this._eocCatalogBootstrap?.pending);
      this._eocInterruptedRead ||= this._hasInterruptedRead();
      this._retirePanelReads();
      this._resolveConfirm(false);
      pauseLiveStatus(this);
      stopDraftRecovery(this);
      getRouteFeature("status")?.retireDiagnostics(this);
      getRouteFeature("usage-maintenance/diagnostics")?.stopDiagnosticsWatch(this);
    }
    const wasBlocked = this._eocPresentationBlocked;
    this._hass = value;
    this._syncHaSidebar();
    updateAuthenticationPresentation(this, previousUser);
    const downgrade = observedAdmin === false && this._data?.is_admin === true;
    const upgrade = !changed && previousAdmin === false && observedAdmin === true && this._data?.is_admin === false;
    const access = this._eocAssistantAccess;
    const reversed = access && access.userId === userId && typeof observedAdmin === "boolean"
      && access.admin !== observedAdmin;
    const refreshRole = !this._eocPresentationBlocked && (downgrade || upgrade || reversed);
    if (refreshRole) {
      this._eocAssistantAccess = {userId, admin:observedAdmin};
      if (downgrade) {
        this._retirePermissionPresentation();
        this._data = {...this._data, is_admin: false, scopes: []};
        this._baseScopes = [];
        this._scopeCatalogCache.clear();
        this._eocScopeCatalogTimes.clear();
      }
      this._refreshAssistantAccess();
    }
    if (wasBlocked && !this._eocPresentationBlocked) {
      resumeLiveStatus(this);
      if (this._data && this.isConnected !== false) {
        if (this._eocAssistantAccess && this._eocAssistantAccess.userId === userId) this._refreshAssistantAccess();
        else if (!refreshRole && (this._eocInterruptedRead || this._eocInterruptedCatalogue)) this._resumePanelReads(this._eocInterruptedCatalogue);
        else restorePanelDrafts(this);
      } else this._eocCatalogBootstrap = null;
      this._eocInterruptedCatalogue = this._eocInterruptedRead = false;
      getRouteFeature("usage-maintenance/diagnostics")?.enhanceDiagnostics(this);
    }
    this.style.colorScheme = value.themes?.darkMode ? "dark" : "light";
    this.shadowRoot?.querySelectorAll("ha-selector, ha-entity-picker, ha-user-picker, ha-yaml-editor").forEach(element => {
      try {
        element.hass = value;
        element.removeAttribute?.("data-eoc-ha-context-error");
      } catch (error) {
        if (!element.hasAttribute?.("data-eoc-ha-context-error")) {
          element.setAttribute?.("data-eoc-ha-context-error", "");
          this._toast?.("A Home Assistant editor could not update. The other panel controls remain available.", true);
          console.warn("Unable to update Home Assistant editor", element.localName, error);
        }
      }
    });
    this._loadInitialAgents();
    retryPageSaveReadsOnTransport(this);
  }

  _hasInterruptedRead() {
    return Boolean(this._busy || this._eocSectionRead || this._eocOverviewDetailState?.remaining.size
      || this._eocLiveMetadataPending?.size
      || Object.values(this._result?.loading || this._contentData?.loading || {}).some(Boolean));
  }

  _retirePanelReads({catalogue = true, model = true} = {}) {
    ++this._loadToken;
    if (catalogue) this._eocCatalogReadSequence = (this._eocCatalogReadSequence || 0) + 1;
    if (model) this._eocModelChangeToken = (this._eocModelChangeToken || 0) + 1;
    this._eocViewAssetToken = (this._eocViewAssetToken || 0) + 1;
    this._eocBroadcastReadToken = (this._eocBroadcastReadToken || 0) + 1;
    this._eocPendingRouteReads?.clear();
    this._pendingSettingFocus = this._eocNavigationFocus = null;
    this._eocOverviewDetailState = null;
    this._eocLiveMetadataPending?.clear();
    discardStoredConfigurationPrefetch(this, "panel-retired");
    syncConversationSearchOwner(this);
  }

  _refreshAssistantAccess() {
    const access = this._eocAssistantAccess;
    if (!access || access.userId !== this.hass?.user?.id || this._eocPresentationBlocked
        || this.isConnected === false || access.pending?.()) return;
    const authenticated = captureAuthentication(this);
    access.pending = authenticated;
    access.failed = false;
    this._render();
    const settle = () => {
      if (access.pending !== authenticated) return;
      access.pending = null;
      if (!authenticated() || this.isConnected === false) return;
      if (this._eocAssistantAccess === access) access.failed = true;
      if (this._eocAssistantAccess === access || !this._eocAssistantAccess) this._render();
    };
    void this._loadAgents(this._agentId, null, null, {preserveAuthoringOnFailure:true}).then(settle, settle);
  }

  _resumePanelReads(refreshCatalogue = false) {
    if (this._eocPresentationBlocked || this.isConnected === false) return;
    const authenticated = captureAuthentication(this);
    const resume = async () => {
      const token = this._loadToken;
      if (refreshCatalogue) {
        const accepted = await this._loadAgents(this._agentId, null, null, {preserveAuthoringOnFailure: true});
        if (!accepted || token !== this._loadToken) return;
      }
      if (authenticated() && this.isConnected !== false) await this._loadSection(true);
    };
    void resume().catch(error => {
      if (!authenticated() || this.isConnected === false) return;
      this._error = error.message || String(error);
      this._busy = false;
      this._render();
    });
  }

  _retainRecoveryCopy(agent, kind, values) { return retainRecoveryCopy(this, agent, kind, values); }
  _visibleRecoveryCopies() { return visibleRecoveryCopies(this); }
  _dismissRecoveryCopy(id) { return dismissRecoveryCopy(this, id); }

  _retirePermissionPresentation() {
    const agent = this._selectedAgent();
    if (this._data?.is_admin === true && agent && !this._eocRemovedAssistant) {
      const editors = [...(this.shadowRoot?.querySelectorAll?.('dialog[open]:not(#confirm-dialog)') || [])]
        .filter(dialog => !dialog.querySelector('input[type=password]'))
        .map(dialog => ({id: dialog.id, values: dialogState(dialog)})).filter(editor => editor.values);
      if (editors.length) this._retainRecoveryCopy(agent, "permission", editors);
    }
    this._eocAuthentication = {userId: this.hass?.user?.id, generation: this._eocAuthenticationGeneration + 1};
    this._resolveConfirm(false);
    this._retirePanelReads({catalogue: false});
    stopLiveStatus(this);
    stopDraftRecovery(this);
    this._cacheGeneration++;
    this._sectionCache.clear();
    this._eocSectionCacheTimes.clear();
    this._cleanConfigSnapshots.clear();
    this._eocLiveMetadataCache?.clear();
    this._eocLiveMetadataErrors?.clear();
    this._configDataStale = true;
    this._settingsSearchConfig = null;
    this._settingsSearchConfigError = null;
    this._modelCatalogData = null;
    this.shadowRoot?.querySelector?.("#eoc-dialog-host")?.replaceChildren();
    this.shadowRoot?.querySelectorAll?.("dialog[data-eoc-recovered-editor]").forEach(dialog => dialog.remove());
    this._eocDialogMarkup = null;
    this._result = this._contentData = null;
    this._busy = false;
    this._error = null;
  }

  _loadInitialAgents(retry = false) {
    // HA can assign hass before appending an already-defined custom panel.
    // Schedule cold work only once connected; publication remains owner-gated.
    if (this.isConnected === false || !this._hass || this._eocPresentationBlocked) return;
    const user = this._hass.user?.id;
    const previous = this._eocCatalogBootstrap;
    const resolved = previous?.pending && previous.user == null && user != null;
    if (this._data && !retry && !resolved) return;
    if (previous && previous.user === user && (!retry || previous.pending)) return;
    this._interruptInitialAgents();
    const attempt = {user, pending:true};
    this._eocCatalogBootstrap = attempt;
    this._error = null;
    this._busy = true;
    this._render();
    // A newly available user requires a new owned read, never adoption of the
    // old unknown-user result. Keep this attempt after failure as well: normal
    // HA state updates must not become an unbounded catalog retry loop.
    void Promise.resolve(this._loadAgents()).finally(() => {attempt.pending = false;});
  }

  _interruptInitialAgents() {
    if (!this._eocCatalogBootstrap?.pending) return;
    this._eocCatalogBootstrap.interrupted = true;
    // Retire both page data and lazy presentation from the interrupted attempt.
    // Its catalogue may already exist while its initial page is still pending.
    ++this._loadToken;
    this._eocViewAssetToken = (this._eocViewAssetToken || 0) + 1;
  }

  set route(value) {
    this._route = value;
    const route = routeFromPath(window.location.pathname);
    if (route.page !== this._page || route.section !== this._subsection) void this._syncRouteFromLocation();
    else if (!this.shadowRoot.querySelector("[data-eoc-persistent-shell]")) this._render();
  }

  connectedCallback() {
    // Home Assistant custom panels scroll in the document. Reserve its gutter
    // for the lifetime of this panel so routes of different heights line up.
    if (this.parentElement?.localName === "ha-panel-custom") {
      const style = this.ownerDocument.createElement("style");
      style.textContent = ":where(:root){scrollbar-gutter:stable}";
      this.ownerDocument.head.append(style);
      this._eocGutterStyle = style;
    }
    const retry = Boolean(this._eocCatalogBootstrap?.interrupted);
    this._eocCatalogBootstrap = null;
    this._markColdLifecycle("connected");
    bindManagementNavigation(this);
    // Home Assistant can assign properties before custom-element upgrade. Replay
    // own properties so the class setters receive the values after definition.
    for (const name of ["narrow", "hass", "route"]) {
      if (!Object.prototype.hasOwnProperty.call(this, name)) continue;
      const value = this[name];
      delete this[name];
      this[name] = value;
    }
    bindStateSafety(this);
    bindPanelDialogs(this);
    bindSingleRequestSave(this);
    bindFrontendCorrectness(this);
    bindPageDrafts(this);
    bindConfigurationClarity(this);
    this._bindSettingsSearchLazyLoad();
    this._bindRouteAssetWarmup();
    if (this._viewKey() === "usage-maintenance/diagnostics") {
      getRouteFeature("usage-maintenance/diagnostics")?.enhanceDiagnostics(this);
    }
    this._eocPendingModelPreparation?.resumeIfIdle?.({reconnect:true});
    if (this._eocReconnect && this._data) {
      this._eocReconnect = false;
      resumeLiveStatus(this);
      if (this._eocAssistantAccess && this._eocReconnectRead) this._refreshAssistantAccess();
      else if (this._eocReconnectRead) this._resumePanelReads(retry);
      else {
        this._render();
        restorePanelDrafts(this);
      }
    } else this._loadInitialAgents(retry);
  }

  disconnectedCallback() {
    observeTable(this, null);
    this._eocGutterStyle?.remove();
    this._eocGutterStyle = null;
    this._interruptInitialAgents();
    this._eocReconnect = Boolean(this._data);
    this._eocReconnectRead = this._hasInterruptedRead() || Boolean(this._eocAssistantAccess?.pending);
    if (this._eocAssistantAccess) this._eocAssistantAccess.pending = null;
    this._retirePanelReads({model: false});
    this._resolveConfirm(false);
    retainPanelDrafts(this);
    stopDraftRecovery(this);
    this._eocNavigationCleanup?.();
    pauseLiveStatus(this);
    getRouteFeature("status")?.retireDiagnostics(this);
    getRouteFeature("usage-maintenance/diagnostics")?.stopDiagnosticsWatch(this);
    cleanupStateSafety(this);
  }

  _warmNavigationTarget(target) {
    const page = target?.dataset?.page || this._page;
    const subsection = target?.dataset?.subsection
      || (target?.dataset?.page ? this._visibleSubsections(page)[0]?.id || null : null);
    const view = this._viewKey(page, subsection);
    warmRouteAsset(view);
  }

  _currentRouteUsableForSpeculation() {
    return !!this._data && !this._busy && !this._error
      && this._eocRenderedRoute === `${this._agentId}|${this._viewKey()}`
      && this._eocRenderedFeatureReady
      && !this.shadowRoot.querySelector("[data-eoc-main][aria-busy='true']");
  }

  _bindSettingsSearchLazyLoad() {
    const root = this.shadowRoot;
    if (!root || root.__eocSettingsSearchLazyBound) return;
    root.__eocSettingsSearchLazyBound = true;
    // A newer interaction owns focus even if the old route is still loading
    // or its destination focus has already been queued for the next frame.
    const cancelFocus = () => {
      this._pendingSettingFocus = this._eocNavigationFocus = null;
    };
    for (const type of ["pointerdown", "keydown", "input"]) {
      root.addEventListener(type, cancelFocus, true);
    }
    const load = (event) => {
      const input = event.target?.closest?.("#settings-search");
      if (!input) return;
      if (event.type === "input") {
        this._settingsSearchQuery = input.value;
        if (navigationSearchModule || navigationSearchPromise) return;
      }
      void ensureNavigationSearchModule(this);
    };
    root.addEventListener("focusin", load, true);
    root.addEventListener("input", load, true);
  }

  _bindRouteAssetWarmup() {
    const root = this.shadowRoot;
    if (!root || root.__eocRouteAssetWarmupBound) return;
    root.__eocRouteAssetWarmupBound = true;
    let hoverTimer = null;
    let hoverTarget = null;
    const cancelHover = () => {
      if (hoverTimer !== null) clearTimeout(hoverTimer);
      hoverTimer = null;
      hoverTarget = null;
    };
    root.addEventListener("pointerover", (event) => {
      const target = event.target?.closest?.("[data-page],[data-subsection]");
      if (!target || target === hoverTarget) return;
      cancelHover();
      hoverTarget = target;
      hoverTimer = setTimeout(() => {
        hoverTimer = null;
        if (hoverTarget === target && this._currentRouteUsableForSpeculation()) this._warmNavigationTarget(target);
      }, 100);
    });
    root.addEventListener("pointerout", (event) => {
      const target = event.target?.closest?.("[data-page],[data-subsection]");
      if (target && target === hoverTarget && !target.contains(event.relatedTarget)) cancelHover();
    });
    root.addEventListener("focusin", (event) => {
      const target = event.target?.closest?.("[data-page],[data-subsection]");
      if (target) this._warmNavigationTarget(target);
    });
    root.addEventListener("pointerdown", (event) => {
      const target = event.target?.closest?.("[data-page],[data-subsection]");
      if (target) {
        cancelHover();
        this._warmNavigationTarget(target);
        prefetchIntentRead(this, this._navigationTargetView(target));
      }
    });
    root.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" && event.key !== " ") return;
      const target = event.target?.closest?.("[data-page],[data-subsection]");
      if (target) prefetchIntentRead(this, this._navigationTargetView(target));
    });
  }

  _navigationTargetView(target) {
    const page = target?.dataset?.page || this._page;
    const subsection = target?.dataset?.subsection
      || (target?.dataset?.page ? this._visibleSubsections(page)[0]?.id || null : null);
    return this._viewKey(page, subsection);
  }

  _setConfigDirty(value) {
    if (!value) {
      this._eocDirtyConfigKeys = new Set();
      this._configDirty = false;
      syncSharedConfigurationBar(this);
      return;
    }
    this._configDirty = true;
    if (this._eocDirtyConfigKeys instanceof Set) {
      const keys = this._eocDirtyConfigKeys;
      queueMicrotask(() => {
        // Clearing or transferring a draft replaces its key set. An older
        // callback must not mark the consumed source dirty again.
        if (this._eocDirtyConfigKeys !== keys || keys.size) return;
        const changed = rebuildConfigDirtyKeys(this);
        const dirty = changed.size > 0;
        const wasDirty = Boolean(this._configDirty);
        this._configDirty = dirty;
        if (wasDirty && !dirty) this._render();
      });
    }
  }

  _clearConfigDraft() {
    clearVoiceMappingDraft(this);
    this._eocDraftGeneration = (this._eocDraftGeneration || 0) + 1;
    // Model work belongs to this draft owner. A new assistant or explicitly
    // replaced configuration must not inherit its intent or choice revision.
    this._eocModelChangeToken = (this._eocModelChangeToken || 0) + 1;
    this._eocPendingModelPreparation = null;
    this._eocModelIntent = null;
    this._eocReasoningChoiceRevision = 0;
    this._eocAcknowledgedConfiguration = null;
    this._eocRecoverySubmission = null;
    this._eocRestoredConfiguration = null;
    this._eocConfigurationConflictFields = null;
    this._setConfigDirty(false);
    this._configData = null;
    this._configDataStale = false;
    this._draft = null;
    this._draftTitle = null;
    this._draftAgentId = null;
    this._configSearchQuery = "";
    this._clearSearchData();
  }

  _clearSearchData() {
    this._settingsSearchConfig = null;
    this._settingsSearchConfigAgentId = null;
    this._settingsSearchConfigLoadedAt = null;
    this._settingsSearchConfigError = null;
    this._settingsSearchConfigErrorAgentId = null;
  }

  _configurationSnapshotKey(agentId = this._agentId, projection = "full") {
    const agent = this._data?.agents?.find((item) => item.subentry_id === agentId);
    return agent ? `${agent.entry_id}|${agentId}|${projection}` : null;
  }

  _rememberCleanConfiguration(configData, agentId = this._agentId) {
    if (!configData?.config || configData.revision == null) return;
    const projection = configData.projection === "retention" ? "retention" : "full";
    const key = this._configurationSnapshotKey(agentId, projection);
    if (key) this._cleanConfigSnapshots.set(key, {result: configData, loadedAt: Date.now(), generation: this._cacheGeneration,
      catalogGeneration: configData.catalog_generation ?? this._eocCatalogGeneration ?? null,
      catalogVersion: configData.catalog_version ?? this._eocCatalogVersion ?? null});
  }

  _freshCleanConfiguration(agentId, projection) {
    const key = this._configurationSnapshotKey(agentId, projection);
    const cached = key ? this._cleanConfigSnapshots.get(key) : null;
    return cached?.result?.config && cached.result.revision != null
      && (cached.result.projection === "retention" ? "retention" : "full") === projection
      && cached.generation === this._cacheGeneration && cacheTimestampIsFresh(cached.loadedAt, CLEAN_CONFIG_TTL_MS)
      && (this._eocCatalogGeneration == null || cached.catalogGeneration === this._eocCatalogGeneration)
      && (this._eocCatalogVersion == null || cached.catalogVersion === this._eocCatalogVersion)
      ? cached.result : null;
  }

  _hydrateCleanConfiguration(view) {
    if (this._configDirty || !this._selectedAgent() || !this._isDraftView()
        || ["data-memory/conversations", "capabilities/request-rules", "usage-maintenance/backup-restore"].includes(view)) return false;
    const projection = view === "usage-maintenance/retention" ? "retention" : "full";
    const configData = this._freshCleanConfiguration(this._agentId, projection);
    if (!configData) return false;
    this._observeConfigurationRead(configData);
    this._configData = configData;
    this._configDataStale = false;
    this._draft = JSON.parse(JSON.stringify(configData.config));
    this._draftTitle = configData.title;
    this._draftAgentId = this._agentId;
    this._setConfigDirty(false);
    this._contentData = null;
    this._result = configData;
    this._error = null;
    this._busy = false;
    this._applyConfigurationLiveMetadata(view);
    return true;
  }

  _observeConfigurationRead(configData, options = {}) {
    const {fresh = false, previousTitle} = options;
    this._eocConfigurationReadEpoch = (this._eocConfigurationReadEpoch || 0) + 1;
    // Cached, prefetched and retention projections do not certify that a later
    // catalogue repair issue has cleared. Only a sequential full backend read
    // validates the complete Function/Group configuration.
    if (!fresh || configData?.projection === "retention"
        || !Array.isArray(configData?.config?.functions)
        || !Array.isArray(configData?.config?.function_groups)) return;
    const agent = this._selectedAgent();
    if (agent && Object.hasOwn(options, "previousTitle") && agent.title === previousTitle && typeof configData.title === "string") agent.title = configData.title;
    if (agent && typeof configData.config.read_only === "boolean") agent.read_only = configData.config.read_only;
    const existing = agent?.configuration_issue;
    if (!agent || (existing && existing.field !== "functions")) return;
    const repair = configData.function_repair;
    if (repair != null) {
      if (typeof repair !== "object" || Array.isArray(repair)
          || !Array.isArray(repair.invalid_tools) || !Array.isArray(repair.group_issues)
          || !Number.isInteger(repair.invalid_count) || repair.invalid_count < 0
          || typeof repair.tools_valid !== "boolean"
          || (repair.validation_error != null && typeof repair.validation_error !== "string")) return;
      const needsRepair = Boolean(repair.validation_error || repair.invalid_count || repair.invalid_tools.length || repair.group_issues.length);
      if (needsRepair) {
        agent.configuration_issue = {field:"functions", repairable:true,
          message:repair.validation_error || existing?.message || "Saved Function Tools need repair."};
        return;
      }
      if (!repair.tools_valid) return;
    }
    if (existing?.field === "functions") delete agent.configuration_issue;
  }

  _invalidateCleanConfiguration(agentId) {
    if (!agentId) return;
    if (agentId === this._draftAgentId) this._configDataStale = true;
    if (agentId === this._settingsSearchConfigAgentId || agentId === this._settingsSearchConfigErrorAgentId) {
      this._clearSearchData();
    }
    if (agentId === this._settingsSearchConfigRequest?.agentId) {
      this._settingsSearchConfigRequest = null;
    }
    for (const projection of ["full", "retention"]) {
      const key = this._configurationSnapshotKey(agentId, projection);
      if (key) this._cleanConfigSnapshots.delete(key);
    }
    if (agentId === this._agentId) {
      void navigationSearchModule?.ensureSearchConfiguration(this);
      this._eocLiveMetadataEpoch = (this._eocLiveMetadataEpoch || 0) + 1;
      this._eocLiveMetadataCache?.clear();
      this._eocLiveMetadataPending?.clear();
    } else {
      for (const records of [this._eocLiveMetadataCache, this._eocLiveMetadataPending]) {
        for (const [key, record] of records || []) if (record.agentId === agentId) records.delete(key);
      }
    }
  }

  _configurationDirtyDestinations() {
    return configurationDestinations(this);
  }

  _syncConfigDirty() {
    const changed = rebuildConfigDirtyKeys(this);
    this._configDirty = changed.size > 0;
    return this._configDirty;
  }

  _captureDialogBaseline(dialog) {
    openDialogBaseline(this, dialog);
  }

  _confirmEditorClose(dialog) {
    return confirmDialogClose(this, dialog);
  }

  _confirmUnsavedNavigation(destination) {
    return confirmStateSafeNavigation(this, destination);
  }

  _syncRouteFromLocation() {
    // HA route notifications and popstate can describe the same transition.
    // Serialize them and reread the URL after any asynchronous discard prompt.
    if (this._routeSyncPromise) return this._routeSyncPromise;
    this._routeSyncPromise = Promise.resolve().then(async () => {
      while (true) {
        const path = window.location.pathname;
        if (path !== "/extended-openai" && !path.startsWith("/extended-openai/")) return;
        const route = routeFromPath(path);
        if (route.page === this._page && route.section === this._subsection) return;
        await this._handleRouteChange(route, false);
        if (path === window.location.pathname) return;
      }
    }).catch((error) => {
      this._error = error.message || String(error);
      this._render();
    }).finally(() => { this._routeSyncPromise = null; });
    return this._routeSyncPromise;
  }

  async _handleRouteChange(route, waitForLoad = true) {
    if (this.isConnected === false || this._eocPresentationBlocked) return;
    const authenticated = captureAuthentication(this);
    const destination = route.section ? `${route.page}/${route.section}` : route.page;
    const accepted = await confirmStateSafeNavigation(this, destination);
    if (this.isConnected === false || !authenticated()) return;
    if (!accepted) {
      history.pushState({}, "", routePath(this._page, this._subsection));
      return;
    }
    stopLiveStatus(this);
    this._page = route.page;
    this._subsection = route.section;
    this._pendingSettingFocus = this._eocNavigationFocus = null;
    this._query = "";
    this._result = null;
    if (this._hydrateCleanConfiguration(this._viewKey())) this._render();
    else showPendingDestination(this);
    const loading = this._loadSection();
    if (waitForLoad) await loading;
    else {
      // Serialize discard prompts, not network reads. A newer route must be
      // able to invalidate the old load token while its request is still pending.
      const loadToken = this._loadToken;
      void loading.catch((error) => {
        if (destination !== this._viewKey() || loadToken !== this._loadToken) return;
        this._busy = false;
        this._error = error.message || String(error);
        this._render();
      });
    }
  }

  _viewKey(page = this._page, subsection = this._subsection) {
    return subsection ? `${page}/${subsection}` : page;
  }

  _isDraftView(page = this._page, subsection = this._subsection) {
    if ((page === "data-memory" && subsection === "memory-settings") || (page === "capabilities" && subsection === "web-skills")) return this._data?.is_admin !== false;
    if (this._data && !this._data.is_admin) return false;
    return page === "assistant" ||
      (page === "capabilities" && ["home-assistant", "request-rules", "functions"].includes(subsection)) ||
      (page === "data-memory" && subsection === "conversations") ||
      (page === "usage-maintenance" && ["backup-restore", "retention"].includes(subsection));
  }

  _configSectionsForView() {
    return {
      "capabilities/home-assistant": ["local"],
      "capabilities/web-skills": ["capabilities"],
      "assistant/basics": ["general"],
      "assistant/model-responses": ["model"],
      "assistant/conversation": ["conversation", "context"],
      "assistant/prompt-context": ["prompt"],
      "assistant/voice": ["voice"],
      "assistant/speech": ["speech"],
      "assistant/advanced": ["capabilities"],
      "data-memory/conversations": ["archive"],
      "usage-maintenance/retention": ["retention"],
    }[this._viewKey()] || [];
  }

  _configurationActions() {
    return this._data?.is_admin === true && this._selectedAgent() && !globalManagementView(this) ? renderConfigurationActions(this) : "";
  }

  _canAccessView(page, subsection = null) {
    if (this._eocPresentationBlocked) return false;
    if (page === "data-memory" && subsection === "memory-settings" && this._data?.is_admin === false) return false;
    if (this._data?.is_admin === false && isRestrictedManagementView(page, subsection)) return false;
    if (page === "capabilities" && subsection === "scheduled-actions") return this._data?.is_admin === true;
    if (page === "usage-maintenance" && subsection === "request-debug") return this._data?.is_admin === true;
    if (this._data?.is_admin !== false) return true;
    if (page === "assistant") return false;
    if (page === "capabilities" && subsection && subsection !== "guest-mode") return false;
    if (page === "usage-maintenance" && ["backup-restore", "retention"].includes(subsection)) return false;
    return true;
  }

  _enhanceSubsectionNavigation() {
    const root = this.shadowRoot;
    if (!root) return;
    const local = this._visibleSubsections();
    const topNav = root.querySelector(".top-nav");
    let nav = root.querySelector(".subsection-nav");
    const markup = local.length > 1
      ? local.map((item) => `<button type="button" data-subsection="${this._e(item.id)}" class="${item.id === this._subsection ? "active" : ""}" ${item.id === this._subsection ? 'aria-current="page"' : ""}>${this._e(item.label)}</button>`).join("")
      : "";
    if (!nav && topNav) {
      nav = document.createElement("nav");
      nav.className = "subsection-nav";
      topNav.after(nav);
    }
    if (nav && nav._eocMarkup !== markup) {
      const focused = nav.contains(root.activeElement) ? root.activeElement.dataset.subsection : null;
      nav.innerHTML = markup;
      nav._eocMarkup = markup;
      this._eocNavigationRevision = (this._eocNavigationRevision || 0) + 1;
      nav.hidden = !markup;
      nav.setAttribute("aria-label", `${pageMetadata(this._page).label} sections`);
      revealActiveSubsection(nav);
      if (focused && focused === this._subsection) {
        nav.querySelector('[aria-current="page"]')?.focus({preventScroll:true});
      }
    }
  }

  _visibleSubsections(page = this._page) {
    return pageMetadata(page).sections.filter((item) => this._canAccessView(page, item.id));
  }

  async _call(section, action, extra = {}) {
    if (this._eocPresentationBlocked) throw new Error("Home Assistant account changed. Reload settings for this account.");
    if (this._eocRemovedAssistant) throw new Error("Select an available assistant first.");
    if (this._data?.is_admin === false && ["configuration", "function_repair", "tools", "provider", "backup"].includes(section)) {
      throw new Error("Administrator permission is required.");
    }
    if (section === "usage" && action === "daily" && !extra.start_date && !extra.end_date) {
      const {loadUsageDaily} = await import("./usage-data.js");
      return loadUsageDaily(this, extra);
    }
    const guidanceCall = section === "configuration"
      && ["get", "validate", "update", "save"].includes(action);
    const guidanceAgentId = this._agentId;
    const owner = {...captureConfigurationOwner(this), readEpoch:this._eocConfigurationReadEpoch || 0};
    // A fresh list supersedes a previously tracked revision, unless navigation
    // or a newer read/mutation made that response obsolete while it was in flight.
    const ruleRead = section === "request_rules" && action === "list" ? {
      agentId: this._agentId,
      uncertainty: requestRuleUncertainty(this, owner),
      generation: this._cacheGeneration,
      mutationEpoch: this._eocRequestRuleMutationEpoch || 0,
      sequence: this._eocRequestRuleReadSequence = (this._eocRequestRuleReadSequence || 0) + 1,
    } : null;
    const guidanceRevision = guidanceCall
      ? (this._eocGuidanceCallRevision = (this._eocGuidanceCallRevision || 0) + 1)
      : null;

    let result;
    if (
      this._data?.is_admin === false
      && this._viewKey() === "overview"
      && section === "knowledge"
      && action === "list"
    ) {
      result = nonAdminOverviewKnowledgeSnapshot(this);
    } else {
      result = await this._callWithMutationSafety(section, action, extra);
    }

    const publish = () => {
      if (
        ruleRead
        && configurationSubmissionIsCurrent(this, owner)
        && ruleRead.agentId === this._agentId
        && ruleRead.generation === this._cacheGeneration
        && ruleRead.mutationEpoch === (this._eocRequestRuleMutationEpoch || 0)
        && ruleRead.sequence === this._eocRequestRuleReadSequence
        && result?.revision !== undefined
        && result?.revision !== null
      ) {
        this._eocRequestRuleRevision = {agentId: ruleRead.agentId, value: result.revision};
        // Only an admitted, complete authoritative read can settle uncertainty.
        // Epoch/sequence/owner checks above reject reads crossing a mutation;
        // the captured marker also prevents clearing a newer uncertain write.
        if (!this._eocRequestRuleMutationTail && Array.isArray(result.rules) && Array.isArray(result.groups)
            && result.defaults && Array.isArray(result.wording_groups)) {
          clearRequestRuleUncertainty(this, owner, ruleRead.uncertainty);
        }
      }
      if (
        guidanceCall
        && guidanceRevision === this._eocGuidanceCallRevision
        && configurationSubmissionIsCurrent(this, owner)
      ) {
        storeRuntimeGuidance(this, result, guidanceAgentId);
      }
    };
    if (mutationEffects(section, action)) processMutationResponse(result, publish);
    else publish();
    return result;
  }

  _callWithMutationSafety(section, action, extra = {}) {
    const effects = mutationEffects(section, action);
    if (!effects) return this._callCore(section, action, extra);

    this._pendingMutations ||= new Map();
    const owner = captureConfigurationOwner(this);
    const key = JSON.stringify([owner.userId, owner.entryId, owner.agentId, owner.draftGeneration, owner.authenticationGeneration, section, action, extra]);
    if (this._pendingMutations.has(key)) return this._pendingMutations.get(key);
    // Keep new writes out of the lane while its authoritative recovery read
    // is in flight. Writes already queued still check uncertainty at dispatch.
    const toolUncertainty = effects.revision === "tools" && functionUncertainty(this, owner);
    if (toolUncertainty) return Promise.reject(toolUncertainty);

    const mutationTrace = effects.revision === "tools" ? {
      id: ++functionMutationSequence,
      section,
      action,
      queuedAt: performanceNow(),
      status: "queued",
    } : null;
    const previous = effects.revision === "tools"
      ? (this._eocFunctionMutationTail || Promise.resolve())
      : effects.revision === "request_rules"
        ? (this._eocRequestRuleMutationTail || Promise.resolve())
        : Promise.resolve();
    const pending = previous.catch(() => {}).then(
      () => {
        if (this._eocPresentationBlocked || !configurationSubmissionIsCurrent(this, owner)) throw new Error("The selected assistant changed before the mutation started");
        if (mutationTrace) {
          mutationTrace.startedAt = performanceNow();
          mutationTrace.queueWaitMs = mutationTrace.startedAt - mutationTrace.queuedAt;
          mutationTrace.status = "running";
        }
        // Resolve implicit Function Tool revisions only after this serialized
        // operation reaches the head of the queue. Explicit caller revisions
        // remain concurrency guards and must never be rewritten.
        // An indexed repair always requires the revision of the confirmed card.
        let payload = effects.revision === "tools"
          && !(section === "function_repair" && action === "delete_one")
          && extra.revision === undefined
          && typeof this._configData?.revision === "string"
          ? {...extra, revision: this._configData.revision}
          : extra;
        if (
          effects.revision === "request_rules"
          && extra.revision === undefined
        ) {
          const trackedRevision = this._eocRequestRuleRevision;
          const revision = trackedRevision?.agentId === this._agentId
            ? trackedRevision.value
            : this._result?.revision;
          if (revision !== undefined && revision !== null) payload = {...extra, revision};
        }
        return this._runAgentMutation(section, action, payload, mutationTrace);
      },
    );
    const tracked = pending.finally(() => {
      this._pendingMutations.delete(key);
      if (this._eocFunctionMutationTail === tracked) this._eocFunctionMutationTail = null;
      if (this._eocRequestRuleMutationTail === tracked) this._eocRequestRuleMutationTail = null;
      if (mutationTrace) {
        mutationTrace.tailReleasedAt = performanceNow();
        mutationTrace.totalUntilTailReleaseMs = mutationTrace.tailReleasedAt - mutationTrace.queuedAt;
        this._eocFunctionMutationDiagnostics ||= [];
        this._eocFunctionMutationDiagnostics.push(mutationTrace);
        if (this._eocFunctionMutationDiagnostics.length > 50) {
          this._eocFunctionMutationDiagnostics.shift();
        }
      }
    });
    if (effects.revision === "tools") this._eocFunctionMutationTail = tracked;
    if (effects.revision === "request_rules") this._eocRequestRuleMutationTail = tracked;
    this._pendingMutations.set(key, tracked);
    return tracked;
  }

  async _runAgentMutation(section, action, extra, mutationTrace = null) {
    const toolMutation = mutationEffects(section, action)?.revision === "tools";
    const ruleMutation = mutationEffects(section, action)?.revision === "request_rules";
    const agentId = this._agentId;
    const previousRuleRevision = ruleMutation ? (this._eocRequestRuleRevision?.agentId === agentId
      ? this._eocRequestRuleRevision.value : this._result?.revision) : null;
    const owner = {...captureConfigurationOwner(this), readEpoch:this._eocConfigurationReadEpoch || 0};
    if (ruleMutation) this._eocRequestRuleMutationEpoch = (this._eocRequestRuleMutationEpoch || 0) + 1;
    this._eocAgentMutations = Number(this._eocAgentMutations || 0) + 1;
    syncAgentPicker(this);
    if (toolMutation) this._eocFunctionMutationEpoch = (this._eocFunctionMutationEpoch || 0) + 1;
    let result;
    try {
      if (toolMutation && functionUncertainty(this, owner)) throw functionUncertainty(this, owner);
      // Validate before revision adoption or releasing the serialized write lane.
      // A queued mutation must not dispatch against an uncertain predecessor.
      if (ruleMutation && requestRuleUncertainty(this, owner)) throw requestRuleUncertainty(this, owner);
      result = await this._callCore(section, action, extra, mutationTrace);
      if (ruleMutation) requireRequestRuleAcknowledgement(action, result, extra.rule_id);
      if (section === "function_repair" && action === "delete_one") {
        requireFunctionAcknowledgement({
          revision:result?.revision, functions:result?.config?.functions, function_groups:result?.config?.function_groups,
        });
        requireMutationAcknowledgement(Array.isArray(result?.function_repair?.invalid_tools), "deleting the Function Tool");
      } else if (toolMutation) {
        requireFunctionAcknowledgement(result, section === "function_repair" && action === "save_groups");
      }
      processMutationResponse(result, () => this._applyToolRevision(section, action, result, owner));
      if (
        ruleMutation
        && configurationSubmissionIsCurrent(this, owner)
        && result?.revision !== undefined
        && result?.revision !== null
        && (this._eocRequestRuleRevision?.agentId !== agentId
          || [previousRuleRevision, result.revision].includes(this._eocRequestRuleRevision.value))
      ) {
        this._eocRequestRuleRevision = {agentId, value: result.revision};
      }
      if (mutationTrace) mutationTrace.status = "fulfilled";
      return result;
    } catch (err) {
      if (ruleMutation) markUncertainRuleMutation(this, owner, err);
      if (toolMutation) markFunctionUncertainty(this, owner, err);
      if (mutationTrace) {
        mutationTrace.status = "rejected";
        mutationTrace.error = err?.message || String(err);
      }
      throw err;
    } finally {
      // Reads begun during the mutation must not overwrite its acknowledgement.
      if (ruleMutation) this._eocRequestRuleMutationEpoch += 1;
      if (toolMutation) this._eocFunctionMutationEpoch += 1;
      this._eocAgentMutations = Math.max(0, Number(this._eocAgentMutations || 1) - 1);
      if (result) processMutationResponse(result, () => syncAgentPicker(this));
      else syncAgentPicker(this);
    }
  }

  _applyToolRevision(section, action, result, owner) {
    if (
      mutationEffects(section, action)?.revision === "tools"
      && configurationSubmissionIsCurrent(this, owner)
      && !configurationReadOvertookSubmission(this, owner)
      && result?.valid !== false
      && typeof result?.revision === "string"
      && this._configData
    ) {
      this._configData = {...this._configData, revision: result.revision};
    }
  }

  _callCore(section, action, extra = {}, mutationTrace = null) {
    // Configuration remains editable even when persisted Function Tools need repair.
    const issue = this._selectedAgent()?.configuration_issue;
    if (section === "configuration" && issue?.field === "functions" && issue.repairable === true) {
      const repairAction = {validate:"configuration_validate", save:"configuration_save", update:"configuration_save"}[action];
      if (repairAction) return this._request("function_repair", repairAction, extra, mutationTrace);
    }
    let payload = extra;
    if (section === "guest_mode" && action === "update") {
      payload = {...extra};
      for (const key of ["active_from", "active_until"]) {
        if (payload[key] && !Object.hasOwn(payload.local_times || {}, key)) payload[key] = normalizeGuestModeTimestamp(payload[key]);
      }
    }
    return this._request(section, action, payload, mutationTrace);
  }

  async _request(section, action, extra = {}, mutationTrace = null) {
    if (!this._hass) return null;
    const agent = this._selectedAgent();
    const requestTrace = {
      section,
      action,
      view: this._viewKey?.() || null,
      sentAt: performanceNow(),
      mutationId: mutationTrace?.id || null,
    };
    if (mutationTrace) mutationTrace.wsSentAt = requestTrace.sentAt;
    try {
      const send = () => this._hass.callWS({
        type: WS_TYPE,
        section,
        action,
        ...(agent ? { entry_id: agent.entry_id, subentry_id: agent.subentry_id } : {}),
        ...extra,
      });
      const result = await (mutationEffects(section, action) ? callMutation(send) : send());
      requestTrace.responseAt = performanceNow();
      requestTrace.durationMs = requestTrace.responseAt - requestTrace.sentAt;
      requestTrace.status = "fulfilled";
      if (mutationTrace) {
        mutationTrace.wsResponseAt = requestTrace.responseAt;
        mutationTrace.wsDurationMs = requestTrace.durationMs;
        mutationTrace.backend = result?._performance || null;
        if (result && typeof result === "object") functionMutationResults.set(result, mutationTrace);
      }
      const invalidationStarted = performanceNow();
      const process = () => {
        const configurationSave = (section === "configuration" && action === "save")
          || (section === "function_repair" && action === "configuration_save");
        // These endpoints return validation errors before writing. A rejected
        // save must leave reads of the committed configuration current.
        if (configurationSave && result?.valid === false) return;
        const usageRetentionWrite = configurationSave && result?.valid === true
          && USAGE_RETENTION_FIELDS.some(key => Object.hasOwn(extra.config || {}, key));
        this._invalidateAfterMutation(agent?.subentry_id, section, action, usageRetentionWrite);
        pruneCacheTimes(this);
      };
      if (mutationEffects(section, action)) processMutationResponse(result, process);
      else process();
      requestTrace.invalidationMs = performanceNow() - invalidationStarted;
      if (mutationTrace) mutationTrace.invalidationMs = requestTrace.invalidationMs;
      return result;
    } catch (err) {
      requestTrace.responseAt = performanceNow();
      requestTrace.durationMs = requestTrace.responseAt - requestTrace.sentAt;
      requestTrace.status = "rejected";
      if (mutationTrace) {
        mutationTrace.wsResponseAt = requestTrace.responseAt;
        mutationTrace.wsDurationMs = requestTrace.durationMs;
      }
      if (["uncertain", "committed"].includes(err?.mutationOutcome)) requestTrace.status = err.mutationOutcome;
      throw err;
    } finally {
      this._eocRequestDiagnostics ||= [];
      this._eocRequestDiagnostics.push(requestTrace);
      if (this._eocRequestDiagnostics.length > 100) this._eocRequestDiagnostics.shift();
    }
  }

  _recordFunctionMutationUi(result, detail) {
    if (!result || typeof result !== "object") return;
    const trace = functionMutationResults.get(result);
    if (!trace) return;
    trace.ui = {...detail, completedAt: performanceNow()};
  }

  _invalidateAfterMutation(agentId, section, action, usageRetentionWrite = false) {
    const effects = mutationEffects(section, action);
    const currentAgent = agentId === this._agentId || effects?.global === true;
    if (agentId && effects?.configuration) {
      this._invalidateCleanConfiguration(agentId);
    }
    if (agentId && (effects?.usageWindows || usageRetentionWrite)) {
      if (agentId === this._agentId) this._usageWindowGeneration = (this._usageWindowGeneration || 0) + 1;
      invalidateUsageWindows(this, agentId);
    }
    if (agentId && effects) {
      if (currentAgent) this._cacheGeneration += 1;
      this._sectionCache.delete(`${agentId}|overview`);
      this._eocSectionCacheTimes.delete(`${agentId}|overview`);
      if (currentAgent) this._eocPendingRouteReads?.clear();
      else for (const key of this._eocPendingRouteReads?.keys() || []) {
        if (key.split("|")[1] === agentId) this._eocPendingRouteReads.delete(key);
      }
      if (effects.global) {
        for (const key of this._sectionCache.keys()) if (key.endsWith("|overview")) {
          this._sectionCache.delete(key);
          this._eocSectionCacheTimes.delete(key);
        }
      }
      if (this._eocStoredConfigPrefetch?.subentryId === agentId) discardStoredConfigurationPrefetch(this, "agent-mutated");
    }
    if (agentId && effects?.restore) {
      if (currentAgent) this._cacheGeneration += 1;
      if (currentAgent) this._usageWindowGeneration = (this._usageWindowGeneration || 0) + 1;
      const prefix = `${agentId}|`;
      for (const key of this._sectionCache.keys()) if (key.startsWith(prefix)) this._sectionCache.delete(key);
      for (const key of this._eocSectionCacheTimes.keys()) if (key.startsWith(prefix)) this._eocSectionCacheTimes.delete(key);
      for (const key of this._scopeCatalogCache.keys()) if (key.startsWith(prefix)) this._scopeCatalogCache.delete(key);
      if (this._scopeCatalogVisitKey?.startsWith(prefix)) this._scopeCatalogVisitKey = null;
    } else {
      if (agentId && (effects?.collectionView || effects?.scopeCatalog)) {
        if (currentAgent) this._cacheGeneration += 1;
        const prefix = `${agentId}|`;
        const view = effects.collectionView;
        if (view) {
          this._sectionCache.delete(`${prefix}${view}`);
          this._eocSectionCacheTimes.delete(`${prefix}${view}`);
        }
        if (effects.scopeCatalog) {
          for (const key of this._scopeCatalogCache.keys()) {
            if (key.startsWith(prefix)) this._scopeCatalogCache.delete(key);
          }
          if (this._scopeCatalogVisitKey?.startsWith(prefix)) this._scopeCatalogVisitKey = null;
        }
      }
    }

    if (agentId && effects?.requestRules) {
      const key = `${agentId}|${REQUEST_RULE_CACHE_KEY}`;
      this._sectionCache?.delete(key);
      this._eocSectionCacheTimes?.delete(key);
    }
  }

  _sectionCacheKey(view = this._viewKey()) {
    const agentId = this._agentId;
    if (!agentId) return null;
    if (view === "usage-maintenance/usage") return `${agentId}|${view}|${this._usageHistoryWindow || "30"}`;
    if (["overview", "capabilities/request-rules", "data-memory/knowledge", "usage-maintenance/usage"].includes(view)) return `${agentId}|${view}`;
    return null;
  }

  _scopeCatalogKind(view = this._viewKey()) {
    if (view === "data-memory/conversations") return "archive";
    if (view === "data-memory/memories") return this._memoryKind === "temporary" ? "temporary" : "memory";
    return null;
  }

  _scopeCatalogKey(view = this._viewKey(), agentId = this._agentId) {
    const kind = this._scopeCatalogKind(view);
    if (!agentId || !kind) return null;
    return `${agentId}|scopes|${kind}`;
  }

  _prepareScopeCatalogVisit(view) {
    const key = this._scopeCatalogKey(view);
    this._scopeCatalogVisitKey = key;
    return key;
  }

  _applyScopes(scopes) {
    this._data.scopes = scopes || [];
    const current = this._data.scopes.find((scope) => scope.is_current_user);
    if (!this._data.scopes.some((scope) => scope.scope_id === this._scopeId)) {
      this._scopeId = current?.scope_id || this._data.scopes[0]?.scope_id;
      if (this._viewKey?.() === "data-memory/conversations") syncConversationSearchOwner(this);
    }
  }

  async _loadServiceCatalog() {
    if (this._serviceCatalog) return this._serviceCatalog;
    if (!this._serviceCatalogPromise) {
      this._serviceCatalogPromise = this._call("service_catalog", "get")
        .then((response) => {
          this._serviceCatalog = response?.services || {};
          return this._serviceCatalog;
        })
        .finally(() => { this._serviceCatalogPromise = null; });
    }
    return this._serviceCatalogPromise;
  }

  async _loadAgents(selectedId = null, owner = null, selectionIntent = null, {preserveAuthoringOnFailure = false} = {}) {
    const context=captureCatalogLoad(this,owner,selectionIntent);
    this._agentCatalogRetry = null;
    this._markColdLifecycle("agents-start");
    try {
      await loadAgentsWithOverviewPrefetch(this, selectedId, owner, context);
      restorePanelDrafts(this);
      this._markColdLifecycle("agents-complete", {status: "fulfilled"});
      return context.acceptedRead || null;
    } catch (err) {
      this._markColdLifecycle("agents-complete", {status: "rejected"});
      // Import recovery keeps an unsubmitted source visible while its next
      // preview remains blocked. Let that caller present the failed read.
      if (preserveAuthoringOnFailure) throw err;
      if (!catalogFailureIsCurrent(this,context)) return;
      if (!context.acceptedRead) this._agentCatalogRetry = {context, selectedId};
      // Failed catalogue reads cannot validate the owner of a mounted editor.
      // Close it so the failure can render and stale drafts cannot be submitted.
      this.shadowRoot?.querySelectorAll("dialog[open]").forEach(dialog => dialog.close());
      this._memoryEditorAgent = null;
      this._memoryEditorScope = null;
      this._busy = false;
      this._error = err.message || String(err);
      this._render();
      return null;
    }
  }

  async _loadScopes(scopeCatalogKey, scopeKind = this._scopeCatalogKind()) {
    if (!this._selectedAgent() || !scopeCatalogKey || !scopeKind) return;
    const agentId = this._agentId;
    const loadedAt = this._eocScopeCatalogTimes.get(scopeCatalogKey);
    if (!cacheTimestampIsFresh(loadedAt, SCOPE_CACHE_TTL_MS)) {
      this._scopeCatalogCache.delete(scopeCatalogKey);
      this._eocScopeCatalogTimes.delete(scopeCatalogKey);
    }
    if (this._scopeCatalogCache.has(scopeCatalogKey)) {
      this._applyScopes(this._scopeCatalogCache.get(scopeCatalogKey));
      return;
    }
    const generation = this._cacheGeneration;
    const loadToken = this._loadToken;
    const response = await this._call("scopes", "catalog", {scope_kind: scopeKind});
    const scopes = response.scopes || [];
    if (scopeCatalogKey !== this._scopeCatalogVisitKey || agentId !== this._agentId
        || generation !== this._cacheGeneration || loadToken !== this._loadToken) return;
    this._scopeCatalogCache.set(scopeCatalogKey, scopes);
    this._eocScopeCatalogTimes.set(scopeCatalogKey, Date.now());
    this._applyScopes(scopes);
  }

  _selectedAgent() {
    return this._data?.agents?.find((item) => item.subentry_id === this._agentId);
  }

  async _loadSection(silent = false) {
    if (this._eocPresentationBlocked) return;
    if (!this._canAccessView(this._page, this._subsection) || this._eocRemovedAssistant) {
      ++this._loadToken;
      this._busy = false;
      this._render();
      return;
    }
    // Same-scope Memory refreshes keep their read-only collection on screen.
    // Scope/agent/kind changes still take the normal loading/replacement path.
    if (this._viewKey() === "data-memory/memories" && getRouteFeature("data-memory/memories")?.hasMemoryCollection(this)) silent = true;
    if (this._viewKey() === "data-memory/memories" && this._memoryKind === "temporary") ensureTemporaryScope(this);
    prepareMemoryBrowser(this);
    const pending = this._eocSectionRead = {};
    try {
      const value = await trackAsync(this, LOAD_MARK_PREFIX, () => loadRoute(this, silent));
      await getRouteFeature("memory-browser")?.finishMemoryBrowserLoad(this);
      restorePanelDrafts(this);
      return value;
    } finally { if (this._eocSectionRead === pending) this._eocSectionRead = null; }
  }

  async _loadSectionData(silent = false, {refreshOverview = false, configurationChanged = false} = {}) {
    if (!this._canAccessView(this._page, this._subsection) || this._eocRemovedAssistant) return;
    const view = this._viewKey();
    const loadToken = ++this._loadToken;
    // A cached visit may reuse the same select. Retire its pending choice
    // with the read, even if the old request never settles.
    if (view === "usage-maintenance/usage") {
      const selector = this.shadowRoot?.querySelector?.("#usage-window:disabled");
      if (selector) {
        selector.value = this._usageHistoryWindow || "30";
        selector.disabled = false;
      }
    }
    if (view === "overview" && refreshOverview && !configurationChanged) {
      this._eocOverviewBroadcastRefreshVisit = loadToken;
    }
    if (!this._selectedAgent()) {
      this._result = null;
      this._error = null;
      this._busy = false;
      return this._render();
    }
    const owner = captureConfigurationOwner(this);
    const ownsLoad = () => loadToken === this._loadToken && configurationSubmissionIsCurrent(this, owner);
    const cacheGeneration = this._cacheGeneration;
    const scopeCatalogKey = this._prepareScopeCatalogVisit(view);
    const pageRead = capturePageRead(this, view);
    let catalogueEpoch = this._eocModelCatalogueEpoch || 0;
    const configOnly = this._isDraftView() && view !== "data-memory/conversations" && !["capabilities/request-rules", "usage-maintenance/backup-restore"].includes(view);
    if (configOnly && this._hasConfigurationCatalogGeneration()) {
      try {
        if (!await this._validateConfigurationCatalog()) {
          if (ownsLoad() && catalogueEpoch !== (this._eocModelCatalogueEpoch || 0)) {
            return this._loadSectionData(silent, {refreshOverview, configurationChanged});
          }
          return;
        }
      } catch (error) {
        if (!ownsLoad() || cacheGeneration !== this._cacheGeneration) return;
        this._invalidateCleanConfiguration(this._agentId);
        this._error = `Unable to verify current model data: ${error.message || String(error)}. Retry loading this section.`;
        this._busy = false;
        this._render();
        return;
      }
      if (!ownsLoad()) return;
      catalogueEpoch = this._eocModelCatalogueEpoch || 0;
    }
    if (configOnly && this._configData && !this._configDataStale && this._draftAgentId === this._agentId
        && (this._configData.projection !== "retention" || view === "usage-maintenance/retention")) {
      this._applyConfigurationLiveMetadata(view);
      this._contentData = null;
      this._result = this._configData;
      this._error = null;
      this._busy = false;
      this._render();
      void this._loadConfigurationLiveMetadata(view);
      return;
    }
    const generationIsCurrent = () => cacheGeneration === this._cacheGeneration
      && (!(configOnly || view === "overview") || catalogueEpoch === (this._eocModelCatalogueEpoch || 0));
    const needsScopes = ["data-memory/memories", "data-memory/conversations"].includes(view);
    const cache = readSectionCache(this, view);
    const cacheKey = cache.key;
    // Configuration uses its generation-checked clean snapshots, never the
    // generic read-only section cache's independent freshness window.
    // Policy recovery also requires a fresh accepted read before another save.
    const intervalRead = view === "capabilities/guest-mode" && this._unsavedState?.scopes.get("guest-interval")?.needsRead?.();
    const overviewAgent = view === "overview" ? this._selectedAgent() : null;
    const cacheMatchesAgent = !overviewAgent || overviewSnapshotMatches(cache.result, overviewAgent);
    const previousOverview = overviewAgent && (refreshOverview && overviewSnapshotMatches(this._result, overviewAgent)
      ? this._result : cacheMatchesAgent ? cache.result : null);
    const showCached = cacheMatchesAgent && !configOnly && !hasPendingPageSaveRead(this) && !intervalRead && cache.result !== undefined && (cache.fresh || ["overview", "data-memory/knowledge", "usage-maintenance/usage"].includes(view));
    if (showCached) {
      this._contentData = null;
      this._result = view === "usage-maintenance/usage"
        ? {...cache.result, loading: {
          summary: !cache.fresh || !cache.result.summary,
          days: !cache.fresh || !usageDaysMatchWindow(this, cache.result.days),
          runs: true,
          retention: true,
        }} : overviewAgent && (!cache.fresh || refreshOverview) ? {...cache.result, refreshing: true} : cache.result;
      this._error = null;
      this._busy = false;
      this._render();
      if (cache.fresh && !refreshOverview && view !== "usage-maintenance/usage") return;
      // Expired read-only summaries/lists remain useful while refreshing.
      silent = true;
    }
    if (overviewAgent && refreshOverview && !showCached && previousOverview) {
      this._result = configurationChanged ? {
        agent: {entry_id: overviewAgent.entry_id, subentry_id: overviewAgent.subentry_id,
          title: overviewAgent.title, model: overviewAgent.model, provider: overviewAgent.provider},
        usage: previousOverview.usage, loading: {usage: true, memory: true, knowledge: true, setup_health: true, guest_mode: true},
        stale: {usage: true}, refreshing: true,
      } : {...previousOverview, refreshing: true};
      this._render();
    }
    if (!silent) {
      this._busy = true;
      this._render();
    }
    let historyPrimary = null;
    try {
      const adminHistory = view === "data-memory/conversations" && this._data?.is_admin;
      const readHistoryConfig = () => this._loadConfigDraft();
      const configPromise = adminHistory ? settleSecondaryRead(readHistoryConfig) : null;
      const initialScopeId = needsScopes ? this._scopeId : null;
      const cachedScopeLoadedAt = scopeCatalogKey ? this._eocScopeCatalogTimes.get(scopeCatalogKey) : null;
      const cachedScopes = cacheTimestampIsFresh(cachedScopeLoadedAt, SCOPE_CACHE_TTL_MS)
        ? this._scopeCatalogCache.get(scopeCatalogKey) : null;
      const knownScopes = cachedScopes || this._data?.scopes || this._baseScopes || [];
      const canPrefetchScopedCollection = Boolean(
        initialScopeId && knownScopes.some((scope) => scope.scope_id === initialScopeId),
      );
      const loadScopedCollection = (scopeId) => view === "data-memory/conversations"
        ? this._call("conversations", "list", { scope_id: scopeId, limit: 50 })
        : this._call("memories", this._memoryKind === "temporary" ? "temporary_list" : "list", { scope_id: scopeId, limit: 100 });
      const scopeCatalogKind = this._scopeCatalogKind(view);
      const readScopes = () => this._loadScopes(scopeCatalogKey, scopeCatalogKind);
      const scopePromise = needsScopes ? readScopes() : Promise.resolve();
      const prefetchedScopedCollection = canPrefetchScopedCollection
        ? loadScopedCollection(initialScopeId).then(
          (value) => ({status: "fulfilled", value}),
          (reason) => ({status: "rejected", reason}),
        )
        : null;
      const readActiveConversations = () => this._call("conversations", "active");
      const activeConversationsPromise = adminHistory ? settleSecondaryRead(readActiveConversations) : null;
      const deferredScopes = view === "data-memory/conversations"
        ? settleSecondaryRead(() => scopePromise) : null;
      // Memory still waits for an authoritative scope selection. History may
      // render a known selected scope immediately while its archive counts refresh.
      if (needsScopes && view !== "data-memory/conversations") {
        await scopePromise;
      }
      if (!ownsLoad()) return;
      const scopedCollection = async () => {
        if (prefetchedScopedCollection && initialScopeId === this._scopeId) {
          const settled = await prefetchedScopedCollection;
          if (settled.status === "rejected") throw settled.reason;
          return settled.value;
        }
        return loadScopedCollection(this._scopeId);
      };
      let result;
      let contentData = null;
      let usageSecondary = null;
      let usagePrimaryComplete = false;
      const usageDetailGeneration = this._usageDetailGeneration || 0;
      let guestDetailsSecondary = null;
      if (view === "overview") {
        this._markColdLifecycle("overview-summary-start");
        let primary;
        let failure;
        try {
          primary = await (refreshOverview ? this._call("overview", "primary")
            : consumeIntentRead(this, view, "overview", "primary"));
        } catch (reason) {
          failure = reason || new Error("Overview is unavailable");
        }
        this._markColdLifecycle("overview-summary-complete");
        if (!ownsLoad() || !generationIsCurrent()) return;
        const previous = configurationChanged && previousOverview
          ? {agent: overviewAgent, usage: previousOverview.usage, loading: previousOverview.loading,
            load_errors: previousOverview.load_errors}
          : previousOverview;
        result = {...startOverviewSnapshot(overviewAgent, previous, primary, failure, this._data?.is_admin), catalogueEpoch};
      } else if (view === "usage-maintenance/usage") {
        const usageWindow = this._usageHistoryWindow, epoch = this._usageEpoch;
        const cachedSummary = cache.fresh && cache.result?.summary;
        const cachedDays = cache.fresh && usageDaysMatchWindow(this, cache.result?.days);
        const summaryPromise = cachedSummary
          ? Promise.resolve(cache.result.summary) : this._call("usage", "summary");
        const daysPromise = cachedDays
          ? Promise.resolve(cache.result.days) : this._call("usage", "daily");
        const runs = () => this._call("usage", "runs", {limit: 30});
        const retention = () => this._call("usage", "retention");
        const runsPromise = settleSecondaryRead(runs);
        const retentionPromise = settleSecondaryRead(retention);
        const primary = await Promise.allSettled([summaryPromise, daysPromise]);
        const settledPrimary = settledSectionResult([["summary", "Usage summary"], ["days", "Daily usage"]], primary);
        const windowChanged = this._usageHistoryWindow !== usageWindow;
        if (windowChanged) {
          settledPrimary.days = this._result?.days;
          settledPrimary.load_errors = settledPrimary.load_errors.filter(issue => issue.key !== "days");
        }
        usagePrimaryComplete = epoch === this._usageEpoch && !windowChanged && settledPrimary.load_errors.length === 0
          && usageDaysMatchWindow(this, settledPrimary.days) && !(cachedSummary && cachedDays);
        result = {
          ...(showCached ? cache.result : {}),
          ...settledPrimary,
          loading: {runs: true, retention: true},
        };
        usageSecondary = [
          ["runs", "Recent runs", runsPromise, runs],
          ["retention", "Usage retention", retentionPromise, retention],
        ];
      } else if (view === "data-memory/conversations") {
        const admin = Boolean(this._data?.is_admin);
        contentData = {
          sessions: null,
          active: {active: []},
          loading: {
            scopes: needsScopes,
            sessions: true,
            active: admin,
            config: admin,
          },
          load_errors: [],
        };
        result = admin ? (this._configData || null) : contentData;

        const ownsHistory = () => ownsLoad() && this._viewKey() === view && this._contentData;
        const retries = {};
        this._historySectionRetries = retries;
        const patchHistory = (key, settled, label) => {
          const loadErrors = (this._contentData.load_errors || []).filter((issue) => issue.key !== key);
          const loading = {...(this._contentData.loading || {}), [key]: false};
          if (settled.status === "rejected") {
            this._contentData = {
              ...this._contentData,
              loading,
              load_errors: [...loadErrors, {
                key,
                label,
                message: settled.reason?.message || String(settled.reason || "Unknown error"),
              }],
            };
          } else {
            this._contentData = {...this._contentData, loading, load_errors: loadErrors};
            if (key === "active") this._contentData.active = settled.value;
            if (key === "sessions") this._contentData.sessions = settled.value;
            if (key === "config") this._result = this._configData;
          }
          if (key === "active" && getRouteFeature("data-memory/conversations")?.reconcileActiveConversations(this)) return;
          if (key === "config") {
            if (this._patchHistorySettings()) return;
            // An open conversation dialog keeps its list and editor DOM intact.
            if (this.shadowRoot?.querySelector?.("[data-eoc-history-config]")) return;
          }
          const search = this._scopeId === initialScopeId && (key === "scopes" || key === "sessions")
            ? this.shadowRoot?.querySelector("#archive-query") : null;
          const focused = search && this.shadowRoot.activeElement === search;
          this._render();
          const replacement = search && this.shadowRoot.querySelector("#archive-query");
          // A refresh for the same scope can replace the list while the user
          // is typing. Carry the already-bound input through that refresh.
          if (replacement && replacement !== search) {
            replacement.replaceWith(search);
            if (focused) search.focus({preventScroll: true});
          }
        };

        const trackHistory = (key, label, pending, read, publish = settled => patchHistory(key, settled, label)) => {
          const attach = request => trackSecondaryRead(this, ownsHistory, request, read, publish);
          retries[key] = () => {
            if (!ownsHistory() || this._contentData.loading?.[key]) return;
            this._contentData = {...this._contentData, loading: {...this._contentData.loading, [key]: true},
              load_errors: this._contentData.load_errors.filter(issue => issue.key !== key)};
            this._render();
            attach(settleSecondaryRead(read));
          };
          attach(pending);
        };
        let sessionsRead = 0;
        let sessionsPending = null;
        const startSessions = (scopeId, pending = null) => {
          const revision = ++sessionsRead;
          const read = () => loadScopedCollection(scopeId);
          sessionsPending = pending || settleSecondaryRead(read);
          trackHistory("sessions", "Retained conversations", sessionsPending, read, settled => {
            if (revision === sessionsRead && scopeId === this._scopeId) patchHistory("sessions", settled, "Retained conversations");
          });
        };
        if (prefetchedScopedCollection) startSessions(initialScopeId, prefetchedScopedCollection);
        trackHistory("scopes", "Scope catalogue", deferredScopes, readScopes, settled => {
          if (settled.status === "fulfilled" && (!sessionsRead || this._scopeId !== initialScopeId)) {
            this._contentData = {...this._contentData, sessions: null,
              loading: {...this._contentData.loading, sessions: true},
              load_errors: this._contentData.load_errors.filter(issue => issue.key !== "sessions")};
            startSessions(this._scopeId);
          } else if (settled.status === "rejected" && !sessionsRead) {
            this._contentData = {...this._contentData,
              loading: {...this._contentData.loading, sessions: false}};
          }
          patchHistory("scopes", settled, "Scope catalogue");
        });
        historyPrimary = prefetchedScopedCollection || deferredScopes.then(() => sessionsPending);
        if (admin) {
          trackHistory("active", "Active conversations", activeConversationsPromise, readActiveConversations);
          trackHistory("config", "Archive settings", configPromise, readHistoryConfig);
        }
      } else if (view === "data-memory/memories") {
        result = await scopedCollection();
      } else if (view === "data-memory/knowledge") {
        result = await consumeIntentRead(this, view, "knowledge", "list");
      } else if (view === "capabilities/scheduled-actions") {
        result = await this._call("scheduled_actions", "list");
      } else if (view === "capabilities/guest-mode") {
        const details = () => this._call("guest_mode", "details");
        const detailsPromise = settleSecondaryRead(details);
        result = await this._call("guest_mode", "get");
        result = {
          ...result,
          loading: {...(result.loading || {}), details: true},
          load_errors: result.load_errors || [],
        };
        guestDetailsSecondary = [detailsPromise, details];
      } else if (view === "capabilities/request-rules") {
        result = await consumeIntentRead(this, view, "request_rules", "list");
      } else if (this._isDraftView() && view !== "usage-maintenance/backup-restore") {
        await this._loadConfigDraft();
        result = this._configData;
      } else {
        result = null;
      }
      if (!ownsLoad()) return;
      if (!generationIsCurrent()) return;
      if (view === "capabilities/guest-mode") {
        // Authoring mode belongs to the accepted policy read, just as its
        // values do. A late response from another assistant cannot reset it.
        if (!this._unsavedState?.scopes.get(view)?.isCurrent?.()) this._guestDraft = clone(result.config || {});
        if (!guestPolicyNeedsReview(result)) {
          this._guestMigrationReview = false;
          this._guestStartingFresh = false;
        }
      }
      this._contentData = contentData;
      this._result = result;
      if (view === "usage-maintenance/usage") {
        if (usagePrimaryComplete && result.summary) {
          writeSectionCache(this, cacheKey, {summary: result.summary, days: result.days});
        }
      } else if (view !== "overview") writeSectionCache(this, cacheKey, result);
      this._error = null;
      acceptPageRead(this, result, pageRead);
      if (view === "overview") {
        reconcileOverviewCatalogue(this, result);
        void startOverviewDetailReads(this, {loadToken, cacheGeneration});
      }
      if (guestDetailsSecondary) {
        trackSecondaryRead(this, () => ownsLoad() && this._viewKey() === view, ...guestDetailsSecondary, settled => {
          if (settled.status === "fulfilled") settled.value = guestDetailsForStatus(this, result.status, settled.value);
          publishSecondaryResult(this, "details", "Guest Mode capabilities", settled, true);
          this._render();
        });
      }
      if (usageSecondary) {
        for (const [key, label, pending, read] of usageSecondary) {
          const current = () => ownsLoad() && this._viewKey() === view
            && (key !== "runs" || usageDetailGeneration === (this._usageDetailGeneration || 0));
          trackSecondaryRead(this, current, pending, read, settled => {
            publishSecondaryResult(this, key, label, settled);
            if (!getRouteFeature("usage-maintenance/usage")?.reconcileUsageSecondary(this, key)) this._render();
          });
        }
      }
    } catch (err) {
      if (ownsLoad() && generationIsCurrent()) this._error = err.message || String(err);
    } finally {
      if (ownsLoad()) {
        if (!generationIsCurrent()) {
          // A mutation of this agent superseded the response. Keep loading
          // until a current read settles instead of rendering an empty section.
          queueMicrotask(() => {
            if (ownsLoad()) void this._loadSectionData(silent, {refreshOverview, configurationChanged});
          });
        } else {
          this._busy = false;
          this._render();
          if (this._isDraftView() && this._configData && this._draftAgentId === this._agentId) {
            void this._loadConfigurationLiveMetadata(view);
          }
        }
      }
    }
    if (historyPrimary) await historyPrimary;
  }

  _configurationLiveMetadataKeys(view = this._viewKey()) {
    return {
      "capabilities/home-assistant": ["local_handling"],
      "assistant/prompt-context": ["exposed_attribute_catalog"],
    }[view] || [];
  }

  _applyConfigurationLiveMetadata(view = this._viewKey()) {
    const cache = this._eocLiveMetadataCache;
    if (!cache || !this._configData) return false;
    let changed = false;
    for (const key of this._configurationLiveMetadataKeys(view)) {
      const record = cache.get(key);
      if (!record || record.agentId !== this._agentId
          || record.entryId !== this._selectedAgent()?.entry_id || !record.authenticated()
          || record.epoch !== (this._eocLiveMetadataEpoch || 0)
          || record.revision !== this._configData.revision
          || record.activeToken !== this._loadToken
          || this._configData[key] === record.value) continue;
      this._configData = {...this._configData, [key]: record.value};
      changed = true;
    }
    return changed;
  }

  async _loadConfigurationLiveMetadata(view = this._viewKey()) {
    if (!this._configData || this._draftAgentId !== this._agentId || this._data?.is_admin === false || this._eocPresentationBlocked) return;
    const requested = this._configurationLiveMetadataKeys(view);
    if (!requested.length) return;
    this._eocLiveMetadataCache ||= new Map();
    this._eocLiveMetadataPending ||= new Map();
    const agentId = this._agentId;
    const entryId = this._selectedAgent()?.entry_id;
    const epoch = this._eocLiveMetadataEpoch || 0;
    const revision = this._configData.revision;
    if (this._viewKey() !== view) return;
    const activeToken = this._loadToken;
    const authenticated = captureAuthentication(this);
    const owner = {agentId, entryId, epoch, revision, activeToken, authenticated};
    const mine = record => record && record.agentId === agentId && record.entryId === entryId
      && record.epoch === epoch && record.revision === revision && record.authenticated();
    const renderMetadata = () => {
      // The command list shares its form with Request Rule creation. Keep the current
      // keyboard position, even if the user moved on after a search.
      const root = this.shadowRoot, active = root?.activeElement;
      const id = active?.closest?.("[data-shortcut-settings]") && active.id;
      this._render();
      if (id && !root.activeElement) focusManagementSetting(root.getElementById(id), {preventScroll:true});
    };
    const pending = requested.map(key => {
      const cached = this._eocLiveMetadataCache.get(key);
      // HA owns this metadata independently of the configuration revision.
      // Reuse a result and coalesce pending work only within the owning visit.
      if (mine(cached) && cached.activeToken === activeToken) return null;
      const existing = this._eocLiveMetadataPending.get(key);
      if (mine(existing) && existing.activeToken === activeToken) return existing.promise;
      const record = {...owner, promise: null};
      const currentVisit = () => this._eocLiveMetadataPending.get(key) === record
        && authenticated() && this.isConnected !== false
        && this._viewKey() === view && activeToken === this._loadToken
        && agentId === this._agentId && entryId === this._selectedAgent()?.entry_id
        && epoch === (this._eocLiveMetadataEpoch || 0);
      this._eocLiveMetadataErrors ||= new Map();
      this._eocLiveMetadataErrors.delete(key);
      record.promise = this._call("configuration", "live_metadata", {metadata_keys: [key]})
        .then(metadata => {
          const cleanRevision = this._cleanConfigSnapshots.get(this._configurationSnapshotKey(agentId, "full"))?.result?.revision;
          if (!currentVisit() || (revision !== this._configData?.revision && revision !== cleanRevision)) return;
          const value = metadata?.[key];
          const valid = key === "local_handling" ? typeof value?.supported === "boolean"
            && Array.isArray(value.intents) && Array.isArray(value.pipeline_conflicts)
            : Array.isArray(value?.entities) && (value.saved_unexposed == null || Array.isArray(value.saved_unexposed));
          if (!valid) throw new Error("Missing live configuration metadata");
          this._eocLiveMetadataCache.set(key, {...owner, value});
          if (this._viewKey() !== view || record.activeToken !== this._loadToken) return;
          const previous = this._configData;
          if (this._applyConfigurationLiveMetadata(view) && this._result === previous) {
            this._result = this._configData;
            renderMetadata();
            // The optional attribute section hydrates outside the main markup.
            // An unchanged placeholder can make _render reuse its existing DOM.
            if (key === "exposed_attribute_catalog") void this._hydrateExposedAttributes();
          }
        })
        .catch(() => {
          if (!currentVisit() || revision !== this._configData?.revision) return;
          this._eocLiveMetadataErrors.set(key, {...owner,
            lastKnown: key === "exposed_attribute_catalog" && mine(cached) ? cached.value : null,
          });
          renderMetadata();
          if (key === "exposed_attribute_catalog") void this._hydrateExposedAttributes();
        })
        .finally(() => {
          if (this._eocLiveMetadataPending.get(key) === record) this._eocLiveMetadataPending.delete(key);
        });
      this._eocLiveMetadataPending.set(key, record);
      return record.promise;
    }).filter(Boolean);
    await Promise.all(pending);
  }

  _hasConfigurationCatalogGeneration() {
    return Number.isInteger(this._eocCatalogGeneration) || Number.isInteger(this._configData?.catalog_generation)
      || [...this._cleanConfigSnapshots.values()].some((cached) => Number.isInteger(cached.result?.catalog_generation));
  }

  async _validateConfigurationCatalog() {
    const agentId = this._agentId;
    const entryId = this._selectedAgent()?.entry_id;
    const view = this._viewKey();
    const loadToken = this._loadToken;
    const cacheGeneration = this._cacheGeneration;
    const catalogueEpoch = this._eocModelCatalogueEpoch || 0;
    const generation = this._eocCatalogGeneration ?? this._configData?.catalog_generation;
    const version = this._eocCatalogVersion ?? this._configData?.catalog_version;
    const validated = this._eocCatalogValidation;
    if (validated?.agentId === agentId && validated.entryId === entryId && validated.view === view
        && validated.loadToken === loadToken && validated.cacheGeneration === cacheGeneration
        && validated.generation === generation && validated.version === version
        && (this._configData?.catalog_generation == null || this._configData.catalog_generation === generation)
        && (this._configData?.catalog_version == null || this._configData.catalog_version === version)) return true;
    const result = await this._hass.callWS({type:"extended_openai_conversation_responses/model_catalog", action:"status"});
    if (agentId !== this._agentId || entryId !== this._selectedAgent()?.entry_id || view !== this._viewKey()
        || loadToken !== this._loadToken || cacheGeneration !== this._cacheGeneration
        || catalogueEpoch !== (this._eocModelCatalogueEpoch || 0)) return false;
    if (!Number.isInteger(result?.catalog_generation)) throw new Error("Invalid model catalogue generation");
    observeCatalogGeneration(this, result);
    this._eocCatalogValidation = {agentId, entryId, view, loadToken, cacheGeneration, generation:result.catalog_generation, version:result.catalog_version};
    return true;
  }

  async _loadConfigDraft({preserveResult = false, full = false} = {}) {
    // A global acknowledgement retains an authoring baseline until a complete
    // read resolves it, including when the current route is Retention.
    const recoverySubmission = this._eocRecoverySubmission;
    full ||= Boolean(this._eocAcknowledgedConfiguration || this._eocRestoredConfiguration || recoverySubmission);
    if (this._data?.is_admin === false || this._eocRemovedAssistant || this._eocPresentationBlocked) return;
    const readOwner = captureConfigurationOwner(this);
    const functionTail = functionUncertainty(this, readOwner) && this._eocFunctionMutationTail;
    if (functionTail) {
      // Withheld writes still advance the mutation epoch as they leave the
      // lane. Capture the read's epoch only after they have settled.
      const visit = this._loadToken;
      const view = this._viewKey();
      await functionTail.catch(() => {});
      if (this.isConnected === false || this._loadToken !== visit || this._viewKey() !== view
          || !configurationSubmissionIsCurrent(this, readOwner)) return;
    }
    const previousConfig = this._configData, previousResult = this._result;
    const uncertainSave = uncertainConfigurationSave(this, readOwner);
    const uncertainFunction = functionUncertainty(this, readOwner);
    const functionEpoch = this._eocFunctionMutationEpoch || 0;
    if (uncertainSave || uncertainFunction) {
      full = true; this._configDataStale = true;
      this._invalidateCleanConfiguration?.(this._agentId);
      discardStoredConfigurationPrefetch(this, "function-recovery");
    }
    // Validate shared model data before reusing an active baseline, clean cache
    // or prefetched configuration on any route or assistant.
    if (this._hasConfigurationCatalogGeneration() && !await this._validateConfigurationCatalog()) return;
    if (!configurationSubmissionIsCurrent(this, readOwner)) return;
    const diagnostics = this._eocConfigurationReadDiagnostics ||= {};
    if (!this._configData || this._configDataStale || this._draftAgentId !== this._agentId
        || (this._configData.projection === "retention" && (full || this._viewKey() !== "usage-maintenance/retention"))) {
      const agentId = this._agentId;
      const baseline = this._draftAgentId === agentId ? this._configData : null;
      const loadToken = this._loadToken;
      const cacheGeneration = this._cacheGeneration;
      const catalogueEpoch = this._eocModelCatalogueEpoch || 0;
      const view = this._viewKey();
      // Cold Retention visits stay partial. Refresh an existing full baseline
      // with a full read so its unrelated draft fields cannot disappear.
      const projection = !full && view === "usage-maintenance/retention" && (!baseline || baseline.projection === "retention") ? "retention" : "full";
      const action = projection === "retention" ? "retention_get" : "get";
      const snapshotCoverage = {
        baseline: {...baseline?.config, ...this._eocRestoredConfiguration?.baseline, ...uncertainSave?.baseline},
        submitted: uncertainSave?.fields,
        recovery: Boolean(uncertainSave || uncertainFunction || this._eocRestoredConfiguration
          || this._eocAcknowledgedConfiguration),
      };
      const trace = (event, detail) => markConfigurationRead(event, {view, action, ...detail});
      const key = this._configurationSnapshotKey(agentId, projection);
      const cached = uncertainSave ? null : this._freshCleanConfiguration(agentId, projection);
      let configData = cached;
      let healthReadOwner, healthReadIssue, healthReadTitle, certifiesHealth = false;
      if (cached) {
        discardStoredConfigurationPrefetch(this, "clean-snapshot");
        diagnostics.draft = {source: "clean-snapshot", action, sentAction: null};
        trace("draft-source", {source: "clean-snapshot"});
      } else {
        const prefetched = uncertainSave ? null : consumeStoredConfigurationPrefetch(this, action);
        if (prefetched) {
          const settled = await prefetched;
          const staleReason = agentId !== this._agentId ? "agent-changed"
            : view !== this._viewKey() ? "route-changed"
              : cacheGeneration !== this._cacheGeneration ? "cache-generation-changed"
                : loadToken !== this._loadToken ? "load-token-changed" : null;
          if (staleReason) {
            diagnostics.prefetch.status = "discarded";
            diagnostics.prefetch.reason = staleReason;
            diagnostics.prefetch.discardedAt = Date.now();
            trace("prefetch-discarded", {status: "discarded", reason: staleReason});
            return;
          }
          if (settled.status === "fulfilled" && isConfigurationSnapshot(settled.value, projection, snapshotCoverage)
              && (this._eocCatalogGeneration == null || settled.value.catalog_generation === this._eocCatalogGeneration)
              && (this._eocCatalogVersion == null || settled.value.catalog_version === this._eocCatalogVersion)) {
            configData = settled.value;
            diagnostics.draft = {source: "prefetched-request", action, sentAction: null};
            trace("draft-source", {source: "prefetched-request"});
          } else {
            diagnostics.prefetch.status = "discarded";
            diagnostics.prefetch.reason = settled.status === "rejected" ? "request-failed"
              : (settled.value?.catalog_generation != null && settled.value.catalog_generation !== this._eocCatalogGeneration)
                || (settled.value?.catalog_version != null && settled.value.catalog_version !== this._eocCatalogVersion) ? "catalogue-changed" : "invalid-response";
            diagnostics.prefetch.discardedAt = Date.now();
            trace("prefetch-discarded", {status: "discarded", reason: diagnostics.prefetch.reason});
          }
        }
        if (!configData) {
          diagnostics.draft = {source: "new-backend-request", action, sentAction: action};
          trace("draft-source", {source: "new-backend-request"});
          trace("fallback-started", {source: "new-backend-request", status: "started"});
          const finishFallback = measureConfigurationRead("fallback-response", {view, action, source: "new-backend-request"});
          healthReadOwner = this._selectedAgent();
          healthReadIssue = healthReadOwner?.configuration_issue;
          healthReadTitle = healthReadOwner?.title;
          try {
            configData = projection === "retention"
              ? await consumeIntentRead(this, view, "configuration", "retention_get")
              : await this._call("configuration", "get");
            certifiesHealth = projection === "full";
            finishFallback("fulfilled");
          } catch (err) {
            finishFallback("rejected");
            throw err;
          }
        }
      }
      if (loadToken !== this._loadToken || cacheGeneration !== this._cacheGeneration || view !== this._viewKey()
          || catalogueEpoch !== (this._eocModelCatalogueEpoch || 0)) return;
      // A detached source may already have transferred its serialized draft.
      // Ordinary route reads must not revive those consumed values either.
      if (!configurationSubmissionIsCurrent(this, readOwner) || this.isConnected === false) return;
      const currentBaseline = this._draftAgentId === agentId ? this._configData : null;
      // A newer acknowledgement/read owns its revision and baseline. Metadata
      // additions may replace the envelope while retaining the same config.
      if (currentBaseline?.config !== baseline?.config || currentBaseline?.revision !== baseline?.revision) return;
      if (!isConfigurationSnapshot(configData, projection, snapshotCoverage)) {
        throw new Error("The server returned invalid assistant configuration. Retry loading this section.");
      }
      const retainedDraft = baseline?.config && this._draftAgentId === agentId && this._draft
        ? {draft:this._draft, title:this._draftTitle} : null;
      if (this._configDirty && this._draftAgentId === agentId && !retainedDraft) return;
      const prior = key ? this._cleanConfigSnapshots.get(key)?.result : null;
      if (prior && prior.revision !== configData.revision) this._invalidateCleanConfiguration(agentId);
      if (uncertainFunction) requireFunctionAcknowledgement({revision:configData.revision,
        functions:configData.config.functions, function_groups:configData.config.function_groups});
      observeCatalogGeneration(this, configData);
      this._observeConfigurationRead(configData, {previousTitle:healthReadTitle, fresh:certifiesHealth
        && this._selectedAgent() === healthReadOwner && healthReadOwner?.configuration_issue === healthReadIssue});
      this._configData = configData;
      this._configDataStale = false;
      if (!cached) this._rememberCleanConfiguration(configData, agentId);
      // Adopt fresh unchanged fields and keep the latest local delta, including
      // edits/deletions made while the read was pending and Retention expansion.
      const merged = retainedDraft ? mergeConfigurationRead(this, retainedDraft, baseline, configData) : {draft:clone(configData.config), title:configData.title};
      if (uncertainSave?.conflict && retainedDraft) {
        const accepted = {draft: configData.config, title: configData.title};
        const original = uncertainSave.conflict;
        this._eocConfigurationConflictFields = planConfigurationRecovery(
          retainedDraft, original, accepted, original
        ).conflicts;
      }
      const nextDraft = merged.draft;
      if (retainedDraft) this._eocPendingModelPreparation?.rebindDraft?.(retainedDraft.draft, nextDraft,
        {savedConfig:configData.projection === "retention" ? undefined : configData.config});
      this._draft = nextDraft;
      this._draftTitle = merged.title;
      settleFunctionRead(this, readOwner, uncertainFunction, functionEpoch, configData);
      settleConfigurationSaveRecovery(this, readOwner, uncertainSave);
      if (configData.projection !== "retention") {
        if (this._eocRecoverySubmission === recoverySubmission) this._eocRecoverySubmission = null;
        this._eocAcknowledgedConfiguration = null;
        this._eocRestoredConfiguration = null;
      }
      this._draftAgentId = agentId;
      this._setConfigDirty(false);
      if (retainedDraft) this._syncConfigDirty();
    } else {
      diagnostics.draft = {source: "active-config", action: this._viewKey() === "usage-maintenance/retention" ? "retention_get" : "get", sentAction: null};
      markConfigurationRead("draft-source", {view: this._viewKey(), action: diagnostics.draft.action, source: "active-config"});
    }
    if (!preserveResult || (this._result === previousResult && previousResult === previousConfig)) this._result = this._configData;
  }

  async _navigate(page, subsection = null, {focus = null} = {}) {
    const authenticated = captureAuthentication(this);
    const targetSubsection = subsection || this._visibleSubsections(page)[0]?.id || null;
    const destination = targetSubsection ? `${page}/${targetSubsection}` : page;
    if (!this._canAccessView(page, targetSubsection)
        || !await confirmStateSafeNavigation(this, destination) || !authenticated() || this.isConnected === false
        || !this._canAccessView(page, targetSubsection)) {
      return false;
    }
    return trackAsync(this, NAVIGATION_MARK_PREFIX, async () => {
      stopLiveStatus(this);
      const metadata = pageMetadata(page);
      const resolvedSubsection = subsection || this._visibleSubsections(page)[0]?.id || metadata.sections[0]?.id || null;
      this._page = page;
      this._subsection = resolvedSubsection;
      const focusIntent = focus ? {} : null;
      this._eocNavigationFocus = focusIntent;
      this._pendingSettingFocus = focus || null;
      this._query = "";
      history.pushState({}, "", routePath(page, resolvedSubsection));
      this._result = null;
      if (this._hydrateCleanConfiguration(this._viewKey())) this._render();
      else showPendingDestination(this);
      const route = this._viewKey(), agent = this._agentId;
      try {
        await this._loadSection();
        const landed = authenticated() && this.isConnected !== false && this._viewKey() === route
          && this._agentId === agent && !this._busy && !this._error && !this._eocRemovedAssistant
          && this._canAccessView(page, resolvedSubsection) && this._eocRenderedRoute === `${agent}|${route}`;
        if (!landed && this._eocNavigationFocus === focusIntent) this._eocNavigationFocus = null;
        if (landed && focus && this._eocNavigationFocus === focusIntent && this._pendingSettingFocus === focus) {
          focusManagementSetting(this.shadowRoot.getElementById?.(focus));
        }
        return landed;
      } finally {
        if (focus && (this._eocNavigationFocus === focusIntent || !this._eocNavigationFocus)
            && this._pendingSettingFocus === focus) this._pendingSettingFocus = null;
      }
    }, true);
  }

  _render(...args) {
    if (this._eocPresentationBlocked) return;
    this._markColdLifecycle("first-render-start");
    getRouteFeature("usage-maintenance/diagnostics")?.stopDiagnosticsWatch(this);
    const view = this._viewKey?.() || null;
    const busy = Boolean(this._busy);
    const measure = startMeasure(this, RENDER_MARK_PREFIX);
    try {
      const root = this.shadowRoot;
      const main = root?.querySelector?.("[data-eoc-main]") || root?.querySelector?.("main");
      const preserve = Boolean(
        this._busy
        && this._eocNavigationDepth > 0
        // A pending route may keep its previous content only for the same assistant.
        && this._eocRenderedRoute?.startsWith(`${this._agentId}|`)
        && main
        && main.childNodes.length
        && !main.querySelector?.(".loading")
      );
      let result;
      if (preserve) {
        showPendingDestination(this);
        syncSharedConfigurationBar(this);
      } else {
        result = this._renderContent(...args);
        if (view === "data-memory/conversations") {
          getRouteFeature(view)?.decorateConversationPager(this);
        }
      }
      if (view === "capabilities/functions") getRouteFeature(view)?.bindFunctionRepair(this);
      if (view === "usage-maintenance/request-debug") getRouteFeature(view)?.bindManagementDebug(this);
      if (view === "usage-maintenance/diagnostics") getRouteFeature(view)?.enhanceDiagnostics(this);
      if (view === "assistant/model-responses") getRouteFeature(view)?.enhanceProviderSettings(this);
      if (preserve) return undefined;
      setProseDirection(root);
      return result;
    } finally {
      const main = this.shadowRoot?.querySelector?.("[data-eoc-main]")
        || this.shadowRoot?.querySelector?.("main");
      if (main && !this._busy) {
        main.removeAttribute("aria-busy");
        main.inert = false;
        main.classList.remove("eoc-loading-in-background");
      }
      syncAgentPicker(this);
      finishMeasure(measure, {view, busy});
      this._markColdLifecycle("first-render-complete");
    }
  }

  _renderContent() {
    if (this._eocPresentationBlocked) return;
    const view = this._viewKey();
    if (!this._canAccessView(this._page, this._subsection) || this._eocRemovedAssistant) {
      renderManagement(this);
      observeTable(this, null);
      syncSharedConfigurationBar(this);
      return;
    }
    const ownsPageDraft = ["capabilities/guest-mode", "capabilities/quiet-hours", "capabilities/request-rules"].includes(view);
    if (ownsPageDraft) initializePageDraft(this);
    renderManagement(this);
    observeTable(this, view);
    this._eocRenderedFeatureReady = routeFeaturesReady(view);
    const main = this.shadowRoot?.querySelector?.("[data-eoc-main]") || this.shadowRoot?.querySelector?.("main");
    const routeTitle = main?.querySelector?.(".page-intro h1");
    if (routeTitle && this._markColdLifecycle("route-title-present", {view: this._viewKey()})) {
      requestAnimationFrame(() => this._markColdLifecycle("route-title-next-frame", {view: this._viewKey()}));
    }
    if (this._viewKey() === "overview" && main?.querySelector?.(".dashboard-grid")
        && this._markColdLifecycle("overview-content-present")) {
      requestAnimationFrame(() => this._markColdLifecycle("overview-content-next-frame"));
    }
    if (view === "capabilities/request-rules") {
      bindRequestRuleSearch(this);
      applyRequestRuleSearch(this);
    }
    if (ownsPageDraft) refreshPageSaveBar(this);
    syncSharedConfigurationBar(this);
    refreshConfigurationErrors(this);

    // Keep the former decorator ordering explicit without mutating class methods at runtime.
    this._enhanceSubsectionNavigation();
    navigationSearchModule?.enhanceNavigationSearch(this);
    enhanceConfigurationClarity(this);
    const ownsConfigurationGuidance = (
      (routeAssetKind(view) === "agent-config"
        && view !== "capabilities/functions"
        && (view !== "data-memory/conversations" || this._data?.is_admin))
      || view === "data-memory/memory-settings"
    );
    if (ownsConfigurationGuidance) {
      getRouteFeature("configuration")?.enhanceConfigurationGuidance(this);
    }
    syncOverviewBroadcastDestination(this);
    if (this._page === "overview") {
      bindOverviewBroadcast(this);
      queueMicrotask(() => enhanceOverviewHealthClarity(this));
    }
  }

  _renderShell() {
    this._markColdLifecycle("shell-start");
    this._eocShellRevision = (this._eocShellRevision || 0) + 1;
    const agent = this._selectedAgent();
    const navigation = NAVIGATION.filter((item) => this._canAccessView(item.id));
    const local = this._visibleSubsections();
    this._eocMainMarkup = renderManagementRoute(this, agent);
    const configurationActions = this._configurationActions();
    this._eocDialogMarkup = this._dialogs();
    this._eocRenderedRoute = `${this._agentId}|${this._viewKey()}`;
    const shell = document.createElement("template");
    shell.innerHTML = `
      <div class="page-shell" data-eoc-persistent-shell lang="en">
        <header>
          <div class="header-navigation">
            <span class="ha-sidebar-control"><ha-menu-button></ha-menu-button><button type="button" class="secondary ha-sidebar-fallback" aria-label="Sidebar toggle">☰</button></span>
            <details class="mobile-destinations" data-shell-disclosure>
              <summary>Navigate</summary>
              <nav class="mobile-destination-list" aria-label="Settings destinations" data-mobile-destinations>${mobileDestinations(this, navigation)}</nav>
            </details>
          </div>
          <div class="page-heading"><div class="product-title">Extended OpenAI</div><span class="mobile-product-title">EOAI</span></div>
          <button type="button" class="secondary mobile-search-toggle" aria-label="Search settings" aria-expanded="false" aria-controls="settings-search">Search</button>
          ${settingsSearchShellMarkup(this)}
        </header>
        <div class="eoc-agent-context-row">
          <div data-mobile-scope>${mobileScopeMarkup(this)}</div>
          <label class="agent-picker" ${agentPickerState(this, agent)}><span>Editing assistant</span><select id="agent">${(this._data?.agents || []).map((a) => `<option value="${this._e(a.subentry_id)}" ${a.subentry_id === this._agentId ? "selected" : ""}>${this._e(a.title)}</option>`).join("")}</select>${agent ? `<small>${this._e(agent.provider)} · ${this._e(agent.model)}</small>` : ""}</label>
          <div id="eoc-agent-actions-host" class="eoc-agent-actions" ${configurationActions ? "" : "hidden"}>${configurationActions}</div>
        </div>
        <nav class="top-nav" aria-label="Management sections">${navigation.map((item) => `<button type="button" data-page="${item.id}" class="${item.id === this._page ? "active" : ""}" ${item.id === this._page ? 'aria-current="page"' : ""}>${item.label}</button>`).join("")}</nav>
        <nav class="subsection-nav" aria-label="${this._e(pageMetadata(this._page).label)} sections" ${local.length > 1 ? "" : "hidden"}>${local.length > 1 ? local.map((item) => `<button type="button" data-subsection="${this._e(item.id)}" class="${item.id === this._subsection ? "active" : ""}" ${item.id === this._subsection ? 'aria-current="page"' : ""}>${this._e(item.label)}</button>`).join("") : ""}</nav>
        ${mobileReviews()}
        <div id="eoc-memories-intro-host">${renderMemoriesIntro(this)}</div>
        <div id="eoc-scope-host">${["data-memory/conversations", "data-memory/memories"].includes(this._viewKey()) ? this._scopePicker() : ""}</div>
        <div class="section-layout">
          <main data-eoc-main ${this._page === "guide" ? 'data-eoc-guide-layout=""' : ""}>${this._eocMainMarkup}</main>
        </div>
        <div id="eoc-shared-configuration-bar" hidden></div>
      </div>
      <div id="eoc-dialog-host" lang="en">${this._eocDialogMarkup}</div>
      <div id="toast" class="toast" role="status" aria-live="polite" lang="en" dir="auto"></div>`;
    for (const child of [...this.shadowRoot.children]) {
      if (!child.matches('style[data-eoc-critical-styles],link[data-eoc-persistent-styles],[data-frontend-asset-error="styles"]')) child.remove();
    }
    this.shadowRoot.append(shell.content);
    if (navigationSearchFailed) showFrontendAssetFailure(this, "search", "Settings Search could not load.");
    this._bindActions();
    this._markColdLifecycle("shell-complete");
    if (this.shadowRoot.querySelector(".page-heading .product-title")
        && this._markColdLifecycle("shell-title-present")) {
      requestAnimationFrame(() => this._markColdLifecycle("shell-next-frame"));
    }
  }

  _reconcileCollectionView() {
    const view = this._viewKey();
    if (view === "data-memory/knowledge") return getRouteFeature(view)?.reconcileKnowledge(this) || false;
    if (view === "data-memory/memories") return getRouteFeature(view)?.reconcileMemories(this) || false;
    if (view === "capabilities/request-rules") return getRouteFeature(view)?.reconcileRequestRules?.(this) || false;
    if (view !== "capabilities/functions") return false;
    const repair = getRouteFeature(view);
    if (repair?.repairIssue(this) && repair.requiresToolRepairFallback(this)) return false;
    return getConfigurationTools()?.reconcileTools?.(this, {repairCards: repair?.renderFunctionRepairCards(this) || ""}) || false;
  }

  _loadingContent(agent) {
    if (this._viewKey() === "capabilities/home-assistant") {
      return `${this._homeAssistantIntro()}${this._loading()}`;
    }
    return this._loading();
  }

  _content(agent) {
    const view = this._viewKey();
    if (!this._canAccessView(this._page, this._subsection)) return this._empty("Administrator permission is required for this section.");
    if (!routeFeaturesReady(view)) return this._loadingContent(agent);
    if (view === "data-memory/memory-settings") return getRouteFeature(view)?.renderMemorySettings(this) || this._loading();
    if (view === "capabilities/home-assistant") {
      this._configSections = ["local"];
      return `${this._homeAssistant(agent)}${(getConfigurationEditor()?.renderConfiguration(this) || this._loading())}`;
    }
    if (view === "capabilities/web-skills") {
      this._configSections = ["capabilities"];
      return (getConfigurationEditor()?.renderConfiguration(this) || this._loading());
    }
    if (view === "overview") return renderOverview(this, agent);
    if (view === "guide") return renderGuide(this);
    if (this._page === "assistant") {
      this._configSections = this._configSectionsForView();
      const voiceIdentity = view === "assistant/voice" ? getRouteFeature(view)?.renderVoiceIdentityCore : null;
      const specialized = getRouteFeature(view);
      return (getConfigurationEditor()?.renderConfiguration(this, {
        voiceIdentity,
        renderExposedAttributes: view === "assistant/prompt-context" ? () => `<div class="exposed-attribute-settings" data-exposed-feature style="min-height:96px;padding:16px 0 4px;border-top:1px solid var(--divider-color)"><h2>Additional entity attributes</h2><p class="help">Loading Assist-exposed entity choices…</p></div>` : specialized?.renderExposedAttributeSettings,
      }) || this._loading());
    }
    if (view === "capabilities/request-rules") return getRouteFeature("capabilities/request-rules")?.renderRequestRules(this) || this._loading();
    if (view === "capabilities/functions") {
      const repair = getRouteFeature(view);
      const issue = repair?.repairIssue(this);
      if (issue && repair.requiresToolRepairFallback(this)) return repair.renderFallbackRepair(this, issue);
      const repairCards = issue ? repair.renderFunctionRepairCards(this) : "";
      return getConfigurationTools()?.renderTools(this, {repairCards}) || this._loading();
    }
    if (view === "capabilities/quiet-hours") return getRouteFeature(view)?.renderQuietHours(this) || this._loading();
    if (view === "usage-maintenance/request-debug") return getRouteFeature(view)?.renderManagementDebug(this) || this._loading();
    if (view === "capabilities/scheduled-actions") return getRouteFeature(view)?.renderScheduledActions(this) || this._loading();
    if (view === "capabilities/guest-mode") return this._guestMode();
    if (view === "data-memory/memories") return this._memories();
    if (view === "data-memory/knowledge") return `<section class="page-intro"><h1>Knowledge Library</h1><p>Manage reference sources the assistant can search when needed. <button type="button" class="guide-topic-link guide-link" data-guide-topic="knowledge">Learn more</button></p></section>${this._knowledge()}`;
    if (view === "data-memory/conversations") {
      this._configSections = ["archive"];
      return `${this._conversations()}<div data-eoc-history-config>${this._historySettingsMarkup()}</div>`;
    }
    if (view === "usage-maintenance/usage") return this._usage();
    if (view === "usage-maintenance/backup-restore") return getRouteFeature(view)?.renderBackupTransferPanel(Boolean(this._configDirty)) || this._loading();
    if (view === "usage-maintenance/diagnostics") return this._diagnostics(agent);
    if (view === "usage-maintenance/retention") {
      return getRouteFeature(view)?.renderRetentionSettings(this) || this._loading();
    }
    return this._empty("This section is not available.");
  }

  _homeAssistantIntro() {
    return `<section class="page-intro"><h1>Home Assistant & local handling</h1><p>Review the Home Assistant access available to this assistant and choose which supported commands Extended OpenAI should handle locally before using AI.</p></section>`;
  }

  _homeAssistant(agent) {
    const contextIncluded = this._draft?.exposed_entities_enabled === true;
    return `${this._homeAssistantIntro()}<section class="content-card access-explainer"><div><h2>Entity access</h2><p>Home Assistant's Assist exposure settings decide which entities may be used by the assistant. Manage exposure in Home Assistant's voice assistant settings.</p></div><div class="compact-status"><span><strong>Include exposed entity states in the prompt</strong><small>Adds exposed entity names and current states to the context sent with each request. Turning this off does not necessarily prevent the assistant from using exposed entities through Home Assistant tools.</small></span><strong class="status-value ${contextIncluded ? "on" : ""}">${contextIncluded ? "On" : "Off"}</strong></div><button type="button" class="secondary inline-route" data-page="assistant" data-subsection="prompt-context">Configure exposed entity context</button></section><section class="home-assistant-boundary"><div><strong>Guest Mode</strong><p>Adds extra restrictions to the assistant's normal Home Assistant access when active.</p></div><button type="button" class="secondary inline-route compact-button" data-page="capabilities" data-subsection="guest-mode">Configure Guest Mode</button></section>`;
  }
  _usage() {
    const usage = getRouteFeature("usage-maintenance/usage");
    return usage ? usage.renderUsagePage(this, this._result || {}) : this._loading();
  }

  _conversations() {
    return getRouteFeature("data-memory/conversations")?.renderConversations(this) || this._loading();
  }

  _historySettingsMarkup() {
    if (!this._data?.is_admin) return "";
    const error = this._contentData?.load_errors?.find((issue) => issue.key === "config")?.message
      || this._eocHistoryEditorError;
    if (error) return `<section class="content-card"><div class="error" role="alert">Archive settings unavailable: ${this._e(error)}</div><button type="button" class="secondary" data-history-retry="config">Retry Archive settings</button></section>`;
    if (this._configData && this._draftAgentId === this._agentId && !this._eocHistoryEditorLoading) {
      const markup = getConfigurationEditor()?.renderConfiguration(this);
      if (markup) return markup;
    }
    return `<section class="content-card"><div class="loading" role="status">Loading archive settings…</div></section>`;
  }

  _patchHistorySettings() {
    if (this._viewKey?.() !== "data-memory/conversations" || !this._contentData) return false;
    if (!reconcileHistoryConfiguration(this, this._historySettingsMarkup())) return false;
    if (this._configData && this._draftAgentId === this._agentId && !this._eocHistoryEditorLoading
        && !this._eocHistoryEditorError) getConfigurationEditor()?.bindConfiguration(this);
    syncSharedConfigurationBar(this);
    refreshConfigurationErrors(this);
    return true;
  }

  _memories() {
    if (this._memoryKind === "temporary") return getRouteFeature("data-memory/memories")?.renderTemporaryMemories(this);
    return getRouteFeature("memory-browser")?.renderPersistentMemories(this);
  }

  _knowledge() {
    return getRouteFeature("data-memory/knowledge")?.renderKnowledge(this) || this._loading();
  }

  _guestMode() {
    return getRouteFeature("capabilities/guest-mode")?.guestMode(this) || this._loading();
  }

  _setupGuestSelectors() {
    const result = this._result || {};
    const select = (items, value, label, customValue = false) => ({select: {multiple: true, custom_value: customValue, options: items.map((item) => ({value: value(item), label: label(item)}))}});
    this.shadowRoot.querySelectorAll("ha-selector[data-guest-key]").forEach((element) => {
      const type = element.dataset.guestSelector;
      element.hass = this.hass;
      element.value = this._guestDraft?.[element.dataset.guestKey] || [];
      element.selector = type === "entity" ? {entity: {multiple: true}} : type === "area" ? {area: {multiple: true}} : type === "label" ? {label: {multiple: true}} : type === "domain" ? select(result.domains || [], (item) => item, (item) => item, true) : type === "knowledge" ? select(result.knowledge_sources || [], (item) => item.source_id, (item) => `${item.title} — ${item.description || "No description"}`) : type === "group" ? select(result.function_groups || [], (item) => item.id, (item) => `${item.name} — ${item.description}`) : select((result.functions || []).filter((item) => !item.unsafe_in_guest_mode), (item) => item.name, (item) => `${item.name}${item.enabled ? "" : " (disabled)"} — ${item.description || "No description"}`);
      element.addEventListener("value-changed", (event) => {
        if (!this._guestDraft) return;
        this._guestDraft[element.dataset.guestKey] = event.detail.value || [];
        queueMicrotask(() => refreshPageSaveBar(this));
      });
    });
  }

  async _saveGuestPolicy() {
    return savePageChanges(this);
  }

  async _startFreshGuestPolicy() {
    const owner = this._retainedMutationOwner();
    if (!await this._confirm(
      "Start a fresh Guest policy?",
      "Guests can use the entities available to this assistant unless you add exclusions. The saved policy stays in effect until you save.",
      "Start fresh",
    ) || !this._ownsRetainedMutation(owner)) return;
    this._guestDraft = getRouteFeature("memory-browser")?.freshGuestPolicyDraft(this._guestDraft);
    this._guestMigrationReview = true;
    this._guestStartingFresh = true;
    this._render();
  }

  _dateTimeLocal(value) {
    const status = this._result?.status || {};
    for (const field of ["active_from", "active_until"]) {
      if (value && value === status[field] && status[`${field}_local`]) return status[`${field}_local`];
    }
    return scheduleWallTime(value, this._hass?.config?.time_zone || "UTC");
  }

  _runGuestOperation(operation) {
    if (this._guestOperation) return this._guestOperation;
    const release = () => {
      if (this._guestOperation !== pending) return;
      this._guestOperation = null;
      syncAgentPicker(this);
    };
    const pending = Promise.resolve().then(() => operation(release));
    this._guestOperation = pending;
    syncAgentPicker(this);
    return pending.finally(release);
  }

  _patchGuestModeStatus(agentId, status) {
    if (!agentId || !status) return;
    const agent = this._data?.agents?.find((item) => item.subentry_id === agentId);
    if (agent) agent.guest_mode = {...(agent.guest_mode || {}), ...status};
    if (this._agentId === agentId && this._viewKey() === "capabilities/guest-mode" && this._result) {
      this._result = {...this._result, status: {...(this._result.status || {}), ...status},
        ...(status.state === "unavailable" ? emptyGuestMetrics : {})};
    }
  }

  async _refreshGuestModeMutation(agentId, mutationResult) {
    if (this._agentId !== agentId || this._viewKey() !== "capabilities/guest-mode") return;
    const loadToken = ++this._loadToken;
    const submission = captureConfigurationOwner(this);
    const current = () => configurationSubmissionIsCurrent(this, submission)
      && this._agentId === agentId && this._viewKey() === "capabilities/guest-mode" && this._loadToken === loadToken;
    this._patchGuestModeStatus(agentId, mutationResult?.status);
    if (mutationResult?.status?.state === "unavailable") {
      getRouteFeature("capabilities/guest-mode")?.refreshTimedStatus(this);
      return;
    }
    this._result = {...this._result, ...emptyGuestMetrics, loading: {...(this._result?.loading || {}), details: true}};
    const status = this._result.status;
    this._error = null;
    this._render();
    try {
      const details = await this._call("guest_mode", "details");
      if (!current()) return;
      this._result = {...this._result, ...guestDetailsForStatus(this, status, details), loading: {...this._result.loading, details: false},
        load_errors: (this._result.load_errors || []).filter(issue => issue.key !== "details")};
    } catch (err) {
      if (!current()) return;
      this._result = {...this._result, loading: {...this._result.loading, details: false},
        load_errors: [...(this._result.load_errors || []).filter(issue => issue.key !== "details"),
          {key: "details", label: "Guest Mode capabilities", message: err.message || String(err)}]};
    }
    this._render();
  }

  async _recoverSavedGuestSchedule(agentId, submission, intervalSubmission = null) {
    void this._refreshGuestModeMutation(agentId, {status:{state:"unavailable", currently_active:null}});
    const visit = this._loadToken;
    const current = () => configurationSubmissionIsCurrent(this, submission) && this._loadToken === visit;
    try {
      const result = await this._call("guest_mode", "get");
      if (!current()) return;
      if (typeof result?.status?.state !== "string") throw new Error();
      if (intervalSubmission && result.status.state !== "unavailable") {
        getRouteFeature("capabilities/guest-mode")?.acknowledgeGuestInterval(this, intervalSubmission, result.status);
      }
      void this._refreshGuestModeMutation(agentId, result).catch(() => {});
    } catch { /* Leave status unavailable until the next successful read. */ }
  }

  async _presentGuestModeAcknowledgement(agentId, submission, message, result, acknowledgeInterval = null) {
    if (!await presentAcknowledgedMutation(this, submission, message, acknowledgeInterval, result)) return;
    if (!configurationSubmissionIsCurrent(this, submission) || this._viewKey() !== "capabilities/guest-mode") return;
    const refresh = this._refreshGuestModeMutation(agentId, result);
    const loadToken = this._loadToken;
    void refresh.catch(() => {
      if (configurationSubmissionIsCurrent(this, submission) && this._loadToken === loadToken
          && this._viewKey() === "capabilities/guest-mode") {
        this._toast(`${message}, but details could not be refreshed.`, true);
      }
    });
  }

  _updateGuestMode(now = false) {
    return this._runGuestOperation(async release => {
      const agentId = this._agentId;
      const submission = captureConfigurationOwner(this);
      const guest = getRouteFeature("capabilities/guest-mode");
      const intervalSubmission = guest?.captureGuestInterval(this);
      if (!intervalSubmission) {
        this._toast("Reload Guest Mode before changing its interval.", true);
        return;
      }
      try {
        const payload = guest.guestIntervalUpdatePayload(this, intervalSubmission, now);
        const result = await this._call("guest_mode", "update", payload);
        requireMutationAcknowledgement(result?.status && typeof result.status === "object", "the Guest Mode change");
        release();
        await this._presentGuestModeAcknowledgement(agentId, submission, "Guest Mode updated", result, () => {
          getRouteFeature("capabilities/guest-mode")?.acknowledgeGuestInterval(this, intervalSubmission, result.status);
        });
      } catch (err) {
        getRouteFeature("capabilities/guest-mode")?.retainUncertainGuestInterval(this, intervalSubmission, err);
        if (!configurationSubmissionIsCurrent(this, submission)) return;
        if (err?.mutationOutcome === "committed") {
          this._toast(err.message, true);
          await this._recoverSavedGuestSchedule(agentId, submission, intervalSubmission);
        } else this._toast(`Unable to update Guest Mode: ${err.message || String(err)}`, true);
      }
    });
  }

  _disableGuestMode() {
    return getRouteFeature("capabilities/guest-mode")?.disableGuestMode(this);
  }

  _diagnostics(agent) {
    return getRouteFeature("status")?.diagnosticsMarkup(this, agent);
  }

  _dialogOwnership() {
    const owner = `${this._data?.entry_id || ""}|${this._agentId}|${this._viewKey()}|${this._memoryKind || ""}`;
    if (this._eocDialogOwner !== owner) {
      this._eocDialogOwner = owner;
      this._eocOwnedDialogs = new Set();
    }
    return this._eocOwnedDialogs;
  }

  _dialogs() {
    const owned = this._dialogOwnership();
    const view = this._viewKey();
    const configDialogs = routeAssetKind(view) === "agent-config"
      || (view === "data-memory/conversations" && this._data?.is_admin);
    const content = `${view === "data-memory/knowledge" && owned.has("knowledge-dialog") ? `<dialog id="knowledge-dialog" class="editor-dialog wide" aria-labelledby="knowledge-dialog-title"><form id="knowledge-form"><div class="dialog-header"><h2 id="knowledge-dialog-title">Add Knowledge source</h2><button type="button" class="icon close-editor" aria-label="Close">×</button></div><div class="dialog-body"><label>Title<input id="knowledge-title" required></label><label>Description<textarea id="knowledge-description" class="short-textarea" spellcheck="true"></textarea></label>${knowledgeSourceAvailabilityControl()}<label>Content<textarea id="knowledge-content" class="knowledge-editor" required spellcheck="true"></textarea></label><div id="knowledge-counter" class="counter">0 / ${KNOWLEDGE_LIMIT.toLocaleString()} characters</div><div id="knowledge-error" class="inline-error" role="alert"></div></div><div class="dialog-actions"><button type="button" id="knowledge-delete" class="danger" hidden>Delete</button><button type="button" class="secondary close-editor">Cancel</button><button type="submit" id="knowledge-save">Save</button></div></form></dialog>` : ""}
      ${view === "data-memory/memories" && owned.has("memory-dialog") ? `<dialog id="memory-dialog" class="editor-dialog" aria-labelledby="memory-dialog-title"><form id="memory-form"><div class="dialog-header"><h2 id="memory-dialog-title">Add memory</h2><button type="button" class="icon close-editor" aria-label="Close">×</button></div><div class="dialog-body"><label>Memory<textarea id="memory-content" required spellcheck="true" placeholder="What should the agent remember?"></textarea></label><div id="memory-metadata"></div><p id="memory-meta" class="meta"></p><div id="memory-error" class="inline-error" role="alert"></div></div><div class="dialog-actions"><button type="button" id="memory-delete" class="danger" hidden>Delete</button><button type="button" class="secondary close-editor">Cancel</button><button type="submit" id="memory-save">Save</button></div></form></dialog>` : ""}
      ${view === "data-memory/conversations" && owned.has("session-dialog") ? `<dialog id="session-dialog" class="editor-dialog wide" aria-labelledby="session-title"><div class="dialog-header"><h2 id="session-title">Conversation</h2><button type="button" class="icon close-session" aria-label="Close">×</button></div><div id="session-body" class="dialog-body session-body"></div><div class="dialog-actions"><button type="button" class="secondary close-session">Close</button></div></dialog>` : ""}
      ${view === "data-memory/memories" && this._memoryKind !== "temporary" && owned.has("reassign-dialog") ? `<dialog id="reassign-dialog" class="editor-dialog" aria-labelledby="reassign-title"><div class="dialog-header"><h2 id="reassign-title">Assign unowned memory</h2></div><div class="dialog-body"><p class="help">Choose the user or household that should be able to use this older memory.</p><label>Assign to<select id="reassign-scope"></select></label></div><div class="dialog-actions"><button type="button" class="secondary" id="reassign-cancel">Cancel</button><button type="button" id="reassign-save">Assign memory</button></div></dialog>` : ""}
      <dialog id="confirm-dialog" class="editor-dialog confirm-dialog" aria-labelledby="confirm-title"><div class="dialog-header"><h2 id="confirm-title">Confirm</h2></div><div class="dialog-body" role="region" aria-label="Confirmation details"><p id="confirm-message"></p></div><div class="dialog-actions"><button type="button" class="secondary" id="confirm-cancel" autofocus>Cancel</button><button type="button" class="danger" id="confirm-accept">Confirm</button></div></dialog>
      ${view === "capabilities/request-rules" ? (getRouteFeature(view)?.requestRulesDialog(this) || "") : ""}${configDialogs ? getConfigurationEditor()?.configurationDialogs(this) || "" : view === "capabilities/functions" ? getConfigurationTools()?.configurationDialogs(this) || "" : ""}${view === "usage-maintenance/backup-restore" ? getRouteFeature("usage-maintenance/backup-restore")?.renderRestoreTransferDialog(this) || "" : ""}`;
    const usageDialog = view === "usage-maintenance/usage"
      ? getRouteFeature("usage-maintenance/usage")?.requestDetailsDialog() || "" : "";
    const importDialog = owned.has("import-dialog") && this._data?.is_admin === true
      ? this._eocConfigurationImportDialog?.(this) || "" : "";
    return `${content}${view === "data-memory/memories" && this._memoryKind === "temporary" && owned.has("temporary-memory-dialog") ? getRouteFeature(view)?.temporaryDialog(this) || "" : ""}${usageDialog}${importDialog}`;
  }

  _ensureOwnedDialog(id) {
    this._dialogOwnership().add(id);
    const markup = this._dialogs();
    if (markup !== this._eocDialogMarkup || !this.shadowRoot.querySelector(`#${id}`)) {
      updateDialogs(this, markup, {preserveEditors: true});
      this._eocDialogMarkup = markup;
    }
  }

  _bindActiveConversationActions() {
    this.shadowRoot.querySelectorAll(".end-active").forEach((button) => button.addEventListener("click", async () => {
      const agentId = this._agentId;
      const loadToken = this._loadToken;
      const submission = captureConfigurationOwner(this);
      if (!await this._confirm("End active conversation?", "The next matching Assist request will start with fresh model context.", "End conversation")) return;
      if (agentId !== this._agentId || loadToken !== this._loadToken
          || this._viewKey() !== "data-memory/conversations") return;
      this._setSaving(button, true, "Ending…");
      try {
        const response = await this._call("conversations", "end_active", { continuity_key: button.dataset.key });
        requireMutationAcknowledgement(Number.isInteger(response?.ended) && response.ended >= 0, "ending the conversation");
        await presentAcknowledgedMutation(this, submission, "Conversation will start fresh next time", () => {
          if (response?.ended && agentId === this._agentId && loadToken === this._loadToken
              && this._viewKey() === "data-memory/conversations" && this._contentData?.active?.active) {
            this._contentData = {
              ...this._contentData,
              active: {
                ...this._contentData.active,
                active: this._contentData.active.active.filter((item) => item.key !== button.dataset.key),
              },
            };
            getRouteFeature("data-memory/conversations")?.reconcileActiveConversations(this);
          }
        }, response);
      } catch (err) {
        this._toast(`Unable to end conversation: ${err.message || String(err)}`, true);
      } finally {
        this._setSaving(button, false);
      }
    }));
  }

  _bindActions() {
    const root = this.shadowRoot;
    const q = (selector) => root.querySelector(selector);
    q("#retry-local-handling")?.addEventListener("click", event => {
      const button = event.currentTarget;
      button.disabled = true;
      void this._loadConfigurationLiveMetadata("capabilities/home-assistant").finally(() => {
        if (button.isConnected) button.disabled = false;
      });
    });
    if (!["data-memory/knowledge", "data-memory/memories"].includes(this._viewKey())) {
      q("#list-search")?.addEventListener("input", (event) => { this._query = event.target.value; this._updateVisibleList(); });
    }
    const view = this._viewKey();
    q("#reload-frontend")?.addEventListener("click", async () => {
      const current = captureAuthentication(this);
      if (await this._confirmUnsavedNavigation(null) && current()
          && this.isConnected && this._viewKey() === view) window.location.reload();
    });
    q("#retry-assistant-access")?.addEventListener("click", () => this._refreshAssistantAccess());
    q("#retry-route")?.addEventListener("click", () => {
      const retry = this._agentCatalogRetry;
      if (this._data === null) this._loadInitialAgents(true);
      else if (retry && catalogMayPublish(this, retry.context)) {
        void this._loadAgents(retry.selectedId, retry.context.owner, retry.context.intent);
      } else void this._loadSection();
    });
    if (view === "capabilities/scheduled-actions") getRouteFeature(view)?.bindScheduledActions(this);
    if (view === "data-memory/knowledge") getRouteFeature(view)?.bindKnowledge(this);
    if (view === "data-memory/conversations") getRouteFeature(view)?.bindConversationActions(this);
    if (view === "data-memory/conversations") {
      this._bindActiveConversationActions();
      if (!this._historyRetryBound) {
        this._historyRetryBound = true;
        root.addEventListener("click", event => {
          const retry = event.target?.closest?.("[data-history-retry]");
          if (retry && this._viewKey() === "data-memory/conversations") {
            this._historySectionRetries?.[retry.dataset.historyRetry]?.();
          }
        });
      }
    }
    if (view === "usage-maintenance/usage") q("#clear-details")?.addEventListener("click", (event) => this._clearUsageDetails(event.currentTarget));
    q("#test-agent")?.addEventListener("click", () => this._testAgent());
    getRouteFeature("status")?.bindDiagnostics(this);
    if (view === "capabilities/guest-mode") {
      getRouteFeature("capabilities/guest-mode")?.bindGuestInterval(this);
      q("#guest-indefinite")?.addEventListener("change", (event) => { const end = q("#guest-end"); if (end) end.disabled = event.target.checked; });
      q("#guest-review-converted")?.addEventListener("click", () => { this._guestMigrationReview = true; this._render(); });
      q("#guest-start-fresh")?.addEventListener("click", () => this._startFreshGuestPolicy());
      q("#guest-separate-control")?.addEventListener("change", (event) => { this._guestDraft.guest_separate_control_restrictions = event.target.checked; this._render(); q("#guest-separate-control")?.focus({preventScroll:true}); });
      q("#guest-controls-enabled")?.addEventListener("change", (event) => { this._guestDraft.guest_mode_enabled = event.target.checked; });
      root.querySelectorAll("[data-guest-mode]").forEach((element) => element.addEventListener("change", () => { this._guestDraft[element.dataset.guestMode] = element.value; this._render(); }));
      this._setupGuestSelectors();
    }
    if (this._page === "assistant" || view === "data-memory/conversations") getConfigurationEditor()?.bindConfiguration(this);
    if (view === "usage-maintenance/retention") getRouteFeature(view)?.bindRetentionSettings(this);
    if (view === "assistant/prompt-context") this._hydrateExposedAttributes();
    if (view === "usage-maintenance/backup-restore") getRouteFeature(view)?.bindBackupTransfer(this);
    if (view === "capabilities/functions") getConfigurationTools()?.bindTools(this);
    if (view === "capabilities/request-rules") getRouteFeature(view)?.bindRequestRules(this);
    if (view === "overview") bindOverview(this);
    if (view === "guide") bindGuide(this);
    if (this._pendingSettingFocus && root.querySelector(`#${CSS.escape(this._pendingSettingFocus)}`)) {
      const target = this._pendingSettingFocus;
      this._pendingSettingFocus = null;
      const agent = this._agentId;
      const focusIntent = this._eocNavigationFocus;
      const authenticated = captureAuthentication(this);
      requestAnimationFrame(() => {
        if (authenticated() && this._eocNavigationFocus === focusIntent && this.isConnected !== false
            && this._viewKey() === view && this._agentId === agent && !this._error) {
          focusManagementSetting(this.shadowRoot.getElementById(target));
        }
      });
    }
    if (["data-memory/memories", "capabilities/guest-mode"].includes(view)) {
      getRouteFeature("memory-browser")?.bindMemoryBrowser(this);
    }
    if (view === "data-memory/memories") getRouteFeature(view)?.bindTemporaryMemory(this);
    if (view === "data-memory/memory-settings") getRouteFeature(view)?.bindMemorySettings(this);
    if (["capabilities/home-assistant", "capabilities/web-skills"].includes(view)) {
      getRouteFeature("capabilities")?.bindCapabilities(this);
    }
    if (view === "assistant/voice") getRouteFeature(view)?.bindVoiceIdentityCore(this);
    if (view === "capabilities/quiet-hours") getRouteFeature(view)?.bindQuietHours(this);
    const timed = getRouteFeature(view);
    if (timed?.refreshTimedStatus) watchTimedFeatureStatus(this, timed);
    if (view === "usage-maintenance/usage") {
      getRouteFeature(view)?.bindUsageDiagnostics(this);
    }
  }

  async _hydrateExposedAttributes() {
    const target = this.shadowRoot?.querySelector("[data-exposed-feature], .exposed-attribute-settings");
    if (!target) return;
    const agentId = this._agentId;
    const revision = this._configData?.revision;
    const loadToken = this._loadToken;
    try {
      const [feature] = await Promise.all([
        import("./exposed-attributes-ui.js"),
        this._loadConfigurationLiveMetadata("assistant/prompt-context"),
      ]);
      if (!target.isConnected || agentId !== this._agentId
          || loadToken !== this._loadToken
          || revision !== this._configData?.revision
          || this._viewKey() !== "assistant/prompt-context") return;
      target.outerHTML = feature.renderExposedAttributeSettings(this);
      feature.bindExposedAttributeSettings(this);
    } catch (error) {
      if (target.isConnected && agentId === this._agentId
          && loadToken === this._loadToken
          && this._viewKey() === "assistant/prompt-context") {
        target.querySelector(".help").textContent = `Unable to load entity choices: ${error.message || String(error)}`;
      }
    }
  }

  _activate(element, callback) {
    element.addEventListener("click", (event) => { if (!event.target.closest("button") || event.currentTarget === event.target) callback(); });
    element.addEventListener("keydown", (event) => { if ((event.key === "Enter" || event.key === " ") && event.target === element) { event.preventDefault(); callback(); } });
  }

  _updateVisibleList() {
    if (this._viewKey() === "data-memory/knowledge") return getRouteFeature("data-memory/knowledge")?.filterKnowledge(this);
    if (this._viewKey() === "data-memory/memories") return this._memoryKind === "persistent"
      ? getRouteFeature("memory-browser")?.filterPersistentMemories(this)
      : getRouteFeature("data-memory/memories")?.filterTemporaryMemories(this);
    const query = this._query.trim().toLocaleLowerCase();
    this.shadowRoot.querySelectorAll(".list-card").forEach((card) => {
      card.hidden = query && !card.textContent.toLocaleLowerCase().includes(query);
    });
  }

  async _openKnowledge(sourceId = null) {
    if (!sourceId && knowledgeSourcesReadOnly(this._result)) return;
    const feature = getRouteFeature("data-memory/knowledge");
    this._ensureOwnedDialog("knowledge-dialog");
    beginOperation(this, "knowledge-editor");
    this._setSaving(this.shadowRoot.querySelector("#knowledge-save"), false);
    const availability = this.shadowRoot?.querySelector("#knowledge-source-enabled");
    if (availability) availability.checked = true;
    const owner = captureConfigurationOwner(this);
    const root = this.shadowRoot;
    const dialog = root.querySelector("#knowledge-dialog");
    delete dialog.__eocUncertainMutation;
    delete dialog.__eocKnowledgeCreate;
    delete dialog.__eocKnowledgeDuplicateEdit;
    const loadToken = (this._knowledgeLoadToken || 0) + 1;
    this._knowledgeLoadToken = loadToken;
    this._editingSource = null;
    this._knowledgeMode = sourceId ? "edit-loading" : "create";
    setDialogBaseline(this, "knowledge-dialog", null);
    this._setDialogError("knowledge", "");
    root.querySelector("#knowledge-title").value = "";
    root.querySelector("#knowledge-description").value = "";
    root.querySelector("#knowledge-content").value = "";
    root.querySelector("#knowledge-delete").hidden = true;
    root.querySelector("#knowledge-dialog-title").textContent = sourceId ? "Loading source…" : "Add Knowledge source";
    feature.setKnowledgeEditorFields(root, Boolean(sourceId));
    this._editorKind = "knowledge";
    dialog.showModal();
    if (sourceId) {
      try {
        const summary = this._result?.sources?.find(source => source.source_id === sourceId);
        const response = await this._call("knowledge", "get", { source_id: sourceId });
        if (this._knowledgeLoadToken !== loadToken || !dialog.open || !configurationSubmissionIsCurrent(this, owner)) return;
        this._requireKnowledgeSourceRead(response?.source, sourceId, summary);
        this._editingSource = response.source;
        if (availability) availability.checked = response.source.enabled !== false;
        const readOnly = knowledgeSourcesReadOnly(response) || knowledgeSourcesReadOnly(this._result);
        this._knowledgeMode = readOnly ? "view" : "edit";
        root.querySelector("#knowledge-title").value = response.source.title || "";
        root.querySelector("#knowledge-description").value = response.source.description || "";
        root.querySelector("#knowledge-content").value = response.source.content || "";
        root.querySelector("#knowledge-delete").hidden = readOnly;
        root.querySelector("#knowledge-dialog-title").textContent = readOnly ? "View Knowledge source" : "Edit Knowledge source";
        feature.setKnowledgeEditorFields(root, false, readOnly);
      } catch (err) {
        if (this._knowledgeLoadToken !== loadToken || !dialog.open || !configurationSubmissionIsCurrent(this, owner)) return;
        this._knowledgeMode = "edit-error";
        this._setDialogError("knowledge", `Unable to load source: ${err.message || String(err)}`);
        root.querySelector("#knowledge-dialog-title").textContent = "Unable to load source";
      }
    }
    if (["create", "edit"].includes(this._knowledgeMode)) {
      setDialogBaseline(this, "knowledge-dialog", this._knowledgeValues());
    }
    this._updateKnowledgeCounter();
    // The dialog and fields are ready; a deferred focus can steal later input.
    (this._knowledgeMode === "edit-error" ? dialog.querySelector(".close-editor") : root.querySelector("#knowledge-title")).focus();
  }

  async _openMemory(memoryId = null) {
    this._ensureOwnedDialog("memory-dialog");
    beginOperation(this, "memory-editor");
    const dialog = this.shadowRoot.querySelector("#memory-dialog");
    delete dialog.__eocUncertainMutation;
    delete dialog.__eocMemoryDuplicateEdit;
    this._setSaving(this.shadowRoot.querySelector("#memory-save"), false);
    const root = this.shadowRoot;
    root.querySelectorAll("#memory-dialog input,#memory-dialog textarea,#memory-dialog select").forEach(control => {control.disabled = false;});
    const memory = getRouteFeature("memory-browser")?.findPersistentMemory(this, memoryId) || null;
    this._editingMemory = memory ? {...memory} : null;
    this._memoryEditorScope = this._scopeId;
    this._memoryMutationScope = this._scopeId;
    this._memoryEditorAgent = this._agentId;
    this._editorKind = "memory";
    root.querySelector("#memory-dialog-title").textContent = memory ? "Edit memory" : "Add memory";
    root.querySelector("#memory-content").value = memory?.content || "";
    getRouteFeature("data-memory/memories").populateMemoryMetadata(this, memory);
    root.querySelector("#memory-category").value = memory?.category || "general";
    root.querySelector("#memory-delete").hidden = !memory;
    root.querySelector("#memory-meta").textContent = memory ? [memory.source, memory.created_at ? `Created ${this._formatDate(memory.created_at)}` : "", memory.updated_at ? `Updated ${this._formatDate(memory.updated_at)}` : ""].filter(Boolean).join(" · ") : "Categories help organise memories.";
    this._setDialogError("memory", "");
    setDialogBaseline(this, "memory-dialog", this._memoryValues());
    root.querySelector("#memory-dialog").showModal();
    root.querySelector("#memory-content").focus();
  }

  async _requestEditorClose() {
    return this._confirmEditorClose(this.shadowRoot.querySelector(`#${this._editorKind}-dialog`));
  }

  _requireKnowledgeSource(source, expectedId = null) {
    requireMutationAcknowledgement(typeof source?.source_id === "string" && source.source_id.length > 0
      && (expectedId === null || source.source_id === expectedId)
      && typeof source.updated_at === "string" && source.updated_at.length > 0,
      "receiving the Knowledge source and its revision");
  }

  _requireKnowledgeSourceRead(source, expectedId, summary) {
    this._requireKnowledgeSource(source, expectedId);
    // A read supplies the entire editable baseline. Missing metadata must not
    // become an authored empty value on the next whole-source update.
    requireMutationAcknowledgement(["title", "description", "content"].every(key => typeof source[key] === "string")
      && (Object.hasOwn(source, "enabled") ? typeof source.enabled === "boolean" : typeof summary?.enabled !== "boolean"),
      "loading the complete Knowledge source");
  }

  _knowledgeValues() {
    const root = this.shadowRoot;
    return { enabled: root.querySelector("#knowledge-source-enabled")?.checked ?? true, title: root.querySelector("#knowledge-title").value, description: root.querySelector("#knowledge-description").value, content: root.querySelector("#knowledge-content").value };
  }

  _memoryValues() {
    const root = this.shadowRoot;
    return { content: root.querySelector("#memory-content").value, category: root.querySelector("#memory-category").value, ...getRouteFeature("data-memory/memories").memoryMetadataValues(this) };
  }

  _retainedMutationOwner() {
    return {agent: this._agentId, entry: this._selectedAgent()?.entry_id,
      user: this._hass?.user?.id, route: this._viewKey(), scope: this._scopeId,
      kind: this._memoryKind, loadToken: this._loadToken};
  }

  _ownsRetainedMutation(owner, {allowRefresh = false} = {}) {
    return this._agentId === owner.agent && this._selectedAgent()?.entry_id === owner.entry
      && this._hass?.user?.id === owner.user && this._viewKey() === owner.route
      && this._scopeId === owner.scope && this._memoryKind === owner.kind
      && (allowRefresh || this._loadToken === owner.loadToken);
  }

  _revalidateAcknowledgedCollection(owner) {
    if (!this._ownsRetainedMutation(owner, {allowRefresh:true})) return false;
    if (!this.isConnected) {
      if (!owner.user || !owner.entry || !owner.agent) return false;
      // Recovery may have already read the collection before this detached
      // editor's write committed. Hand off only cache invalidation/read intent;
      // the saved response must never become another panel's collection data.
      const sameIdentity = panel => panel._agentId === owner.agent
        && panel._selectedAgent?.()?.entry_id === owner.entry && panel.hass?.user?.id === owner.user;
      this._eocAcknowledgedCollection = panel => {
        if (!panel.isConnected || !sameIdentity(this) || !sameIdentity(panel)) return {accepted:false, refreshing:false};
        panel._invalidateAfterMutation(owner.agent, owner.route === "data-memory/knowledge" ? "knowledge" : "memories", "update");
        return {accepted:true, refreshing:panel._revalidateAcknowledgedCollection(owner)};
      };
      return false;
    }
    // A read completed during this save may precede its commit, or may contain
    // a newer write than this acknowledgement. Re-read through the normal route
    // ownership guards instead of applying an old response over either case.
    void this._loadSection(true).catch(() => {
      if (this.isConnected && this._ownsRetainedMutation(owner, {allowRefresh:true})) {
        this._toast("Changes saved, but the collection could not be refreshed. Refresh this section to retry.", true);
      }
    });
    return true;
  }

  _patchScopeCount(scopeId, field, delta) {
    const scopes = this._data?.scopes;
    if (!Array.isArray(scopes)) return;
    this._data.scopes = scopes.map(scope => scope.scope_id === scopeId
      ? {...scope, [field]: Math.max(0, Number(scope[field] || 0) + delta)} : scope);
    const key = this._scopeCatalogKey();
    if (key) {
      this._scopeCatalogCache.set(key, this._data.scopes);
      this._eocScopeCatalogTimes.set(key, Date.now());
      this._scopeCatalogVisitKey = key;
    }
  }

  async _saveKnowledge() {
    const button = this.shadowRoot.querySelector("#knowledge-save");
    const dialog = this.shadowRoot.querySelector("#knowledge-dialog");
    if (button.disabled || knowledgeSourcesReadOnly(this._result) || dialog.__eocUncertainMutation
        || !["create", "edit"].includes(this._knowledgeMode)) return;
    const editing = this._knowledgeMode === "edit";
    const previousCreate = editing ? null : dialog.__eocKnowledgeCreate;
    const retrying = previousCreate?.pending === true;
    const values = retrying ? previousCreate.values : this._knowledgeValues();
    const edit = editing ? {source_id:this._editingSource.source_id, expected_revision:this._editingSource.updated_at} : null;
    for (const [label, value, limit] of [
      ["Title", normalizedKnowledgeLine(values.title), KNOWLEDGE_TITLE_LIMIT],
      ["Description", normalizedKnowledgeLine(values.description), KNOWLEDGE_DESCRIPTION_LIMIT],
      ["Content", normalizedKnowledgeContent(values.content), KNOWLEDGE_LIMIT],
    ]) {
      if (codePointLength(value) > limit) {
        this._setDialogError("knowledge", `${label} must be at most ${formatUsageNumber(limit)} characters.`);
        return;
      }
    }
    // Keep an unacknowledged create bound to the exact original submission.
    // Edits made while it was pending stay available for a later update.
    let create = editing ? null : previousCreate;
    if (!editing && (!create || !same(create.values, values))) {
      const random = globalThis.crypto.getRandomValues(new Uint8Array(16));
      create = {values, token:Array.from(random, byte => byte.toString(16).padStart(2, "0")).join("")};
    }
    if (create) {
      create.pending = true;
      dialog.__eocKnowledgeCreate = create;
    }
    const owner = this._retainedMutationOwner();
    const submission = captureConfigurationOwner(this);
    const ownsOperation = beginOperation(this, "knowledge-editor");
    const ownsEditor = () => ownsOperation() && dialog.open
      && this.shadowRoot.querySelector("#knowledge-dialog") === dialog;
    const current = () => ownsEditor() && configurationSubmissionIsCurrent(this, submission)
      // A reconnect read can refresh the same editor's list without changing
      // its operation, dialog or owner. Its save still needs acknowledgement.
      && this._ownsRetainedMutation(owner, {allowRefresh:true});
    const confirmEdit = editing && same(dialog.__eocKnowledgeDuplicateEdit, {edit, values});
    delete dialog.__eocKnowledgeDuplicateEdit;
    this._setDialogError("knowledge", "");
    this._setSaving(button, true);
    try {
      const response = await this._call("knowledge", editing ? "update" : "create", {
        ...(editing ? {...edit, confirm_duplicate:confirmEdit} : {
          create_token:create.token, confirm_duplicate:create.confirmDuplicate === true,
        }), ...values,
      });
      if (!current()) {
        // Retired authentication cannot adopt this reply, but the original
        // draft must not become a fresh create when it is recovered later.
        if (ownsEditor()) requireMutationAcknowledgement(false, "reconciling the Knowledge save after its owner changed");
        return;
      }
      if (response?.status === "duplicate") {
        if (create) create.pending = false;
        if (same(this._knowledgeValues(), values)) {
          if (create) create.confirmDuplicate = true;
          else dialog.__eocKnowledgeDuplicateEdit = {edit, values};
          this._setDialogError("knowledge", "Another Knowledge source has the same content. Select Save again to keep both sources.");
        }
        return;
      }
      if (create && response?.status === "deleted_after_create") {
        return await getRouteFeature("data-memory/knowledge").presentDeletedKnowledgeCreation(
          this, dialog, values, owner, submission, response);
      }
      const ownsList = this._ownsRetainedMutation(owner);
      this._requireKnowledgeSource(response?.source, edit?.source_id ?? null);
      delete dialog.__eocKnowledgeCreate;
      // Retain the committed identity before touching the collection or DOM. A
      // failed patch/close must never turn the next save into another create.
      this._editingSource = response.source;
      this._knowledgeMode = "edit";
      setDialogBaseline(this, "knowledge-dialog", values);
      return await presentAcknowledgedMutation(this, submission, editing ? "Knowledge source updated" : "Knowledge source saved", async () => {
        if (ownsList && !retrying && !getRouteFeature("data-memory/knowledge")?.applyKnowledgeMutation(this, response)) throw new Error("The saved source could not be displayed.");
        this._setSaving(button, false);
        const returnFocus = Boolean(dialog.contains?.(this.shadowRoot.activeElement));
        if (same(this._knowledgeValues(), values)) dialog.close();
        else {
          // Acknowledge this submission without discarding text authored while
          // it was saving. A subsequent save updates the acknowledged record.
          this.shadowRoot.querySelector("#knowledge-delete").hidden = false;
          this.shadowRoot.querySelector("#knowledge-dialog-title").textContent = "Edit Knowledge source";
        }
        // The editor owns its acknowledgement across a refresh, but only the
        // original visit owns collection data. A newer read must remain intact.
        if (ownsList && !retrying) writeSectionCache(this, this._sectionCacheKey(), this._result);
        this._render();
        if (returnFocus && !dialog.open) getRouteFeature("data-memory/knowledge")?.restoreKnowledgeFocus(this.shadowRoot, response.source.source_id);
        if (retrying || !this.isConnected || !this._ownsRetainedMutation(owner)) this._revalidateAcknowledgedCollection(owner);
      }, response);
    } catch (err) {
      const uncertain = err?.mutationOutcome === "uncertain";
      const committed = err?.mutationOutcome === "committed";
      if (create) create.pending = uncertain || committed;
      else if (ownsEditor() && (uncertain || committed)) dialog.__eocUncertainMutation = err;
      if (current()) {
        const message = err.message || String(err);
        this._setDialogError("knowledge", create?.pending
          ? `${uncertain ? "The save outcome is unknown." : message} Select Save again to recover the original submission.`
          : committed ? message : `Unable to save source: ${message}`);
      }
    } finally {
      if (ownsEditor()) {
        this._setSaving(button, false);
        if (dialog.__eocUncertainMutation || this._knowledgeMode === "view") button.disabled = true;
      }
    }
  }

  async _saveMemory() {
    const button = this.shadowRoot.querySelector("#memory-save");
    if (button.disabled || this.shadowRoot.querySelector("#memory-dialog").__eocUncertainMutation) return;
    const values = this._memoryValues();
    const editing = Boolean(this._editingMemory);
    const temporary = values.type === "temporary";
    const sourceScope = this._memoryMutationScope;
    const owner = this._retainedMutationOwner();
    const submission = captureConfigurationOwner(this);
    const dialog = this.shadowRoot.querySelector("#memory-dialog");
    const ownsOperation = beginOperation(this, "memory-editor");
    const ownsEditor = () => ownsOperation() && dialog.open && this.shadowRoot.querySelector("#memory-dialog") === dialog;
    const current = () => ownsEditor() && configurationSubmissionIsCurrent(this, submission)
      && this._ownsRetainedMutation(owner, {allowRefresh:true});
    // Temporary creation has no movable-record editor in this form. Keep its
    // fields stable until acknowledgement rather than risk a duplicate add.
    // Persistent content/metadata can keep changing; only its type is fixed.
    const locked = [...dialog.querySelectorAll(temporary ? "input,textarea,select" : "#memory-type")]
      .map(control => ({control, disabled:control.disabled}));
    const unlock = () => { for (const {control, disabled} of locked) control.disabled = disabled; };
    for (const {control} of locked) control.disabled = true;
    this._setDialogError("memory", "");
    this._setSaving(button, true);
    try {
      if (this._memoryEditorAgent !== this._agentId || this._memoryEditorScope !== this._scopeId) throw new Error("The selected agent or scope changed. Close and reopen this editor.");
      if (!temporary && this._editingMemory && !this._editingMemory.revision) throw new Error("Refresh the Memory list and reopen this editor before saving.");
      const feature = getRouteFeature("data-memory/memories");
      const payload = {
        scope_id: sourceScope,
        ...(this._editingMemory ? {memory_id: this._editingMemory.memory_id, expected_revision: this._editingMemory.revision} : {}),
        ...feature.memoryMutationValues(values, this._editingMemory),
        ...(temporary ? {expires_at: values.expires_at, local_times: {expires_at: values.expires_at}} : {}),
      };
      const confirmDuplicate = editing && !temporary && same(dialog.__eocMemoryDuplicateEdit, payload);
      delete dialog.__eocMemoryDuplicateEdit;
      const response = await this._call("memories", temporary ? (editing ? "temporary_update" : "temporary_add") : editing ? "update" : "add", {
        ...payload, ...(editing && !temporary ? {confirm_duplicate:confirmDuplicate} : {}),
      });
      if (!current()) {
        if (ownsEditor()) requireMutationAcknowledgement(false, "reconciling the Memory save after its owner changed");
        return;
      }
      if (!temporary && editing && response?.status === "duplicate") {
        if (same(this._memoryValues(), values)) {
          dialog.__eocMemoryDuplicateEdit = payload;
          this._setDialogError("memory", "An identical memory exists in the selected scope. Select Save again to keep both records.");
        }
        return;
      }
      const savedScope = response?.scope_id ?? (temporary && editing ? sourceScope : null);
      const noChanges = "Memory already exists; no changes made";
      const message = temporary ? (response?.status === "unchanged" ? noChanges
        : editing || response?.status === "updated" ? "Memory updated" : "Memory added")
        : feature.persistentMemorySaveAcknowledgement(response, values, this._editingMemory);
      if (!temporary && !editing && response?.status === "duplicate") {
        // A confirmed no-op owns no saved edit. Preserve the Add draft and its
        // baseline, counts, and identity, including fields changed while waiting.
        // Incomplete duplicate details cannot make that no-op an uncertain write.
        return await presentAcknowledgedMutation(this, submission, message || noChanges, () => {
          if (current()) this._setDialogError("memory", message
            ? `${message}. Your draft is preserved; close it and open the existing memory to edit.`
            : "The server confirmed no changes, but existing memory details were incomplete or did not match this request. Your draft is preserved; refresh the list before editing the existing memory.");
        }, response);
      }
      requireMutationAcknowledgement(response?.memory?.memory_id && savedScope && message, "saving the memory");
      this._editingMemory = {...response.memory};
      this._memoryMutationScope = savedScope;
      setDialogBaseline(this, "memory-dialog", values);
      return await presentAcknowledgedMutation(this, submission, message, async () => {
        const ownsList = this._ownsRetainedMutation(owner);
        let needsRefresh = false;
        if (ownsList && temporary) {
          if (savedScope === owner.scope && owner.kind === "temporary") {
            needsRefresh = !feature.applyTemporaryMemoryMutation(this, response);
          }
          if (response.status === "created") this._patchScopeCount(savedScope, "temporary_memory_count", 1);
        } else if (ownsList && owner.kind === "persistent" && !await getRouteFeature("data-memory/memories")?.applyPersistentMemoryMutation(this, response, {sourceScope: owner.scope})) throw new Error("The saved memory response was incomplete.");
        if (!current()) return;
        this._setSaving(button, false);
        unlock();
        const returnFocus = Boolean(dialog.contains?.(this.shadowRoot.activeElement));
        if (same(this._memoryValues(), values)) dialog.close();
        else {
          this._editingMemory = {...response.memory};
          this._memoryMutationScope = savedScope;
          setDialogBaseline(this, "memory-dialog", values);
          this.shadowRoot.querySelector("#memory-type").disabled = true;
          this.shadowRoot.querySelector("#memory-delete").hidden = false;
          this.shadowRoot.querySelector("#memory-dialog-title").textContent = "Edit memory";
        }
        if (ownsList && !temporary && response.status === "created") this._patchScopeCount(savedScope, "memory_count", 1);
        else if (ownsList && editing && savedScope !== sourceScope) {
          this._patchScopeCount(sourceScope, "memory_count", -1);
          this._patchScopeCount(savedScope, "memory_count", 1);
        }
        if (ownsList) this._patchScopeCount(owner.scope, "memory_count", 0);
        if (ownsList && !temporary && response.status === "created") this._selectedAgent().memory_count = Number(this._selectedAgent().memory_count || 0) + 1;
        this._render();
        if (returnFocus && !dialog.open) getRouteFeature("data-memory/memories")?.restoreMemoryFocus(this.shadowRoot, response.memory.memory_id);
        if (needsRefresh || !this.isConnected || !this._ownsRetainedMutation(owner)) this._revalidateAcknowledgedCollection(owner);
      }, response);
    } catch (err) {
      if (ownsEditor() && ["uncertain", "committed"].includes(err?.mutationOutcome)) dialog.__eocUncertainMutation = err;
      if (current()) this._setDialogError("memory", err.mutationOutcome === "committed" ? err.message : `Unable to save memory: ${err.message || String(err)}`);
    } finally { if (ownsEditor()) { unlock(); this._setSaving(button, false); if (dialog.__eocUncertainMutation) button.disabled = true; const type = this.shadowRoot.querySelector("#memory-type"); if (this._editingMemory && type) type.disabled = true; } }
  }

  async _deleteSource(sourceId, fromDialog = false, button = null) {
    const owner = this._retainedMutationOwner();
    const submission = captureConfigurationOwner(this);
    if (!sourceId || knowledgeSourcesReadOnly(this._result)
        || !await this._confirm("Delete Knowledge source?", "Deleting this source prevents future Knowledge retrieval. Previously shared information and conversation history remain.", "Delete")) return;
    if (!configurationSubmissionIsCurrent(this, submission) || !this._ownsRetainedMutation(owner)) return;
    if (knowledgeSourcesReadOnly(this._result)) return;
    this._setSaving(button, true, "Deleting…");
    try {
      const response = await this._call("knowledge", "delete", { source_id: sourceId, confirm: true });
      if (!this._ownsRetainedMutation(owner)) return;
      requireMutationAcknowledgement([0, 1].includes(response?.deleted), "deleting the Knowledge source");
      if (response.deleted === 0) throw new Error("No Knowledge source was deleted. Refresh this section before retrying.");
      return await presentAcknowledgedMutation(this, submission, "Knowledge source deleted", async () => {
        if (!getRouteFeature("data-memory/knowledge")?.applyKnowledgeMutation(this, response, sourceId)) throw new Error("The deleted source could not be removed from the display.");
        if (fromDialog) this.shadowRoot.querySelector("#knowledge-dialog").close();
        writeSectionCache(this, this._sectionCacheKey(), this._result);
        this._render();
      }, response);
    } catch (err) { this._toast(`Unable to delete source: ${err.message || String(err)}`, true); }
    finally { this._setSaving(button, false); }
  }

  async _deleteMemory(memoryId, fromDialog = false, button = null) {
    const sourceScope = fromDialog && this._editingMemory?.memory_id === memoryId
      ? this._memoryMutationScope : this._scopeId;
    const owner = this._retainedMutationOwner();
    const submission = captureConfigurationOwner(this);
    if (!memoryId || !await this._confirm("Delete memory?", "This memory will be permanently removed from the selected scope.", "Delete")) return;
    if (!configurationSubmissionIsCurrent(this, submission) || !this._ownsRetainedMutation(owner)) return;
    this._setSaving(button, true, "Deleting…");
    try {
      const response = await this._call("memories", "delete", { scope_id: sourceScope, memory_id: memoryId });
      if (!this._ownsRetainedMutation(owner)) return;
      requireMutationAcknowledgement([0, 1].includes(response?.deleted), "deleting the memory");
      if (response.deleted === 0) throw new Error("No memory was deleted. Refresh this section before retrying.");
      return await presentAcknowledgedMutation(this, submission, "Memory deleted", async () => {
        if (!await getRouteFeature("data-memory/memories")?.applyPersistentMemoryMutation(this, response, {deletedId: memoryId, sourceScope: owner.scope})) throw new Error("The deleted memory could not be removed from the display.");
        if (!this._ownsRetainedMutation(owner)) return;
        if (fromDialog) this.shadowRoot.querySelector("#memory-dialog").close();
        this._patchScopeCount(sourceScope, "memory_count", -1);
        this._selectedAgent().memory_count = Math.max(0, Number(this._selectedAgent().memory_count || 0) - 1);
        getRouteFeature("data-memory/memories")?.reconcileMemories(this);
        this.shadowRoot.querySelector("#add-memory")?.focus({preventScroll: true});
      }, response);
    } catch (err) { this._toast(`Unable to delete memory: ${err.message || String(err)}`, true); }
    finally { this._setSaving(button, false); }
  }

  _adjustConversationScopeCount(delta) {
    const patch = (scopes) => (scopes || []).map((scope) => scope.scope_id === this._scopeId
      ? {...scope, conversation_count: Math.max(0, Number(scope.conversation_count || 0) + delta)}
      : scope);
    if (this._data?.scopes) this._data.scopes = patch(this._data.scopes);
    const key = this._scopeCatalogKey("data-memory/conversations");
    if (key && this._scopeCatalogCache.has(key)) {
      this._scopeCatalogCache.set(key, patch(this._scopeCatalogCache.get(key)));
    }
  }

  async _deleteSession(sessionId, button = null) {
    const submission = captureConfigurationOwner(this);
    const agentId = this._agentId;
    const scopeId = this._scopeId;
    const loadToken = this._loadToken;
    if (!await this._confirm("Delete conversation?", "This retained conversation and its turns will be permanently removed.", "Delete")) return;
    if (agentId !== this._agentId || scopeId !== this._scopeId || loadToken !== this._loadToken
        || this._viewKey() !== "data-memory/conversations") return;
    this._setSaving(button, true, "Deleting…");
    try {
      const response = await this._call("conversations", "delete", { scope_id: scopeId, session_id: sessionId });
      requireMutationAcknowledgement(Number.isInteger(response?.deleted_sessions) && response.deleted_sessions >= 0, "deleting the conversation");
      return await presentAcknowledgedMutation(this, submission, "Conversation deleted", async () => {
        if (response?.deleted_sessions && agentId === this._agentId && scopeId === this._scopeId
            && loadToken === this._loadToken && this._viewKey() === "data-memory/conversations"
            && this._contentData?.sessions) {
          const current = this._contentData.sessions;
          const sessions = (current.sessions || []).filter((item) => item.session_id !== sessionId);
          const removed = (current.sessions || []).length - sessions.length;
          const searching = this._eocHistoryMode === "search";
          const offset = Number(current.offset || 0);
          const previousPage = removed && !sessions.length && offset > 0;
          const refillPage = removed && (current.has_more || current.browse_limit_reached);
          this._contentData = {
            ...this._contentData,
            // Search pages contain turns: the deleted conversation may also
            // have matches before this page. Only a fresh search can rebase it.
            sessions: searching ? {
              sessions: [], results: [], offset: 0, returned: 0,
              has_more: false, next_offset: null,
            } : {
              ...current,
              sessions,
              returned: Math.max(0, Number(current.returned ?? current.sessions?.length ?? 0) - removed),
              ...(Number.isFinite(Number(current.total))
                ? {total: Math.max(0, Number(current.total) - removed)}
                : {}),
            },
          };
          if (removed) this._adjustConversationScopeCount(-1);
          if (searching || previousPage || refillPage) {
            // Refill a shortened middle page so Next and Previous use the
            // same page boundaries after the server removes the row.
            const nextPage = searching ? 0 : previousPage ? Math.max(0, offset - Number(current.limit || 50)) : offset;
            if (!await getRouteFeature("data-memory/conversations").loadConversationPage(this, nextPage)) throw new Error("Conversation history could not be refreshed.");
          } else {
            this._render();
          }
        }
      }, response);
    } catch (err) {
      this._toast(`Unable to delete conversation: ${err.message || String(err)}`, true);
    } finally {
      this._setSaving(button, false);
    }
  }

  _openReassign(memoryId) {
    this._ensureOwnedDialog("reassign-dialog");
    this.shadowRoot.querySelector("#reassign-scope").innerHTML = this._scopeOptions("memories", true, true);
    this._reassignMemoryId = memoryId;
    this.shadowRoot.querySelector("#reassign-dialog").showModal();
  }

  async _saveReassign(button = null) {
    const submission = captureConfigurationOwner(this);
    const target = this.shadowRoot.querySelector("#reassign-scope").value;
    if (!target) return;
    this._setSaving(button, true, "Assigning…");
    try {
      const result = await this._call("memories", "reassign_legacy", { scope_id: "__anonymous__", target_scope_id: target, memory_ids: [this._reassignMemoryId] });
      requireMutationAcknowledgement(Number.isInteger(result?.reassigned) && result.reassigned >= 0, "reassigning the memory");
      return await presentAcknowledgedMutation(this, submission, `Reassigned ${formatUsageNumber(result.reassigned)} memory record${result.reassigned === 1 ? "" : "s"}`, async () => {
          this.shadowRoot.querySelector("#reassign-dialog").close();
          await this._refreshAfterMutation();
      }, result);
    } catch (err) { this._toast(`Unable to reassign memory: ${err.message || String(err)}`, true); }
    finally { this._setSaving(button, false); }
  }

  async _clearUsageDetails(button = null) {
    const owner = this._retainedMutationOwner();
    const submission = captureConfigurationOwner(this);
    if (!await this._confirm("Clear recent usage details?", "Remove recent runs and requests. Usage totals are kept.", "Clear details")) return;
    if (!configurationSubmissionIsCurrent(this, submission) || !this._ownsRetainedMutation(owner)) return;
    this._setSaving(button, true, "Clearing…");
    try {
      const response = await this._call("usage", "clear_details", { confirm: true });
      if (!this._ownsRetainedMutation(owner)) return;
      requireMutationAcknowledgement([response?.deleted_requests, response?.deleted_runs].every(value => Number.isInteger(value) && value >= 0), "clearing usage details");
      return await presentAcknowledgedMutation(this, submission, "Recent usage details cleared", async () => {
        const {clearedUsageProjection} = await import("./usage-data.js");
        if (!this._ownsRetainedMutation(owner)) return;
        this._usageDetailGeneration = (this._usageDetailGeneration || 0) + 1;
        const {current, cached} = clearedUsageProjection(this._result, response);
        this._result = current;
        writeSectionCache(this, this._sectionCacheKey(), cached);
        this.shadowRoot.querySelector("#usage-request-dialog")?.close();
        this._render();
        getRouteFeature("usage-maintenance/usage")?.reconcileUsageSecondary(this, "runs");
      }, response);
    }
    catch (err) { this._toast(`Unable to clear details: ${err.message || String(err)}`, true); }
    finally { this._setSaving(button, false); }
  }

  _testAgent() {
    return getRouteFeature("status")?.testAgent(this);
  }

  async _refreshAfterMutation() {
    await this._loadSection(true);
  }

  _confirm(title, message, confirmLabel = "Confirm", agent = this._selectedAgent?.(), {danger = true} = {}) {
    const subject = this._eocDecisionConfirmSubject || "";
    this._eocDecisionConfirmSubject = "";
    const root = this.shadowRoot;
    if (this.isConnected === false || this._eocPresentationBlocked || this._confirmResolver) return Promise.resolve(false);
    const dialog = root.querySelector("#confirm-dialog");
    if (!dialog) return Promise.resolve(false);
    root.querySelector("#confirm-title").textContent = title;
    root.querySelector("#confirm-message").textContent = message;
    const accept = root.querySelector("#confirm-accept");
    accept.textContent = confirmLabel;
    accept.classList.toggle("danger", danger);
    enhanceConfirmationScope(this, subject, agent);
    dialog.showModal();
    prepareConfirmationDetails(dialog);
    return new Promise((resolve) => { this._confirmResolver = resolve; });
  }

  _resolveConfirm(value) {
    const resolver = this._confirmResolver;
    this._confirmResolver = null;
    if (!resolver) return;
    const dialog = this.shadowRoot?.querySelector?.("#confirm-dialog");
    try { if (dialog?.open) dialog.close(); }
    finally { resolver(value); }
  }

  _setSaving(button, saving, label = "Saving…") {
    if (!button) return;
    if (saving && !button.dataset.label) button.dataset.label = button.textContent;
    button.disabled = saving;
    button.textContent = saving ? label : button.dataset.label || "Save";
  }

  _setDialogError(kind, message) {
    const element = this.shadowRoot.querySelector(`#${kind}-error`);
    if (element) element.textContent = message;
  }

  _updateKnowledgeCounter() {
    const value = this.shadowRoot.querySelector("#knowledge-content")?.value || "";
    const length = codePointLength(normalizedKnowledgeContent(value));
    this.shadowRoot.querySelector("#knowledge-counter").textContent = `${formatUsageNumber(length)} / ${formatUsageNumber(KNOWLEDGE_LIMIT)} characters`;
  }

  _toast(message, error = false) {
    if (this._eocPresentationBlocked) return;
    const toast = this.shadowRoot.querySelector("#toast");
    if (!toast) return;
    toast.textContent = message;
    toast.className = `toast visible${error ? " toast-error" : ""}`;
    clearTimeout(this._toastTimer);
    this._toastTimer = setTimeout(() => { toast.className = "toast"; }, 5000);
  }

  _scopePicker() {
    if (this._viewKey() === "data-memory/memories" && this._memoryKind === "temporary") return getRouteFeature("data-memory/memories")?.renderTemporaryScopePicker(this);
    const memories = this._viewKey() === "data-memory/memories";
    const hasEmpty = (this._data?.scopes || []).some((scope) => (memories ? scope.memory_count : scope.conversation_count) === 0 && scope.scope_type === "user" && !scope.is_current_user);
    return `${memories ? "" : `<section class="page-intro"><h1>Conversation history</h1><p>Recent conversations can continue when the same user or device speaks again. Review or search retained conversations below.</p></section>`}<section class="scope-bar ${memories ? "memory-scope" : ""}" aria-label="${memories ? "Memory scope" : "Conversation scope"}"><span class="scope-title">${memories ? "Memory scope" : "Conversation scope"}</span><label><span>${memories ? "Show memories available to" : "Show conversations belonging to"}</span><select id="scope">${this._scopeOptions(memories ? "memories" : "conversations")}</select></label>${hasEmpty ? `<label class="show-empty"><input id="show-empty-scopes" type="checkbox" ${this._showEmptyScopes ? "checked" : ""}> Show users with no ${memories ? "memories" : "conversations"}</label>` : ""}${this._data?.is_admin ? `<small>You can view data for all users because you are an administrator.</small>` : ""}</section>`;
  }

  _scopeOptions(section, includeEmpty = this._showEmptyScopes, excludeLegacy = false) {
    const key = section === "memories" ? "memory_count" : "conversation_count";
    const scopes = [...(this._data?.scopes || [])].filter((scope) =>
      (!excludeLegacy || scope.scope_type !== "anonymous_legacy")
      && (scope.scope_id === this._scopeId || scope.is_current_user || scope[key] > 0 || scope.scope_type !== "user" || includeEmpty)
    );
    scopes.sort((a, b) => {
      if (a.scope_type === "anonymous_legacy") return 1;
      if (b.scope_type === "anonymous_legacy") return -1;
      if (a.is_current_user !== b.is_current_user) return a.is_current_user ? -1 : 1;
      const populated = Number(b[key] > 0) - Number(a[key] > 0);
      return populated || a.display_name.localeCompare(b.display_name);
    });
    return scopes.map((scope) => `<option value="${this._e(scope.scope_id)}" ${scope.scope_id === this._scopeId ? "selected" : ""}>${this._e(scope.display_name)} (${formatUsageNumber(scope[key] || 0)})${scope.is_current_user ? " · You" : ""}</option>`).join("");
  }

  _filtered(items, value) {
    const query = this._query.trim().toLocaleLowerCase();
    return query ? items.filter((item) => value(item).toLocaleLowerCase().includes(query)) : items;
  }

  _metric(title, value, detail = "") { const display = typeof value === "number" && Number.isFinite(value) ? formatUsageNumber(value) : String(value); return `<article class="metric"><span>${this._e(title)}</span><strong>${this._e(display)}</strong>${detail ? `<small>${this._e(String(detail))}</small>` : ""}</article>`; }
  _toggle(id, label, checked) { return `<label class="toggle"><span>${this._e(label)}</span><input id="${id}" type="checkbox" role="switch" ${checked ? "checked" : ""}></label>`; }
  _loading() { return `<div class="loading" role="status"><span class="spinner"></span>Loading…</div>`; }
  _routeError(message) {
    const failure = this._eocFrontendFailure;
    const asset = failure && failure.view === this._viewKey() && failure.message === message;
    const title = asset ? failure.title || "Unable to load this frontend section" : "Unable to load this section";
    const help = asset ? "Check your connection and retry. If the problem continues, reload the panel. Reloading can discard unsaved changes." : message;
    return `<section class="route-error-state" role="alert">
      <div><strong>${this._e(title)}</strong><p>${this._e(help)}</p></div>
      <div class="actions">
        <button type="button" class="secondary" id="retry-route">Retry</button>
        ${asset ? `<button type="button" class="secondary" id="reload-frontend">Reload panel</button>` : ""}
      </div>
    </section>`;
  }
  _empty(message) { return `<div class="empty">${this._e(message)}</div>`; }
  _label(value) { return value[0].toUpperCase() + value.slice(1); }
  _titleCase(value) { return String(value || "").replaceAll("_", " ").replace(/\b\w/g, (letter) => letter.toUpperCase()); }
  _formatDate(value, timeZoneName) {
    return formatManagementTimestamp(value, this._hass?.config?.time_zone, timeZoneName);
  }
  _e(value) { return String(value ?? "").replace(/[&<>"']/g, (character) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[character]); }

}

if (!customElements.get("extended-openai-management-panel")) {
  customElements.define("extended-openai-management-panel", ExtendedOpenAIManagementPanel);
}
