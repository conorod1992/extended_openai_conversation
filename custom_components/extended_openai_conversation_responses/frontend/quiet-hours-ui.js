import {ensureNativePicker} from "./native-picker-loader.js";
import {captureConfigurationOwner, configurationSubmissionIsCurrent, requireMutationAcknowledgement} from "./configuration-acknowledgement.js";
import {capturePageRead, acceptPageRead, completePolicyResponse} from "./page-save-acknowledgement.js";
import {same} from "./unsaved-state.js";

export async function loadQuietHours(panel, silent = false) {
  const token = ++panel._loadToken;
  const owner = captureConfigurationOwner(panel), generation = panel._cacheGeneration;
  const read = capturePageRead(panel, VIEW);
  const current = () => token === panel._loadToken && panel._viewKey?.() === VIEW
    && panel.isConnected !== false && configurationSubmissionIsCurrent(panel, owner);
  if (!silent) { panel._busy = true; panel._render(); }
  try {
    const result = await panel._call("quiet_hours", "get");
    if (!current() || generation !== panel._cacheGeneration) return;
    panel._result = result;
    acceptPageRead(panel, result, read);
    panel._error = null;
  } catch (err) {
    if (current() && generation === panel._cacheGeneration) panel._error = err.message || String(err);
  } finally {
    if (current()) {
      if (generation !== panel._cacheGeneration) queueMicrotask(() => { if (current()) void loadQuietHours(panel, silent); });
      else { panel._busy = false; panel._render(); }
    }
  }
}

const VIEW = "capabilities/quiet-hours";
const QUIET_HOURS_STYLES = `
      .qh-override[hidden]{display:none}
      .qh-device-status{padding-top:16px}.qh-device-status ul{padding-left:22px;overflow-wrap:anywhere}.qh-device-status li+li{margin-top:4px}
      .qh-satellite-summary{display:grid;gap:5px;overflow-wrap:anywhere;color:var(--secondary-text-color)}.qh-satellite-config{margin-top:12px;padding-top:6px}.qh-satellite-config>summary{min-height:42px}

      .qh-status,.qh-satellite-heading{display:flex;justify-content:space-between;gap:16px;align-items:center}.qh-status{padding-bottom:18px;border-bottom:1px solid var(--divider-color);margin-bottom:8px}.qh-status div,.qh-satellite-heading div{display:flex;flex-direction:column;gap:3px}.qh-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}.qh-grid label{display:flex;flex-direction:column;gap:7px}.qh-grid label>span{font-weight:600}.qh-override{display:block;width:100%;min-width:0;max-width:100%}.qh-grid>*{min-width:0}.qh-satellite,.qh-satellite-config,.qh-satellite-heading>div,.qh-status>div{min-width:0;max-width:100%}.qh-volume input{min-width:0}.qh-satellite-heading,.qh-status{flex-wrap:wrap}.qh-grid small,.qh-entity-note small,.qh-satellite small{color:var(--secondary-text-color);line-height:1.45}.qh-policy{margin-top:20px}.qh-volume{display:flex;align-items:center;gap:12px}.qh-volume input{flex:1}.qh-volume output{min-width:44px;text-align:right;font-variant-numeric:tabular-nums}.qh-entity-note{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-top:20px;padding:14px;border-radius:10px;background:var(--secondary-background-color)}.qh-entity-note small{flex-basis:100%}.qh-entity-note code{min-width:0;max-width:100%;overflow-wrap:anywhere;white-space:normal}.qh-satellites{display:grid;gap:14px}.qh-satellite{border:1px solid var(--divider-color);border-radius:12px;padding:16px}.qh-satellite-heading{margin-bottom:14px}.config-actions{display:flex;gap:10px;justify-content:flex-end;margin-top:16px}@media(max-width:760px){.qh-grid{grid-template-columns:1fr}.qh-status,.qh-satellite-heading{align-items:flex-start}}`;

function manualOverride(config, satelliteId) {
  return config?.overrides?.[satelliteId] || {};
}

