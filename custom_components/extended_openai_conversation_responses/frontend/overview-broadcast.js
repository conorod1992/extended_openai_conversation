import {updateBroadcastShortcut} from "./overview-destination.js";
import {formatManagementTimestamp} from "./management-data-state.js";
import {callMutation, captureConfigurationOwner, presentAcknowledgedMutation, requireMutationAcknowledgement} from "./configuration-acknowledgement.js";
import {acknowledgeBroadcast, requireBroadcastAdmission} from "./broadcast-acknowledgement.js";
import {broadcastAttempt, sameBroadcastPayload, retireBroadcastAttempt} from "./broadcast-retry.js";
import {restoreConfirmationFocus} from "./management-confirmation-scope.js";
import {watchLiveStatus, stopLiveStatus} from "./management-live-status.js";
import {captureAuthentication, authenticationReadIsCurrent} from "./authentication-presentation.js";
const ROUTE_STYLE = `/* Overview Broadcast */
.broadcast-toggle-row{display:flex;justify-content:space-between;gap:18px;align-items:center;padding:16px 0;border-bottom:1px solid var(--divider-color)}
.broadcast-toggle-row p{margin:4px 0 0;color:var(--eoc-muted-text);line-height:1.45}
.status-pill{padding:5px 10px;border-radius:999px;background:var(--secondary-background-color);font-size:13px}.status-on{color:var(--eoc-success-text)}
.broadcast-compose{display:grid;gap:12px}
.broadcast-message>span,.broadcast-destination legend{display:block;font-weight:600;margin-bottom:8px}
.broadcast-message textarea{box-sizing:border-box;width:100%;resize:vertical;padding:10px 12px;border:1px solid var(--divider-color);border-radius:8px;background:var(--card-background-color);color:var(--primary-text-color);font:inherit}
.broadcast-destination{border:0;padding:0;margin:0;min-width:0}
.broadcast-mode-options{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
.broadcast-mode-option,.broadcast-target{display:flex;align-items:flex-start;gap:10px;padding:12px 14px;border:1px solid var(--divider-color);border-radius:10px;background:var(--card-background-color);cursor:pointer}
.broadcast-mode-option.is-selected,.broadcast-target.is-selected{border-color:var(--primary-color);background:color-mix(in srgb,var(--primary-color) 6%,var(--card-background-color))}
.broadcast-mode-option input,.broadcast-target input{width:18px!important;height:18px!important;min-height:0;min-width:18px;flex:0 0 18px;margin:2px 0 0;padding:0}
.broadcast-mode-option span,.broadcast-target span{display:grid;gap:3px;min-width:0}
.broadcast-mode-option small,.broadcast-target small,.broadcast-target-heading small{color:var(--eoc-muted-text);font-weight:400}
.broadcast-target-section{display:grid;gap:8px;margin-top:14px}
.broadcast-target-heading{display:flex;align-items:center;justify-content:space-between;gap:12px}
.broadcast-targets{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(230px,100%),1fr));gap:8px}
.broadcast-actions{justify-content:flex-end}
.broadcast-history{margin-top:24px}.broadcast-history h2{margin:0 0 8px;font-size:17px}
.broadcast-history-item{display:grid;gap:8px;padding:12px 0;border-top:1px solid var(--divider-color)}
.broadcast-history-item>div{display:flex;justify-content:space-between;gap:14px}.broadcast-history-item small{color:var(--eoc-muted-text)}
.broadcast-history-item ul{list-style:none;padding:0;margin:0;display:grid;gap:4px}.broadcast-history-item li{display:flex;justify-content:space-between;gap:12px}.broadcast-history-item li>div{text-align:end}
@media (max-width:700px){.broadcast-mode-options{grid-template-columns:1fr}.broadcast-actions{justify-content:stretch}.broadcast-actions button{flex:1}}`;
function ensureRouteStyle(panel) {
  if (typeof document === "undefined") return;
  if (panel.shadowRoot.querySelector('style[data-eoc-feature-style="broadcast"]')) return;
  const style = document.createElement("style");
  style.dataset.eocFeatureStyle = "broadcast";
  style.textContent = ROUTE_STYLE;
  panel.shadowRoot.append(style);
}

const WS_BROADCAST = "extended_openai_conversation_responses/broadcast";

