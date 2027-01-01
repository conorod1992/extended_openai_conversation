import {syncOverviewBroadcastDestination} from "./overview-destination.js";
import {setProseDirection} from "./prose-direction.js";
import {bindMobileShell, globalManagementView, mobileDestinations, mobileScopeMarkup} from "./management-mobile-shell.js";
import {captureOverviewFocus, restoreOverviewFocus} from "./overview-focus.js";
import {updateDialogs} from "./management-dialogs.js";
import {NAVIGATION, pageMetadata} from "./frontend-navigation.js";
import {writeOptionalStorage} from "./browser-storage.js";
import {retireAssistantDraft} from "./management-catalog-ownership.js";
import {assistantSetup, bindAssistantActions} from "./assistant-actions-menu.js";

export function renderMemoriesIntro(panel) {
  if (panel._viewKey() !== "data-memory/memories") return "";
  return '<section class="page-intro memories-intro"><h1>Memories</h1>'
    + (panel._canAccessView?.("data-memory", "memory-settings") !== false
      ? '<button type="button" class="quiet inline-route" data-page="data-memory" data-subsection="memory-settings">Memory settings</button>' : "")
    + '</section>';
}

export function renderManagementRoute(panel, agent) {
  const access = panel._eocAssistantAccess;
  const notice = access && access.userId === panel.hass?.user?.id
    ? access.failed
      ? '<section class="notice warning" role="alert"><p>Assistant access could not be refreshed.</p><button type="button" class="secondary" id="retry-assistant-access">Retry assistant access</button></section>'
      : '<p class="notice" role="status">Refreshing assistant access…</p>'
    : "";
  const copies = (panel._visibleRecoveryCopies?.() || []).filter(copy => copy !== panel._eocRemovedAssistant);
  return notice + copies.map(copy => renderRecoveryCopy(panel, copy)).join("") + renderRouteContent(panel, agent);
}

function renderRouteContent(panel, agent) {
  if (panel._eocRemovedAssistant) {
    const recovery = panel._eocRemovedAssistant;
    const mayReview = !recovery.isAdmin || panel._data?.is_admin === true;
    return `<section class="content-card" data-assistant-recovery aria-label="Assistant removed"><h1>Assistant removed</h1><p>The selected assistant is no longer available. Choose an available assistant to continue.</p>${mayReview ? recoveryValues(panel, recovery) : ""}</section>`;
  }
  if (panel._canAccessView?.(panel._page, panel._subsection) === false && panel._data?.is_admin === false) {
    return panel._empty("Administrator permission is required for this section.");
  }
  if (panel._error) return panel._routeError(panel._error);
  if (panel._busy) return panel._loadingContent?.(agent) || panel._loading();
  if (!agent && !["overview", "guide", "capabilities/quiet-hours"].includes(panel._viewKey())) return assistantSetup(panel);
  const section = panel._page === "assistant" && pageMetadata("assistant").sections.find(item => item.id === panel._subsection);
  const limited = agent?.read_only && !globalManagementView(panel)
    && ["overview", "capabilities", "data-memory"].includes(panel._page);
  const access = limited
    ? '<p class="notice" data-read-only><strong>Read-only assistant.</strong> Actions and external tools are blocked in conversation. You can still manage saved settings and data here.</p>'
    : "";
  return (section ? `<section class="page-intro"><h1>${section.label}</h1><p>${section.description} Changes save together.</p></section>` : "") + access + panel._content(agent);
}

function recoveryValues(panel, copy) {
  const title = panel._e(copy.title || "the original assistant");
  const permission = copy.kind === "permission";
  return `<label class="field"><span>${permission ? `Unsaved values from before the permission change for ${title}` : `Unsaved values for ${title}`}</span><textarea rows="8" readonly>${panel._e(JSON.stringify(copy.values, null, 2))}</textarea></label><button type="button" class="secondary" data-dismiss-recovery-copy="${copy.id || ""}">Dismiss recovered values</button>`;
}

function renderRecoveryCopy(panel, copy) {
  const title = panel._e(copy.title || "the removed assistant");
  return `<details class="content-card" data-recovery-copy><summary>${copy.kind === "permission" ? "Recovered editor values" : `Recovered values for ${title}`}</summary>${recoveryValues(panel, copy)}</details>`;
}

function navigationFor(panel) {
  return NAVIGATION.filter((item) => panel._canAccessView(item.id));
}

function preparePersistentShell(panel) {
  const root = panel.shadowRoot;
  const shell = root.querySelector("[data-eoc-persistent-shell]");
  const main = shell?.querySelector("[data-eoc-main]");
  const dialogHost = root.querySelector("#eoc-dialog-host");
  if (!shell || !main || !dialogHost) return false;

  bindDynamicBase(panel);
  return true;
}

