import {same, clone, saveBarMarkup} from "./unsaved-state.js";
import {reconcileSavedConfiguration, refreshConfigurationSaveBar} from "./configuration-save-dom.js";
import {isConfigurationSnapshot, isConfigurationRevisionConflict} from "./configuration-response.js";
import {requireMutationAcknowledgement, captureConfigurationDraftOwner, captureConfigurationOwner, captureConfigurationSubmission, configurationSubmissionIsCurrent, completeConfigurationAcknowledgement, reconcileConfigurationAcknowledgement, discardConfigurationDraft, recoverCommittedRetention, USAGE_RETENTION_FIELDS, markConfigurationSaveRecovery, uncertainConfigurationSave} from "./configuration-acknowledgement.js";
import {permissionChangeText, sharesConnection} from "./shortcut-settings.js";
import {CONFIG_OWNER_BY_KEY} from "./management-config-owners.js";
import {SETTING_LOOKUP} from "./management-setting-lookup.js";
import {focusManagementSetting} from "./frontend-navigation.js";
import {captureVoiceMappingDraft, knownVoiceMappingDeviceKey, voiceMappingDraftDirty, voiceMappingDraftError} from "./voice-mapping-draft.js";
import {broadensPersonalVoiceAccess, unavailableVoiceUser} from "./voice-identity-policy.js";
import {configKeyForControl, configurationControlValue, isTimeoutKey, numericError} from "./configuration-controls.js";
import {pendingRetentionFields} from "./management-state-safety.js";
import {resumeSecondaryReads} from "./management-secondary-reads.js";
import {updateAgentPicker} from "./management-renderer.js";
import {destinationHeading} from "./management-focus.js";
import {assistantScopeLabel, restoreConfirmationFocus} from "./management-confirmation-scope.js";
import {reconcileOverviewAssistant, resumeOverviewDetails} from "./overview-page.js";
import {acknowledgeGuestConfigurationRevision} from "./management-page-drafts.js";

import {modelFieldPresentation} from "./agent-config-model-presentation.js";

function draftNumberError(panel, key) {
  const value = panel._draft?.[key];
  return numericError(key, value, key === "max_tokens" ? modelFieldPresentation(panel, key, value) : {});
}

const savedReceipt = "Changes saved";

function fieldErrorKey(key) {
  return key === "title" ? "__title" : key;
}