const PENDING_STATUSES = new Set(["pending", "queued", "queued_idle", "queued_busy", "waiting_idle", "delivering"]);
const broadcastWatches = new WeakMap();
const settingsChanges = new WeakMap();
const IDLE_REFRESH_MS = 20000;
const STALE_REFRESH_MS = 2500;

function pendingBroadcasts(snapshot) {
  return [...(snapshot?.pending || []), ...(snapshot?.history || [])].filter(item =>
    PENDING_STATUSES.has(item.status) || Object.values(item.deliveries || {}).some(delivery => PENDING_STATUSES.has(delivery.status)));
}

export function hasPendingBroadcast(snapshot) {
  return pendingBroadcasts(snapshot).length > 0;
}

function observeBroadcasts(panel, snapshot) {
  const ids = new Set(pendingBroadcasts(snapshot).map(item => item.id));
  const current = broadcastWatches.get(panel);
  if (!current || [...ids].some(id => !current.ids.has(id))) {
    broadcastWatches.set(panel, {ids, started:Date.now()});
  } else {
    current.ids = ids;
  }
}

export function watchBroadcastStatus(panel, snapshot, refresh, {restart = false} = {}) {
  observeBroadcasts(panel, snapshot);
  if (restart) stopLiveStatus(panel, "broadcast");
  watchLiveStatus(panel, "broadcast", {
    view:"overview",
    delay:() => {
      const watch = broadcastWatches.get(panel);
      const readError = broadcastReadError(panel);
      if (readError) return Math.min(IDLE_REFRESH_MS, STALE_REFRESH_MS * 2 ** Math.min(3, readError.failures - 1));
      if (activeSettingsChange(panel)?.uncertain) return STALE_REFRESH_MS;
      if (!watch?.ids.size) return IDLE_REFRESH_MS;
      return Date.now() - watch.started < 30000 ? 1000 : 5000;
    },
    refresh:async current => {
      const result = await refresh(current);
      if (result && current()) observeBroadcasts(panel, result);
    },
  });
}

function statusLabel(status) {
  const labels = {
    pending: "Pending",
    queued: "Queued",
    queued_idle: "Queued",
    queued_busy: "Waiting for idle",
    waiting_idle: "Waiting for idle",
    delivering: "Delivering",
    delivered: "Service completed",
    failed: "Failed",
    expired: "Expired",
    uncertain: "Playback uncertain",
  };
  return Object.hasOwn(labels, status) ? labels[status] : "Status unavailable";
}

function deliveryReason(detail) {
  const reasons = {
    service_completed: "Playback confirmation depends on the satellite.",
    queue_expired: "The queue deadline passed before the announcement could start.",
    authorization_refused: "The sender no longer has permission to announce to this satellite.",
    broadcast_disabled: "Broadcast was disabled before the announcement could start.",
    integration_removed: "Broadcast stopped before the announcement could start.",
    satellite_changed: "The recipient changed. Check the satellite before sending again.",
    satellite_unavailable: "The satellite no longer reports announcement support.",
    satellite_lost: "The satellite became unavailable during the announcement call.",
    announce_service_unavailable: "The Home Assistant announcement service is unavailable.",
    announce_failed: "The announcement service reported an error. The message may have played.",
    announce_timeout: "The announcement service timed out. The message may have played.",
    delivery_interrupted: "The announcement call was interrupted. The message may have played.",
    worker_unavailable: "Broadcast could not start a delivery worker.",
    worker_failed: "Broadcast could not prepare delivery.",
  };
  return Object.hasOwn(reasons, detail) ? reasons[detail] : "";
}

function broadcastReadError(panel) {
  const error = panel._eocBroadcastReadError;
  return error?.current() ? error : null;
}

function activeSettingsChange(panel) {
  const change = settingsChanges.get(panel);
  return change?.authenticated() ? change : null;
}

function settingValue(snapshot, field) {
  return field === "enabled" ? snapshot.enabled === true : snapshot.builtin_voice_command !== false;
}

function showSettingsChange(panel, snapshot) {
  const change = activeSettingsChange(panel);
  for (const [id, field] of [
    ["#broadcast-enabled", "enabled"], ["#broadcast-builtin-voice-command", "builtin_voice_command"],
  ]) {
    const control = panel.shadowRoot.querySelector(id);
    if (!control) continue;
    control.checked = change?.field === field && !change.uncertain ? change.enabled : settingValue(snapshot, field);
    control.disabled = Boolean(change);
  }
  const status = panel.shadowRoot.querySelector("[data-broadcast-settings-status]");
  if (!status) return;
  status.hidden = !change;
  status.textContent = !change ? "" : change.uncertain
    ? `${change.label} change could not be confirmed. The switches show the last confirmed settings while Broadcast checks saved values.`
    : `Saving ${change.label} settings…`;
}