function navigationMatches(panel, navigation) {
  const buttons = [...panel.shadowRoot.querySelectorAll(".top-nav button")];
  return buttons.length === navigation.length && buttons.every((button, index) => button.dataset.page === navigation[index].id);
}

// Reserve the picker's own height until the first catalogue settles. Global
// views never show it, and an empty or failed catalogue releases the space.
export function agentPickerState(panel, agent) {
  if (globalManagementView(panel)) return "hidden";
  if (panel._data === null && !panel._error) return "data-pending";
  return agent || (panel._eocRemovedAssistant && panel._data?.agents?.length) ? "" : "hidden";
}

export function updateAgentPicker(panel, agent = panel._selectedAgent?.()) {
  const root = panel.shadowRoot;
  const picker = root?.querySelector?.(".agent-picker");
  const select = picker?.querySelector("#agent");
  if (!picker || !select) return;
  updateMobileScope(panel);
  const agents = panel._data?.agents || [];
  const state = agentPickerState(panel, agent);
  picker.toggleAttribute("data-pending", state === "data-pending");
  picker.hidden = state === "hidden";
  const signature = agents.map((item) => `${item.subentry_id}:${item.title}`).join("|");
  if (select.dataset.eocAgentSignature !== signature) {
    select.innerHTML = agents.map((item) => `<option value="${panel._e(item.subentry_id)}">${panel._e(item.title)}</option>`).join("");
    select.dataset.eocAgentSignature = signature;
  }
  select.value = panel._agentId || "";
  let detail = picker.querySelector("small");
  if (agent) {
    if (!detail) {
      detail = document.createElement("small");
      picker.append(detail);
    }
    const subtitle = `${agent.provider} · ${agent.model}`;
    if (detail.textContent !== subtitle) detail.textContent = subtitle;
  } else {
    detail?.remove();
  }
}

function updateNavigation(panel, navigation) {
  const root = panel.shadowRoot;
  root.querySelectorAll(".top-nav button").forEach((button) => {
    const active = button.dataset.page === panel._page;
    button.classList.toggle("active", active);
    if (active) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  });
  updateRegion(root.querySelector("[data-mobile-destinations]"), mobileDestinations(panel, navigation));
}

export function bindManagementNavigation(panel) {
  if (panel._eocNavigationCleanup) return;
  const collapsed = window.matchMedia?.("(max-width: 800px)");
  const revealComposer = event => {
    if (!event.matches) panel.shadowRoot.querySelector("#broadcast-card")?.openBroadcast?.();
  };
  collapsed?.addEventListener("change", revealComposer);
  const historyNavigation = () => {
    const path = window.location.pathname;
    if (path !== "/extended-openai" && !path.startsWith("/extended-openai/")) return;
    panel.route = panel._route;
    syncOverviewBroadcastDestination(panel, true);
  };
  // Match the horizontal strip layout in management.css. Entering this range
  // reveals the current tab once and leaves subsequent manual scrolling alone.
  const stripLayout = window.matchMedia?.("(800px < width <= 1050px)");
  const revealOnEntry = event => {
    if (event.matches) revealActiveSubsection(panel.shadowRoot?.querySelector(".subsection-nav"));
  };
  // HA intercepts fragment links with pushState, which emits no hashchange.
  const haNavigation = () => {
    if (window.location.pathname === "/extended-openai/overview" && panel._viewKey() === "overview") {
      syncOverviewBroadcastDestination(panel, true);
    }
  };
  window.addEventListener("location-changed", haNavigation);
  window.addEventListener("popstate", historyNavigation);
  window.addEventListener("hashchange", historyNavigation);
  stripLayout?.addEventListener("change", revealOnEntry);
  panel._eocNavigationCleanup = () => {
    window.removeEventListener("location-changed", haNavigation);
    collapsed?.removeEventListener("change", revealComposer);
    window.removeEventListener("popstate", historyNavigation);
    window.removeEventListener("hashchange", historyNavigation);
    stripLayout?.removeEventListener("change", revealOnEntry);
    panel._eocNavigationCleanup = null;
  };
}

export function revealActiveSubsection(nav) {
  const current = nav?.querySelector('[aria-current="page"]');
  if (!current || nav.scrollWidth <= nav.clientWidth) return;
  const {left, right} = current.getBoundingClientRect();
  const start = nav.getBoundingClientRect().left + nav.clientLeft;
  const end = start + nav.clientWidth;
  nav.scrollLeft += Math.floor(Math.min(0, left - start)) + Math.ceil(Math.max(0, right - end));
}

