import {callMutation, captureConfigurationOwner, presentAcknowledgedMutation, requireMutationAcknowledgement} from "./configuration-acknowledgement.js";
import {retireDiagnostics} from "./management-feature-status.js";
const CREDENTIAL_COMMAND = "extended_openai_conversation_responses/management/update_api_key";

export function providerCredentialScope(agent = {}) {
  const entryTitle = String(agent.entry_title || "").trim();
  if (entryTitle) {
    return `This credential belongs to “${entryTitle}” and is shared by its Conversation and AI Task agents.`;
  }
  return "This credential belongs to the parent provider connection and is shared by its Conversation and AI Task agents.";
}

export function diagnosticsAuthenticationRejected(result = {}) {
  if (typeof result?.authentication_rejected === "boolean") {
    return result.authentication_rejected;
  }
  const checks = Array.isArray(result.checks) ? result.checks : [];
  return checks.some((check) =>
    check?.name === "Model access"
    && check?.status === "Failed"
    && check?.message === "Authentication rejected"
  );
}

function providerLabel(value) {
  const normalized = String(value || "Provider").trim();
  if (normalized.toLowerCase() === "openai") return "OpenAI";
  if (normalized.toLowerCase() === "azure") return "Azure OpenAI";
  return normalized || "Provider";
}

export async function updateProviderApiKey(panel, agent, apiKey) {
  const connection = panel?._hass;
  if (!connection?.callWS) throw new Error("Home Assistant connection is unavailable.");
  if (!agent?.entry_id) throw new Error("Provider connection is unavailable.");
  if (!agent.provider_revision) throw new Error("Refresh the page to check the provider connection before replacing the key.");
  return callMutation(() => connection.callWS({
    type: CREDENTIAL_COMMAND,
    entry_id: agent.entry_id,
    provider_revision: agent.provider_revision,
    api_key: apiKey,
  }));
}

function ensureStyles(panel) {
  const root = panel.shadowRoot;
  if (!root || root.querySelector("style[data-eoc-provider-credentials]")) return;
  const style = document.createElement("style");
  style.dataset.eocProviderCredentials = "";
  style.textContent = `
    .eoc-provider-credential-row{display:flex;align-items:center;justify-content:space-between;gap:18px;margin-top:14px;padding:13px 0;border-top:1px solid var(--divider-color)}
    .eoc-provider-credential-row span{display:grid;gap:3px;min-width:0}.eoc-provider-credential-row small,.eoc-provider-scope{color:var(--eoc-muted-text);line-height:1.45}
    .eoc-provider-scope{margin:12px 0 0}.eoc-auth-recovery{margin-top:14px}.eoc-auth-recovery .section-actions{margin-top:10px}
    .eoc-api-key-input{width:100%;box-sizing:border-box}.eoc-api-key-dialog-copy{margin-top:0}.eoc-api-key-error:empty{display:none}
    @media (max-width:600px){.eoc-provider-credential-row{align-items:flex-start;flex-direction:column}.eoc-provider-credential-row button{width:100%}}
  `;
  root.append(style);
}

function dialogBusy(dialog) {
  return dialog?.dataset.eocBusy === "true";
}

function setDialogBusy(dialog, busy) {
  if (!dialog) return;
  if (busy) {
    dialog.dataset.eocBusy = "true";
    dialog.setAttribute("aria-busy", "true");
  } else {
    delete dialog.dataset.eocBusy;
    dialog.removeAttribute("aria-busy");
  }
  for (const id of ["#eoc-api-key-close", "#eoc-api-key-cancel", "#eoc-api-key-save"]) {
    const control = dialog.querySelector(id);
    if (control) control.disabled = busy;
  }
}

function openApiKeyDialog(panel) {
  const agent = panel._selectedAgent?.();
  if (!agent?.entry_id || !panel._data?.is_admin) return;
  // Import and other editors may have refreshed the shared dialog host.
  ensureApiKeyDialog(panel, agent);
  const dialog = panel.shadowRoot?.querySelector("#eoc-api-key-dialog");
  const input = dialog?.querySelector("#eoc-new-api-key");
  const error = dialog?.querySelector("#eoc-api-key-error");
  if (!dialog || !input || !error || dialogBusy(dialog)) return;
  input.value = "";
  error.textContent = "";
  dialog.showModal();
  requestAnimationFrame(() => input.focus());
}

function closeApiKeyDialog(panel) {
  const dialog = panel.shadowRoot?.querySelector("#eoc-api-key-dialog");
  if (!dialog || dialogBusy(dialog)) return;
  const input = dialog.querySelector("#eoc-new-api-key");
  if (input) input.value = "";
  dialog.close();
}

