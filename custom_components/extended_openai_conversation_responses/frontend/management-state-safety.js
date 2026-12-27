import {getConfigurationTools, getRouteFeature, routeAssetPromise} from "./management-route.js";
import {pageCoordinator, currentPageScope} from "./management-page-drafts.js";
import {same, clone} from "./unsaved-state.js";
import {cacheTimestampIsFresh, SECTION_CACHE_TTL_MS} from "./management-cache.js";
import {configurationEditBaseline, configurationSubmissionIsCurrent, captureConfigurationOwner} from "./configuration-acknowledgement.js";
import {editorControls, dialogState, setDialogBaseline, showRecoveredDraftCopy} from "./management-dialogs.js";
export {showRecoveredDraftCopy, reviewRecoveredScope, scopeNeedsRecoveryReview} from "./management-dialogs.js";
import {voiceMappingDraftDirty} from "./voice-mapping-draft.js";
export {SECTION_CACHE_TTL_MS};

const RESET_PROMPT_KEYS = [
  "prompt",
  "current_datetime_enabled",
  "exposed_entities_enabled",
  "current_datetime_template",
  "exposed_entities_template",
];
const RESET_ADVANCED_KEYS = [
  "temperature",
  "top_p",
  "reasoning_effort",
  "service_tier",
  "shorten_tool_call_id",
  "memory_auto_retrieve_limit",
  "memory_retrieval_mode",
  "memory_embedding_model",
];
const RESET_MODEL_KEYS = [
  "temperature",
  "top_p",
  "reasoning_effort",
  "service_tier",
  "shorten_tool_call_id",
];

function configBaselineReady(panel) {
  return Boolean(
    panel?._configData?.config
      && panel?._draft
      && panel._draftAgentId === panel._agentId
  );
}

function configKeyChanged(panel, key) {
  if (!configBaselineReady(panel)) return false;
  if (pendingRetentionFields(panel).includes(key)) return true;
  const baseline = configurationEditBaseline(panel);
  if (key === "__title") return panel._draftTitle !== baseline.title;
  if (key === "voice_device_mappings" && voiceMappingDraftDirty(panel)) return true;
  return !same(panel._draft[key], baseline.config[key]);
}

export function pendingRetentionFields(panel) {
  const pending = panel._eocPendingRetention;
  return pending && configurationSubmissionIsCurrent(panel, pending) ? pending.fields : [];
}

export function rebuildConfigDirtyKeys(panel) {
  const changed = new Set();
  if (configBaselineReady(panel)) {
    const snapshot = configurationEditBaseline(panel);
    const baseline = snapshot.config;
    const draft = panel._draft;
    const keys = new Set([...Object.keys(baseline), ...Object.keys(draft)]);
    for (const key of keys) {
      if (!same(baseline[key], draft[key])) changed.add(key);
    }
    if (panel._draftTitle !== snapshot.title) changed.add("__title");
    if (voiceMappingDraftDirty(panel)) changed.add("voice_device_mappings");
    for (const key of pendingRetentionFields(panel)) changed.add(key);
  }
  panel._eocDirtyConfigKeys = changed;
  return changed;
}

export function syncConfigDirtyKeys(panel, keys) {
  if (!configBaselineReady(panel)) {
    panel._eocDirtyConfigKeys = new Set();
    return panel._eocDirtyConfigKeys;
  }
  const changed = panel._eocDirtyConfigKeys instanceof Set
    ? panel._eocDirtyConfigKeys
    : new Set();
  for (const key of keys) {
    if (!key) continue;
    if (configKeyChanged(panel, key)) changed.add(key);
    else changed.delete(key);
  }
  panel._eocDirtyConfigKeys = changed;
  return changed;
}

export function configKeysForButton(button) {
  if (!button) return [];
  if (button.id === "reset-prompt") return RESET_PROMPT_KEYS;
  if (button.id === "reset-advanced") return RESET_ADVANCED_KEYS;
  if (button.id === "reset-model-parameters") return RESET_MODEL_KEYS;
  if (button.classList?.contains("reset-context-template")) {
    return button.dataset?.templateKey ? [button.dataset.templateKey] : [];
  }
  if (
    button.id === "add-regex"
    || button.classList?.contains("delete-regex")
    || button.classList?.contains("move-regex")
  ) {
    return ["speech_regex_replacements"];
  }
  return [];
}