// A pending route keeps its previous main content, but its destination controls
// must acknowledge the navigation before either code or data arrives.
export function showPendingDestination(panel) {
  const root = panel.shadowRoot;
  if (!root?.querySelector("[data-eoc-persistent-shell]")) return;
  updateNavigation(panel, navigationFor(panel));
  panel._enhanceSubsectionNavigation();
  const main = root.querySelector("[data-eoc-main]");
  if (main) {
    main.setAttribute("aria-busy", "true");
    main.inert = true;
    main.classList.add("eoc-loading-in-background");
  }
}

function bindDynamicBase(panel) {
  const root = panel.shadowRoot;
  if (root.__eocRouteControlsBound) return;
  root.__eocRouteControlsBound = true;
  bindAssistantActions(panel);
  bindMobileShell(panel, nextAgent => selectAssistant(panel, nextAgent));

  // WebKit can wrap Tab focus to a control above the current scroll position
  // without scrolling the shadow-root page. Keep keyboard focus in view.
  root.addEventListener("focusin", (event) => {
    const node = event.target;
    if (!node?.matches?.(":focus-visible")) return;
    requestAnimationFrame(() => {
      if (!node.isConnected || !node.matches(":focus-visible")) return;
      const box = node.getBoundingClientRect();
      if (box.top < 0 || box.bottom > innerHeight || box.left < 0 || box.right > innerWidth) {
        node.scrollIntoView({block: "nearest", inline: "nearest"});
      }
    });
  });
  root.addEventListener("keydown", (event) => {
    if (event.key !== "Tab" || !(event.target instanceof HTMLSelectElement)) return;
    const select = event.target;
    const backwards = event.shiftKey;
    requestAnimationFrame(() => {
      // Most engines move focus themselves. Firefox can leave a native select
      // focused after Tab in the embedded panel; recover only in that case.
      if (root.activeElement !== select || !select.isConnected) return;
      const controls = [...root.querySelectorAll("a[href],button,input,select,textarea,[tabindex]")]
        .filter((node) => node.tabIndex >= 0 && !node.disabled && !node.closest("[inert]")
          && node.getClientRects().length && getComputedStyle(node).visibility !== "hidden");
      const index = controls.indexOf(select);
      if (index < 0 || controls.length < 2) return;
      controls[(index + (backwards ? controls.length - 1 : 1)) % controls.length].focus();
    });
  });

  root.addEventListener("click", (event) => {
    const target = event.target;
    const dismissal = target?.closest?.("[data-dismiss-recovery-copy]");
    if (dismissal) {
      const id = Number(dismissal.dataset.dismissRecoveryCopy);
      const removed = panel._eocRemovedAssistant;
      if (id && !panel._dismissRecoveryCopy(id)) return;
      if (removed && (removed.id || 0) === id && (!removed.isAdmin || panel._data?.is_admin === true)) {
        panel._eocRemovedAssistant = null;
        retireAssistantDraft(panel, panel._data?.agents[0]?.subentry_id);
        panel._applyScopes(panel._baseScopes);
        void panel._loadSection();
      } else panel._render();
      return;
    }
    const pageButton = target?.closest?.(".top-nav button[data-page]");
    if (pageButton) {
      void panel._navigate(pageButton.dataset.page);
      return;
    }
    const subsectionButton = target?.closest?.(".subsection-nav button[data-subsection]");
    if (subsectionButton) {
      void panel._navigate(panel._page, subsectionButton.dataset.subsection);
      return;
    }
    const routeButton = target?.closest?.(".inline-route");
    if (routeButton) {
      void panel._navigate(routeButton.dataset.page, routeButton.dataset.subsection, {focus:routeButton.dataset.target});
      return;
    }
    const guideButton = target?.closest?.(".guide-topic-link");
    if (guideButton) {
      panel._guideTopic = guideButton.dataset.guideTopic;
      void panel._navigate("guide");
    }
  });

  root.addEventListener("change", async (event) => {
    const control = event.target;
    if (control?.id === "agent") {
      const nextAgent = control.value;
      control.value = panel._agentId;
      await selectAssistant(panel, nextAgent);
      return;
    }
    if (control?.id === "scope") {
      const nextScope = control.value;
      control.value = panel._scopeId;
      if (!await panel._confirmUnsavedNavigation(panel._viewKey())) return;
      panel._scopeId = nextScope;
      control.value = nextScope;
      void panel._loadSection();
      return;
    }
    if (control?.id === "show-empty-scopes") {
      panel._showEmptyScopes = control.checked;
      panel._render();
    }
  });
}