function retryableBroadcast(panel, owner = captureConfigurationOwner(panel)) {
  const attempt = panel._broadcastAttempt;
  return attempt?.uncertain && !attempt.blocked && attempt.operationId
    && attempt.userId === owner.userId && attempt.authenticationGeneration === owner.authenticationGeneration
    ? attempt : null;
}

function broadcastMarkup(panel, snapshot) {
  if (!snapshot) return `<p class="empty">Loading Broadcast…</p>`;
  const satellites = snapshot.catalog?.satellites || [];
  const satellitesById = new Map(satellites.map((satellite) => [satellite.id, satellite]));
  const areas = new Map((snapshot.catalog?.areas || []).map((area) => [area.id, area.name]));
  const selected = panel._broadcastSelected || new Set();
  const wholeHome = Boolean(panel._broadcastWholeHome);
  const message = panel._broadcastMessage || "";
  const enabled = snapshot.enabled === true;
  const canManage = snapshot.can_manage === true;
  const historyLevel = panel.shadowRoot.querySelector("[data-broadcast-destination]") ? 2 : 3;
  const builtinVoiceCommand = snapshot.builtin_voice_command !== false;
  const active = snapshot.pending || [];
  const history = snapshot.terminal_history
    ?? (snapshot.history || []).filter(item => !active.some(({id}) => id === item.id));
  const renderItems = (items) => items.map((item) => {
    const deliveries = Object.entries(item.deliveries || {}).map(([entityId, delivery]) => {
      const satellite = satellitesById.get(entityId);
      const reason = deliveryReason(delivery.detail);
      return `<li><span>${panel._e(satellite?.name || entityId)}</span><div><strong>${panel._e(statusLabel(delivery.status))}</strong>${reason ? `<br><small>${panel._e(reason)}</small>` : ""}</div></li>`;
    }).join("");
    return `<article class="broadcast-history-item"><div><strong>${panel._e(item.message)}</strong><small>${panel._e(formatManagementTimestamp(item.created_at, panel._hass?.config?.time_zone))}</small></div><ul>${deliveries}</ul></article>`;
  }).join("");
  const settings = `<details class="eoc-details-base broadcast-settings" open ${enabled ? "data-secondary" : ""}>
      <summary>Broadcast settings</summary>
    <div class="broadcast-toggle-row" data-broadcast-setting="enabled">
      <div><strong>Enable Broadcast</strong>${enabled ? "" : "<p>Broadcast is currently off.</p>"}</div>
      ${canManage ? `<label class="switch-control" for="broadcast-enabled"><input id="broadcast-enabled" type="checkbox" role="switch" aria-label="Enable Broadcast" ${enabled ? "checked" : ""}><span class="switch-track" aria-hidden="true"></span></label>` : `<strong class="status-pill ${enabled ? "status-on" : "status-off"}">${enabled ? "On" : "Off"}</strong>`}
    </div>
    <div class="broadcast-toggle-row" data-broadcast-setting="voice">
      <div><strong>Built-in voice command</strong><p>Handle ‘Broadcast [message]’ locally without AI. Turn this off to manage Broadcast commands using Request Rules or your AI model.</p></div>
      ${canManage ? `<label class="switch-control" for="broadcast-builtin-voice-command"><input id="broadcast-builtin-voice-command" type="checkbox" role="switch" aria-label="Built-in voice command" ${builtinVoiceCommand ? "checked" : ""}><span class="switch-track" aria-hidden="true"></span></label>` : `<strong class="status-pill ${builtinVoiceCommand ? "status-on" : "status-off"}">${builtinVoiceCommand ? "On" : "Off"}</strong>`}
    </div>
    <p data-broadcast-settings-status role="status" hidden></p>
    </details>`;
  const retryNotice = `    <div id="broadcast-retry" ${panel._broadcastAttempt?.uncertain || panel._broadcastAttempt?.blocked ? "" : "hidden"}>
      <p id="broadcast-retry-status" role="status">An earlier send may already have been queued. Sending as new can repeat an announcement. Recent history is cleared on restart, and the earlier announcement may already have played.</p>
      <button id="broadcast-retry-unchanged" type="button" class="secondary" ${retryableBroadcast(panel) ? "" : "hidden"} ${panel._broadcastSending ? "disabled" : ""}>Retry unchanged</button>
    </div>
`;
  return `
    <div data-broadcast-load-error class="error" role="alert" hidden></div>
    <div class="section-heading broadcast-heading"><h2>Broadcast</h2></div>
    <p class="help">Applies to all assistants. Settings changes save immediately.</p>
    ${enabled ? `
      <div class="broadcast-compose">
        <label class="broadcast-message"><span>Message</span><textarea id="broadcast-message" rows="3" placeholder="Dinner is ready">${panel._e(message)}</textarea></label>
        <fieldset class="broadcast-destination">
          <legend>Send to</legend>
          <div class="broadcast-mode-options" role="radiogroup" aria-label="Broadcast destination">
            <label class="broadcast-mode-option ${wholeHome ? "is-selected" : ""}"><input type="radio" name="broadcast-destination" value="whole" ${wholeHome ? "checked" : ""}><span><strong>Whole home</strong></span></label>
            <label class="broadcast-mode-option ${wholeHome ? "" : "is-selected"}"><input type="radio" name="broadcast-destination" value="selected" ${wholeHome ? "" : "checked"}><span><strong>Selected satellites</strong></span></label>
          </div>
          ${wholeHome ? "" : `<div class="broadcast-target-section"><div class="broadcast-target-heading"><strong>Satellites</strong><small>${satellites.length} available</small></div><div class="broadcast-targets">
            ${satellites.map((sat) => {
              const area = areas.get(sat.area_id);
              const detail = [area, panel._titleCase(sat.state || "unknown")].filter(Boolean).join(" · ");
              return `<label class="broadcast-target ${selected.has(sat.id) ? "is-selected" : ""}"><input type="checkbox" data-broadcast-entity="${panel._e(sat.id)}" ${selected.has(sat.id) ? "checked" : ""}><span><strong>${panel._e(sat.name)}</strong><small>${panel._e(detail || "Assist satellite")}</small></span></label>`;
            }).join("") || `<p class="empty">No announcement-capable Assist satellites are available.</p>`}
            ${[...selected].filter(id => !satellitesById.has(id)).map(id =>
                `<label class="broadcast-target is-selected"><input type="checkbox" data-broadcast-entity="${panel._e(id)}" checked><span><strong>${panel._e(id)}</strong><small>Unavailable · Clear to remove this recipient</small></span></label>`).join("")}
          </div></div>`}
        </fieldset>
        ${retryNotice}
        <small>Busy satellites deliver the message when they are free.</small>
        <div class="actions broadcast-actions"><button id="broadcast-send" type="button" ${!satellites.length || panel._broadcastSending ? "disabled" : ""}>Send broadcast</button></div>
      </div>` : retryNotice}
    ${settings}
    <div class="broadcast-history">
      ${active.length ? `<section aria-label="Pending broadcasts"><h3 data-broadcast-history-heading aria-level="${historyLevel}">Pending broadcasts</h3>${renderItems(active)}</section>` : ""}
      <section aria-label="Recent broadcasts"><h3 data-broadcast-history-heading aria-level="${historyLevel}">Recent broadcasts</h3>
        ${history.length ? renderItems(history.slice(0, 10)) : `<p class="empty">No completed broadcasts yet.</p>`}
      </section>
    </div>`;
}

