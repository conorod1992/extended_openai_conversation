import {initializeVoiceUserPicker, unavailableVoiceUser, voiceUserCatalogue, voiceUserPickerValue} from "./voice-user-picker.js";
import {voiceMappingDraft, newVoiceMappingRow, updateVoiceMappingRows, voiceMappingDraftError, voiceMappingDraftDirty, voiceMappingRowIsCurrent, rememberVoiceDeviceAliases, voiceMappingDeviceKey} from "./voice-mapping-draft.js";
import {captureConfigurationOwner, configurationSubmissionIsCurrent} from "./configuration-acknowledgement.js";
import {voiceIdentitySummary} from "./voice-identity-policy.js";
export {voiceIdentitySummary};
const SHARED_SCOPE = "shared:household";
const UNRETAINED_SCOPE = "unretained";

const OWNER_TYPES = Object.freeze({
  unretained: "Don’t use saved personal data",
  shared: "Shared household",
  user: "Home Assistant user",
});


const e = (panel,value) => panel._e(String(value ?? ""));
const rawUserId = (value) => String(value || "").replace(/^user:/,"");
const panelHass = (panel) => panel?.hass || panel?._hass || null;

export const voiceUsers = voiceUserCatalogue;

export function voiceUserLabel(panel,userId) {
  const id = rawUserId(userId);
  return voiceUsers(panel).find((user) => user.id === id)?.name || null;
}

export function deviceIdForSatellite(entries,entityId) {
  if (!entityId) return "";
  const entry = (Array.isArray(entries) ? entries : []).find((item) => item?.entity_id === entityId);
  return String(entry?.device_id || "");
}

export function satelliteForDeviceId(entries,deviceId) {
  if (!deviceId) return "";
  const entry = (Array.isArray(entries) ? entries : []).find((item) =>
    (item?.device_id === deviceId || item?.entity_id === deviceId)
    && String(item?.entity_id || "").startsWith("assist_satellite."));
  return String(entry?.entity_id || "");
}

function normalizedOwner(owner) {
  const value = String(owner || "");
  if (owner === "" || owner === "user:") return {type:"unmapped",stored:owner};
  if (value === "shared" || value === SHARED_SCOPE) return {type:"shared",stored:value};
  if (!value || value === UNRETAINED_SCOPE) return {type:"unretained",stored:UNRETAINED_SCOPE};
  return {type:"user",id:rawUserId(value),stored:value};
}

function nativeUserPicker(panel,id,value,cssClass="") {
  return `<ha-user-picker id="${e(panel,id)}" class="voice-native-picker ${e(panel,cssClass)}" data-user-picker data-initial-value="${e(panel,rawUserId(value))}"></ha-user-picker>`;
}

function mappingRow(panel, {id, deviceId="", owner=UNRETAINED_SCOPE, satellite="", lookup=""} = newVoiceMappingRow()) {
  const normalized = normalizedOwner(owner);
  const fallbackOption = normalized.type === "unmapped" ? '<option value="unmapped" selected disabled>Uses the unassigned-device fallback</option>' : "";
  return `<article class="voice-mapping-row" data-voice-mapping-row data-voice-row-id="${e(panel,id)}" data-voice-lookup="${e(panel,lookup)}">
    <div><label>Assist satellite</label><ha-entity-picker class="voice-native-picker voice-satellite-picker" data-initial-device-id="${e(panel,deviceId)}" data-initial-entity="${e(panel,satellite)}"></ha-entity-picker><input type="hidden" class="voice-device-id" value="${e(panel,deviceId)}"><small class="voice-picker-warning voice-satellite-warning" hidden></small><small class="voice-picker-warning voice-assignment-warning" hidden></small></div>
    <div><label>Use retained data for<select class="voice-owner-type">${fallbackOption}<option value="unretained" ${normalized.type === "unretained" ? "selected" : ""}>${OWNER_TYPES.unretained}</option><option value="shared" ${normalized.type === "shared" ? "selected" : ""}>${OWNER_TYPES.shared}</option><option value="user" ${normalized.type === "user" ? "selected" : ""}>${OWNER_TYPES.user}</option></select></label><div class="voice-owner-user" ${normalized.type === "user" ? "" : "hidden"}>${nativeUserPicker(panel,"",normalized.id,"voice-owner-user-picker")}</div><input type="hidden" class="voice-mapping-owner" value="${e(panel,normalized.stored)}"><small class="voice-picker-warning voice-owner-warning" hidden></small></div>
    <div><button type="button" class="secondary keep-voice-mapping" hidden>Keep this assignment</button><button type="button" class="danger remove-voice-mapping">Remove</button></div>
  </article>`;
}

