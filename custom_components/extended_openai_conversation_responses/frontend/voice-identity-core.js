import {initializeVoiceUserPicker, unavailableVoiceUser, voiceUserCatalogue} from "./voice-user-picker.js";
import {captureVoiceMappingDraft} from "./voice-mapping-draft.js";
const escape = (panel, value) => panel._e(String(value ?? ""));
const rawUserId = (value) => String(value || "").replace(/^user:/, "");
const policyLabels = {
  unretained: "Don’t use saved personal data",
  shared: "Use shared household data",
  default_user: "Use the default user",
  device_mapping: "Use a device assignment",
};

const users = voiceUserCatalogue;

function summary(config, panel) {
  const target = (policy) => {
    if (policy === "shared") return "shared household data";
    if (policy === "default_user") {
      if (!config.voice_default_user_id) return "the default user, but none is selected — so no personal data is used or saved";
      const id = rawUserId(config.voice_default_user_id);
      if (unavailableVoiceUser(panel, id)) return "no saved personal data because the default user is unavailable";
      const name = users(panel).find((user) => user.id === id)?.name || "the selected Home Assistant user";
      return `the default user (${name})`;
    }
    if (policy === "device_mapping") return "a device assignment";
    return "no saved personal data";
  };
  const policy = config.voice_scope_policy || "unretained";
  if (policy !== "device_mapping") return `Unidentified voice requests use ${target(policy)}.`;
  const count = Object.keys(config.voice_device_mappings || {}).length;
  const fallback = config.voice_unmapped_policy || "unretained";
  return `Unidentified voice requests use ${count} device assignment${count === 1 ? "" : "s"}. Devices without a usable assignment use ${target(fallback === "device_mapping" ? "unretained" : fallback)}.`;
}

function policySelect(panel, key, label, value, help, fallback = false) {
  const values = (panel?._result?.options?.[key] || ["unretained", "shared", "default_user", "device_mapping"])
    .map((item) => typeof item === "string" ? item : item.value)
    .filter((item) => !fallback || item !== "device_mapping");
  const savedChoice = values.includes(value) ? "" : `<option value="${escape(panel, value)}" disabled selected>${fallback && value === "device_mapping" ? "Legacy fallback · no retained data" : "Invalid saved policy"}</option>`;
  return `<div class="setting" data-field="${key}" data-setting><label for="config-${key}">${escape(panel, label)}</label><select id="config-${key}" data-config="${key}">${savedChoice}${values.map((item) => `<option value="${escape(panel, item)}" ${item === value ? "selected" : ""}>${escape(panel, policyLabels[item] || item.replaceAll("_", " "))}</option>`).join("")}</select><small>${escape(panel, help)}</small><span class="field-error" data-error="${key}"></span></div>`;
}