function bindBroadcastControls(panel, snapshot) {
  const root = panel.shadowRoot;
  for (const [selector, action, field, label] of [
    ["#broadcast-enabled", "set_enabled", "enabled", "Broadcast"],
    ["#broadcast-builtin-voice-command", "set_builtin_voice_command", "builtin_voice_command", "Built-in voice command"],
  ]) root.querySelector(selector)?.addEventListener("change", async (event) => {
    const latest = () => panel._eocBroadcastSnapshotIsCurrent?.() ? panel._eocBroadcastSnapshot : snapshot;
    if (activeSettingsChange(panel)) {
      showSettingsChange(panel, latest());
      return;
    }
    const enabled = event.target.checked;
    const authenticated = captureAuthentication(panel);
    const current = () => authenticated() && panel.isConnected !== false && panel._viewKey?.() === "overview";
    const controls = [root.querySelector("#broadcast-enabled"), root.querySelector("#broadcast-builtin-voice-command")].filter(Boolean);
    const change = {authenticated, controls, field, label, enabled, uncertain:false};
    settingsChanges.set(panel, change);
    showSettingsChange(panel, latest());
    try {
      let result;
      try {
        result = await callMutation(() => panel._hass.callWS({type: WS_BROADCAST, action, enabled}));
        requireMutationAcknowledgement(typeof result?.[field] === "boolean", `changing ${label}`);
      } catch (err) {
        if (settingsChanges.get(panel) !== change) return;
        const rejected = err.mutationOutcome === "rejected" || ["invalid_request", "invalid_format", "unauthorized"].includes(err.code);
        if (rejected || !authenticated()) settingsChanges.delete(panel);
        else change.uncertain = true;
        if (!current()) return;
        showSettingsChange(panel, latest());
        panel._toast(`Unable to change ${label}: ${err.message || String(err)}`, true);
        if (!rejected) await loadBroadcast(panel, current);
        return;
      }
      if (settingsChanges.get(panel) !== change) return;
      settingsChanges.delete(panel);
      if (!authenticated()) return;
      panel._eocBroadcastSettingsRevision = (panel._eocBroadcastSettingsRevision || 0) + 1;
      if (!current()) return;
      applyBroadcastSnapshot(panel, {...latest(), [field]:result[field]}, {authoritative:false});
      const refresh = loadBroadcast(panel, current);
      await presentAcknowledgedMutation(panel, current, `${label} ${result[field] ? "enabled" : "disabled"}`, async () => {
        if (await refresh === null) throw Error("Broadcast status could not be refreshed.");
      }, result);
    } finally {
      const active = activeSettingsChange(panel);
      for (const control of controls) {
        if (!active?.controls.includes(control)) control.disabled = false;
      }
    }
  });
  root.querySelector("#broadcast-message")?.addEventListener("input", (event) => { panel._broadcastMessage = event.target.value; panel._broadcastDraftRevision = (panel._broadcastDraftRevision || 0) + 1; });
  root.querySelectorAll('input[name="broadcast-destination"]').forEach((input) => input.addEventListener("change", (event) => {
    if (!event.target.checked) return;
    panel._broadcastWholeHome = event.target.value === "whole";
    panel._broadcastDraftRevision = (panel._broadcastDraftRevision || 0) + 1;
    const host = root.querySelector("#broadcast-card");
    const latest = panel._eocBroadcastSnapshot || snapshot;
    if (host) renderBroadcastCard(panel, host, latest);
  }));
  bindBroadcastTargets(panel, root);
  const send = async (event, unchanged = false) => {
    if (panel._broadcastSending) return;
    const button = event.currentTarget;
    const draftRevision = panel._broadcastDraftRevision || 0;
    const submission = captureConfigurationOwner(panel);
    const authenticated = captureAuthentication(panel);
    const original = unchanged ? retryableBroadcast(panel, submission) : null;
    if (unchanged && !original) return;
    const message = String(panel._broadcastMessage || "").trim();
    const selected = [...(panel._broadcastSelected || new Set())];
    const wholeHome = Boolean(panel._broadcastWholeHome);
    if (!unchanged && !message) return panel._toast("Enter a message to broadcast.", true);
    if (!unchanged && !wholeHome && !selected.length) return panel._toast("Choose at least one Assist satellite or Whole home.", true);
    const hadFocus = root.activeElement === button;
    panel._broadcastSending = true;
    button.disabled = true;
    let sending = true;
    const release = () => {
      if (!sending) return;
      sending = false;
      panel._broadcastSending = false;
      const notice = panel.shadowRoot.querySelector("#broadcast-retry");
      if (notice) notice.hidden = !(panel._broadcastAttempt?.uncertain || panel._broadcastAttempt?.blocked);
      const retryButton = panel.shadowRoot.querySelector("#broadcast-retry-unchanged");
      if (retryButton) {
        retryButton.hidden = !retryableBroadcast(panel);
        retryButton.disabled = false;
      }
      const currentButton = panel.shadowRoot.querySelector("#broadcast-send");
      if (currentButton) currentButton.disabled = !(panel._eocBroadcastSnapshot?.catalog?.satellites || []).length;
    };
    let attempt;
    let retrying = false;
    let dispatched = false;
    try {
      const draft = {message, whole_home:wholeHome, entity_ids:wholeHome ? [] : selected};
      const payload = original?.payload || draft;
      attempt = original;
      if (!attempt && panel._broadcastAttempt) attempt = broadcastAttempt(panel, submission, payload, null);
      const replace = !original && (!attempt || attempt.blocked || !sameBroadcastPayload(attempt.payload, payload));
      const ownsSubmission = () => {
        return authenticated()
          && (panel._broadcastDraftRevision || 0) === draftRevision
          && (panel._broadcastAttempt || null) === (attempt || null)
          && panel.isConnected !== false && panel._viewKey?.() === "overview";
      };
      if (attempt && replace) {
        const recipients = wholeHome ? "Whole home" : selected.map(id =>
          panel._eocBroadcastSnapshot?.catalog?.satellites?.find(item => item.id === id)?.name || id).join(", ");
        if (!await panel._confirm("Send a new Broadcast?", `The previous send may already have been queued or delivered. Check recent broadcasts before sending again. A new send to ${recipients} can repeat the announcement.`, "Send as new", null)) {
          release();
          if (hadFocus && ownsSubmission()) restoreConfirmationFocus(panel, button);
          return;
        }
        // Confirmation yields. Never send later edits or a different user's work.
        if (!ownsSubmission()) return;
      }
      if (replace) {
        // A page may be idle for longer than the retry window. Fresh intent gets
        // server-clock freshness now; uncertain retries retain their old token.
        // Read without replacing the composer or treating read failure as a send.
        const fresh = await panel._hass.callWS({type:WS_BROADCAST, action:"snapshot"});
        if (!ownsSubmission()) return;
        if (typeof fresh?.retry_token !== "string" || !fresh.retry_token) throw Error("Broadcast could not be prepared. Refresh Overview before sending.");
        if (!wholeHome && Array.isArray(fresh.catalog?.satellites)) {
          const available = new Set(fresh.catalog.satellites.map(satellite => satellite.id));
          if (selected.some(id => !available.has(id))) {
            void loadBroadcast(panel, ownsSubmission);
            throw Error("A selected satellite is unavailable. Review the recipients before sending.");
          }
        }
        retireBroadcastAttempt(panel, attempt);
        attempt = broadcastAttempt(panel, submission, payload, fresh.retry_token);
      }
      retrying = attempt.uncertain;
      attempt.uncertain = true;
      dispatched = true;
      const response = await callMutation(() => panel._hass.callWS({
        type: WS_BROADCAST,
        action: "send",
        ...attempt.payload,
        ...(attempt.operationId ? {operation_id:attempt.operationId} : {}),
      }));
      const result = sameBroadcastPayload(draft, payload)
        ? acknowledgeBroadcast(panel, submission, message, draftRevision, response)
        : requireBroadcastAdmission(response);
      // A stale authentication cannot clear its retained draft. Keep new-send
      // confirmation coupled to it rather than silently rearming that message.
      if (authenticated()) retireBroadcastAttempt(panel, attempt);
      else attempt.blocked = true;
      release();
      if (await presentAcknowledgedMutation(panel, submission, "Broadcast queued", null, result)) {
        const visit = panel._loadToken;
        const current = () => authenticated() && panel.isConnected !== false
          && panel._viewKey() === "overview" && panel._loadToken === visit;
        if (current() && await loadBroadcast(panel, current) === null && current()) {
          panel._toast("Broadcast queued, but history could not be refreshed.", true);
        }
      }
    } catch (err) {
      if (attempt && dispatched) {
        if (["invalid_request", "broadcast_retry_capacity"].includes(err.code) || err.mutationOutcome === "rejected") {
          if (retrying) attempt.blocked = true;
          else retireBroadcastAttempt(panel, attempt);
        }
        else if (!attempt.operationId || ["broadcast_retry_expired", "broadcast_retry_uncertain"].includes(err.code)) attempt.blocked = true;
      }
      panel._toast(`Unable to send Broadcast: ${err.message || String(err)}`, true);
    } finally {
      release();
    }
  };
  root.querySelector("#broadcast-send")?.addEventListener("click", event => send(event));
  root.querySelector("#broadcast-retry-unchanged")?.addEventListener("click", event => send(event, true));
}