function resetDiagnosticsAfterCredentialUpdate(panel, result) {
  // If validation was explicitly skipped and the stored key did not change, the
  // previous diagnostic result is still the best evidence we have; keep it.
  if (result?.updated === false && result?.validation_performed === false) return;
  retireDiagnostics(panel);
  syncAuthenticationRecovery(panel, {authentication_rejected: false});
  const output = panel.shadowRoot?.querySelector("#test-result");
  if (output) {
    output.textContent = "Credential updated or validated. Run the connection test again to verify this assistant.";
  }
}

function ensureApiKeyDialog(panel, agent) {
  const root = panel.shadowRoot;
  if (!root || root.querySelector("#eoc-api-key-dialog")) return;
  const skipCheck = agent.provider_validation_skipped === true;
  const dialog = document.createElement("dialog");
  dialog.id = "eoc-api-key-dialog";
  dialog.className = "editor-dialog";
  dialog.setAttribute("aria-labelledby", "eoc-api-key-dialog-title");
  dialog.innerHTML = `
    <form id="eoc-api-key-form">
      <div class="dialog-header"><h2 id="eoc-api-key-dialog-title">Replace API key</h2><button type="button" class="icon" id="eoc-api-key-close" aria-label="Close">×</button></div>
      <div class="dialog-body">
        <p class="eoc-api-key-dialog-copy">Enter the replacement API key for ${panel._e(providerLabel(agent?.provider))}. Existing provider and endpoint settings are kept.</p>
        <p class="eoc-provider-scope"><strong>Affects this provider connection:</strong> ${panel._e(providerCredentialScope(agent))}</p>
        <label>New API key<input id="eoc-new-api-key" class="eoc-api-key-input" type="password" autocomplete="off" autocapitalize="none" autocorrect="off" spellcheck="false" required></label>
        <small>The saved key is never displayed here. ${skipCheck
          ? "This connection skips the model list check. Requests will use the replacement key even though it has not been tested."
          : "Extended OpenAI will ask the provider for a model list using this key before saving it. This does not verify access to a specific model."}</small>
        <div id="eoc-api-key-error" class="inline-error eoc-api-key-error" role="alert"></div>
      </div>
      <div class="dialog-actions"><button type="button" class="secondary" id="eoc-api-key-cancel">Cancel</button><button type="submit" id="eoc-api-key-save">${skipCheck ? "Replace without testing" : "Validate & replace"}</button></div>
    </form>`;
  const dialogHost = root.querySelector("#eoc-dialog-host") || root;
  dialogHost.append(dialog);

  dialog.querySelector("#eoc-api-key-close")?.addEventListener("click", () => closeApiKeyDialog(panel));
  dialog.querySelector("#eoc-api-key-cancel")?.addEventListener("click", () => closeApiKeyDialog(panel));
  dialog.addEventListener("cancel", (event) => {
    event.preventDefault();
    closeApiKeyDialog(panel);
  });
  dialog.querySelector("#eoc-api-key-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (dialogBusy(dialog)) return;
    const input = dialog.querySelector("#eoc-new-api-key");
    const error = dialog.querySelector("#eoc-api-key-error");
    const save = dialog.querySelector("#eoc-api-key-save");
    if (!input || !error || !save) return;
    const apiKey = input.value || "";
    if (!apiKey.trim()) {
      error.textContent = "Enter a new API key.";
      input.focus();
      return;
    }
    error.textContent = "";
    const previousLabel = save.textContent;
    setDialogBusy(dialog, true);
    save.textContent = skipCheck ? "Updating…" : "Validating…";
    const submission = captureConfigurationOwner(panel);
    const revision = agent.provider_revision;
    try {
      const result = await updateProviderApiKey(panel, agent, apiKey);
      requireMutationAcknowledgement(typeof result?.updated === "boolean", "updating provider credentials");
      // Never retain the submitted secret while refreshing the displayed state.
      input.value = "";
      const validationNote = result.validation_performed === false ? " Authentication validation is skipped for this provider connection." : "";
      const message = result.updated === false && result.reload_requested !== true ? `API key unchanged.${validationNote}`
        : result.reload_requested === false ? `API key updated.${validationNote} The provider connection was not reloaded automatically.`
        : result.updated === false ? `API key unchanged.${validationNote} Extended OpenAI is retrying the provider connection.`
        : `API key updated.${validationNote} Extended OpenAI is reloading the provider connection.`;
      await presentAcknowledgedMutation(panel, submission, message, () => {
        // The same connection may have several assistants. A late reply must
        // not replace a fresher catalogue revision from another operation.
        if (result.provider_revision) {
          for (const row of panel._data?.agents || []) {
            if (row.entry_id === agent.entry_id && row.provider_revision === revision) {
              row.provider_revision = result.provider_revision;
            }
          }
        }
        dialog.close();
        resetDiagnosticsAfterCredentialUpdate(panel, result);
      }, result);
    } catch (err) {
      error.textContent = err.message || String(err);
      input.focus();
      input.select();
    } finally {
      setDialogBusy(dialog, false);
      save.textContent = previousLabel;
    }
  });
}