export function renderVoiceIdentityCore(panel) {
  const config = panel?._draft || panel?._result?.config || {};
  // Recovery can replace invalid authoring rows while their valid persistence
  // map stays unchanged. Rebuild the lazy surface for that row projection too.
  const mappingRows = captureVoiceMappingDraft(panel) || Object.entries(config.voice_device_mappings || {})
    .map(([deviceId,owner]) => ({deviceId,owner}));
  const selectedUser = String(config.voice_default_user_id || "");
  const mapping = config.voice_scope_policy === "device_mapping";
  const defaultActive = config.voice_scope_policy === "default_user" || (mapping && config.voice_unmapped_policy === "default_user");
  const repairs = panel?._result?.configuration_repair || {};
  const clearDamagedDefault = repairs.voice_default_user_id && config.voice_default_user_id === null;
  const clearDamagedMappings = repairs.voice_device_mappings && config.voice_device_mappings === null;
  const fallbackCard = `<section class="supporting-panel voice-policy-card" data-voice-fallback-card><h2>When a voice device is not assigned</h2><p>Used when device assignment is selected but no usable assignment exists, including deleted or inactive users. An explicit no-retained-data assignment takes precedence.</p>${policySelect(panel, "voice_unmapped_policy", "If the device is not assigned", String(config.voice_unmapped_policy ?? (repairs.voice_unmapped_policy ? "" : "unretained")), "Choose the fallback when an assignment is missing or unusable.", true)}</section>`;
  const defaultCard = `<section class="supporting-panel voice-default-card" data-voice-default-card><h2>Default voice user</h2><p>Used only when an unidentified-voice policy explicitly chooses the default user.</p><div class="setting" data-field="voice_default_user_id" data-setting><label>Home Assistant user</label><ha-user-picker id="config-voice_default_user_picker" class="voice-native-picker" data-user-picker></ha-user-picker><input type="hidden" id="config-voice_default_user_id" data-config="voice_default_user_id" value="${escape(panel, selectedUser)}"><small>Choose a Home Assistant user.</small><span class="field-error" data-error="voice_default_user_id"></span></div></section>`;
  return `<p class="help">Authenticated Home Assistant identity takes precedence over these settings.</p>
    ${clearDamagedDefault ? '<button type="button" class="secondary" data-clear-voice-setting="voice_default_user_id">Clear invalid saved default user</button>' : ""}
    ${clearDamagedMappings ? '<button type="button" class="secondary" data-clear-voice-setting="voice_device_mappings">Clear invalid saved assignments</button>' : ""}
    <details class="eoc-details-base voice-identity-help"><summary>How voice identity is resolved</summary><div class="voice-identity-flow"><div class="voice-flow-step"><strong>1 · Signed-in identity wins</strong><small>If Home Assistant supplies an authenticated user, that user's personal scope is used regardless of the settings below.</small></div><div class="voice-flow-step"><strong>2 · Otherwise use the voice policy</strong><small>Unidentified requests can use no saved personal data, shared household data, a default user, or a device assignment.</small></div><div class="voice-flow-step"><strong>3 · No identity guessing</strong><small>Assignments use the source device ID, or satellite ID if unavailable. Room, presence, Bluetooth and camera data do not identify the speaker.</small></div></div></details>
    <div class="notice"><strong>Behaviour with these settings</strong><p id="voice-current-summary">${escape(panel, summary(config, panel))}</p></div>
    <div class="voice-policy-grid" data-voice-policy-grid><section class="supporting-panel voice-policy-card"><h2>Unidentified voice requests</h2>${policySelect(panel, "voice_scope_policy", "Use saved data from", String(config.voice_scope_policy ?? (repairs.voice_scope_policy ? "" : "unretained")), "Choose the data owner for unidentified voice requests.")}</section>${mapping ? fallbackCard : ""}</div>
    <div data-voice-default-host>${defaultActive ? defaultCard : ""}</div>
    <details class="eoc-details-base voice-inactive-settings" data-voice-inactive-settings ${mapping && defaultActive ? "hidden" : ""}><summary>Saved inactive voice settings</summary><p class="help">These saved values are retained, but are used only when the voice policy above selects them.</p><div data-voice-inactive-host>${mapping ? "" : fallbackCard}${defaultActive ? "" : defaultCard}</div></details>
    <div data-voice-mapping-feature data-voice-mapping-value="${escape(panel,JSON.stringify(config.voice_device_mappings || {}))}" data-voice-mapping-rows="${escape(panel,JSON.stringify(mappingRows))}" ${mapping ? 'style="min-height:96px"' : ""}>${mapping ? '<section class="supporting-panel voice-mappings-card"><h2>Voice device assignments</h2><p class="help">Loading saved assignments…</p></section>' : ""}</div>`;
}

