import {usageRetentionDeletionNotice} from "./retention-settings-ui.js";
import {captureConfigurationOwner, captureConfigurationSubmission, configurationSubmissionIsCurrent, presentAcknowledgedMutation, processMutationResponse, requireMutationAcknowledgement, retireReplacedConfigurationDraft, recoverCommittedRetention} from "./configuration-acknowledgement.js";
import {beginOperation, invalidateOperation} from "./operation-ownership.js";
import {bindOwnedEvent} from "./management-owned-events.js";
import {captureCatalogSelectionIntent} from "./management-catalog-ownership.js";

// A payload-free membership recovery obligation follows the authenticated HA
// connection when Home Assistant replaces its custom panel.
const assistantOperations = new WeakMap();

function assistantOperationState(panel) {
  const connection = panel.hass?.connection || panel;
  const user = panel.hass?.user?.id;
  let users = assistantOperations.get(connection);
  if (!users) assistantOperations.set(connection, users = new Map());
  if (!users.has(user)) users.set(user, {pending: false, recovery: null, replacements: new Map()});
  return users.get(user);
}

const configurationOwnerKey = owner => JSON.stringify([owner.entryId, owner.agentId]);
const uncertainOutcome = error => ["uncertain", "committed"].includes(error?.mutationOutcome);
const validAssistantId = value => typeof value === "string" && value.trim().length > 0;
const importRecovery = (panel, state, owner) => panel._eocImportRecovery
  || state.replacements.get(configurationOwnerKey(owner)) || state.recovery;

export function invalidateImportPreview(panel, applyButton, summary) {
  invalidateOperation(panel, "import-preview");
  panel._importDocument = null;
  panel._importRevision = null;
  panel._importShortenedRetention = null;
  if (applyButton) applyButton.disabled = true;
  if (summary) summary.textContent = "Validate the document to preview it.";
}

// A lost import reply may already have created an assistant. Keep the source
// text, but require an authoritative catalogue read before another preview can
// authorize a new write. A new assistant affects the global catalogue, so this
// payload-free barrier survives draft, selection and authentication changes.
export async function refreshUncertainConfigurationImport(panel, {configuration = false} = {}) {
  const owner = captureConfigurationOwner(panel);
  const state = assistantOperationState(panel);
  if (state.pending) throw new Error("Wait for the assistant operation to finish.");
  const key = configurationOwnerKey(owner);
  const replacement = state.replacements.get(key);
  const creation = state.recovery;
  const recovery = importRecovery(panel, state, owner);
  if (!recovery) return;
  const receipt = await panel._loadAgents(panel._agentId, owner, captureCatalogSelectionIntent(panel), {preserveAuthoringOnFailure:true});
  if (panel._error) throw new Error(panel._error);
  if (!receipt || receipt.sequence !== panel._eocCatalogReadSequence
      || receipt.userId !== owner.userId || !configurationSubmissionIsCurrent(panel, owner)) {
    throw new Error("The assistant list could not be refreshed. Keep the import source and validate again before another import.");
  }
  if (configuration || replacement) {
    panel._invalidateCleanConfiguration?.(owner.agentId);
    panel._configDataStale = true;
    await panel._loadConfigDraft({preserveResult:true, full:true});
    if (!configurationSubmissionIsCurrent(panel, owner) || panel._configDataStale) {
      throw new Error("Configuration could not be refreshed. Validate again before another import.");
    }
  }
  if (state.pending || state.recovery !== creation || state.replacements.get(key) !== replacement) {
    throw new Error("Another assistant operation needs recovery. Refresh again before continuing.");
  }
  if (replacement) state.replacements.delete(key);
  state.recovery = null;
  if (panel._eocImportRecovery === recovery) panel._eocImportRecovery = null;
  return true;
}

export function bindSavedConfigurationActions(panel, root) {
  bindOwnedEvent(root.querySelector("#duplicate-agent"), "click", "assistant-actions",
    event => duplicateSavedConfiguration(panel, event.currentTarget));
}

