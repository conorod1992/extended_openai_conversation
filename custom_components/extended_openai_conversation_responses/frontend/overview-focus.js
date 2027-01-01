const selector = "[data-overview-focus]";

export function captureOverviewFocus(panel, container) {
  const root = panel.shadowRoot;
  const active = root?.activeElement;
  const key = active?.dataset?.overviewFocus;
  if (!key || !container?.contains(active)) return;
  panel._eocOverviewFocus = {key, agentId: panel._agentId};
}

export function restoreOverviewFocus(panel, container, terminal = false) {
  const saved = panel._eocOverviewFocus;
  if (!saved) return;
  const root = panel.shadowRoot;
  if (saved.agentId !== panel._agentId || panel._viewKey?.() !== "overview" || root?.activeElement) {
    panel._eocOverviewFocus = null;
    return;
  }
  const doc = root?.host?.ownerDocument;
  if (doc?.activeElement && doc.activeElement !== doc.body && doc.activeElement !== root.host) {
    panel._eocOverviewFocus = null;
    return;
  }
  const control = [...(container?.querySelectorAll?.(selector) || [])]
    .find(element => element.dataset.overviewFocus === saved.key);
  if (!control && !terminal) return;
  panel._eocOverviewFocus = null;
  // Cleared warnings move their action inside the collapsed health checks.
  const summary = control?.closest("#overview-health-details:not([open])")?.querySelector("summary");
  (summary || control || root.querySelector('[data-overview-focus="refresh"]'))?.focus({preventScroll: true});
}