export function updatePolicy(panel) {
  const root = panel.shadowRoot;
  const policy = root.querySelector('[data-config="voice_scope_policy"]')?.value || "unretained";
  const fallback = root.querySelector('[data-config="voice_unmapped_policy"]')?.value || "unretained";
  const defaultUser = root.querySelector('[data-config="voice_default_user_id"]')?.value || "";
  const mapping = policy === "device_mapping";
  const defaultActive = policy === "default_user" || (mapping && fallback === "default_user");
  root.querySelector("#config-voice_default_user_picker")?.toggleAttribute("inert", !defaultActive);
  for (const [selector, active] of [["[data-voice-fallback-card]", mapping], ["[data-voice-default-card]", defaultActive]]) {
    const card = root.querySelector(selector);
    card?.classList.toggle("is-disabled", !active);
    card?.querySelectorAll("input,select,button,ha-user-picker").forEach((control) => { control.disabled = !active; });
    const host = root.querySelector(!active ? "[data-voice-inactive-host]"
      : selector === "[data-voice-fallback-card]" ? "[data-voice-policy-grid]" : "[data-voice-default-host]");
    // Move the existing picker/control, rather than remounting or clearing it.
    if (card && host && card.parentElement !== host) host.append(card);
  }
  const inactiveSettings = root.querySelector("[data-voice-inactive-settings]");
  if (inactiveSettings) inactiveSettings.hidden = mapping && defaultActive;
  const text = root.querySelector("#voice-current-summary");
  if (text) text.textContent = summary({...panel._draft, voice_scope_policy: policy, voice_unmapped_policy: fallback, voice_default_user_id: defaultUser}, panel);
  const mappingFeature = root.querySelector("[data-voice-mapping-feature]");
  if (mappingFeature) {
    mappingFeature.hidden = !mapping;
    mappingFeature.querySelectorAll("input,select,button,ha-user-picker,ha-entity-picker")
      .forEach((control) => { control.disabled = !mapping; });
  }
  if (mapping) void hydrateMapping(panel);
}

async function hydrateMapping(panel) {
  const target = panel.shadowRoot?.querySelector("[data-voice-mapping-feature]");
  if (!target || Object.hasOwn(target.dataset, "loading") || Object.hasOwn(target.dataset, "ready")) return;
  target.dataset.loading = "";
  if (!target.firstElementChild) {
    target.style.minHeight = "96px";
    target.innerHTML = '<section class="supporting-panel voice-mappings-card"><h2>Voice device assignments</h2><p class="help">Loading saved assignments…</p></section>';
  }
  const agentId = panel._agentId;
  try {
    const feature = await import("./voice-identity-ui.js");
    if (!target.isConnected || panel._agentId !== agentId || panel._viewKey?.() !== "assistant/voice"
        || panel.shadowRoot.querySelector('[data-config="voice_scope_policy"]')?.value !== "device_mapping") return;
    target.innerHTML = feature.renderVoiceMappings(panel);
    target.style.minHeight = "";
    target.dataset.ready = "";
    feature.bindVoiceMappings(panel);
  } catch (error) {
    if (target.isConnected && panel._agentId === agentId && panel._viewKey?.() === "assistant/voice") {
      const help = target.querySelector(".help");
      if (help) help.textContent = `Unable to load device assignments: ${error.message || String(error)}`;
    }
  } finally {
    if (!Object.hasOwn(target.dataset, "ready")) delete target.dataset.loading;
  }
}

export function bindVoiceIdentityCore(panel) {
  const root = panel.shadowRoot;
  for (const button of root.querySelectorAll("[data-clear-voice-setting]")) {
    button.addEventListener("click", () => {
      const field = button.dataset.clearVoiceSetting;
      if (!panel._draft || panel._draft[field] !== null) return;
      panel._draft[field] = field === "voice_device_mappings" ? {} : "";
      panel._syncConfigDirty();
      panel._render();
    });
  }
  const picker = root.querySelector("#config-voice_default_user_picker");
  const hidden = root.querySelector('[data-config="voice_default_user_id"]');
  if (picker) {
    initializeVoiceUserPicker(panel, picker, hidden?.value, () => updatePolicy(panel));
    picker.addEventListener("value-changed", (event) => {
      const value = rawUserId(event.detail?.value || "");
      if (picker.inert || unavailableVoiceUser(panel, value)) {
        picker.value = rawUserId(hidden?.value);
        return;
      }
      picker.value = value;
      if (hidden?.isConnected && root.contains(hidden)) {
        hidden.value = value;
        hidden.dispatchEvent(new Event("input", {bubbles: true}));
        hidden.dispatchEvent(new Event("change", {bubbles: true}));
      }
      updatePolicy(panel);
    });
  }
  root.querySelector('[data-config="voice_scope_policy"]')?.addEventListener("change", () => updatePolicy(panel));
  root.querySelector('[data-config="voice_unmapped_policy"]')?.addEventListener("change", () => updatePolicy(panel));
  updatePolicy(panel);
}
