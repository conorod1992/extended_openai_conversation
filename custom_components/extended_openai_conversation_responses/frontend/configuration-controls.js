import {same, clone} from "./unsaved-state.js";
import {voiceMappingDraftDirty} from "./voice-mapping-draft.js";
import {configurationDraftBaseline} from "./configuration-acknowledgement.js";

export const CONFIGURATION_CONTROLS = "[data-config],[data-memory-config],#voice-mappings,[data-local-intent-exclusion],.regex-pattern,.regex-replacement";
export const isOptionalSamplingKey = (key) => key === "temperature" || key === "top_p";
export const isTimeoutKey = (key) => /^(archive_session|conversation)_timeout_minutes$/.test(key);
export const validTimeout = (value) => Number.isInteger(value) && value >= 1 && value <= 1440;
export const skillNamesFromText = (value) => String(value || "").split(/\r?\n/).map((item) => item.trim()).filter(Boolean);

export function recordReasoningChoice(panel) {
  panel._eocReasoningChoiceRevision = (panel._eocReasoningChoiceRevision || 0) + 1;
}

export function configKeyForControl(control) {
  if (!control) return null;
  if (control.dataset?.config) return control.dataset.config;
  if (control.dataset?.memoryConfig) return control.dataset.memoryConfig;
  if (control.id === "voice-mappings") return "voice_device_mappings";
  if (control.matches?.("[data-local-intent-exclusion]")) return "local_intent_exclusions";
  if (control.matches?.(".regex-pattern,.regex-replacement")) {
    return "speech_regex_replacements";
  }
  if (control.id === "conversation-timeout-preset") {
    return "conversation_timeout_minutes";
  }
  return null;
}

export function configurationControlValue(control) {
  const key = control.dataset?.config || control.dataset?.memoryConfig;
  const {value} = control;
  if (key === "shortcut_creators") return JSON.parse(value || "[]");
  if (control.id === "voice-mappings") {
    try {
      const mapping = JSON.parse(value || "{}");
      return mapping && typeof mapping === "object" && !Array.isArray(mapping) ? mapping : undefined;
    } catch (_) { return undefined; }
  }
  if (control.dataset?.type === "boolean" || control.type === "checkbox") return Boolean(control.checked);
  if (control.dataset?.type === "number") {
    if (control.validity?.badInput) return value;
    if (typeof value === "string" && !value.trim()) return isOptionalSamplingKey(key) && value === "" ? null : value;
    if (value === "true" || value === "false") return value === "true";
    const number = Number(value);
    // Keep malformed recovery text for validation. JSON converts NaN and
    // Infinity to null, and empty recovery text does not specify zero.
    if (isOptionalSamplingKey(key)) return Number.isFinite(number) && String(number) === value ? number : value;
    return Number.isSafeInteger(number) && /^[+-]?\d+(?:\.0+)?$/.test(value) ? number : value;
  }
  if (key === "reasoning_effort" && value === "") return null;
  if (key === "skills") return skillNamesFromText(value);
  if (key?.startsWith("guest_readable_") || key?.startsWith("guest_controllable_")) {
    return String(value).split(",").map((item) => item.trim()).filter(Boolean);
  }
  return value;
}

// The full reader and delegated edits share both parsing and assignment rules.
// Compound controls touch only their own field/row, never the rest of the form.
export function applyConfigurationControl(panel, control, preserveText = true) {
  if (!panel._draft || !control) return null;
  const key = configKeyForControl(control);
  if (control.selectedOptions?.[0]?.hasAttribute("data-invalid-saved-value")) return {key, changed:false};
  let value = configurationControlValue(control);
  // A partial timeout edit belongs to the input, while the draft retains
  // the last valid value for saving when its parent setting is disabled.
  if (isTimeoutKey(key) && !validTimeout(value)) return {key, changed:false};
  if (key === "local_intent_exclusions") {
    const values = new Set(panel._draft[key] || []);
    if (control.checked) values.add(control.value);
    else values.delete(control.value);
    // Rechecking a baseline choice restores its original position, so an
    // off/on round trip does not leave a spurious order-only dirty change.
    const baseline = panel._configData?.config?.local_intent_exclusions || [];
    const baselineKeys = new Set(baseline);
    value = [...baseline.filter((item) => values.has(item)), ...[...values].filter((item) => !baselineKeys.has(item))];
  }
  if (key === "speech_regex_replacements") {
    const index = Number(control.closest?.(".rule-row")?.dataset?.regexIndex);
    const rule = panel._draft[key]?.[index];
    if (!Number.isInteger(index) || index < 0 || !rule) return null;
    const field = control.classList.contains("regex-pattern") ? "pattern" : "replacement";
    // Native textareas normalize CR/CRLF to LF. An untouched control must not
    // rewrite an imported regex (or replacement) just because its row moves.
    if (value === String(rule[field] ?? "").replace(/\r\n?/g, "\n")) return {key, changed:false};
    const changed = rule[field] !== value;
    if (changed) rule[field] = value;
    return {key, changed};
  }
  if (!key) return null;
  if (key === "voice_device_mappings" && value === undefined) return {key, changed:voiceMappingDraftDirty(panel)};
  const target = key === "__title" ? panel : panel._draft;
  const property = key === "__title" ? "_draftTitle" : key;
  // Untouched normalization is not authoring; explicit resets use exact values.
  if (preserveText && ["prompt", "current_datetime_template", "exposed_entities_template"].includes(key)
      && value === String(target[property] ?? "").replace(/\r\n?/g, "\n")) return {key, changed:false};
  const changed = !same(target[property], value);
  if (changed) target[property] = value;
  // Correcting an invalid row can restore the baseline without changing the
  // canonical map. Revisit its previous dirty key so that edit becomes clean.
  return {key, changed:changed || (key === "voice_device_mappings"
    && (voiceMappingDraftDirty(panel) || Boolean(panel._eocDirtyConfigKeys?.has(key))))};
}

// A noncommitting read is a preview snapshot, preserving draft/model ownership.
export function readConfigurationDraft(panel, commit = true) {
  const root = panel.shadowRoot;
  const baseline = configurationDraftBaseline(panel) || panel._result;
  const state = {_draft:clone(panel._draft || panel._result?.config || {}), _draftTitle:panel._draftTitle, _configData:panel._configData};
  if (root.querySelector("#local-intent-list")) state._draft.local_intent_exclusions = [];
  if (root.querySelector("#regex-rules")) {
    state._draft.speech_regex_replacements = [...root.querySelectorAll(".rule-row")].map((_, index) =>
      clone(state._draft.speech_regex_replacements?.[index] || {pattern:"", replacement:""}));
  }
  root.querySelectorAll(CONFIGURATION_CONTROLS).forEach((control) => {
    const key = configKeyForControl(control);
    // Repair controls can display a placeholder or an unchecked switch for a
    // damaged value. Only a targeted edit may replace the saved projection.
    if (baseline?.configuration_repair?.[key] && same(state._draft[key], baseline.config?.[key])) return;
    applyConfigurationControl(state, control);
  });
  if (commit) {
    panel._eocPendingModelPreparation?.rebindDraft?.(panel._draft, state._draft);
    panel._draft = state._draft;
    panel._draftTitle = state._draftTitle;
  }
  return state._draft;
}

export function readConfigurationPreview(panel) {
  const draft = readConfigurationDraft(panel, false);
  const baseline = configurationDraftBaseline(panel)?.config || {};
  return Object.fromEntries(Object.entries(draft).filter(([key, value]) => !same(value, baseline[key])));
}