function bindBroadcastTargets(panel, root) {
  root.querySelectorAll("[data-broadcast-entity]").forEach((box) => box.addEventListener("change", (event) => {
    panel._broadcastSelected ||= new Set();
    if (event.target.checked) panel._broadcastSelected.add(event.target.dataset.broadcastEntity);
    else panel._broadcastSelected.delete(event.target.dataset.broadcastEntity);
    panel._broadcastDraftRevision = (panel._broadcastDraftRevision || 0) + 1;
    event.target.closest(".broadcast-target")?.classList.toggle("is-selected", event.target.checked);
  }));
}

function preserveBroadcastFocus(panel, host) {
  const active = panel.shadowRoot.activeElement;
  if (!active || !host.contains(active)) return () => {};
  const {id, name, value, selectionStart, selectionEnd, selectionDirection} = active;
  const satellite = active.dataset.broadcastEntity;
  return () => {
    if (host.contains(active)) return;
    const next = id ? panel.shadowRoot.getElementById(id)
      : [...host.querySelectorAll("input")].find(input => satellite
        ? input.dataset.broadcastEntity === satellite
        : input.name === name && input.value === value);
    const focus = next || host.querySelector("#broadcast-enabled")
      || panel.shadowRoot.querySelector('[data-overview-focus="refresh"]');
    focus?.focus({preventScroll: true});
    if (next && selectionStart != null) next.setSelectionRange(selectionStart, selectionEnd, selectionDirection);
  };
}