function volumeStatus(panel, satellite) {
  const entityId = satellite.media_player_entity_id;
  if (!entityId) return {label: "No compatible speaker found", ready: false};
  const state = panel._hass?.states?.[entityId];
  const volume = state?.attributes?.volume_level;
  if (!state || state.state === "unavailable" || state.state === "unknown" || typeof volume !== "number" || !Number.isFinite(volume)) {
    return {label: "Speaker temporarily unavailable", ready: false};
  }
  const features = state.attributes.supported_features;
  const volumeSetFeature = 4; // Home Assistant MediaPlayerEntityFeature.VOLUME_SET
  if (features !== undefined && (!Number.isInteger(features) || features < 0 || !(features & volumeSetFeature))) {
    return {label: "Absolute volume control unavailable", ready: false, unsupported: true};
  }
  return {label: "Speaker ready", ready: true};
}

const bindingStatus = {
  missing: "Saved binding missing",
  replaced: "Replacement requires confirmation",
  rename_conflict: "Rename conflicts with another saved binding",
  invalid: "Saved binding invalid",
  unavailable: "Temporarily unavailable",
};

function quietHourSatellites(result) {
  const discovered = result?.satellites || [];
  const ids = new Set(discovered.map(item => item.satellite_entity_id));
  const orphaned = Object.keys(result?.config?.overrides || {}).filter(id => !ids.has(id));
  return [...discovered, ...orphaned.map(id => ({satellite_entity_id:id, orphaned:true}))];
}

function bindingIssue(panel, entityId) {
  return panel._result?.selection_issues?.[entityId];
}

function replacementBindings(result, satelliteId) {
  const saved = manualOverride(result?.config, satelliteId);
  return [
    [satelliteId, "satellite"], [saved.media_player_entity_id, "speaker"], [saved.wake_sound_entity_id, "wake-word switch"],
  ].filter(([id]) => result?.selection_issues?.[id]?.status === "replaced");
}

// Summaries use the draft's selected entities. Clearing a saved manual override
// does not guess what the backend will detect automatically after Save.
export function quietHoursSatellitePresentation(panel, satellite, config) {
  const override = manualOverride(config, satellite.satellite_entity_id);
  const saved = manualOverride(panel._result?.config, satellite.satellite_entity_id);
  const selected = (key, source) => {
    if (override[key]) return {id: override[key], manual: true, pending: false};
    if (saved[key]) return {id: "", manual: false, pending: true};
    return {id: satellite[key] || "", manual: source === "manual", pending: false};
  };
  const media = selected("media_player_entity_id", satellite.media_player_source);
  const wake = selected("wake_sound_entity_id", satellite.wake_sound_source);
  const label = (choice) => {
    if (choice.pending) return "Automatic — resolved after saving";
    const friendly = panel._hass?.states?.[choice.id]?.attributes?.friendly_name;
    const entity = friendly ? `${friendly} (${choice.id})` : choice.id;
    return `${choice.manual ? "Manual" : "Automatic"} · ${entity}`;
  };
  const mediaReview = !media.id && !media.pending && (satellite.media_player_candidates || []).length > 1;
  const speaker = media.pending ? {label: "Speaker selection pending save", ready: false}
    : mediaReview ? {label: "Manual selection required", ready: false}
    : volumeStatus(panel, {media_player_entity_id: media.id});
  const wakeState = panel._hass?.states?.[wake.id]?.state;
  const wakeUnavailable = Boolean(wake.id) && (!wakeState || ["unknown", "unavailable"].includes(wakeState));
  const wakeReview = !wake.id && !wake.pending && satellite.wake_sound_ambiguous === true;
  const wakeUsed = config.wake_sound !== "unchanged";
  const mediaIssue = media.manual && media.id === saved.media_player_entity_id ? bindingIssue(panel, media.id) : null;
  const wakeIssue = wake.manual && wake.id === saved.wake_sound_entity_id ? bindingIssue(panel, wake.id) : null;
  const satelliteIssue = bindingIssue(panel, satellite.satellite_entity_id);
  return {
    media, wake, speaker: mediaIssue ? {label:bindingStatus[mediaIssue.status], ready:false} : speaker,
    mediaSummary: media.id ? `${label(media)}${mediaIssue ? ` — ${bindingStatus[mediaIssue.status]}` : speaker.ready ? "" : speaker.unsupported ? " — absolute volume control unavailable" : " — temporarily unavailable"}`
      : media.pending ? label(media)
      : mediaReview ? `Manual selection required · ${satellite.media_player_candidates.length} media players on this device`
      : "No compatible speaker found",
    wakeSummary: wake.id ? `${label(wake)}${wakeIssue ? ` — ${bindingStatus[wakeIssue.status]}` : wakeUnavailable ? " — temporarily unavailable" : ""}`
      : wake.pending ? label(wake)
      : wakeReview ? "Manual selection required · multiple recognised wake-word switches"
      : "No wake-word switch found (optional)",
    needsAttention: Boolean(satelliteIssue || mediaIssue || wakeIssue || satellite.orphaned) || (!media.pending && !speaker.ready) || (wakeUsed && (wakeUnavailable || wakeReview)),
  };
}

