import {characterCount, codePointLength} from "./character-count.js";
import {CONFIGURATION_CONTROLS, applyConfigurationControl, configurationControlValue, recordReasoningChoice, restoreDisabledTimeout} from "./configuration-controls.js";
import {applyTargetedConfigDirty} from "./management-state-safety.js";
import {refreshSettingEffects} from "./management-setting-metadata.js";
import {configurationGuidanceChanged} from "./management-configuration-guidance.js";
import {bindSingleRequestSave} from "./management-actions.js";
import {discardConfigurationDraft} from "./configuration-acknowledgement.js";
import {refreshConfigurationSaveBar} from "./configuration-save-dom.js";

function setDependent(root, key, enabled) {
  const container = key === "memory_retrieval_mode" ? root.querySelector("[data-memory-hybrid]") : root.querySelector(`[data-dependent="${CSS.escape(key)}"]`);
  if (!container) return;
  container.classList.toggle("is-disabled", !enabled);
  container.querySelectorAll("input:not([readonly]),select,textarea:not([readonly]),button:not(.help-button)").forEach((control) => { control.disabled = !enabled; });
  if (key === "local_intents_enabled") {
    const review = container.querySelector(".local-handling-review");
    const summary = container.querySelector(".local-handling-saved-summary");
    if (review) review.open = enabled;
    if (summary) summary.hidden = enabled;
  }
}

export function updateConfigurationControl(panel, control, eventType = "input") {
  const result = applyConfigurationControl(panel, control, eventType !== "reset");
  if (!result) return null;
  const {key, changed} = result;
  if (changed) {
    const root = panel.shadowRoot;
    if (control.dataset?.type === "boolean") setDependent(root, key, control.checked);
    if (key === "speech_processing_enabled" || key === "speech_strip_markdown") {
      const skip = root.querySelector('[data-config="speech_skip_struck"]');
      if (skip) skip.disabled = !panel._draft.speech_processing_enabled || !panel._draft.speech_strip_markdown;
    }
    if (key === "conversation_continuity") {
      const active = control.value !== "ha_default";
      setDependent(root, key, active);
      const input = root.getElementById("config-conversation_timeout_minutes");
      if (input) input.hidden = !active || root.getElementById("conversation-timeout-preset")?.value !== "custom";
    }
    if (key === "memory_retrieval_mode") setDependent(root, key, control.value === "hybrid");
    if (key === "prompt") {
      const counter = root.querySelector("#prompt-count");
      if (counter) counter.textContent = characterCount(codePointLength(control.value));
    }
    applyTargetedConfigDirty(panel, [key, restoreDisabledTimeout(panel, key)], control, false);
    refreshConfigurationSaveBar(panel);
    refreshSettingEffects(panel, control);
    configurationGuidanceChanged(panel, key);
  }
  if (key === "api_mode" && eventType === "change") configurationGuidanceChanged(panel, key, true);
  return result;
}

export function bindConfigurationInputs(panel, handlers = {}) {
  const root = panel.shadowRoot;
  if (!root) return;
  if (root.__eocConfigurationInputs) {
    Object.assign(root.__eocConfigurationInputs, handlers);
    return;
  }
  root.__eocConfigurationInputs = {...handlers};
  bindSingleRequestSave(panel);
  const handle = (event) => {
    const control = event.composedPath?.().find((node) => node?.matches?.(CONFIGURATION_CONTROLS)) || event.target;
    if (!control?.matches?.(CONFIGURATION_CONTROLS)) return;
    const result = updateConfigurationControl(panel, control, event.type);
    if (!result || event.type !== "change") return;
    if (["chat_model", "azure_model"].includes(result.key)) void root.__eocConfigurationInputs.modelChanged?.(control);
    if (result.key === "reasoning_effort") {
      recordReasoningChoice(panel);
      root.__eocConfigurationInputs.reasoningChanged?.(control);
    }
    // Recompute dependent choices on commit, including after an input event
    // already updated the draft. Numeric keystrokes must not rebuild the form.
    // A pressed Save/Discard owns the next redraw. Blur commits the input
    // normally, but must not remove that command before its click arrives.
    const command = root.querySelector("#save-config:active, #revert-config:active");
    if (["api_mode", "web_search", "max_function_calls_per_conversation", "continue_conversation"].includes(result.key)) {
      if (command) root.__eocConfigurationInputs.pendingCapabilityControl = control;
      else root.__eocConfigurationInputs.capabilityChanged?.(control);
    }
  };
  root.addEventListener("keydown", event => {
    const control = event.target;
    if (!control.matches?.('input[data-type="number"][inputmode="numeric"]') || control.disabled
        || event.isComposing || event.altKey || event.metaKey || event.ctrlKey || event.shiftKey
        || !["ArrowUp", "ArrowDown"].includes(event.key)) return;
    const value = configurationControlValue(control);
    if (!Number.isSafeInteger(value)) return;
    event.preventDefault();
    const next = value + (event.key === "ArrowUp" ? 1 : -1);
    if (!Number.isSafeInteger(next) || next < Number(control.dataset.min) || next > Number(control.dataset.max)) return;
    control.value = String(next);
    control.dispatchEvent(new Event("input", {bubbles:true}));
    control.dispatchEvent(new Event("change", {bubbles:true}));
  });
  root.addEventListener("input", handle);
  root.addEventListener("change", handle);
  root.addEventListener("click", (event) => {
    if (!event.target?.closest?.("#revert-config") || panel._configurationSaving) return;
    discardConfigurationDraft(panel);
    // Explicit discard restores every mounted control, even when the cached
    // pre-edit markup already equals the baseline being restored.
    panel._eocMainMarkup = null;
    panel._render();
  });
}