function restoreConfigFocus(panel, control) {
  const id = control?.id;
  if (!id || typeof requestAnimationFrame !== "function") return;
  requestAnimationFrame(() => {
    const escaped = typeof CSS !== "undefined" && CSS.escape ? CSS.escape(id) : id;
    panel.shadowRoot?.querySelector?.(`#${escaped}`)?.focus?.({preventScroll: true});
  });
}

export function applyTargetedConfigDirty(panel, keys, control = null, renderWhenClean = true) {
  if (!keys.length) return;
  const wasDirty = Boolean(panel._configDirty);
  const changed = syncConfigDirtyKeys(panel, keys);
  panel._setConfigDirty(changed.size > 0);
  panel.shadowRoot?.dispatchEvent?.(new Event("eoc-config-dirty-changed"));
  if (renderWhenClean && wasDirty && !panel._configDirty) {
    panel._render?.();
    restoreConfigFocus(panel, control);
  }
}

export function dialogHasUnsavedChanges(dialog, baseline, toolInitialYaml = null) {
  if (!dialog) return false;
  if (dialog.id === "tool-dialog") {
    if (dialog.querySelector("#tool-error")?.textContent === "Loading editor...") return false;
    if (typeof toolInitialYaml === "string") {
      return dialog.querySelector("#tool-yaml")?.value !== toolInitialYaml;
    }
  }
  return baseline != null && !same(dialogState(dialog), baseline);
}

export function syncGuestDirty(panel) {
  const scope = currentPageScope(panel);
  return Boolean(panel._viewKey?.() === "capabilities/guest-mode" && scope?.dirty());
}

const EDITOR_IDS = ["rule-dialog", "tool-dialog", "group-dialog", "knowledge-dialog", "memory-dialog", "temporary-memory-dialog", "ha-llm-tools-dialog"];

export function openDialogBaseline(panel, dialog) {
  if (!dialog?.id || !EDITOR_IDS.includes(dialog.id)) return;
  // These editors capture typed values at open/load/acknowledgement, rather
  // than the primitive control array used to transport recovered input.
  if (["memory-dialog", "knowledge-dialog"].includes(dialog.id)) return;
  if (dialog.id === "tool-dialog") {
    // Function Tools already keep their authoritative initial YAML on the panel,
    // but it arrives asynchronously after the dialog opens.
    setDialogBaseline(panel, dialog.id, null);
    return;
  }
  setDialogBaseline(panel, dialog.id, dialogState(dialog));
}

function clearDialogBaseline(panel, dialog) {
  if (!dialog?.id) return;
  panel._eocDialogBaselines?.delete(dialog.id);
}

function dialogDirty(panel, dialog) {
  if (!dialog?.open) return false;
  if (dialog.id === "knowledge-dialog" || dialog.id === "memory-dialog") {
    const read = dialog.id === "knowledge-dialog" ? panel._knowledgeValues : panel._memoryValues;
    const baseline = panel._eocDialogBaselines?.get(dialog.id);
    return baseline != null && !same(read.call(panel), baseline);
  }
  if (dialog.id === "temporary-memory-dialog") return getRouteFeature("data-memory/memories")?.temporaryMemoryDirty(panel) || false;
  return dialogHasUnsavedChanges(
    dialog,
    panel._eocDialogBaselines?.get(dialog.id),
    dialog.id === "tool-dialog" ? panel._toolInitialYaml : null,
  );
}

function modifiedOpenDialog(panel) {
  for (const id of EDITOR_IDS) {
    const dialog = panel.shadowRoot?.querySelector?.(`#${id}`);
    if (dialogDirty(panel, dialog)) return dialog;
  }
  return null;
}