function pickerHelp(satellite, media) {
  const {source, automatic, candidates} = pickerContext(satellite, media);
  if (source === "manual") return media ? "Manually selected for this satellite." : "Confirm this controls the wake-word chime.";
  if (automatic) return `Found automatically: ${automatic}`;
  if (media) return candidates.length ? "Choose a speaker on this device." : "This device has no media player entity.";
  return candidates.length ? "Choose the wake-word chime switch." : "This device has no switch for the optional chime.";
}

function satelliteCard(panel, satellite, config) {
  const presentation = quietHoursSatellitePresentation(panel, satellite, config);
  const speakerStatus = presentation.speaker;
  const satelliteId = satellite.satellite_entity_id;
  const satelliteName = panel._e(satellite.name || satelliteId);
  const status = bindingStatus[bindingIssue(panel, satelliteId)?.status] || (satellite.orphaned ? "Temporarily unavailable" : "");
  const replacementButtons = replacementBindings(panel._result, satelliteId)
    .map(([id, name]) => `<button type="button" class="secondary qh-rebind" data-id="${panel._e(id)}">Use replacement ${name}</button>`).join("");
  const clearOverride = satellite.orphaned && Object.hasOwn(config.overrides || {}, satelliteId)
    ? `<button type="button" class="secondary qh-clear-override" data-id="${panel._e(satelliteId)}">Clear saved override</button>` : "";
  return `<article class="qh-satellite" data-qh-satellite="${panel._e(satellite.satellite_entity_id)}" ${presentation.needsAttention ? "data-qh-attention" : ""}>
    <div class="qh-satellite-heading">
      <div><strong>${satelliteName}</strong><small>${panel._e(satelliteId)}${status ? ` · ${panel._e(status)}` : ""}</small></div>
      <span data-qh-speaker-status class="${speakerStatus.ready ? "availability-badge" : "disabled-badge"}">${speakerStatus.label}</span>
    </div>
    <div class="qh-satellite-summary"><span>Speaker: <span data-qh-media-summary>${panel._e(presentation.mediaSummary)}</span></span><span>Wake-word switch: <span data-qh-wake-summary>${panel._e(presentation.wakeSummary)}</span></span></div>
    <details class="qh-satellite-config eoc-details-base" ${presentation.needsAttention ? "open" : ""}><summary>Configure</summary><div class="qh-grid">
      <div><ha-entity-picker class="qh-override" label="Speaker volume entity for ${satelliteName}" data-satellite="${panel._e(satellite.satellite_entity_id)}" data-kind="media_player_entity_id" data-domain="media_player"></ha-entity-picker><small>${panel._e(pickerHelp(satellite, true))}</small></div>
      <div><ha-entity-picker class="qh-override" label="Wake-word sound switch for ${satelliteName}" data-satellite="${panel._e(satellite.satellite_entity_id)}" data-kind="wake_sound_entity_id" data-domain="switch"></ha-entity-picker><small>${panel._e(pickerHelp(satellite, false))}</small></div>
    </div>${replacementButtons || clearOverride ? `<div class="actions">${replacementButtons}${clearOverride}</div>` : ""}</details>
  </article>`;
}

