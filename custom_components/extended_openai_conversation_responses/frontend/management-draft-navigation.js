import {dirtyConfigurationDestinations} from "./management-config-destinations.js";
import {enhancementChanged} from "./management-enhancement-state.js";

function setText(node, text) {
  if (node && node.textContent !== text) node.textContent = text;
}

function enhanceAgentContext(panel, destinations) {
  const root = panel.shadowRoot;
  const picker = root?.querySelector(".agent-picker");
  const agent = panel._selectedAgent?.();
  if (!picker) return;
  picker.classList.add("eoc-agent-context");
  picker.classList.toggle("eoc-has-unsaved", destinations.size > 0);
  const heading = picker.querySelector(":scope > span");
  setText(heading, "Editing assistant");
  const select = picker.querySelector("#agent");
  if (select) select.setAttribute("aria-label", "Editing assistant");
  const draftActive = panel._draft && panel._draftAgentId === panel._agentId;
  const detail = picker.querySelector("small");
  if (detail && agent) {
    const model = draftActive ? panel._draft.chat_model || agent.model : agent.model;
    setText(detail, `${agent.provider} · ${model}${destinations.size ? " · Unsaved changes" : ""}`);
  }
}

function setDirtyMarker(element, dirty, label) {
  if (!element) return;
  element.classList?.toggle?.("eoc-has-unsaved", dirty);
  if (dirty) element.setAttribute?.("aria-label", `${label}, has unsaved changes`);
  else element.removeAttribute?.("aria-label");
}

function enhanceDirtyNavigation(panel, destinations) {
  const root = panel.shadowRoot;
  if (!root) return;
  const dirtyPages = new Set([...destinations].map((item) => item.split("/", 1)[0]));
  root.querySelectorAll(".top-nav button[data-page]").forEach((button) => {
    const label = button.textContent.replace(/\s+•$/, "").trim();
    setDirtyMarker(button, dirtyPages.has(button.dataset.page), label);
  });
  root.querySelectorAll(".subsection-nav button[data-subsection]").forEach((button) => {
    const label = button.textContent.replace(/\s+•$/, "").trim();
    setDirtyMarker(button, destinations.has(`${panel._page}/${button.dataset.subsection}`), label);
  });
  root.querySelectorAll("[data-mobile-destinations] a").forEach((link) => {
    const {page, subsection} = link.dataset;
    setDirtyMarker(link, destinations.has(subsection ? page + "/" + subsection : page), link.textContent.trim());
  });
}

export function enhanceConfigurationClarity(panel) {
  if (!panel.shadowRoot) return;
  const destinations = dirtyConfigurationDestinations(panel);
  const agent = panel._selectedAgent?.();
  const model = panel._draft && panel._draftAgentId === panel._agentId ? panel._draft.chat_model || agent?.model : agent?.model;
  if (!enhancementChanged(panel, "configuration-clarity", [panel._agentId, panel._page, panel._subsection, agent?.provider, model, [...destinations].sort().join("|"), panel._eocNavigationRevision])) return;
  enhanceAgentContext(panel, destinations);
  enhanceDirtyNavigation(panel, destinations);
}

export function bindConfigurationClarity(panel) {
  const root = panel.shadowRoot;
  if (!root || root.__eocClarityInteractionBound) return;
  root.__eocClarityInteractionBound = true;
  // State safety dispatches this after updating authoritative dirty state.
  root.addEventListener("eoc-config-dirty-changed", () => enhanceConfigurationClarity(panel));
}