function showRecoveredEditorValues(panel, old, values, ownsSource) {
  // The preset picker is only a way to insert text. The authored Function
  // is the YAML itself, including comments and incomplete syntax.
  const yaml = old.id === "tool-dialog" ? values.find(field => field.id === "tool-yaml")?.value : undefined;
  const current = () => ownsSource() && same(dialogState(old), values);
  showRecoveredDraftCopy(panel, {
    values,
    ...(typeof yaml === "string" ? {
      title:"Recovered Function draft", label:"Recovered Function YAML", plainText:yaml,
      description:"The editor could not safely restore these edits. Copy the YAML before reloading or closing this tab. Review the saved Function before applying your changes.",
      copyLabel:"Copy YAML", canCopy:current,
    } : {}),
    canDiscard:current,
    onDiscard:() => old.close(),
  });
}

export async function recoverDisconnectedEditor(panel, source, retry = () => recoverDisconnectedEditor(panel, source)) {
  const old = modifiedOpenDialog(source);
  if (!old || source.isConnected || !panel.isConnected) return;
  const user = panel.hass?.user?.id, agent = panel._agentId, view = panel._viewKey(), scope = panel._scopeId;
  const entry = panel._selectedAgent?.()?.entry_id, memoryKind = panel._memoryKind;
  const visit = panel._loadToken;
  const adminRequired = !["memory-dialog", "knowledge-dialog", "temporary-memory-dialog"].includes(old.id);
  const ownsContext = () => panel.isConnected && !source.isConnected && panel.hass?.user?.id === user
    && !panel._eocPresentationBlocked && !panel._eocRemovedAssistant
    && old.open && source.shadowRoot.querySelector(`#${old.id}`) === old
    && source.hass?.user?.id === user && panel._agentId === agent && source._agentId === agent
    && panel._selectedAgent?.()?.entry_id === entry && source._selectedAgent?.()?.entry_id === entry
    && panel._viewKey() === view && source._viewKey() === view
    && panel._scopeId === scope && source._scopeId === scope
    && (!adminRequired || panel._data?.is_admin === true && panel.hass?.user?.is_admin !== false)
    && (view !== "data-memory/memories" || (panel._memoryKind === memoryKind && source._memoryKind === memoryKind));
  const current = () => ownsContext() && panel._loadToken === visit;
  if (!user || !entry || !agent || !current()) return;
  const canOpen = () => current() && !panel.shadowRoot.querySelector("dialog[open]");
  const pending = source._eocRecoveringEditor || panel._eocReceivingEditor;
  if (pending) {
    // Repeated restore points from the active attempt must not displace a
    // replacement panel that has already requested the retained source.
    if (panel !== pending.panel || !pending.retry) pending.retry = {panel, run: retry};
    return;
  }
  if (panel.shadowRoot.querySelector("dialog[open]")) return;
  const values = dialogState(old);
  const baseline = source._eocDialogBaselines?.get(old.id);
  let openedEditor, dismissal;
  const attempt = {panel, retry:null, dismiss:dialog => {
    if (openedEditor?.dialog === dialog && ownsContext()) dismissal = {visit:panel._loadToken};
  }};
  const openRecoveryEditor = async (open, generation) => {
    const opening = open();
    const token = generation(), dialog = panel.shadowRoot.querySelector(`#${old.id}`);
    const owns = () => generation() === token && panel.shadowRoot.querySelector(`#${old.id}`) === dialog;
    openedEditor = {dialog, owns};
    await opening;
    return owns();
  };
  source._eocRecoveringEditor = panel._eocReceivingEditor = attempt;
  try {
    if (old.id === "rule-dialog") {
      const {openRequestRuleEditor} = await import("./request-rules-ui-impl.js");
      if (!canOpen()) return;
      openRequestRuleEditor(panel, source._editingRuleId);
    } else if (old.id === "tool-dialog" || old.id === "group-dialog") {
      // Reuse the route's loaded module. Importing its dependencies directly
      // can request new re-export chunks from a build HA has since replaced.
      await routeAssetPromise("agent-config-tools");
      if (!canOpen()) return;
      const tools = getConfigurationTools();
      if (old.id === "group-dialog") {
        tools.openFunctionGroup(panel, source._groupOriginalId, source._groupRepair);
      } else {
        const index = source._toolOriginalName == null ? null : panel._draft?.functions?.findIndex(tool => tool.spec?.name === source._toolOriginalName);
        if (index === -1 || index === undefined) return showRecoveredEditorValues(panel, old, values, ownsContext);
        if (!await openRecoveryEditor(() => tools.openTool(panel, index), () => panel._toolEditorLoad)) return;
      }
    } else if (old.id === "memory-dialog") await panel._openMemory(source._editingMemory?.memory_id);
    else if (old.id === "knowledge-dialog") {
      if (!await openRecoveryEditor(() => panel._openKnowledge(source._editingSource?.source_id), () => panel._knowledgeLoadToken)) return;
    }
    else if (old.id === "temporary-memory-dialog") {
      if (!canOpen()) return;
      const memoryId = source._temporaryMemoryDraft?.memory_id;
      // Expiry or deletion can remove the saved item during a disconnect. Do
      // not silently leave its retained edits in the detached panel, or reopen
      // them as a new record. Preserve the original until explicit discard.
      if (!panel._result?.memories?.some(memory => memory.memory_id === memoryId)) return showRecoveredEditorValues(panel, old, values, ownsContext);
      getRouteFeature(view).openTemporaryMemory(panel, memoryId);
    } else if (old.id === "ha-llm-tools-dialog") {
      await panel._ensureHALlmTools?.();
      if (!canOpen()) return;
      if (!await openRecoveryEditor(() => panel._openHALlmTools?.(), () => panel.shadowRoot.querySelector("#ha-llm-tools-dialog"))) return;
    } else return;
    if (!current()) return;
    if (openedEditor && !openedEditor.owns()) return;
    const dialog = panel.shadowRoot.querySelector(`#${old.id}`);
    if (!dialog?.open) return;
    // A changed saved baseline needs review, not an automatic rebase of an
    // editor's revision or selectors. Keep the original work available to copy.
    const changed = old.id === "ha-llm-tools-dialog" ? false : old.id === "tool-dialog" ? source._toolInitialYaml !== panel._toolInitialYaml
      : baseline && !same(baseline, panel._eocDialogBaselines?.get(old.id));
    if (changed) {
      dialog.close();
      showRecoveredEditorValues(panel, old, values, ownsContext);
      return;
    }
    if (dialog.__eocRestoreDraft) {
      dialog.__eocRestoreDraft(values);
      old.close();
      return;
    }
    // Never turn an invalid native YAML draft into the last parsed valid value.
    // If its native editing mode cannot be recreated safely, keep the raw copy.
    if (values.some(value => value.yaml?.length)) {
      dialog.close();
      showRecoveredEditorValues(panel, old, values, ownsContext);
      return;
    }
    const toolEditor = old.id === "tool-dialog" ? getConfigurationTools().getToolYamlEditor(panel) : null;
    const controls = editorControls(dialog);
    for (const [index, value] of values.entries()) {
      const control = value.id ? controls.find(control => (control.id || control.name) === value.id) : controls[index];
      if (!control || (control.type || control.tagName) !== value.type) continue;
      if (value.checked !== undefined) control.checked = value.checked;
      control.value = clone(value.value);
      control.dispatchEvent(new CustomEvent(control.tagName === "HA-SELECTOR" ? "value-changed" : "change", {bubbles:true, detail:{value:clone(value.value)}}));
    }
    if (old.id === "group-dialog") panel._groupIdEdited = source._groupIdEdited;
    if (toolEditor) {
      toolEditor.setYaml(old.querySelector("#tool-yaml").value, undefined, {preserveText:true});
      toolEditor.focus();
    }
    // Select options and dynamically created controls may have changed without
    // changing the saved definition. Never consume the source unless every
    // authored value survived; retain the complete copy for explicit review.
    if (!same(dialogState(dialog), values)) {
      dialog.close();
      showRecoveredEditorValues(panel, old, values, ownsContext);
      return;
    }
    if (old.id === "knowledge-dialog" && old.__eocKnowledgeCreate) {
      dialog.__eocKnowledgeCreate = old.__eocKnowledgeCreate;
      if (dialog.__eocKnowledgeCreate.pending) panel._setDialogError("knowledge", "Select Save again to recover the original submission.");
    }
    if (["knowledge-dialog", "memory-dialog", "rule-dialog"].includes(old.id) && old.__eocUncertainMutation) {
      // Automatic draft recovery is not a new intent or acknowledgement. Keep
      // the outcome guard even though opening recreated the Save control.
      dialog.__eocUncertainMutation = old.__eocUncertainMutation;
      if (old.id !== "rule-dialog") {
        const kind = old.id === "memory-dialog" ? "memory" : "knowledge";
        panel.shadowRoot.querySelector(`#${kind}-save`).disabled = true;
        panel._setDialogError(kind, old.__eocUncertainMutation.message);
      } else panel.shadowRoot.querySelector("#rule-error").textContent = old.__eocUncertainMutation.message;
    }
    old.close();
  } catch (_err) {
    if (current() && (openedEditor?.owns() || !panel.shadowRoot.querySelector("dialog[open]"))) {
      if (openedEditor?.owns()) openedEditor.dialog?.close();
      showRecoveredEditorValues(panel, old, values, ownsContext);
    }
  } finally {
    // An in-place reconnect refresh can supersede this visit while preserving
    // its loading dialog. Retire only our own unchanged editor so it cannot
    // block the fresh recovery. A cancelled/reopened or edited dialog belongs
    // to the user and must survive cleanup of this older attempt.
    try {
      if (!current() && openedEditor?.owns() && openedEditor.dialog?.open && !dialogDirty(panel, openedEditor.dialog)) {
        openedEditor.dialog.close();
        attempt.retry ||= {panel, run:retry};
      }
    } finally {
      if (source._eocRecoveringEditor === attempt) source._eocRecoveringEditor = null;
      if (panel._eocReceivingEditor === attempt) panel._eocReceivingEditor = null;
      const next = attempt.retry;
      // A repeated restore point on this same, still-current panel must not
      // reopen an editor the user just cancelled. Wake a replacement destination
      // only when this attempt lost its context or a newer panel requested it.
      const dismissedHere = dismissal && next?.panel === panel && dismissal.visit === panel._loadToken;
      if (next && !dismissedHere && (!current() || next.panel !== panel)) queueMicrotask(() => {
        if (!next.panel.isConnected) return;
        void Promise.resolve().then(next.run).catch(() => next.panel._toast?.("Unsaved editor recovery is pending. Return to its original page to retry.", true));
      });
    }
  }
}

