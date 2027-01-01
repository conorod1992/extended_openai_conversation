export function syncOverviewBroadcastDestination(panel, moveFocus = false) {
  const main = panel.shadowRoot.querySelector("[data-eoc-main]");
  if (!main) return;
  const active = panel._viewKey() === "overview" && window.location.hash === "#broadcast";
  if (active) main.querySelector("#broadcast-card")?.openBroadcast?.();
  const changed = main.hasAttribute("data-broadcast-destination") !== active;
  main.toggleAttribute("data-broadcast-destination", active);
  const title = main.querySelector(".overview-page-intro h1");
  const heading = active ? "Broadcast" : "Overview";
  if (title && title.textContent !== heading) title.textContent = heading;
  for (const section of main.querySelectorAll("[data-broadcast-history-heading]")) {
    section.setAttribute("aria-level", active ? "2" : "3");
  }
  const settings = main.querySelector(".broadcast-settings[data-secondary]");
  if (settings && changed) {
    settings.open = !active;
    settings.toggleAttribute("data-focused-view", active);
  }
  if (moveFocus && changed && panel._viewKey() === "overview") {
    (active ? title : main.querySelector(".broadcast-shortcut"))?.focus();
  }
}

export const broadcastShortcut = '<a tabindex="0" class="quiet-link broadcast-shortcut" data-overview-focus="broadcast-shortcut" href="/extended-openai/overview#broadcast">Broadcast</a>';

export const overviewTitle = '<h1 tabindex="-1" data-overview-focus="broadcast-title">Overview</h1>'
  + '<a tabindex="0" class="quiet-link broadcast-back" data-overview-focus="broadcast-back" href="/extended-openai/overview#overview">Back to Overview</a>';

export function updateBroadcastShortcut(panel, snapshot) {
  const shortcut = panel.shadowRoot.querySelector(".broadcast-shortcut");
  if (shortcut) (shortcut.querySelector?.("span") || shortcut).textContent = snapshot.enabled === true ? "Send a broadcast"
    : snapshot.enabled === false && snapshot.can_manage === true ? "Set up Broadcast" : "Broadcast";
}