function quietHoursStatus(panel) {
  if (panel._result?.live_status_unavailable) {
    return '<div><strong data-qh-live-title>Quiet Hours status unavailable</strong><small>Saved schedule shown below.</small></div><span data-qh-live-badge class="neutral-badge">Unknown</span>';
  }
  const {active, config = {}} = panel._result || {};
  const title = active ? "Quiet Hours active now" : config.enabled ? "Outside Quiet Hours" : "Quiet Hours schedule disabled";
  const detail = config.enabled ? `${panel._e(config.start || "22:00")}–${panel._e(config.end || "07:00")} every day` : "The saved schedule is currently turned off.";
  return `<div><strong data-qh-live-title>${title}</strong><small>${detail}</small></div><span data-qh-live-badge class="${active ? "availability-badge" : "neutral-badge"}">${active ? "Active" : "Inactive"}</span>`;
}

const deviceStatusLabels = {
  applied: "Quiet effect applied",
  unowned: "Already quiet or independently adjusted",
  report_changed: "Device report changed since the quiet effect",
  unavailable: "Device unavailable",
  unsupported: "Absolute volume control unavailable",
  pending_application: "Waiting to apply",
  awaiting_feedback: "Awaiting device confirmation",
  pending_restoration: "Restoration pending",
};

function quietHoursDeviceStatus(panel) {
  if (panel._result?.live_status_unavailable) return "";
  const detached = panel._result?.detached_restore_count || 0;
  const rows = (panel._result?.control_status || []).flatMap(({entity_id, status, available}) =>
    Object.hasOwn(deviceStatusLabels, status) ? [
      `<li><code>${panel._e(entity_id)}</code> · ${deviceStatusLabels[status]}${status === "pending_restoration" && available === false ? " · Device unavailable" : ""}</li>`,
    ] : []).join("");
  if (!rows && !detached) return "";
  return `<h2>Device status</h2>${rows ? `<ul>${rows}</ul>` : ""}${
    detached ? `<p>Restoration is pending for ${panel._e(detached)} missing ${detached === 1 ? "control" : "controls"}.</p>` : ""
  }`;
}

function refreshVolumeDisplay(root, value) {
  const output = root.querySelector("#qh-volume-value");
  if (output) output.textContent = value + "%";
  const warning = root.querySelector("#qh-zero-volume");
  if (warning) {
    warning.hidden = Number(value) !== 0;
    const volume = root.querySelector("#qh-volume");
    if (warning.hidden) volume?.removeAttribute("aria-describedby");
    else volume?.setAttribute("aria-describedby", "qh-zero-volume");
  }
}

const refreshable = (root, control, blurred) => blurred ? control === blurred : control !== root.activeElement;

function refreshScheduleControls(panel, blurred) {
  const root = panel.shadowRoot, config = panel._quietHoursDraft;
  if (!config) return;
  const values = {
    enabled: Boolean(config.enabled), start: config.start ?? "22:00",
    end: config.end ?? "07:00", wake: config.wake_sound ?? "off",
    volume: Math.round(Number(config.max_volume ?? 0.2) * 100),
  };
  for (const [name, value] of Object.entries(values)) {
    const input = root.querySelector("#qh-" + name);
    if (input && refreshable(root, input, blurred)) {
      input[name === "enabled" ? "checked" : "value"] = value;
    }
  }
  const volume = root.querySelector("#qh-volume");
  if (volume) refreshVolumeDisplay(root, volume.value);
}

export function refreshTimedStatus(panel) {
  const node = panel.shadowRoot.querySelector(".qh-status");
  if (node) node.innerHTML = quietHoursStatus(panel);
  const deviceStatus = panel.shadowRoot.querySelector(".qh-device-status");
  if (deviceStatus) {
    const content = quietHoursDeviceStatus(panel);
    deviceStatus.innerHTML = content;
    deviceStatus.hidden = !content;
  }
  refreshScheduleControls(panel);
  refreshSatelliteControls(panel);
}

export function timedStructure(result) {
  const cards = quietHourSatellites(result).map(({satellite_entity_id, name, orphaned}) =>
    [satellite_entity_id, name, orphaned, replacementBindings(result, satellite_entity_id)]);
  return [result?.available, result?.state_entity_id, result?.state_entity_enabled, cards, result?.selection_issues];
}