function ensureProviderCard(panel, agent) {
  const root = panel.shadowRoot;
  const config = root?.querySelector(".config-surface");
  if (!config || root.querySelector("#eoc-provider-credentials")) return;
  const card = document.createElement("section");
  card.id = "eoc-provider-credentials";
  card.className = "content-card";
  card.innerHTML = `
    <div class="section-heading"><div><h2>Provider credentials</h2><p>Change the shared API key here. To change the provider or endpoint, open Settings → Devices &amp; services in Home Assistant and choose Reconfigure from the entry menu.</p></div></div>
    <div class="eoc-provider-credential-row"><span><strong>${panel._e(providerLabel(agent?.provider))}</strong><small>API key configured on the parent integration entry. The saved value is never returned to this page.</small></span><button type="button" class="secondary" id="eoc-change-api-key">Change API key</button></div>
    <p class="eoc-provider-scope">${panel._e(providerCredentialScope(agent))}</p>`;
  config.insertAdjacentElement("afterend", card);
  card.querySelector("#eoc-change-api-key")?.addEventListener("click", () => openApiKeyDialog(panel));
}

function showAuthenticationRecovery(panel) {
  const root = panel.shadowRoot;
  const output = root?.querySelector("#test-result");
  const testCard = output?.closest(".content-card");
  if (!root || !testCard || root.querySelector("#eoc-auth-recovery")) return;
  const notice = document.createElement("div");
  notice.id = "eoc-auth-recovery";
  notice.className = "notice eoc-auth-recovery";
  notice.innerHTML = `<strong>Provider authentication was rejected</strong><p>Replace the shared API key here, or complete Home Assistant's reauthentication flow if it is offered.</p><div class="section-actions"><button type="button" class="secondary" id="eoc-auth-replace-api-key">Replace API key</button></div>`;
  testCard.append(notice);
  notice.querySelector("#eoc-auth-replace-api-key")?.addEventListener("click", () => openApiKeyDialog(panel));
}

function syncAuthenticationRecovery(panel, result) {
  if (diagnosticsAuthenticationRejected(result)) {
    showAuthenticationRecovery(panel);
    return;
  }
  panel.shadowRoot?.querySelector("#eoc-auth-recovery")?.remove();
}

export function stopDiagnosticsWatch(panel) {
  const root = panel.shadowRoot;
  if (root && panel._eocProviderCredentialResultHandler) {
    root.removeEventListener("eoc-diagnostics-result", panel._eocProviderCredentialResultHandler);
  }
  panel._eocProviderCredentialResultHandler = null;
}

function bindDiagnosticsResult(panel) {
  const root = panel.shadowRoot;
  if (!root || panel._eocProviderCredentialResultHandler) return;
  const handler = (event) => syncAuthenticationRecovery(panel, event?.detail?.result || {});
  panel._eocProviderCredentialResultHandler = handler;
  root.addEventListener("eoc-diagnostics-result", handler);
}

export function enhanceDiagnostics(panel) {
  if (
    panel._data?.is_admin === false
    || panel._page !== "usage-maintenance"
    || panel._subsection !== "diagnostics"
  ) return;
  const agent = panel._selectedAgent?.();
  if (!agent?.entry_id || !panel.shadowRoot) return;
  ensureStyles(panel);
  ensureApiKeyDialog(panel, agent);
  bindDiagnosticsResult(panel);
  const test = panel.shadowRoot.querySelector("#test-agent");
  if (test && !panel.shadowRoot.querySelector("#eoc-credentials-recovery")) {
    test.insertAdjacentHTML("afterend", ' <button type="button" class="quiet inline-route" id="eoc-credentials-recovery" data-page="assistant" data-subsection="model-responses" data-target="eoc-change-api-key">Provider credentials</button>');
  }
}

export function enhanceProviderSettings(panel) {
  const agent = panel._selectedAgent?.();
  if (!agent?.entry_id || panel._data?.is_admin !== true) return;
  ensureStyles(panel);
  ensureApiKeyDialog(panel, agent);
  ensureProviderCard(panel, agent);
}