// Loaded only after the policy core has painted and device assignment is active.
export function renderVoiceMappings(panel) {
  const entries = voiceMappingDraft(panel).rows;
  return `<section id="voice-mappings" class="supporting-panel voice-mappings-card" data-voice-mappings-card data-setting><div class="section-heading"><div><h2>Voice device assignments</h2><p>Select an Assist satellite to assign its device to a Home Assistant user, the shared household, or no retained data.</p></div><button type="button" class="secondary" id="add-voice-mapping">+ Add assignment</button></div><div id="voice-mapping-list" class="voice-mapping-list">${entries.length ? entries.map(row => mappingRow(panel,row)).join("") : '<div class="voice-mapping-empty">No device assignments saved. Unidentified requests use the unassigned-device fallback.</div>'}</div><span class="field-error" data-error="voice_device_mappings"></span></section>`;
}

function setWarning(element,message="") {
  if (!element) return;
  element.textContent = message;
  element.hidden = !message;
}

const registryReadScopes = new WeakMap();
let registryReadOrder = 0;
const registryCard = panel => panel.shadowRoot.querySelector("#voice-mappings");

function registryReadIsCurrent(panel, scope) {
  return registryReadScopes.get(panel) === scope && registryCard(panel) === scope.card
    && configurationSubmissionIsCurrent(panel, scope.owner);
}

function registryReadScope(panel) {
  let scope = registryReadScopes.get(panel);
  if (!scope || !registryReadIsCurrent(panel, scope)) {
    scope = {card:registryCard(panel), owner:captureConfigurationOwner(panel), lookups:new Map()};
    registryReadScopes.set(panel, scope);
  }
  return scope;
}

function entityRegistry(panel, scope) {
  // Share pending reads only within the mounted editor and configuration owner.
  if (!scope.list) {
    const order = ++registryReadOrder;
    const hass = panelHass(panel);
    const result = Promise.resolve().then(() => hass?.callWS?.({type:"config/entity_registry/list"}))
      .then(entries => Array.isArray(entries) && entries.every(entry => typeof entry?.entity_id === "string")
        ? entries : null).catch(() => null)
      .then(entries => {
        const snapshot = {entries:entries?.filter(entry => entry.entity_id.startsWith("assist_satellite.")), order};
        if (entries) scope.snapshot = snapshot;
        return snapshot;
      }).finally(() => { scope.list = null; });
    scope.list = {order, result};
  }
  return scope.list.result;
}

function selectedEntityRegistryEntry(panel, scope, entityId) {
  if (!scope.lookups.has(entityId)) {
    const order = ++registryReadOrder;
    const hass = panelHass(panel);
    const result = (async () => {
      let entry;
      let resolved = false;
      try {
        entry = await hass?.callWS?.({type:"config/entity_registry/get", entity_id:entityId});
        resolved = entry?.entity_id === entityId;
      } catch (error) {
        resolved = error?.code === "not_found";
      }
      if (scope.list?.order > order) await scope.list.result;
      const snapshot = scope.snapshot;
      // A listing started after this lookup is newer evidence, even if it returned first.
      return snapshot?.order > order
        ? {entry:snapshot.entries.find(item => item.entity_id === entityId), order:snapshot.order, resolved:true}
        : {entry, order, resolved};
    })().finally(() => scope.lookups.delete(entityId));
    scope.lookups.set(entityId, result);
  }
  return scope.lookups.get(entityId);
}

function configureUserPicker(panel,picker,value) {
  if (!picker) return;
  initializeVoiceUserPicker(panel, picker, value, () => updateDependencies(panel));
}

function configureEntityPicker(panel,picker,value="") {
  if (!picker) return;
  picker.hass = panelHass(panel);
  picker.value = value;
  picker.includeDomains = ["assist_satellite"];
  picker.allowCustomEntity = false;
}

function readRows(root) {
  return [...root.querySelectorAll("[data-voice-mapping-row]")].map(row => ({
    id:row.dataset.voiceRowId,
    deviceId:row.querySelector(".voice-device-id")?.value || "",
    owner:row.querySelector(".voice-mapping-owner")?.value ?? UNRETAINED_SCOPE,
    satellite:row.querySelector(".voice-satellite-picker")?.value || "",
    lookup:row.dataset.voiceLookup || "",
  }));
}
function rowsToMapping(root) {
  return {mapping:Object.fromEntries(readRows(root).filter(row => row.deviceId).map(row => [row.deviceId,row.owner]))};
}