export function reconcileSavedPolicy(panel, previous) {
  if (!same(timedStructure(previous), timedStructure(panel._result))) return false;
  refreshTimedStatus(panel);
  return true;
}

export function renderQuietHours(panel) {
  const result = panel._result || {};
  if (result.available === false) {
    return `<section class="page-intro"><h1>Quiet Hours</h1></section>
      <section class="content-card" role="alert"><h2>Quiet Hours unavailable</h2>
      <p>${panel._e(result.error || "Repair Quiet Hours storage and restart Home Assistant.")}</p>
      <p>Quiet Hours cannot change devices or save settings.</p></section>`;
  }
  const savedConfig = result.config || {};
  const config = panel._quietHoursDraft || savedConfig;
  const satellites = quietHourSatellites(result);
  const deviceStatus = quietHoursDeviceStatus(panel);
  const maxPercent = Math.round(Number(config.max_volume ?? 0.2) * 100);
  return `<style>${QUIET_HOURS_STYLES}</style><section class="page-intro"><h1>Quiet Hours</h1><p>Schedule quieter Assist speakers and wake-word chimes.</p></section>
    <section class="content-card">
      <div class="qh-status">${quietHoursStatus(panel)}</div>
      <div class="config-toggle setting"><span class="setting-copy"><span class="setting-label-row"><label for="qh-enabled"><strong>Enable daily schedule</strong></label></span><small>Enabling within the schedule takes effect immediately.</small></span><label class="switch-control" for="qh-enabled"><input id="qh-enabled" type="checkbox" role="switch" ${config.enabled ? "checked" : ""}><span class="switch-track" aria-hidden="true"></span></label></div>
      <div class="qh-grid qh-policy">
        <label><span>Start</span><input id="qh-start" type="time" value="${panel._e(config.start || "22:00")}"></label>
        <label><span>End</span><input id="qh-end" type="time" value="${panel._e(config.end || "07:00")}"></label>
        <label><span>Starting volume limit</span><div class="qh-volume"><input id="qh-volume" type="range" min="0" max="100" step="1" value="${maxPercent}" ${maxPercent === 0 ? 'aria-describedby="qh-zero-volume"' : ""}><output id="qh-volume-value">${maxPercent}%</output></div><small>When Quiet Hours starts, louder satellites are lowered to this level. The quieter ones stay unchanged. Satellites appearing later may also be adjusted. Later volume changes by you or automations are respected. Volume is restored only if it was not independently changed. Saving a new limit during Quiet Hours adjusts retained speakers directly, up to their original volume. Other audio played on the satellite is affected too.</small><small id="qh-zero-volume" ${maxPercent === 0 ? "" : "hidden"}>At 0%, voice responses and other audio from an adjusted speaker may be inaudible.</small></label>
        <label><span>Wake-word sound</span><select id="qh-wake">${[["off","Off during Quiet Hours"],["on","On during Quiet Hours"],["unchanged","Don't change it"]].map(([value,label]) => `<option value="${value}" ${value === config.wake_sound ? "selected" : ""}>${label}</option>`).join("")}</select><small>The chime played when a satellite hears its wake word. Requires a compatible switch.</small></label>
      </div>
      <div class="qh-entity-note"><strong>Use Quiet Hours in automations</strong>${result.state_entity_enabled === false ? "<small>The Quiet Hours binary sensor is disabled in Home Assistant.</small>" : `<code>${panel._e(result.state_entity_id || "binary_sensor.extended_openai_quiet_hours")}</code><small>This entity reports whether the schedule is active.</small>`}<small>Use these actions to change the schedule <code>enable_quiet_hours</code> and <code>disable_quiet_hours</code>.</small></div>
      <div class="qh-device-status" ${deviceStatus ? "" : "hidden"}>${deviceStatus}</div>
    </section>
    <section class="content-card"><div class="section-heading"><div><h2>Assist satellites</h2><p>Choose controls manually if discovery is ambiguous. Quiet Hours keeps control until the period ends and respects manual changes.</p></div></div>${satellites.length ? `<div class="qh-satellites">${satellites.map((satellite) => satelliteCard(panel, satellite, config)).join("")}</div>` : `<p class="empty">Quiet Hours will keep checking and will pick them up as they become available.</p>`}</section>
    `;
}

