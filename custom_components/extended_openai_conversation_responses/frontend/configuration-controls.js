import {same, clone} from "./unsaved-state.js";
import {voiceMappingDraftDirty} from "./voice-mapping-draft.js";
import {configurationDraftBaseline} from "./configuration-acknowledgement.js";

export const CONFIGURATION_CONTROLS = "[data-config],[data-memory-config],#voice-mappings,[data-local-intent-exclusion],.regex-pattern,.regex-replacement";
export const isOptionalSamplingKey = (key) => key === "temperature" || key === "top_p";
export const isTimeoutKey = (key) => /^(archive_session|conversation)_timeout_minutes$/.test(key);
export const validTimeout = (value) => Number.isInteger(value) && value >= 1 && value <= 1440;
const lastTimeouts = new WeakMap();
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

// A native number input can discard a comma *before* input fires. Keep the
// complete text and ask mobile keyboards for the right set of characters.
function integerBounds(key, {min, max} = {}) {
  if (isTimeoutKey(key)) return [1, 1440];
  if (key === "provider_timeout" || key === "satellite_provider_timeout") return [5, 3600];
  if (key === "max_tokens") return [min ?? 1, max];
  if (key === "memory_auto_retrieve_limit") return [0, 10];
  return [key === "context_threshold" ? 1 : 0, max];
}

export function numericInput(key, max, min) {
  if (isOptionalSamplingKey(key)) return 'inputmode="decimal" dir="ltr"';
  const [minimum, maximum] = integerBounds(key, {min, max});
  return `inputmode="numeric" dir="ltr" aria-keyshortcuts="ArrowUp ArrowDown" data-min="${minimum}"${maximum != null ? ` data-max="${maximum}"` : ""}`;
}

function digits(text) {
  // Arabic-Indic, Eastern Arabic-Indic and full-width decimal digits.
  return text.replace(/[٠-٩۰-۹０-９]/g, digit => String(digit.charCodeAt(0) & 15));
}

function significantDigits(text) {
  return text.split(/[eE]/, 1)[0].replace(/[+.-]/g, "").match(/[1-9](?:\d*[1-9])?/)?.[0];
}

function numericValue(key, value) {
  if (typeof value !== "string") return value;
  if (value === "true" || value === "false") return value === "true";
  if (value === "" && isOptionalSamplingKey(key)) return null;
  const text = digits(value.trim());
  if (!isOptionalSamplingKey(key)) {
    const number = Number(text);
    return Number.isSafeInteger(number) && /^[+-]?\d+(?:\.0+)?$/.test(text) ? number : value;
  }
  const decimal = text.replace(/[,٫]/, ".");
  if (!/^[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?$/.test(decimal)) return value;
  const number = Number(decimal);
  // Accept .5 and 0,50. Never round a nonzero input to zero or an invalid
  // value into range. Invalid text remains editable and survives navigation.
  return Number.isFinite(number) && significantDigits(decimal) === significantDigits(String(number)) ? number : value;
}

export function numericError(key, value, limits = {}) {
  if (isOptionalSamplingKey(key)) {
    const max = key === "temperature" ? 2 : 1;
    if (value !== null && !(typeof value === "number" && value >= 0 && value <= max)) {
      return `Enter 0 to ${max}, such as 0.5 or 0,5. Leave blank for the provider default.`;
    }
  } else if (isTimeoutKey(key)) {
    if (!validTimeout(value)) return "Use 1 to 1440 minutes.";
  } else if (key === "provider_timeout" || key === "satellite_provider_timeout") {
    if (!Number.isInteger(value) || value < 5 || value > 3600) return "Enter a whole number from 5 to 3600 seconds.";
  } else if (["max_tokens", "max_function_calls_per_conversation", "memory_auto_retrieve_limit", "context_threshold"].includes(key)) {
    const number = numericValue(key, value);
    if (!Number.isSafeInteger(number)) return "Enter a whole number without commas or spaces.";
    const [min, max] = integerBounds(key, limits);
    if (number < min || (max != null && number > max)) {
      return max == null ? `Enter a whole number of at least ${min}.` : `Enter a whole number from ${min} to ${max}.`;
    }
  }
  return "";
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
    return numericValue(key, value);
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
  if (isTimeoutKey(key)) {
    if (control.disabled || (value === "" && panel._draft[key] == null)) return {key, changed:false};
    // Keep an incomplete edit visible and blocking even after leaving its page.
    // The fallback belongs only to this draft and never travels in a request.
    if (!validTimeout(value) && validTimeout(panel._draft[key])) {
      lastTimeouts.set(panel._draft, {...lastTimeouts.get(panel._draft), [key]:panel._draft[key]});
    }
  }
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

export function restoreDisabledTimeout(panel, parent) {
  const draft = panel._draft;
  const key = parent === "archive_enabled" && !draft.archive_enabled ? "archive_session_timeout_minutes"
    : parent === "conversation_continuity" && draft.conversation_continuity === "ha_default" ? "conversation_timeout_minutes" : null;
  if (!key || validTimeout(draft[key])) return null;
  const previous = lastTimeouts.get(draft)?.[key] ?? configurationDraftBaseline(panel)?.config?.[key];
  if (!validTimeout(previous)) return null;
  draft[key] = previous;
  const input = panel.shadowRoot.getElementById("config-" + key);
  if (input) input.value = String(previous);
  return key;
}

// A noncommitting read is a preview snapshot, preserving draft/model ownership.
export function readConfigurationDraft(panel, commit = true) {
  const root = panel.shadowRoot;
  const baseline = configurationDraftBaseline(panel) || panel._result;
  const state = {_draft:clone(panel._draft || panel._result?.config || {}), _draftTitle:panel._draftTitle, _configData:panel._configData};
  if (lastTimeouts.has(panel._draft)) lastTimeouts.set(state._draft, lastTimeouts.get(panel._draft));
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