export async function duplicateSavedConfiguration(panel, button) {
  const state = assistantOperationState(panel);
  if (panel._configDirty || button.disabled || state.pending || panel._eocAssistantDuplicatePending
      || panel._data?.is_admin === false || panel._eocRemovedAssistant) return;
  if (state.recovery || panel._eocImportRecovery) {
    button.disabled = true;
    try {
      if (await refreshUncertainConfigurationImport(panel)) {
        panel._toast("Assistant list refreshed. Review it before duplicating again.");
      }
    } catch (error) {
      panel._toast(error.message || String(error), true);
    } finally { button.disabled = Boolean(panel._configDirty); }
    return;
  }
  const intent = captureCatalogSelectionIntent(panel);
  panel._eocAssistantDuplicatePending = state.pending = true;
  button.disabled = true;
  try {
    const result = await panel._call("configuration", "duplicate");
    requireMutationAcknowledgement(validAssistantId(result?.subentry_id) && result.subentry_id !== intent.owner.agentId
      && typeof result.title === "string", "creating the duplicate agent");
    // The catalogue has its own publication/selection guards. Refresh it even
    // when a later selection retired the source; never steal that selection.
    await processMutationResponse(result, async () => {
      state.recovery = {};
      if (await panel._loadAgents(result.subentry_id, null, intent)) state.recovery = null;
    });
    let acknowledgementOwner = intent.owner;
    // Selecting the newly created agent deliberately retires the source draft.
    // Adopt only that destination, retaining the original authentication lease.
    if (panel._agentId === result.subentry_id) acknowledgementOwner = {...captureConfigurationOwner(panel), userId:intent.owner.userId, authenticationGeneration:intent.owner.authenticationGeneration};
    await presentAcknowledgedMutation(panel, acknowledgementOwner, `Created ${result.title}`, null, result);
  } catch (err) {
    if (uncertainOutcome(err)) state.recovery = {};
    if (configurationSubmissionIsCurrent(panel, intent.owner)) panel._toast(`Unable to duplicate agent: ${err.message || String(err)}`, true);
  } finally {
    panel._eocAssistantDuplicatePending = state.pending = false;
    button.disabled = Boolean(panel._configDirty);
  }
}