function showBroadcastReadError(panel, host) {
  const notice = host.querySelector?.("[data-broadcast-load-error]");
  if (!notice) return;
  const error = broadcastReadError(panel);
  notice.hidden = !error;
  notice.textContent = error?.message || "";
}

function renderBroadcastCard(panel, host, snapshot) {
  const restoreFocus = preserveBroadcastFocus(panel, host);
  const selector = "[data-broadcast-destination] .broadcast-settings[data-secondary]";
  const previousSettings = panel.shadowRoot.querySelector(selector);
  host.innerHTML = broadcastMarkup(panel, snapshot);
  const settings = panel.shadowRoot.querySelector(selector);
  if (settings) {
    settings.toggleAttribute("data-focused-view", true);
    settings.open = previousSettings?.hasAttribute("data-focused-view") && previousSettings.open;
  }
  bindBroadcastControls(panel, snapshot);
  showSettingsChange(panel, snapshot);
  showBroadcastReadError(panel, host);
  restoreFocus();
}

function reconcileBroadcastPoll(panel, host, previous, result) {
  if (previous.enabled !== result.enabled || previous.can_manage !== result.can_manage) {
    renderBroadcastCard(panel, host, result);
    return;
  }
  showSettingsChange(panel, result);
  showBroadcastReadError(panel, host);
  // A revalidated poll shares these objects and only renews the retry window.
  if (previous.catalog === result.catalog && previous.pending === result.pending
      && previous.history === result.history && previous.terminal_history === result.terminal_history
      && previous.builtin_voice_command === result.builtin_voice_command) return;
  const catalogChanged = JSON.stringify(previous.catalog) !== JSON.stringify(result.catalog);
  const historyChanged = JSON.stringify([previous.pending, previous.terminal_history ?? previous.history])
    !== JSON.stringify([result.pending, result.terminal_history ?? result.history]);
  const voicePillChanged = !result.can_manage && previous.builtin_voice_command !== result.builtin_voice_command;
  if (!catalogChanged && !historyChanged && !voicePillChanged) return;
  const template = host.ownerDocument.createElement("template");
  template.innerHTML = broadcastMarkup(panel, result);
  const replace = selector => {
    const fresh = template.content.querySelector(selector);
    if (fresh) host.querySelector(selector)?.replaceWith(fresh);
    return fresh;
  };
  if (historyChanged || catalogChanged) replace(".broadcast-history");
  if (voicePillChanged) replace('[data-broadcast-setting="voice"] .status-pill');
  if (catalogChanged) {
    const restoreFocus = preserveBroadcastFocus(panel, host);
    const targets = replace(".broadcast-target-section");
    if (targets) bindBroadcastTargets(panel, targets);
    const send = host.querySelector("#broadcast-send");
    if (send) send.disabled = !(result.catalog?.satellites || []).length || Boolean(panel._broadcastSending);
    restoreFocus();
  }
}