function currentConfig(panel) {
  const root = panel.shadowRoot;
  const config = {...(panel._draft || panel._result?.config || {})};
  config.voice_scope_policy = root.querySelector('[data-config="voice_scope_policy"]')?.value || "unretained";
  config.voice_unmapped_policy = root.querySelector('[data-config="voice_unmapped_policy"]')?.value || "unretained";
  config.voice_default_user_id = root.querySelector('[data-config="voice_default_user_id"]')?.value || "";
  config.voice_device_mappings = rowsToMapping(root).mapping;
  return config;
}

function updateDependencies(panel) {
  const root = panel.shadowRoot;
  const config = currentConfig(panel);
  const mappingActive = config.voice_scope_policy === "device_mapping";
  const defaultActive = config.voice_scope_policy === "default_user" || (mappingActive && config.voice_unmapped_policy === "default_user");
  for (const [selector,active] of [["[data-voice-fallback-card]",mappingActive],["[data-voice-default-card]",defaultActive],["[data-voice-mappings-card]",mappingActive]]) {
    const card = root.querySelector(selector);
    card?.classList.toggle("is-disabled",!active);
    card?.querySelectorAll("input,select,button,ha-user-picker,ha-entity-picker").forEach((control) => { control.disabled = !active; });
  }
  root.querySelector("#config-voice_default_user_picker")?.toggleAttribute("inert", !defaultActive);
  if (mappingActive) root.querySelectorAll("[data-voice-mapping-row]").forEach((row) => updateOwnerPicker(row,true));
  const summary = root.querySelector("#voice-current-summary");
  if (summary) summary.textContent = voiceIdentitySummary(config,voiceUsers(panel),id => unavailableVoiceUser(panel,id));
  for (const row of root.querySelectorAll("[data-voice-mapping-row]")) {
    const owner = normalizedOwner(row.querySelector(".voice-mapping-owner")?.value);
    const warning = owner.type === "unmapped" ? "This saved owner is invalid. If this assignment applies, requests use the unassigned-device fallback."
      : unavailableVoiceUser(panel,owner.id) ? "This Home Assistant user is unavailable. If this assignment applies, requests use the unassigned-device fallback."
      : row.querySelector(".voice-owner-type")?.value === "user" && !owner.id
        ? "Choose a Home Assistant user. Until then, this assignment uses no retained data." : "";
    setWarning(row.querySelector(".voice-owner-warning"), warning);
  }
}

function mappingRows(root, state) {
  return [...root.querySelectorAll("[data-voice-mapping-row]")].map(row => {
    const id = row.querySelector(".voice-device-id")?.value;
    return {row, id, key:voiceMappingDeviceKey(state, id)};
  });
}

function mappingGroup(root, state, row) {
  const rows = mappingRows(root, state);
  const selected = rows.find(item => item.row === row);
  return {selected, group:rows.filter(item => item.key && item.key === selected?.key)};
}

function removesLegacyAssignments({id, key}, group, baseline) {
  return id === key && group.length > 1 && group.filter(item => item.id === id).length === 1
    && baseline.some(saved => saved.deviceId === id);
}

function updateMappingConflicts(panel) {
  const root = panel.shadowRoot;
  const state = voiceMappingDraft(panel);
  const error = root.querySelector('[data-error="voice_device_mappings"]');
  if (error) error.textContent = voiceMappingDraftError(panel);
  const rows = mappingRows(root, state);
  const groups = new Map();
  for (const item of rows) {
    if (!groups.has(item.key)) groups.set(item.key, []);
    groups.get(item.key).push(item);
  }
  for (const item of rows) {
    const {row, id, key} = item;
    const group = groups.get(key);
    const conflict = key && group.length > 1;
    const legacy = Boolean(id && key !== id);
    const keep = row.querySelector(".keep-voice-mapping");
    if (keep) {
      keep.hidden = !(conflict || legacy);
      keep.textContent = conflict ? "Keep this assignment" : "Convert to device assignment";
    }
    setWarning(row.querySelector(".voice-assignment-warning"), legacy
      ? group.some(item => item.id === key)
        ? "Legacy Assist satellite assignment. The saved device assignment takes precedence."
        : "Legacy Assist satellite assignment. It applies only when the device has no assignment."
      : "");
    const remove = row.querySelector(".remove-voice-mapping");
    if (remove) remove.textContent = conflict && removesLegacyAssignments(item, group, state.baseline) ? "Remove all assignments for this satellite" : "Remove";
  }
}