export function openConfigurationImport(panel) {
  panel._eocConfigurationImportDialog = renderConfigurationImportDialog;
  panel._ensureOwnedDialog("import-dialog");
  const root = panel.shadowRoot;
  const actionsMenu = root.querySelector(".agent-actions-menu");
  const dialog = root.querySelector("#import-dialog");
  if (!dialog) return;
  const importDocument = root.querySelector("#import-document"), importApply = root.querySelector("#import-apply"), importSummary = root.querySelector("#import-summary");
  bindOwnedEvent(importDocument, "input", "assistant-actions", () => invalidateImportPreview(panel, importApply, importSummary));
  root.querySelectorAll('input[name="import-mode"]').forEach(control => bindOwnedEvent(control, "change", "assistant-actions", () => invalidateImportPreview(panel, importApply, importSummary)));
  bindOwnedEvent(root.querySelector("#import-preview"), "click", "assistant-actions", async () => {
    invalidateImportPreview(panel, importApply, importSummary);
    const document = importDocument.value, mode = root.querySelector('input[name="import-mode"]:checked').value;
    let revision = panel._configData?.revision;
    const agent = panel._agentId;
    const ownsOperation = beginOperation(panel, "import-preview");
    const ownsInput = () => ownsOperation() && dialog?.open && importDocument.isConnected
      && importDocument.value === document && root.querySelector('input[name="import-mode"]:checked').value === mode && panel._agentId === agent;
    const current = () => ownsInput() && panel._configData?.revision === revision;
    try {
      if (await refreshUncertainConfigurationImport(panel, {configuration:mode === "current"})) revision = panel._configData?.revision;
      if (!ownsInput()) return;
      if (mode === "current" && (panel._draftAgentId !== agent || panel._configData?.projection === "retention"
          || panel._configDataStale || !revision)) {
        await panel._loadConfigDraft({preserveResult:true, full:true});
        if (!ownsInput()) return;
        revision = panel._configData?.revision;
        if (!revision || panel._configDataStale || panel._draftAgentId !== agent || panel._configData?.projection === "retention") {
          throw new Error("Unable to load the saved configuration for import.");
        }
      }
      if (!current()) return;
      const result = await panel._call("configuration", "import_preview", {document, mode});
      if (!current()) return;
      panel._importDocument = document;
      panel._importMode = mode;
      panel._importRevision = revision;
      panel._importShortenedRetention = result.shortened_usage_retention || null;
      const retentionNotice = usageRetentionDeletionNotice(panel._importShortenedRetention);
      importSummary.textContent = `${result.title} / ${result.summary.model} / ${result.summary.tools} tools / ${result.summary.function_groups} function groups / ${result.summary.speech_rules} speech rules. ${[retentionNotice, shortcutGrantText(result.summary.shortcut_creation)].filter(Boolean).join(" ")}`;
      importApply.disabled = false;
    } catch (err) {
      if (!current()) return;
      panel._importDocument = null;
      importSummary.textContent = err.message || String(err);
      importApply.disabled = true;
    }
  });
  bindOwnedEvent(root.querySelector("#import-apply"), "click", "assistant-actions", () => applyConfigurationImport(panel, root));
  bindOwnedEvent(root.querySelector("#import-cancel"), "click", "assistant-actions",()=>{invalidateImportPreview(panel,importApply,importSummary);root.querySelector("#import-dialog").close();actionsMenu?.querySelector("summary")?.focus();});
  bindOwnedEvent(root.querySelector("#import-dialog"), "cancel", "assistant-actions",()=>{invalidateImportPreview(panel,importApply,importSummary);requestAnimationFrame(()=>actionsMenu?.querySelector("summary")?.focus());});
  invalidateImportPreview(panel, importApply, importSummary);
  if (!dialog.open) dialog.showModal();
}

function renderConfigurationImportDialog(panel) {
  return `<dialog id="import-dialog" class="editor-dialog wide" aria-labelledby="import-dialog-title"><div class="dialog-header"><h2 id="import-dialog-title">Import agent configuration</h2></div><div class="dialog-body">${panel._configDirty ? `<div class="notice warning"><strong>Unsaved shared draft</strong><p>Creating a new agent preserves this draft. Overwriting the current agent discards it after confirmation.</p></div>` : ""}<label>Exported JSON or YAML<textarea id="import-document" class="yaml-editor" spellcheck="false"></textarea></label><div class="mode-row"><label><input type="radio" name="import-mode" value="new" checked> Create a new agent</label><label><input type="radio" name="import-mode" value="current"> Overwrite current agent</label></div><div id="import-summary" class="validation" aria-live="polite">Validate the document to preview it.</div></div><div class="dialog-actions"><button type="button" class="secondary" id="import-cancel">Cancel</button><button type="button" class="secondary" id="import-preview">Validate & preview</button><button type="button" id="import-apply" disabled>Import</button></div></dialog>`;
}