function applyBroadcastSnapshot(panel, snapshot, {authoritative = true} = {}) {
  if (panel._viewKey?.() !== "overview") return;
  const host = panel.shadowRoot.querySelector("#broadcast-card");
  if (!host) return;
  const previous = panel._eocBroadcastSnapshotIsCurrent?.() && panel._eocBroadcastSnapshot;
  if (authoritative) panel._eocBroadcastReadError = null;
  panel._eocBroadcastEpoch = (panel._eocBroadcastEpoch || 0) + 1;
  panel._eocBroadcastSnapshot = authoritative ? snapshot : {...snapshot, revision:""};
  panel._eocBroadcastSnapshotVisit = panel._loadToken;
  panel._eocBroadcastSnapshotIsCurrent = captureAuthentication(panel);
  updateBroadcastShortcut(panel, snapshot);
  if (previous && host.querySelector?.(".broadcast-history")) {
    reconcileBroadcastPoll(panel, host, previous, snapshot);
  } else renderBroadcastCard(panel, host, snapshot);
}

function syncBroadcastWatch(panel) {
  if (typeof document === "undefined") return;
  const snapshot = panel._eocBroadcastSnapshotIsCurrent?.() && panel._eocBroadcastSnapshot;
  watchBroadcastStatus(panel, snapshot, current => loadBroadcast(panel, current, {fromWatch:true}), {restart:true});
}

