import {routePath} from "./frontend-navigation.js";

// Keep the real save controls in the form footer. These buttons only move focus.
export function mobileReviews() {
  return ["page", "config"].map(kind => `<div class="mobile-review"><span id="pending-${kind}" role="status"></span><button hidden class="secondary" type="button" aria-describedby="pending-${kind}" data-review="${kind}">Review changes</button></div>`).join("");
}

export function globalManagementView(panel) {
  return ["guide", "capabilities/quiet-hours"].includes(panel._viewKey?.()) && !panel._eocRemovedAssistant;
}

export function mobileDestinations(panel, navigation) {
  // Keep the destination links in WebKit’s default Tab order.
  const link = (page, label, section = null) => {
    const current = page === panel._page && section === panel._subsection;
    return '<li><a tabindex="0" href="' + routePath(page, section) + '" data-page="' + page + '"'
      + (section ? ' data-subsection="' + section + '"' : '')
      + (current ? ' aria-current="page"' : '') + '>' + panel._e(label) + '</a></li>';
  };
  return navigation.map(item => {
    if (!item.sections.length) return '<ul>' + link(item.id, item.label) + '</ul>';
    const sections = panel._visibleSubsections(item.id);
    return sections.length ? '<div role="group" aria-label="' + panel._e(item.label) + '"><strong>'
      + panel._e(item.label) + '</strong><ul>'
      + sections.map(section => link(item.id, section.label, section.id)).join("") + '</ul></div>' : "";
  }).join("");
}

export function mobileScopeMarkup(panel) {
  const agent = panel._selectedAgent();
  const recovering = Boolean(panel._eocRemovedAssistant);
  if (!recovering && (!agent || globalManagementView(panel))) return "";
  const agents = panel._data?.agents || [];
  if (!agents.length) return "";
  const title = panel._e(agent?.title || "Choose assistant");
  if (agent && agents.length === 1 && !recovering) {
    return '<div class="mobile-scope-text"><span>Editing assistant</span> <strong>' + title + '</strong></div>';
  }
  return '<details class="mobile-scope-picker" data-shell-disclosure>'
    + '<summary><span>Editing assistant</span><strong>' + title + '</strong></summary>'
    + '<div class="mobile-scope-options" role="group" aria-label="Available assistants"><small data-assistant-switch-pending hidden>Wait for the current change to finish before switching assistants.</small>'
    + agents.map(item => '<button type="button" class="quiet" data-mobile-assistant="' + panel._e(item.subentry_id) + '"'
      + (item.subentry_id === agent?.subentry_id ? ' aria-current="true"' : '')
      + '><strong>' + panel._e(item.title) + '</strong><small>' + panel._e(item.provider) + ' · '
      + panel._e(item.model) + '</small></button>').join("") + '</div></details>';
}

export function bindMobileShell(panel, selectAssistant) {
  const root = panel.shadowRoot;
  const closeDetails = (details, restoreFocus = false) => {
    details.open = false;
    if (restoreFocus) details.querySelector("summary")?.focus({preventScroll:true});
  };
  const setSearch = (button, open, restoreFocus = false) => {
    button.closest("header").toggleAttribute("data-mobile-search-open", open);
    button.setAttribute("aria-expanded", String(open));
    if (open) root.querySelector("#settings-search")?.focus();
    else if (restoreFocus) button.focus({preventScroll:true});
  };
  const dismissOutside = (target) => {
    for (const details of root.querySelectorAll("[data-shell-disclosure][open]")) {
      if (!details.contains(target)) closeDetails(details);
    }
    const header = root.querySelector("header[data-mobile-search-open]");
    if (header && !target?.closest?.(".eoc-global-search,.mobile-search-toggle")) {
      setSearch(header.querySelector(".mobile-search-toggle"), false);
    }
  };
  root.addEventListener("focusin", event => dismissOutside(event.target));
  root.addEventListener("click", event => {
    const target = event.target;
    dismissOutside(target);
    const review = target.closest?.("[data-review]");
    if (review && !review.hidden) {
      const bar = root.getElementById("save-" + review.dataset.review)?.closest(".save-bar");
      bar?.querySelector(".dirty-state")?.focus({preventScroll:true});
      bar?.scrollIntoView({block:"center"});
    }
    if (target.closest?.(".ha-sidebar-fallback")) {
      target.dispatchEvent(new CustomEvent("hass-toggle-menu", {bubbles:true, composed:true}));
    }
    const search = target.closest?.(".mobile-search-toggle");
    if (search) setSearch(search, search.getAttribute("aria-expanded") !== "true", true);
    const assistant = target.closest?.("[data-mobile-assistant]");
    if (assistant && !assistant.disabled) {
      closeDetails(assistant.closest("details"), true);
      if (assistant.dataset.mobileAssistant !== panel._agentId) void selectAssistant(assistant.dataset.mobileAssistant);
    }
    const destination = target.closest?.("[data-mobile-destinations] a");
    if (!destination || event.button || event.altKey || event.shiftKey || event.ctrlKey || event.metaKey) return;
    event.preventDefault();
    closeDetails(destination.closest("details"), true);
    void panel._navigate(destination.dataset.page, destination.dataset.subsection);
  });
  root.addEventListener("keydown", event => {
    if (event.key !== "Escape" || event.defaultPrevented) return;
    const details = event.target.closest?.("[data-shell-disclosure][open]");
    const header = event.target.closest?.("header[data-mobile-search-open]");
    if (details) closeDetails(details, true);
    else if (header) setSearch(header.querySelector(".mobile-search-toggle"), false, true);
    else return;
    event.preventDefault();
    event.stopPropagation();
  });
}