function syncMappings(panel) {
  const root = panel.shadowRoot;
  const card = root.querySelector("#voice-mappings");
  if (!card) return;
  updateVoiceMappingRows(panel, readRows(root));
  updateMappingConflicts(panel);
  card.value = JSON.stringify(panel._draft?.voice_device_mappings || {},null,2);
  card.dispatchEvent(new Event("input",{bubbles:true}));
  updateDependencies(panel);
}

function updateOwnerPicker(row,mappingActive=true) {
  const type = row.querySelector(".voice-owner-type")?.value || "unretained";
  const holder = row.querySelector(".voice-owner-user");
  const picker = row.querySelector(".voice-owner-user-picker");
  if (holder) holder.hidden = type !== "user";
  if (picker) picker.disabled = !mappingActive || type !== "user";
}

function syncOwner(row) {
  const type = row.querySelector(".voice-owner-type")?.value || "unretained";
  const hidden = row.querySelector(".voice-mapping-owner");
  const picker = row.querySelector(".voice-owner-user-picker");
  const warning = row.querySelector(".voice-owner-warning");
  if (!hidden || type === "unmapped") return;
  if (type === "shared") {
    hidden.value = SHARED_SCOPE;
    setWarning(warning);
  } else if (type === "unretained") {
    hidden.value = UNRETAINED_SCOPE;
    setWarning(warning);
  } else {
    const userId = rawUserId(voiceUserPickerValue(picker) || "");
    if (userId) {
      hidden.value = `user:${userId}`;
      setWarning(warning);
    } else {
      hidden.value = UNRETAINED_SCOPE;
      setWarning(warning,"Choose a Home Assistant user. Until then, no personal data is used or saved for this assignment.");
    }
  }
}

async function bindSatellitePicker(panel,row) {
  const picker = row.querySelector(".voice-satellite-picker");
  const hidden = row.querySelector(".voice-device-id");
  const warning = row.querySelector(".voice-satellite-warning");
  if (!picker || !hidden) return;
  configureEntityPicker(panel,picker,picker.dataset.initialEntity || "");
  const rowCurrent = () => row.isConnected && voiceMappingRowIsCurrent(panel,row.dataset.voiceRowId);
  const storedDeviceId = hidden.value;
  picker.addEventListener("value-changed",async (event) => {
    if (!rowCurrent()) return;
    const scope = registryReadScope(panel), selection = {};
    picker.__voiceSelection = selection;
    const selectedEntity = String(event?.detail?.value ?? picker.value ?? "");
    picker.value = selectedEntity;
    // Do not let a pending or failed lookup save the previous device under a
    // newly selected satellite. Preserve all other rows.
    row.dataset.voiceLookup = selectedEntity ? "pending" : "";
    syncMappings(panel);
    if (!selectedEntity) {
      hidden.value = "";
      setWarning(warning);
      syncMappings(panel);
      return;
    }
    const {entry, order, resolved} = await selectedEntityRegistryEntry(panel, scope, selectedEntity);
    if (!rowCurrent() || !registryReadIsCurrent(panel, scope) || panel._viewKey?.() !== "assistant/voice"
        || picker.__voiceSelection !== selection) return;
    const registered = entry?.entity_id === selectedEntity;
    const liveSatellite = resolved && !entry && panelHass(panel)?.states?.[selectedEntity];
    if (resolved && !registered) {
      rememberVoiceDeviceAliases(panel, [], {absent:selectedEntity, order});
    }
    const deviceId = selectedEntity.startsWith("assist_satellite.") && (registered || liveSatellite)
      ? String(entry?.device_id || selectedEntity) : "";
    if (!deviceId) {
      row.dataset.voiceLookup = "unresolved";
      setWarning(warning,resolved ? "Select an available Assist satellite before saving." : "The satellite device lookup failed. Select the satellite again before saving.");
      syncMappings(panel);
      return;
    }
    if (registered) rememberVoiceDeviceAliases(panel, [entry], {order});
    hidden.value = deviceId;
    row.dataset.voiceLookup = "";
    setWarning(warning);
    syncMappings(panel);
  });
  if (row.dataset.voiceLookup) {
    if (row.dataset.voiceLookup === "pending") picker.dispatchEvent(new CustomEvent("value-changed",{detail:{value:picker.value}}));
    else setWarning(warning,"Select an available Assist satellite before saving.");
    return;
  }
  const scope = registryReadScope(panel);
  const {entries, order} = await entityRegistry(panel, scope);
  if (!rowCurrent() || !registryReadIsCurrent(panel, scope) || panel._viewKey?.() !== "assistant/voice") return;
  const currentEntries = rememberVoiceDeviceAliases(panel, entries, {listing:true, order});
  if (voiceMappingDraftDirty(panel)) syncMappings(panel);
  else updateMappingConflicts(panel);
  if (picker.__voiceSelection) return;
  const entityId = satelliteForDeviceId(currentEntries,storedDeviceId)
    || (storedDeviceId.startsWith("assist_satellite.") && panel.hass?.states?.[storedDeviceId] ? storedDeviceId : "");
  if (entityId) {
    picker.value = entityId;
    setWarning(warning);
  } else if (storedDeviceId) {
    setWarning(warning, entries
      ? "No current Assist satellite matches this saved source. It stays saved until you replace or remove it. Requests that no longer match it use the fallback."
      : "Home Assistant could not verify this saved voice source. Its assignment stays saved.");
  }

}