function setOverride(panel, satelliteId, kind, value) {
  const draft = panel._quietHoursDraft;
  if (!draft) return;
  draft.overrides ||= {};
  const current = {...(draft.overrides[satelliteId] || {})};
  if (value) current[kind] = value;
  else delete current[kind];
  if (current.media_player_entity_id || current.wake_sound_entity_id) draft.overrides[satelliteId] = current;
  else delete draft.overrides[satelliteId];
}

function refreshSatelliteSummary(panel, card, satellite) {
  if (!card || !satellite) return;
  const result = quietHoursSatellitePresentation(panel, satellite, panel._quietHoursDraft || {});
  card.querySelector("[data-qh-media-summary]").textContent = result.mediaSummary;
  card.querySelector("[data-qh-wake-summary]").textContent = result.wakeSummary;
  const status = card.querySelector("[data-qh-speaker-status]");
  status.textContent = result.speaker.label;
  status.className = result.speaker.ready ? "availability-badge" : "disabled-badge";
  if (result.needsAttention && !card.hasAttribute("data-qh-attention")) card.querySelector(".qh-satellite-config").open = true;
  card.toggleAttribute("data-qh-attention", result.needsAttention);
}

function satelliteFor(panel, id) {
  return quietHourSatellites(panel._result).find(item => item.satellite_entity_id === id);
}

function pickerContext(satellite, media) {
  const source = media ? satellite?.media_player_source : satellite?.wake_sound_source;
  return {
    source,
    automatic: source === "auto" && (media ? satellite.media_player_entity_id : satellite.wake_sound_entity_id),
    candidates: (media ? satellite?.media_player_candidates : satellite?.wake_sound_candidates) || [],
  };
}

function projectPicker(panel, picker, satellite) {
  const {kind, satellite: id} = picker.dataset;
  const media = kind === "media_player_entity_id";
  const {candidates, automatic} = pickerContext(satellite, media);
  const selected = manualOverride(panel._quietHoursDraft, id)[kind] || "";
  picker.includeEntities = selected && !candidates.includes(selected) ? [...candidates, selected] : candidates;
  picker.placeholder = automatic ? `Automatic · ${automatic}` : "Automatic";
  if (picker.value !== selected) picker.value = selected;
  const help = picker.parentElement?.lastElementChild;
  if (help) help.textContent = pickerHelp(satellite, media);
}

function refreshSatelliteControls(panel, blurred) {
  const root = panel.shadowRoot;
  for (const card of root.querySelectorAll("[data-qh-satellite]")) {
    const satellite = satelliteFor(panel, card.dataset.qhSatellite);
    if (!satellite) continue;
    refreshSatelliteSummary(panel, card, satellite);
    for (const picker of card.querySelectorAll(".qh-override")) {
      if (!picker.hidden && refreshable(root, picker, blurred)) projectPicker(panel, picker, satellite);
    }
  }
}

async function useReplacement(panel, button) {
  const selection = button.dataset.id;
  const issue = bindingIssue(panel, selection);
  const revision = panel._result?.revision;
  if (issue?.status !== "replaced" || !issue.review_token || !revision) return;
  if (!same(panel._quietHoursDraft, panel._result.config)) {
    panel._toast("Save or discard your Quiet Hours edits before using a replacement.", true);
    return;
  }
  const owner = captureConfigurationOwner(panel);
  const current = () => panel._viewKey?.() === VIEW && configurationSubmissionIsCurrent(panel, owner);
  button.disabled = true;
  try {
    const result = await panel._call("quiet_hours", "rebind", {selection, revision, review_token:issue.review_token});
    requireMutationAcknowledgement(completePolicyResponse(result, true, panel._result?.config)
      && result.revision !== revision, "saving the replacement");
    if (current()) {
      panel._result = result;
      panel._error = null;
      panel._render();
      panel._toast("Replacement saved.");
    }
  } catch (err) {
    if (current()) {
      const message = err.message || String(err);
      if (err?.mutationOutcome === "committed") {
        panel._toast(`Replacement saved. ${message}`, true);
        panel._invalidateAfterMutation(owner.agentId, "quiet_hours", "rebind");
        await loadQuietHours(panel, true);
      } else panel._toast(`Unable to use replacement: ${message}`, true);
    }
  } finally {
    button.disabled = false;
  }
}