function applyBroadcastError(panel, err) {
  const host = panel.shadowRoot.querySelector("#broadcast-card");
  if (!host) return;
  const snapshot = panel._eocBroadcastSnapshotIsCurrent?.() && panel._eocBroadcastSnapshot;
  const prefix = snapshot ? "Broadcast information may be out of date" : "Unable to load Broadcast";
  panel._eocBroadcastReadError = {
    current:captureAuthentication(panel),
    failures:(broadcastReadError(panel)?.failures || 0) + 1,
    message:`${prefix}: ${err?.message || String(err)}`,
  };
  if (!host.querySelector?.("[data-broadcast-load-error]")) {
    if (snapshot) renderBroadcastCard(panel, host, snapshot);
    else host.innerHTML = '<div data-broadcast-load-error class="error" role="alert"></div>';
  }
  showBroadcastReadError(panel, host);
}

async function readBroadcast(panel, read, owns, {fromWatch = false, reconcileSettings = true} = {}) {
  if (fromWatch && panel._eocBroadcastReadInFlight?.current()) return;
  const authenticated = captureAuthentication(panel);
  const visit = panel._loadToken;
  const token = panel._eocBroadcastReadToken = (panel._eocBroadcastReadToken || 0) + 1;
  const current = () => authenticated() && owns() && panel.isConnected !== false
    && panel._viewKey?.() === "overview" && panel._loadToken === visit && panel._eocBroadcastReadToken === token;
  const inFlight = {current};
  panel._eocBroadcastReadInFlight = inFlight;
  const change = activeSettingsChange(panel);
  const reconcile = reconcileSettings && change?.uncertain;
  try {
    const snapshot = await read();
    if (!current()) return;
    if (typeof snapshot?.enabled !== "boolean" || !Array.isArray(snapshot.catalog?.satellites)) {
      throw Error("Home Assistant did not return a usable Broadcast snapshot.");
    }
    if (reconcile && activeSettingsChange(panel) === change && typeof snapshot[change.field] === "boolean") {
      settingsChanges.delete(panel);
    }
    applyBroadcastSnapshot(panel, snapshot);
    return snapshot;
  } catch (err) {
    if (!current()) return;
    applyBroadcastError(panel, err);
    return null;
  } finally {
    if (panel._eocBroadcastReadInFlight === inFlight) panel._eocBroadcastReadInFlight = null;
    if (!fromWatch && current()) syncBroadcastWatch(panel);
  }
}

function loadBroadcast(panel, owns = () => true, options) {
  const previous = options?.fromWatch && panel._eocBroadcastSnapshotIsCurrent?.() && panel._eocBroadcastSnapshot;
  const revision = previous?.revision || "";
  return readBroadcast(panel, async () => {
    const reply = await panel._hass.callWS({type:WS_BROADCAST, action:"snapshot", revision});
    return revision && reply?.unchanged === true && reply.revision === revision
      ? {...previous, retry_token:reply.retry_token} : reply;
  }, owns, options);
}

export function bindBroadcast(panel, broadcastPromise, owns = () => true) {
  ensureRouteStyle(panel);
  stopLiveStatus(panel, "broadcast");
  if (broadcastPromise === null) return loadBroadcast(panel, owns);
  return readBroadcast(panel, () => broadcastPromise,
    () => owns() && authenticationReadIsCurrent(broadcastPromise), {reconcileSettings:false});
}