const baseErrorKey = key => fieldErrorKey(key.split(/\[|\./)[0]);

function syncConfigurationAccess(panel, selected, owner, recovery) {
  const unknown = recovery?.fields?.includes("read_only");
  const notice = panel.shadowRoot.querySelector("[data-read-only]");
  if (notice) notice.hidden = Boolean(unknown || !selected?.read_only);
  const access = panel.shadowRoot.getElementById("read-only-status");
  if (!access || !owner) return;
  const saved = panel._configData?.config?.read_only;
  const text = unknown ? "Saved access is unconfirmed. Select Refresh settings before relying on this switch."
    : panel._eocConfigurationSubmission?.fields?.includes("read_only") ? "Save pending…"
    : saved === panel._draft.read_only ? ""
    : saved ? "Last confirmed on. Save to turn it off." : "Last confirmed off. Save to turn it on.";
  if (access.textContent !== text) access.textContent = text;
}

function syncRecoveryControls(panel, save, refreshing, recovery) {
  const check = Boolean(refreshing || recovery);
  const label = refreshing ? "Refreshing…" : check ? "Refresh settings" : save.dataset.label;
  if (save.textContent !== label) save.textContent = label;
  save.toggleAttribute("data-refresh", check);
  if (refreshing) save.disabled = true;
  const discard = panel.shadowRoot.getElementById("revert-config");
  if (discard) {
    discard.hidden = check && !panel._configDirty;
    discard.disabled = Boolean(refreshing || panel._busy);
  }
  const bar = save.closest(".save-bar");
  const heading = bar?.querySelector("#dirty-state");
  if (heading) {
    const title = check ? "Check saved settings" : "Unsaved changes";
    if (heading.textContent !== title) heading.textContent = title;
  }
  const help = bar?.querySelector("small.help");
  if (help && check) {
    help.dataset.original ??= help.textContent;
    const text = (recovery?.fields?.includes("read_only") ? "Saved access is unconfirmed. " : "")
      + "Refresh checks saved settings without resending changes."
      + (panel._configDirty ? " Discard only clears the draft." : "");
    if (help.textContent !== text) help.textContent = text;
  } else if (help?.dataset.original) {
    help.textContent = help.dataset.original;
    delete help.dataset.original;
  }
}

function syncReviewControls(panel) {
  // The dirty event can precede insertion or removal of the local save bar.
  if (panel._eocReviewQueued) return;
  panel._eocReviewQueued = true;
  queueMicrotask(() => {
    panel._eocReviewQueued = false;
    const root = panel.shadowRoot;
    const config = root?.getElementById?.("pending-config");
    if (!config) return;
    const active = panel._data?.is_admin && !panel._eocPresentationBlocked && !panel._eocRemovedAssistant
      && panel._canAccessView?.(panel._page, panel._subsection) !== false;
    const scope = panel._unsavedState?.scopes.get(panel._viewKey());
    const page = active && root.getElementById("save-page") && scope?.isCurrent();
    const selected = panel._selectedAgent();
    const owner = active && panel._draft && panel._draftAgentId === panel._agentId && selected;
    const recovery = selected && uncertainConfigurationSave(panel);
    const refreshing = owner && panel._eocRecoveryRead && configurationSubmissionIsCurrent(panel, panel._eocRecoveryRead);
    const check = refreshing || recovery;
    // A reversion can remove the inline footer while saving. Its recovery
    // obligation survives even when the new draft matches the old baseline.
    // Conversely, a fresh read can settle the last edit without changing the
    // route markup. Update just the controls so focus stays in the form.
    if (owner && !panel._busy && !panel._configurationSaving
        && root.querySelector("main #save-bar-anchor,main #memory-settings-save-anchor")) {
      refreshConfigurationSaveBar(panel, check);
    }
    const save = root.getElementById("save-config");
    const agent = save && owner;
    syncConfigurationAccess(panel, selected, owner, recovery);
    if (agent && !panel._configurationSaving) {
      syncRecoveryControls(panel, save, refreshing, recovery);
    }
    const update = (node, text, label) => {
      const button = node.nextElementSibling;
      if (node.textContent !== text) node.textContent = text;
      if (button.hidden !== !text) button.hidden = !text;
      if (button.textContent !== label) button.textContent = label;
    };
    const count = panel._eocDirtyConfigKeys?.size;
    const changes = count ? count + " unsaved setting" + (count === 1 ? "" : "s") : "Unsaved changes";
    const status = panel._configurationSaving ? "Saving…" : refreshing ? "Refreshing…" : check ? "Check saved settings" : changes;
    update(config, agent ? status + " · " + agent.title : "",
      page ? "Review assistant" : "Review changes");
    const title = page && (root.querySelector("main h1")?.textContent || "Page settings");
    update(root.getElementById("pending-page"), page ? (scope.pending ? "Saving…" : "Unsaved changes") + " · " + title : "",
      page && agent ? "Review " + title : "Review changes");
  });
}

export function syncSharedConfigurationBar(panel) {
  const root = panel.shadowRoot;
  const host = root?.querySelector?.("#eoc-shared-configuration-bar");
  if (!host) return;
  syncReviewControls(panel);
  const main = root.querySelector("main");
  const recovery = panel._draft && uncertainConfigurationSave(panel);
  const visible = Boolean((panel._configDirty || panel._configurationSaving || recovery)
    && panel._data?.is_admin && panel._draftAgentId === panel._agentId
    && panel._canAccessView?.(panel._page, panel._subsection) !== false
    && panel._draft && panel._configData?.config && panel._selectedAgent()
    && !panel._eocPresentationBlocked && !panel._eocRemovedAssistant && !main?.querySelector("#save-config,#save-bar-anchor,#memory-settings-save-anchor"));
  host.hidden = !visible;
  if (!visible) {
    if (host.firstChild) host.replaceChildren();
    return;
  }
  if (!host.querySelector("#save-config")) {
    host.insertAdjacentHTML("beforeend", saveBarMarkup({configuration:true, shared:true}));
  }
  const pending = Boolean(panel._configurationSaving);
  const save = host.querySelector("#save-config");
  save.disabled = pending || panel._busy;
  const title = host.querySelector("#assistant-dirty-state");
  const description = recovery ? "Check saved settings" : "Unsaved assistant settings";
  const heading = `${description} · ${assistantScopeLabel(panel._selectedAgent())}`;
  if (title.textContent !== heading) title.textContent = heading;
  const label = pending ? "Saving…" : save.dataset.label;
  if (save.textContent !== label) save.textContent = label;
  host.querySelector("#revert-config").disabled = pending || panel._busy;
}

function showErrors(panel, errors = {}, submission = null) {
  panel._eocConfigurationErrors = {owner:captureConfigurationDraftOwner(panel), draft:clone(submission?.draft || panel._draft || {}), title:submission ? submission.title : panel._draftTitle, errors:{...errors}};
  refreshConfigurationErrors(panel);
}

export function refreshConfigurationErrors(panel) {
  const root = panel.shadowRoot;
  if (!root?.querySelectorAll) return;
  const state = panel._eocConfigurationErrors;
  const errors = state && panel._data?.is_admin !== false && configurationSubmissionIsCurrent(panel, state.owner) ? state.errors : {};
  for (const key of Object.keys(errors)) {
    const base = baseErrorKey(key);
    if (!same(base === "__title" ? panel._draftTitle : panel._draft?.[base], base === "__title" ? state.title : state.draft[base])) delete errors[key];
  }
  root.querySelectorAll("[data-eoc-server-error]").forEach(control => { control.removeAttribute("aria-invalid"); delete control.dataset.eocServerError; });
  root.querySelectorAll("[data-eoc-configuration-error]").forEach(item => { item.textContent = ""; delete item.dataset.eocConfigurationError; });
  Object.entries(errors).forEach(([key, message]) => {
    const target = root.querySelector(`[data-error="${CSS.escape(fieldErrorKey(key))}"]`) || root.querySelector(`[data-error="${CSS.escape(baseErrorKey(key))}"]`);
    if (target) { target.textContent = String(message); target.dataset.eocConfigurationError = ""; }
  });
  // Reuse existing field markup; connect both normal help and server errors to
  // the control even after route replacement. Do not erase native validity.
  root.querySelectorAll("[data-setting][data-field]").forEach(setting => {
    const key = setting.dataset.field;
    const control = root.getElementById?.(`config-${key}`);
    if (!control) return;
    const descriptions = new Set((control.getAttribute("aria-describedby") || "").split(/\s+/).filter(Boolean));
    setting.querySelectorAll("small,.field-error").forEach((node, index) => {
      node.id ||= `config-${key}-description-${index}`;
      descriptions.add(node.id);
      if (node.matches(".field-error") && node.textContent) {
        if (control.dataset.type === "number" && !node.hasAttribute("data-eoc-configuration-error")
            && !draftNumberError(panel, key)) {
          node.textContent = "";
          return;
        }
        control.setAttribute("aria-invalid", "true");
        control.dataset.eocServerError = "";
      }
    });
    if (descriptions.size) control.setAttribute("aria-describedby", [...descriptions].join(" "));
  });
  let summary = root.querySelector("#configuration-errors");
  if (!Object.keys(errors).length) { summary?.remove(); return; }
  const markup = `<strong>Some settings could not be saved</strong><ul>${Object.entries(errors).map(([key, message]) => {
    const label = SETTING_LOOKUP[baseErrorKey(key)]?.label || key;
    const text = `${label}: ${String(message)}`;
    return `<li>${CONFIG_OWNER_BY_KEY[baseErrorKey(key)] ? `<button type="button" class="secondary" data-config-error="${panel._e(key)}">${panel._e(text)}</button>` : panel._e(text)}</li>`;
  }).join("")}</ul>`;
  const host = root.querySelector("#save-config")?.closest(".save-bar") || root.querySelector("main");
  if (!host) return;
  if (!summary) {
    summary = document.createElement("div");
    summary.id = "configuration-errors";
    summary.className = "notice error";
    summary.tabIndex = -1;
    summary.setAttribute("role", "region");
    summary.setAttribute("aria-label", "Configuration errors");
  }
  if (summary.nextElementSibling !== host) host.before(summary);
  if (summary.innerHTML !== markup) summary.innerHTML = markup;
}

function normalizeGuestModeTimestamp(value) {
  if (typeof value !== "string" || !value) return value;
  if (/(?:z|[+-]\d{2}:\d{2})$/i.test(value)) return value;
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? value : parsed.toISOString();
}

function validatedImportMatches(validatedDocument, currentDocument) {
  return typeof validatedDocument === "string" && validatedDocument === currentDocument;
}

function setControlPending(panel, control, pending) {
  if (!control) return;
  if (control.tagName === "BUTTON" && typeof panel._setSaving === "function") {
    panel._setSaving(control, pending);
    return;
  }
  control.disabled = pending;
}

async function runFrontendMutation(panel, control, label, operation) {
  if (!control || control.dataset?.eocMutationPending === "true") return false;
  control.dataset.eocMutationPending = "true";
  setControlPending(panel, control, true);
  try {
    await operation();
    return true;
  } catch (err) {
    panel._toast(`Unable to ${label}: ${err.message || String(err)}`, true);
    return false;
  } finally {
    delete control.dataset.eocMutationPending;
    setControlPending(panel, control, false);
  }
}

function focusConfiguration(panel, action, fields) {
  const root = panel.shadowRoot;
  if (root.activeElement || !panel.ownerDocument?.hasFocus()) return;
  const button = root.querySelector(action);
  const control = [...root.querySelectorAll("main [data-config]")].find(node =>
    fields.has(node.dataset.config) && !node.disabled && node.getClientRects().length);
  const target = button && !button.disabled && button.getClientRects().length ? button : control || destinationHeading(root);
  target?.focus({preventScroll:true});
}

async function saveConfiguration(panel, button) {
  if (!panel._draft || !panel._selectedAgent?.() || panel._configurationSaving || panel._data?.is_admin === false) return;
  if (panel._eocRecoveryRead && configurationSubmissionIsCurrent(panel, panel._eocRecoveryRead)) return;
  // Another panel may already have satisfied the read. A button presented as
  // Refresh must still only read, even when that shared obligation disappears.
  if (uncertainConfigurationSave(panel) || button?.hasAttribute?.("data-refresh")) {
    const owner = captureConfigurationOwner(panel);
    panel._eocRecoveryRead = owner;
    syncReviewControls(panel);
    try {
      await panel._loadConfigDraft({preserveResult:true, full:true});
      if (configurationSubmissionIsCurrent(panel, owner) && !uncertainConfigurationSave(panel)) {
        panel._render();
        panel._toast("Configuration refreshed. Review your changes before saving.");
      }
    } catch (error) {
      if (configurationSubmissionIsCurrent(panel, owner)) panel._toast(`Refresh configuration before saving again: ${error.message || String(error)}`, true);
    } finally {
      if (panel._eocRecoveryRead === owner) {
        panel._eocRecoveryRead = null;
        if (configurationSubmissionIsCurrent(panel, owner)) {
          const current = panel.shadowRoot.querySelector("#save-config");
          if (current) current.disabled = Boolean(panel._busy);
          syncSharedConfigurationBar(panel);
        }
      }
    }
    return;
  }
  const shared = Boolean(button?.closest?.("#eoc-shared-configuration-bar"));
  // Check edited values even after leaving their route. Untouched legacy
  // values stay in the server's repair path until the user edits them.
  const invalid = {};
  const edited = new Set(panel._eocDirtyConfigKeys || []);
  if (["api_mode", "chat_model", "azure_model", "web_search", "reasoning_effort",
    "max_function_calls_per_conversation", "continue_conversation"].some(key => edited.has(key))
    && panel._draft.max_tokens != null) edited.add("max_tokens");
  for (const key of edited) {
    const message = draftNumberError(panel, key);
    if (message) invalid[key] = message;
  }
  for (const control of panel.shadowRoot?.querySelectorAll?.('input[data-type=number]') || []) {
    if (control.disabled) continue;
    if (control.validity?.badInput) {
      control.reportValidity();
      return;
    }
    const key = configKeyForControl(control);
    if (isTimeoutKey(key) && (control.value || panel._draft[key] != null)) {
      const message = numericError(key, configurationControlValue(control));
      if (message) invalid[key] = message;
    }
  }
  const fields = Object.keys(invalid);
  if (fields.length) {
    showErrors(panel, invalid);
    const target = panel.shadowRoot.getElementById("config-" + fields[0]);
    if (fields.length === 1 && target && !target.disabled && !target.hidden) focusManagementSetting(target);
    else panel.shadowRoot.querySelector("#configuration-errors")?.focus();
    return;
  }
  const mappingError = voiceMappingDraftError(panel);
  if (mappingError && panel._draft.voice_scope_policy === "device_mapping"
      && (voiceMappingDraftDirty(panel) || panel._eocDirtyConfigKeys?.has("voice_scope_policy"))) {
    showErrors(panel, {voice_device_mappings:mappingError});
    panel._toast?.(mappingError, true);
    return;
  }
  if (pendingRetentionFields(panel).length && panel._configDataStale) {
    const owner = captureConfigurationOwner(panel);
    try { await panel._loadConfigDraft({preserveResult:true}); }
    catch (error) {
      if (configurationSubmissionIsCurrent(panel, owner)) panel._toast(`Refresh configuration before retrying retention: ${error.message || String(error)}`, true);
      return;
    }
    if (!configurationSubmissionIsCurrent(panel, owner) || panel._configDataStale) return;
  }
  if ((panel._eocAcknowledgedConfiguration || panel._eocRestoredConfiguration) && panel._configDataStale) {
    const owner = captureConfigurationOwner(panel), visit = panel._loadToken;
    try { await panel._loadConfigDraft({preserveResult:true}); }
    catch (error) {
      if (configurationSubmissionIsCurrent(panel, owner) && panel._loadToken === visit) panel._toast(`Changes already saved; refresh configuration before saving again: ${error.message || String(error)}`, true);
      return;
    }
    if (configurationSubmissionIsCurrent(panel, owner) && panel._loadToken === visit && !panel._configDataStale) {
      panel._render();
      panel._toast("Configuration refreshed. Review your changes before saving.");
    }
    return;
  }
  const submission = captureConfigurationSubmission(panel);
  const submitted = submission.draft, submittedTitle = submission.title;
  const owner = {...submission,
    view:panel._viewKey?.(), main:panel.shadowRoot.querySelector("main"),
    route:panel._eocRenderedRoute, markup:panel._eocMainMarkup, model:submitted.chat_model,
    voiceMappings:clone(submitted.voice_device_mappings || {}), voicePolicy:submitted.voice_scope_policy,
    voiceDefaultActive:submitted.voice_scope_policy === "default_user" || (submitted.voice_scope_policy === "device_mapping" && submitted.voice_unmapped_policy === "default_user")};
  panel._syncConfigDirty?.();
  const dirty = panel._eocDirtyConfigKeys || new Set();
  // Invalid assignment rows remain an editor draft while another policy is
  // active. Do not persist the last valid intermediate mapping in their place.
  const changed = Object.fromEntries([...dirty].filter(key => key !== "__title"
    && !(mappingError && key === "voice_device_mappings") && Object.hasOwn(submitted, key)).map(key => [key, submitted[key]]));
  submission.fields = Object.keys(changed);
  submission.writesTitle = dirty.has("__title");
  if (mappingError && !submission.fields.length && !submission.writesTitle) {
    panel._toast?.("Choose Use a device assignment to finish or remove the unfinished assignment.", true);
    return;
  }
  const assistant = panel._selectedAgent?.();
  let cancelled = false;
  // Validate in the dispatching continuation, without another promise hop.
  const confirmed = accepted => {
    if (!accepted) {
      cancelled = true;
      return false;
    }
    if (!configurationSubmissionIsCurrent(panel, submission)) return false;
    if (panel._configData?.revision !== submission.revision
        || !same(panel._draft, submitted) || panel._draftTitle !== submittedTitle
        || !same(captureVoiceMappingDraft(panel), submission.voiceMappingRows)) {
      panel._toast("Settings changed while confirmation was open. Review your changes and save again.");
      return false;
    }
    return true;
  };
  panel._eocConfigurationSubmission = submission;
  panel._configurationSaving = true;
  // Disabling Save can blur it before a network response arrives. Retain that
  // focus intent only until the next user interaction, including outside EOAI.
  const hadFocus = panel.shadowRoot.activeElement === button;
  const focusFields = new Set(dirty);
  let restoreErrorFocus = hadFocus;
  const focusDocument = panel.ownerDocument;
  const relinquishErrorFocus = () => { restoreErrorFocus = false; };
  const focusEvents = restoreErrorFocus ? ["focusin", "pointerdown", "keydown"] : [];
  for (const type of focusEvents) focusDocument?.addEventListener(type, relinquishErrorFocus, true);
  panel._setSaving(button, true);
  syncSharedConfigurationBar(panel);
  try {
    const destructive = [["usage_request_retention_days", "request details"], ["usage_run_retention_days", "run details"]]
      .flatMap(([key, label]) => {
        if (!Object.hasOwn(changed, key)) return [];
        const days = changed[key], saved = submission.baseline[key];
        const choices = panel._configData?.options?.[key];
        const suspended = Object.hasOwn(submission.baseline, key) && (Array.isArray(choices)
          ? !choices.some(option => (option?.value ?? option) === saved)
          : !Number.isSafeInteger(saved) || saved < 0);
        if (!Number.isSafeInteger(days) || days < 0 || !suspended && !(days === 0 && Number.isSafeInteger(saved) && saved > 0)) return [];
        return [days === 0 ? `all ${label}` : `${label} older than ${days} days`];
      });
    const conflicts = (panel._eocConfigurationConflictFields || []).filter(key => dirty.has(key)
      || key === "model_settings" && ["chat_model", "azure_model", "reasoning_effort"].some(field => dirty.has(field)));
    if (conflicts.length && !confirmed(await panel._confirm("Save over newer settings?", `The saved values changed for ${conflicts.join(", ")}. Choose Save my changes to use the values in your draft.`, "Save my changes", assistant))) return;
    if (destructive.length && !confirmed(await panel._confirm("Delete stored usage details?", `Saving these retention choices deletes ${destructive.join(" and ")} for this assistant. Overall usage totals are kept.`, "Save and delete details", assistant))) return;
    if (submission.fields.some(key => key.startsWith("voice_")) &&
        broadensPersonalVoiceAccess(
          submission.baseline, {...submission.baseline, ...changed},
          source => knownVoiceMappingDeviceKey(panel, source),
          user => unavailableVoiceUser(panel, user),
        )) {
      if (!confirmed(await panel._confirm(
        "Allow voice requests to use personal retained data?",
        "These changes allow affected voice requests to use a Home Assistant user's saved memories and conversation history. A device assignment applies to anyone speaking through that device.",
        "Save Voice Identity changes", assistant,
      ))) return;
    }
    const sharedConnection = changed.read_only === true && sharesConnection(panel, assistant);
    const proposed = {...submission.baseline, ...changed};
    const permissions = permissionChangeText(submission.baseline, proposed, sharedConnection);
    if (permissions) {
      const readOnly = changed.read_only;
      const title = readOnly === true ? "Turn on read-only?" : readOnly === false ? "Turn off read-only?"
        : submission.baseline.read_only ? "Save permissions for later?" : "Expand assistant access?";
      const action = readOnly === true ? "Save and turn on read-only" : readOnly === false ? "Save and turn off read-only" : "Save permissions";
      if (!confirmed(await panel._confirm(title, permissions, action, assistant, {danger:!proposed.read_only}))) return;
    }
    const result = await panel._call("configuration", "save", {
      config: changed,
      ...(dirty.has("__title") ? {title: submittedTitle} : {}),
      revision: submission.revision,
    });
    if (!configurationSubmissionIsCurrent(panel, submission)) return;
    if (result?.valid === false) {
      showErrors(panel, result?.errors || {}, submission);
      const active = panel.shadowRoot.activeElement;
      if (panel._viewKey?.() === submission.view && (active?.id === "save-config"
          || restoreErrorFocus && !active && focusDocument?.hasFocus())) panel.shadowRoot.querySelector("#configuration-errors")?.focus();
      panel._toast("Some settings could not be saved. Review the configuration errors.", true);
      return;
    }

    requireMutationAcknowledgement(result?.valid === true
      && (!Object.hasOwn(changed, "read_only") || result.config?.read_only === changed.read_only)
      && isConfigurationSnapshot(result, "full", {
      baseline: submission.baseline, submitted: submission.fields, recovery: true,
    }), "saving configuration");
    panel._eocConfigurationConflictFields = null;
    panel._eocPendingRetention = null;
    await completeConfigurationAcknowledgement(panel, result, submission, {
      message:mappingError ? "Changes saved. The unfinished Voice assignment remains a draft." : savedReceipt,
      refresh:() => {
        acknowledgeGuestConfigurationRevision(panel, submission, result.revision);
        showErrors(panel, result.errors || {});
        if (!shared) {
          if (panel._viewKey?.() === submission.view && panel._eocRenderedRoute === owner.route) panel._result = panel._configData;
          reconcileSavedConfiguration(panel, owner);
          panel._render();
        } else {
          updateAgentPicker(panel);
          if (panel.shadowRoot.querySelector("main #save-config")) panel._render();
          else reconcileOverviewAssistant(panel, submission);
        }
        if (panel._viewKey?.() === "usage-maintenance/usage" && submission.fields.some(key => USAGE_RETENTION_FIELDS.includes(key))) {
          panel.shadowRoot.querySelector("#usage-request-dialog")?.close();
          void panel._loadSectionData(true);
        }
      },
    });
  } catch (err) {
    if (isConfigurationRevisionConflict(err)) {
      markConfigurationSaveRecovery(panel, submission, false, {config: submission.baseline, title: submission.baselineTitle});
      if (configurationSubmissionIsCurrent(panel, submission)) panel._toast("The saved configuration changed. Select Refresh settings to review the latest values.", true);
      return;
    }
    const retention = submission.fields.filter(key => USAGE_RETENTION_FIELDS.includes(key));
    const committed = err.mutationOutcome === "committed" || err.code === "eoai_mutation_committed";
    if (committed || err.mutationOutcome === "uncertain") markConfigurationSaveRecovery(panel, submission, committed);
    if (configurationSubmissionIsCurrent(panel, submission) && retention.length && committed) {
      await recoverCommittedRetention(panel, submission, retention);
    }
    if (configurationSubmissionIsCurrent(panel, submission)) {
      const accessUnknown = !committed && err.mutationOutcome === "uncertain"
        && submission.fields.some(key => key === "read_only" || key === "camera_inspection" || key.startsWith("shortcut_"));
      panel._toast(accessUnknown
        ? `Save unconfirmed for ${assistantScopeLabel(assistant)}. Select Refresh settings to check current access without resending. Recheck access after Home Assistant restarts.`
        : committed ? err.message : `Unable to save configuration: ${err.message || String(err)}`, true);
    }
  } finally {
    for (const type of focusEvents) focusDocument?.removeEventListener(type, relinquishErrorFocus, true);
    if (panel._eocConfigurationSubmission === submission) panel._eocConfigurationSubmission = null;
    if (panel.isConnected !== false && !panel._configDataStale) panel._eocAcknowledgedConfiguration = null;
    panel._configurationSaving = false;
    panel._setSaving(panel.shadowRoot.querySelector("#save-config") || button, false);
    syncSharedConfigurationBar(panel);
    if (configurationSubmissionIsCurrent(panel, submission)) {
      if (cancelled && hadFocus && panel._viewKey?.() === submission.view) restoreConfirmationFocus(panel, button);
      resumeSecondaryReads(panel);
      resumeOverviewDetails(panel);
    }
    if (shared) panel.shadowRoot.dispatchEvent(new Event("eoc-config-dirty-changed"));
    const discard = panel.shadowRoot.querySelector("#revert-config");
    if (discard) discard.disabled = false;
    if (restoreErrorFocus && panel._viewKey?.() === submission.view && configurationSubmissionIsCurrent(panel, submission)) {
      focusConfiguration(panel, "#save-config", focusFields);
    }
  }
}

export function bindSingleRequestSave(panel) {
  const root = panel.shadowRoot;
  if (root.__eocSingleRequestSaveBound) return;
  root.__eocSingleRequestSaveBound = true;
  // A receipt for the previous submission can otherwise obscure the next
  // Save button or look like confirmation of a new edit. Keep errors visible.
  root.addEventListener("input", () => {
    const receipt = root.getElementById?.("toast");
    if (receipt?.textContent === savedReceipt && !receipt.classList.contains("toast-error")) {
      receipt.className = "toast";
      receipt.textContent = "";
    }
  });
  root.addEventListener("eoc-config-dirty-changed", () => {
    syncSharedConfigurationBar(panel);
    refreshConfigurationErrors(panel);
  });
  root.addEventListener("click", async event => {
    const button = event.target?.closest?.("[data-config-error]");
    if (!button) return;
    const key = baseErrorKey(button.dataset.configError);
    const route = CONFIG_OWNER_BY_KEY[key];
    if (!route) return;
    const [page, section] = route.split("/");
    await panel._navigate(page, section, {focus:`config-${key}`});
  });
  root.addEventListener("click", (event) => {
    if (event.target?.closest?.("#revert-config")) {
      event.preventDefault();
      event.stopImmediatePropagation();
      const discard = event.target.closest("#revert-config");
      if (discard.disabled || panel._configurationSaving || !panel._configData?.config) return;
      const focused = root.activeElement === discard;
      const fields = new Set(panel._eocDirtyConfigKeys);
      const shared = Boolean(discard.closest("#eoc-shared-configuration-bar"));
      if (root.__eocConfigurationInputs) root.__eocConfigurationInputs.pendingCapabilityControl = null;
      discardConfigurationDraft(panel);
      if (shared) {
        syncSharedConfigurationBar(panel);
        root.dispatchEvent(new Event("eoc-config-dirty-changed"));
      } else {
        panel._eocMainMarkup = null;
        panel._render();
      }
      if (focused) focusConfiguration(panel, "#revert-config", fields);
      return;
    }
    let button = event.target?.closest?.("#save-config");
    if (!button) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    if (button.disabled || panel._configurationSaving) return;
    const refresh = button.hasAttribute?.("data-refresh");
    const inputs = root.__eocConfigurationInputs;
    const control = inputs?.pendingCapabilityControl;
    if (inputs) inputs.pendingCapabilityControl = null;
    // The click is admitted now. Refresh deferred capability presentation before
    // saving, including when validation later rejects the submitted draft.
    if (control?.isConnected && root.contains(control)) {
      inputs.capabilityChanged?.(control);
      button = root.querySelector("#save-config") || button;
      if (refresh) button.setAttribute("data-refresh", "");
    }
    const scope = panel._unsavedState?.scopes.get("configuration");
    void (scope ? scope.save() : saveConfiguration(panel, button));
  }, true);
}

export function bindFrontendCorrectness(panel) {
  const root = panel.shadowRoot;
  if (root.__eocFrontendCorrectnessBound) return;
  root.__eocFrontendCorrectnessBound = true;

  root.addEventListener("input", (event) => {
    const input = event.target;
    if (input?.id !== "import-document") return;
    const hadPreview = typeof panel._importDocument === "string";
    panel._importDocument = null;
    const apply = root.querySelector("#import-apply");
    if (apply) apply.disabled = true;
    if (hadPreview) {
      const summary = root.querySelector("#import-summary");
      if (summary) summary.textContent = "Document changed. Validate & preview again before importing.";
    }
  }, true);

  root.addEventListener("click", (event) => {
    const button = event.target?.closest?.("button");
    if (!button) return;

    if (button.id === "import-preview") {
      panel._importDocument = null;
      const apply = root.querySelector("#import-apply");
      if (apply) apply.disabled = true;
      return;
    }

    if (button.id === "import-apply") {
      const current = root.querySelector("#import-document")?.value ?? "";
      if (validatedImportMatches(panel._importDocument, current)) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      button.disabled = true;
      panel._toast("Validate & preview the current import document before importing it", true);
      return;
    }




  }, true);



}


export {fieldErrorKey, normalizeGuestModeTimestamp, runFrontendMutation, validatedImportMatches, setControlPending, saveConfiguration};


export {isAgentMutation} from "./management-mutation-effects.js";

export function syncAgentPicker(panel) {
  for (const id of ["guest-now", "guest-update", "guest-disable"]) {
    const button = panel.shadowRoot?.querySelector?.(`#${id}`);
    if (button) button.disabled = Boolean(panel._guestOperation);
  }
  const picker = panel.shadowRoot?.querySelector?.("#agent");
  if (!picker) return;
  const pending = Number(panel._eocAgentMutations || 0);
  const mobileChoices = panel.shadowRoot.querySelectorAll("[data-mobile-assistant]");
  for (const choice of mobileChoices) choice.disabled = pending > 0;
  const mobileStatus = panel.shadowRoot.querySelector("[data-assistant-switch-pending]");
  if (mobileStatus) mobileStatus.hidden = pending === 0;
  picker.disabled = pending > 0;
  if (pending > 0) picker.setAttribute("aria-busy", "true");
  else picker.removeAttribute("aria-busy");
}

// Independently saved fields must advance the shared baseline without adopting
// unrelated persisted values over the assistant's pending settings or title.
export function synchronizePersistedConfigurationFields(panel, saved, fields, submission = captureConfigurationSubmission(panel)) {
  return reconcileConfigurationAcknowledgement(panel, saved, submission, {fields});
}
