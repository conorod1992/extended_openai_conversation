import {captureConfigurationOwner, configurationSubmissionIsCurrent} from "./configuration-acknowledgement.js";

const setupLink = '<a class="quiet-link" href="/config/integrations/integration/extended_openai_conversation_responses">Add assistant</a>';

export function assistantSetup(panel) {
  return panel._data?.is_admin === true
    ? '<p>No assistants configured. Add a conversation agent in the Home Assistant integration settings.</p>' + setupLink
    : '<p>No assistant is available to this account. Ask a Home Assistant administrator about access or setup.</p>';
}

export function renderConfigurationActions(panel) {
  const disabled = panel._configDirty;
  return `<details class="agent-actions-menu eoc-details-base" data-shell-disclosure><summary aria-label="Assistant actions"><span>Assistant actions</span><span class="mobile-overflow-icon" aria-hidden="true">⋯</span></summary><div><button type="button" class="secondary inline-route" data-page="usage-maintenance" data-subsection="backup-restore">Export or back up</button><button type="button" class="secondary" id="duplicate-agent"${disabled ? " disabled" : ""}>Duplicate assistant</button><button type="button" class="secondary" id="import-agent">Import configuration</button>${setupLink}<p class="action-help"${disabled ? "" : " hidden"}>Save or discard changes before duplicating this assistant.</p></div></details>`;
}

// Bind the persistent shell once. The import editor stays off the page-load path.
export function bindAssistantActions(panel) {
  const root = panel.shadowRoot;
  const pending = new WeakSet();
  root.addEventListener("keydown", event => {
    const menu = event.target?.closest?.(".agent-actions-menu");
    if (event.key !== "Escape" || !menu?.open) return;
    menu.open = false;
    menu.querySelector("summary")?.focus();
  });
  root.addEventListener("click", async event => {
    const button = event.target?.closest?.(".agent-actions-menu :is(#duplicate-agent,#import-agent)");
    if (!button || button.disabled || pending.has(button) || panel._data?.is_admin !== true) return;
    const menu = button.closest("details");
    menu.open = false;
    menu.querySelector("summary")?.focus({preventScroll:true});
    const owner = captureConfigurationOwner(panel);
    const view = panel._viewKey();
    const current = () => panel.isConnected && !panel._eocPresentationBlocked && panel._data?.is_admin === true
      && button.isConnected && panel._viewKey() === view && configurationSubmissionIsCurrent(panel, owner);
    pending.add(button);
    try {
      const actions = await import("./assistant-configuration-actions.js");
      if (!current()) return;
      if (button.id === "duplicate-agent") await actions.duplicateSavedConfiguration(panel, button);
      else actions.openConfigurationImport(panel);
    } catch (error) {
      if (current()) panel._toast(`Unable to open Assistant actions: ${error.message || String(error)}`, true);
    } finally {
      pending.delete(button);
    }
  });
}