// Preview admission and server acknowledgement are separate from catalogue/DOM
// publication. Consume a successful preview before either can fail.
export async function applyConfigurationImport(panel, root) {
  const input = root.querySelector("#import-document");
  const button = root.querySelector("#import-apply");
  const state = assistantOperationState(panel);
  if (panel._eocImportPending || state.pending || panel._data?.is_admin === false || panel._eocRemovedAssistant) return;
  const mode = root.querySelector('input[name="import-mode"]:checked').value;
  const source = input.value, revision = panel._importRevision;
  const intent = captureCatalogSelectionIntent(panel);
  const matches = () => !state.pending && !importRecovery(panel, state, intent.owner) && configurationSubmissionIsCurrent(panel, intent.owner)
    && panel._importDocument === source && input.value === source
    && panel._importMode === mode && panel._configData?.revision === revision;
  if (!source || !matches()) {
    invalidateImportPreview(panel, button, root.querySelector("#import-summary"));
    return;
  }
  const retentionNotice = usageRetentionDeletionNotice(panel._importShortenedRetention);
  if (mode === "current" && !await panel._confirm(
    "Overwrite this agent?",
    `The saved configuration will be replaced.${panel._configDirty ? " Your unsaved shared draft will be discarded." : ""}${retentionNotice ? ` ${retentionNotice}` : ""}`,
    retentionNotice ? "Overwrite and delete details" : "Overwrite",
  )) return;
  if (!matches()) return;
  const submittedDraft = captureConfigurationSubmission(panel);
  panel._eocImportPending = state.pending = true;
  button.disabled = true;
  try {
    const result = await panel._call("configuration", "import", {document:source, mode, confirm:mode === "current", ...(mode === "current" ? {revision, ...(retentionNotice ? {confirm_retention:true} : {})} : {})});
    requireMutationAcknowledgement(validAssistantId(result?.subentry_id) && (mode === "current"
      ? result.status === "updated" && result.subentry_id === intent.owner.agentId
      : result.status === "created" && result.subentry_id !== intent.owner.agentId), "importing the configuration");
    if (!configurationSubmissionIsCurrent(panel, intent.owner)) {
      // A confirmed create still changes the catalogue when its former editor
      // can no longer consume the preview or display the new identity.
      panel._eocImportRecovery = {};
      if (mode === "current") state.replacements.set(configurationOwnerKey(intent.owner), panel._eocImportRecovery);
      else state.recovery = panel._eocImportRecovery;
      return;
    }
    panel._importDocument = null;
    panel._importRevision = null;
    let acknowledgementOwner = intent.owner;
    if (mode === "new") state.recovery = {};
    await presentAcknowledgedMutation(panel, () => configurationSubmissionIsCurrent(panel, acknowledgementOwner), mode === "current" ? "Configuration imported" : "Agent created from import; your current draft is preserved", async () => {
      let loadIntent = intent;
      if (mode === "current") {
        retireReplacedConfigurationDraft(panel, submittedDraft);
        acknowledgementOwner = captureConfigurationOwner(panel);
      }
      root.querySelector("#import-dialog").close();
      if (mode === "current") loadIntent = captureCatalogSelectionIntent(panel);
      if (await panel._loadAgents(panel._agentId, acknowledgementOwner, loadIntent)) {
        if (mode === "new") state.recovery = null;
      } else if (mode === "current") state.replacements.set(configurationOwnerKey(intent.owner), {});
    }, result);
  } catch (err) {
    const requiresRecovery = uncertainOutcome(err);
    // The effect outlives its presentation owner. Retain no old source or
    // authority, only the requirement for a new owned catalogue read.
    if (requiresRecovery) {
      panel._eocImportRecovery = {};
      if (mode === "current") state.replacements.set(configurationOwnerKey(intent.owner), panel._eocImportRecovery);
      else state.recovery = panel._eocImportRecovery;
    }
    if (configurationSubmissionIsCurrent(panel, intent.owner)) {
      if (requiresRecovery) {
        if (panel._importDocument === source && panel._importRevision === revision) {
          invalidateImportPreview(panel, button, root.querySelector("#import-summary"));
        }
        const summary = root.querySelector("#import-summary");
        if (summary && input.value === source) summary.textContent = "The import may already have been applied. Validate & preview again to refresh the assistant list before another import.";
      }
      if (mode === "current" && err?.mutationOutcome === "committed") {
        // The overwrite committed. Retire its submitted draft, preserving only
        // later edits and a recoverable baseline if the authoritative read fails.
        retireReplacedConfigurationDraft(panel, submittedDraft, {retainUntilRead:true});
        await recoverCommittedRetention(panel, intent.owner);
      }
      if (!configurationSubmissionIsCurrent(panel, intent.owner)) return;
      panel._toast(`Unable to import: ${err.message || String(err)}`, true);
    }
  } finally {
    panel._eocImportPending = state.pending = false;
    button.disabled = !panel._importDocument || Boolean(panel._eocImportRecovery);
  }
}
import {shortcutGrantText} from "./shortcut-settings.js";