export async function confirmDialogClose(panel, dialog) {
  if (panel._eocDialogClosePending) return false;
  panel._eocDialogClosePending = true;
  try { return await closeEditor(panel, dialog); }
  finally { panel._eocDialogClosePending = false; }
}

async function closeEditor(panel, dialog) {
  if (!dialog?.open) return true;
  if (dialog.id === "ha-llm-tools-dialog" && dialog.ariaBusy === "true") return false;
  if (!dialogDirty(panel, dialog)) {
    panel._eocReceivingEditor?.dismiss?.(dialog);
    clearDialogBaseline(panel, dialog);
    dialog.close();
    return true;
  }
  const discard = await panel._confirm(
    "Discard unsaved changes?",
    "Your changes in this editor have not been saved.",
    "Discard",
  );
  if (!discard) return false;
  panel._eocReceivingEditor?.dismiss?.(dialog);
  clearDialogBaseline(panel, dialog);
  dialog.close();
  return true;
}

function ensureWindowGuards(panel) {
  if (!panel._eocStateBeforeUnload) {
    panel._eocStateBeforeUnload = (event) => {
      if (!pageCoordinator(panel).hasChanges()) return;
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", panel._eocStateBeforeUnload);
  }
  if (!panel._eocStateFocus) {
    panel._eocStateFocus = () => {
      const view = panel._viewKey();
      const key = panel._sectionCacheKey?.(view);
      const loadedAt = key ? panel._eocSectionCacheTimes?.get(key) : null;
      if (pageCoordinator(panel).hasChanges() || modifiedOpenDialog(panel)) return;
      if (loadedAt != null && !cacheTimestampIsFresh(loadedAt, SECTION_CACHE_TTL_MS)) void panel._loadSection(true);
    };
    window.addEventListener("focus", panel._eocStateFocus);
  }
}

export function bindStateSafety(panel) {
  pageCoordinator(panel).register("editors", {
    dirty: () => Boolean(modifiedOpenDialog(panel)),
    discard: () => {
      for (const id of EDITOR_IDS) {
        const dialog = panel.shadowRoot?.querySelector?.(`#${id}`);
        if (dialog?.open) { clearDialogBaseline(panel, dialog); dialog.close(); }
      }
    },
  });
  ensureWindowGuards(panel);
  const root = panel.shadowRoot;
  if (!root || root.__eocStateSafetyBound) return;
  root.__eocStateSafetyBound = true;

  root.addEventListener("click", (event) => {
    const button = event.target?.closest?.("button");
    if (!button) return;
    const configKeys = configKeysForButton(button);
    if (configKeys.length) {
      queueMicrotask(() => applyTargetedConfigDirty(panel, configKeys, button));
    }

    // Explicit Cancel remains an intentional discard. Protect close/X buttons.
    const dialog = button.closest?.("dialog");
    const explicitCancel = button.id.endsWith("-cancel") || button.hasAttribute("data-cancel")
      || (!button.classList.contains("icon") && (button.classList.contains("close-editor") || button.classList.contains("close-temporary-editor")));
    if (EDITOR_IDS.includes(dialog?.id) && explicitCancel) {
      panel._eocReceivingEditor?.dismiss?.(dialog);
    }
    if (!button.closest?.(".dialog-header") || !button.classList.contains("icon") || !EDITOR_IDS.includes(dialog?.id)) return;
    if (!dialogDirty(panel, dialog)) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    void confirmDialogClose(panel, dialog);
  }, true);

  root.addEventListener("cancel", (event) => {
    const dialog = event.target;
    if (!EDITOR_IDS.includes(dialog?.id)) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    void confirmDialogClose(panel, dialog);
  }, true);

  root.addEventListener("close", (event) => {
    // A queued close can belong to an earlier opening of this same dialog.
    if (event.target.open) return;
    clearDialogBaseline(panel, event.target);
    if (panel._eocDeferredEditorRender) queueMicrotask(() => panel._render());
  }, true);

}

export async function confirmStateSafeNavigation(panel, destination) {
  if (panel._eocUnsavedNavigationPending || panel._eocDialogClosePending) return false;
  panel._eocUnsavedNavigationPending = true;
  try { return await navigateWithUnsavedState(panel, destination); }
  finally { panel._eocUnsavedNavigationPending = false; }
}

async function navigateWithUnsavedState(panel, destination) {
  const scopes = pageCoordinator(panel).leaving(destination);
  if (scopes.some((scope) => scope.pending) || panel._eocAgentMutations) return false;
  const dialog = modifiedOpenDialog(panel);
  if (scopes.length || dialog) {
    const quiet = panel._viewKey?.() === "capabilities/quiet-hours";
    const discard = await panel._confirm(quiet ? "Discard Quiet Hours draft?" : "Discard unsaved changes?", "Your changes have not been saved.", "Discard changes", quiet ? null : undefined);
    if (!discard) return false;
    for (const scope of scopes) scope.discard();
  }
  // Close even clean editors before switching their owning context.
  if (destination !== panel._viewKey?.()) panel._eocBackupTransferCleanup?.();
  // This is a read-only copy of a detached editor. The retained source keeps
  // owning the edits; its modal must not follow a different route or assistant.
  for (const recovery of panel.shadowRoot?.querySelectorAll?.("dialog[data-eoc-recovered-editor]") || []) recovery.close();
  for (const id of EDITOR_IDS) {
    const editor = panel.shadowRoot?.querySelector?.(`#${id}`);
    if (editor?.open) { clearDialogBaseline(panel, editor); editor.close(); }
  }
  return true;
}

export function cleanupStateSafety(panel) {
  panel._eocBackupTransferCleanup?.();
  if (panel._eocStateBeforeUnload) {
    window.removeEventListener("beforeunload", panel._eocStateBeforeUnload);
    panel._eocStateBeforeUnload = null;
  }
  if (panel._eocStateFocus) {
    window.removeEventListener("focus", panel._eocStateFocus);
    panel._eocStateFocus = null;
  }
}
