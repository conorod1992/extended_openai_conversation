import {bindOwnedEvent} from "./management-owned-events.js";
import {bindMemoryExplanations} from "./memory-explanation.js";

export function renderMemoryViewSwitch(panel) {
  return '<div class="view-switch memory-kind-nav" role="group" aria-label="Memory view">'
    + [["persistent", "Long-term"], ["temporary", "Short-term"]].map(([kind, label]) =>
      '<button type="button" class="memory-kind" data-kind="' + kind + '" aria-pressed="'
      + String(panel._memoryKind === kind) + '">' + label + '</button>').join("") + '</div>';
}

export function bindMemoryViewSwitch(panel, host) {
  bindMemoryExplanations(panel, host);
  const viewSwitch = host.querySelector(".view-switch");
  bindOwnedEvent(viewSwitch, "click", "memory-view", async event => {
    const button = event.target.closest(".memory-kind");
    const kind = button?.dataset.kind;
    if (!kind || kind === panel._memoryKind) return;
    const hadFocus = panel.shadowRoot.activeElement === button;
    const assistant = panel._agentId;
    panel._memoryKind = kind;
    panel._query = "";
    await panel._loadSection();
    if (hadFocus && !panel.shadowRoot.activeElement && panel._viewKey() === "data-memory/memories"
        && panel._agentId === assistant && panel._memoryKind === kind) {
      panel.shadowRoot.querySelector(".memory-kind[aria-pressed=true]")?.focus({preventScroll:true});
    }
  });
}