async function selectAssistant(panel, nextAgent) {
  if (panel._eocAgentMutations || !panel._data?.agents.some(agent => agent.subentry_id === nextAgent)) return;
  if (panel._eocRemovedAssistant) {
    if ((!panel._eocRemovedAssistant.isAdmin || panel._data?.is_admin === true)
        && !await panel._confirm("Leave recovered draft?", "Your unsaved values stay tied to the original assistant for review.", "Choose assistant", undefined, {danger:false})) return;
    panel._eocRemovedAssistant = null;
  } else if (!await panel._confirmUnsavedNavigation(null)) return;
  // Editor protection belongs to the panel, not the selected assistant.
  // The confirmed transition closed its old dialogs; future editors still
  // need this scope even though connectedCallback will not run again.
  retireAssistantDraft(panel, nextAgent);
  updateAgentPicker(panel);
  writeOptionalStorage("extended-openai-agent", panel._agentId);
  writeOptionalStorage("extended-openai-agent-entry", panel._selectedAgent()?.entry_id);
  panel._applyScopes(panel._scopeCatalogCache.get(panel._scopeCatalogKey()) || panel._baseScopes);
  await panel._loadSection();
}

function updateMobileScope(panel) {
  const host = panel.shadowRoot.querySelector("[data-mobile-scope]");
  if (!host) return;
  const wasFocused = host.contains(panel.shadowRoot.activeElement);
  updateRegion(host, mobileScopeMarkup(panel));
  if (wasFocused && !host.contains(panel.shadowRoot.activeElement)) {
    host.querySelector("summary")?.focus({preventScroll:true});
  }
}

const regionMarkup = new WeakMap();
function updateRegion(host, markup) {
  if (!host || regionMarkup.get(host) === markup) return;
  const active = host.contains(host.getRootNode().activeElement)
    ? host.getRootNode().activeElement?.id : null;
  host.innerHTML = markup;
  regionMarkup.set(host, markup);
  if (active) host.querySelector(`#${CSS.escape(active)}`)?.focus({preventScroll: true});
}

function updateAgentActions(panel) {
  const host = panel.shadowRoot.querySelector("#eoc-agent-actions-host");
  if (!host) return;
  const markup = panel._configurationActions?.() || "";
  updateRegion(host, markup);
  host.hidden = !markup;
}

export function reconcileScopePicker(panel) {
  const host = panel.shadowRoot?.querySelector?.("#eoc-scope-host");
  if (!host) return false;
  const markup = panel._scopePicker();
  if (host.innerHTML === markup) return true;
  const activeId = host.contains(panel.shadowRoot.activeElement)
    ? panel.shadowRoot.activeElement?.id : null;
  updateRegion(host, markup);
  if (activeId) host.querySelector(`#${activeId}`)?.focus();
  return true;
}

export function reconcileHistoryConfiguration(panel, markup) {
  if (panel._viewKey?.() !== "data-memory/conversations" || panel._busy
      || panel.shadowRoot?.querySelector?.("dialog[open]")) return false;
  const host = panel.shadowRoot?.querySelector?.("[data-eoc-history-config]");
  if (!host) return false;
  host.innerHTML = markup;
  setProseDirection(host);
  updateAgentActions(panel);
  const dialogs = panel._dialogs();
  updateDialogs(panel, dialogs, {preserveEditors: true});
  panel._eocDialogMarkup = dialogs;
  return true;
}