export function bindQuietHours(panel) {
  const root = panel.shadowRoot;
  if (!root.__eocQuietSummaryBound) {
    root.__eocQuietSummaryBound = true;
    root.addEventListener("focusout", ({target}) => {
      if (panel._viewKey?.() !== VIEW) return;
      if (target.matches(".qh-override")) refreshSatelliteControls(panel, target);
      else if (target.id?.startsWith("qh-")) refreshScheduleControls(panel, target);
    });
    let snapshot = panel._result;
    // Page saves preserve the route DOM. Refresh resolved entity summaries when
    // the save coordinator announces dirty-state changes with a new snapshot.
    root.addEventListener("eoc-config-dirty-changed", () => {
      if (panel._viewKey?.() !== VIEW || snapshot === panel._result) return;
      snapshot = panel._result;
      refreshTimedStatus(panel);
    });
  }
  root.querySelectorAll(".qh-rebind").forEach(button => {
    button.addEventListener("click", () => void useReplacement(panel, button));
  });
  root.querySelectorAll(".qh-clear-override").forEach(button => {
    button.addEventListener("click", () => {
      const id = button.dataset.id;
      setOverride(panel, id, "media_player_entity_id", "");
      setOverride(panel, id, "wake_sound_entity_id", "");
      refreshSatelliteControls(panel);
      button.disabled = true;
      button.dispatchEvent(new Event("change", {bubbles:true}));
    });
  });
  root.querySelector("#qh-enabled")?.addEventListener("change", (event) => { panel._quietHoursDraft.enabled = event.target.checked; });
  root.querySelector("#qh-start")?.addEventListener("input", (event) => { panel._quietHoursDraft.start = event.target.value; });
  root.querySelector("#qh-end")?.addEventListener("input", (event) => { panel._quietHoursDraft.end = event.target.value; });
  root.querySelector("#qh-wake")?.addEventListener("change", (event) => {
    panel._quietHoursDraft.wake_sound = event.target.value;
    refreshSatelliteControls(panel);
  });
  const volume = root.querySelector("#qh-volume");
  volume?.addEventListener("input", (event) => {
    const percent = Number(event.target.value);
    panel._quietHoursDraft.max_volume = percent / 100;
    refreshVolumeDisplay(root, percent);
  });
  root.querySelectorAll(".qh-override").forEach((picker) => {
    const agentId = panel._agentId;
    // Assign native properties only after upgrade: pre-upgrade own properties
    // can shadow HA's accessors even after its component has been registered.
    picker.hidden = true;
    const status = picker.ownerDocument.createElement("small");
    status.setAttribute("role", "status");
    status.textContent = "Loading entity selector…";
    picker.after(status);
    const current = () => picker.isConnected && panel._agentId === agentId && panel._viewKey?.() === VIEW;
    const initialize = () => {
      if (!current()) return;
      picker.hass = panel._hass;
      picker.includeDomains = [picker.dataset.domain];
      picker.allowCustomEntity = false;
      projectPicker(panel, picker, satelliteFor(panel, picker.dataset.satellite));
      picker.hidden = false;
      status.remove();
    };
    ensureNativePicker("ha-entity-picker", picker.ownerDocument).then(initialize).catch(() => {
      if (!current()) return;
      status.setAttribute("role", "alert");
      status.textContent = "Entity selector could not be loaded. Reload the page to try again.";
    });
    picker.addEventListener("value-changed", (event) => {
      const value = String(event?.detail?.value ?? picker.value ?? "");
      picker.value = value;
      setOverride(panel, picker.dataset.satellite, picker.dataset.kind, value);
      refreshSatelliteSummary(panel, picker.closest(".qh-satellite"), satelliteFor(panel, picker.dataset.satellite));
    });
  });

}