function bindRows(panel) {
  const root = panel.shadowRoot;
  root.querySelectorAll("[data-voice-mapping-row]").forEach((row) => {
    if (row.dataset.voiceBound !== undefined) return;
    row.dataset.voiceBound = "";
    const normalized = normalizedOwner(row.querySelector(".voice-mapping-owner")?.value);
    const ownerPicker = row.querySelector(".voice-owner-user-picker");
    configureUserPicker(panel,ownerPicker,normalized.id || "");
    bindSatellitePicker(panel,row);
    row.querySelector(".voice-owner-type")?.addEventListener("change",() => {
      if (!row.isConnected || !voiceMappingRowIsCurrent(panel,row.dataset.voiceRowId)) return;
      updateOwnerPicker(row,true);
      syncOwner(row);
      syncMappings(panel);
    });
    ownerPicker?.addEventListener("value-changed",(event) => {
      if (!row.isConnected || !voiceMappingRowIsCurrent(panel,row.dataset.voiceRowId)) return;
      const candidate = rawUserId(event?.detail?.value || "");
      if (unavailableVoiceUser(panel, candidate)) {
        ownerPicker.value = rawUserId(row.querySelector(".voice-mapping-owner")?.value);
        return;
      }
      ownerPicker.value = candidate;
      syncOwner(row);
      syncMappings(panel);
    });
    row.querySelector(".keep-voice-mapping")?.addEventListener("click",() => {
      if (!row.isConnected || !voiceMappingRowIsCurrent(panel,row.dataset.voiceRowId)) return;
      const {selected, group} = mappingGroup(root, voiceMappingDraft(panel), row);
      if (!selected?.key) return;
      for (const other of group) if (other.row !== row) other.row.remove();
      row.querySelector(".voice-device-id").value = selected.key;
      syncMappings(panel);
    });
    row.querySelector(".remove-voice-mapping")?.addEventListener("click",() => {
      if (!row.isConnected || !voiceMappingRowIsCurrent(panel,row.dataset.voiceRowId)) return;
      const state = voiceMappingDraft(panel);
      const {selected, group} = mappingGroup(root, state, row);
      if (selected && removesLegacyAssignments(selected, group, state.baseline)) {
        for (const removed of group) removed.row.remove();
      } else row.remove();
      if (!root.querySelector("[data-voice-mapping-row]")) root.querySelector("#voice-mapping-list").innerHTML = '<div class="voice-mapping-empty">No device assignments saved. Unidentified requests use the unassigned-device fallback.</div>';
      syncMappings(panel);
    });
    updateOwnerPicker(row,true);
  });
}

export function bindVoiceMappings(panel) {
  const root = panel.shadowRoot;
  const mappingDraft = voiceMappingDraft(panel);
  const mappings = root.querySelector("#voice-mappings");
  if (!mappings) return;
  mappings.value = JSON.stringify(rowsToMapping(root).mapping, null, 2);
  root.querySelector("#add-voice-mapping")?.addEventListener("click", () => {
    if (voiceMappingDraft(panel) !== mappingDraft) return;
    const list = root.querySelector("#voice-mapping-list");
    list.querySelector(".voice-mapping-empty")?.remove();
    list.insertAdjacentHTML("beforeend", mappingRow(panel));
    bindRows(panel);
    syncMappings(panel);
    list.querySelector("[data-voice-mapping-row]:last-child .voice-satellite-picker")?.focus?.();
  });
  bindRows(panel);
  updateMappingConflicts(panel);
  updateDependencies(panel);
}

export {SHARED_SCOPE,UNRETAINED_SCOPE};