function renderDynamicRegions(panel) {
  const root = panel.shadowRoot;
  const agent = panel._selectedAgent();
  updateAgentPicker(panel, agent);
  updateNavigation(panel, navigationFor(panel));
  updateAgentActions(panel);

  updateRegion(root.querySelector("#eoc-memories-intro-host"), renderMemoriesIntro(panel));
  const scopeHost = root.querySelector("#eoc-scope-host");
  updateRegion(scopeHost, ["data-memory/conversations", "data-memory/memories"].includes(panel._viewKey()) ? panel._scopePicker() : "");

  const main = root.querySelector("[data-eoc-main]") || root.querySelector("main");
  if (main) main.toggleAttribute("data-eoc-guide-layout", panel._page === "guide");
  const dialogs = panel._dialogs();
  const route = `${panel._agentId}|${panel._viewKey()}`;
  if (agent && !panel._eocAssistantAccess && !root.querySelector("[data-recovery-copy]")
      && !panel._visibleRecoveryCopies?.().length && panel._canAccessView(panel._page, panel._subsection) && !panel._busy && !panel._error && route === panel._eocRenderedRoute
      && !root.querySelector("dialog[open]") && panel._reconcileCollectionView?.()) {
    panel._eocDeferredEditorRender = false;
    if (dialogs !== panel._eocDialogMarkup) {
      updateDialogs(panel, dialogs, {preserveEditors: true});
      panel._eocDialogMarkup = dialogs;
    }
    return;
  }
  const markup = renderManagementRoute(panel, agent);
  const changed = route !== panel._eocRenderedRoute || markup !== panel._eocMainMarkup;
  const dialogsChanged = dialogs !== panel._eocDialogMarkup;
  if ((changed || dialogsChanged) && route === panel._eocRenderedRoute && root.querySelector("dialog[open]")) {
    panel._eocDeferredEditorRender = true;
    return;
  }
  panel._eocDeferredEditorRender = false;
  if (main && changed) {
    const updateOverview = panel._viewKey() === "overview" && route === panel._eocRenderedRoute;
    if (updateOverview) captureOverviewFocus(panel, main);
    else panel._eocOverviewFocus = null;
    const preserveBroadcast = updateOverview && updateOverviewAroundBroadcast(main, markup);
    if (!preserveBroadcast) {
      const open = new Set(route === panel._eocRenderedRoute
        ? [...main.querySelectorAll("details[data-keep-disclosure][open]")].map(node => node.dataset.keepDisclosure)
        : []);
      main.innerHTML = markup;
      for (const disclosure of main.querySelectorAll("details[data-keep-disclosure]")) {
        if (open.has(disclosure.dataset.keepDisclosure)) disclosure.open = true;
      }
    }
    delete main.dataset.eocInitialLoading;
    panel._eocMainRevision = (panel._eocMainRevision || 0) + 1;
    panel._eocMainMarkup = markup;
    panel._eocRenderedRoute = route;
    // Page bindings include feature dialog handlers, so refresh those editors here.
    updateDialogs(panel, dialogs, {preserveEditors: preserveBroadcast});
    panel._eocDialogMarkup = dialogs;
    panel._bindActions();
    if (updateOverview) {
      const key = panel._eocOverviewFocus?.key || "";
      restoreOverviewFocus(panel, main, !key.startsWith("onboarding:") && !key.startsWith("model-data:"));
    }
  }

  if (!changed && dialogsChanged) {
    updateDialogs(panel, dialogs, {preserveEditors: true});
    panel._eocDialogMarkup = dialogs;
  }
}

function updateOverviewAroundBroadcast(main, markup) {
  const current = main.querySelector(":scope > #broadcast-card");
  if (!current) return false;
  const template = main.ownerDocument.createElement("template");
  template.innerHTML = markup;
  const next = template.content.querySelector("#broadcast-card");
  if (next?.parentNode !== template.content || next.nextElementSibling) return false;
  next.remove();
  for (const child of [...main.childNodes]) if (child !== current) child.remove();
  current.before(template.content);
  return true;
}

export function observeTable(panel, view) {
  const region = (view === "guide" || view === "usage-maintenance/usage")
    && panel.shadowRoot.querySelector("main :is(.table,.comparison-table)[aria-labelledby]");
  if (region && panel._eocTable?.region === region) return;
  panel._eocTable?.observer.disconnect();
  panel._eocTable = null;
  if (!region) return;
  // Observe both sides. A new row or a font change can resize just the table.
  if (typeof ResizeObserver === "undefined") { region.tabIndex = 0; return; }
  const observer = new ResizeObserver(() => {
    if (region.scrollWidth > region.clientWidth) region.tabIndex = 0;
    else region.removeAttribute("tabindex");
  });
  observer.observe(region);
  observer.observe(region.querySelector("table"));
  panel._eocTable = {region, observer};
}

// The host calls this directly; feature decorators cannot own shell lifetime.
export function renderManagement(panel) {
  const navigation = navigationFor(panel);
  if (!panel.shadowRoot.querySelector("[data-eoc-persistent-shell]")
      || !navigationMatches(panel, navigation)) {
    panel._renderShell();
    preparePersistentShell(panel);
    showInitialLoading(panel);
    return;
  }
  renderDynamicRegions(panel);
  showInitialLoading(panel);
}

export function showInitialLoading(panel) {
  if (panel?._data !== null || panel._error) return false;
  const main = panel.shadowRoot?.querySelector?.("main");
  if (!main || main.dataset.eocInitialLoading !== undefined) return false;
  main.innerHTML = panel._loading?.() || '<div class="loading" role="status">Loading…</div>';
  panel._eocMainMarkup = main.innerHTML;
  panel._eocMainRevision = (panel._eocMainRevision || 0) + 1;
  main.setAttribute("aria-busy", "true");
  main.dataset.eocInitialLoading = "";
  return true;
}
