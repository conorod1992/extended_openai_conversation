import {captureAuthentication} from "./authentication-presentation.js";
import {capturePageRead, acceptPageRead, completePolicyResponse} from "./page-save-acknowledgement.js";
import {emptyGuestMetrics, initializePageDraft} from "./management-page-drafts.js";
import {same} from "./unsaved-state.js";

const watches = new WeakMap();
const paused = new WeakMap();
const deferred = new WeakMap();
const identityFor = (panel, view) => `${panel._data?.entry_id || ""}|${panel._agentId || ""}|${view}`;

export function stopLiveStatus(panel, key = null) {
  if (!key) paused.delete(panel);
  const entries = watches.get(panel);
  if (!entries) return;
  for (const [name, watch] of entries) {
    if (key && name !== key) continue;
    clearTimeout(watch.timer);
    watch.visibility?.abort();
    watch.stopped = true;
    entries.delete(name);
  }
}

export function pauseLiveStatus(panel) {
  const entries = watches.get(panel);
  if (!entries?.size) return;
  const remaining = [...entries].map(([key, watch]) => ({key, userId:watch.userId, identity:watch.identity,
    options:{...watch.options, maxRefreshes:watch.options.maxRefreshes - watch.attempts}}));
  stopLiveStatus(panel);
  paused.set(panel, remaining);
}

export function resumeLiveStatus(panel) {
  if (panel._eocPresentationBlocked) return;
  const remaining = paused.get(panel);
  paused.delete(panel);
  for (const watch of remaining || []) {
    if (watch.userId === panel.hass?.user?.id && watch.identity === identityFor(panel, panel._viewKey?.())
        && watch.options.maxRefreshes > 0) watchLiveStatus(panel, watch.key, watch.options);
  }
}

export function watchLiveStatus(panel, key, {view, delay, refresh, boundary, maxRefreshes = Infinity}) {
  let entries = watches.get(panel);
  if (!entries) watches.set(panel, entries = new Map());
  const identity = identityFor(panel, view);
  const existing = entries.get(key);
  if (existing?.identity === identity && existing.options.boundary === boundary
      && !existing.stopped && existing.authCurrent()) return;
  stopLiveStatus(panel, key);
  const watch = {identity, userId:panel.hass?.user?.id, options:{view, delay, refresh, boundary, maxRefreshes},
    stopped:false, timer:null, attempts:0, authCurrent:captureAuthentication(panel)};
  entries.set(key, watch);
  const stop = () => {
    if (entries.get(key) === watch) stopLiveStatus(panel, key);
    else {clearTimeout(watch.timer);watch.stopped = true;}
  };
  const current = () => !watch.stopped && watch.authCurrent() && panel.isConnected !== false
    && panel._viewKey?.() === view
    && identityFor(panel, view) === identity;
  let crossed = false;
  const schedule = () => {
    if (!current() || watch.attempts >= maxRefreshes) return stop();
    // A boundary watch follows the accepted snapshot, even when its deadline
    // passed during a delayed response. Retry an overdue timestamp only once.
    const milliseconds = boundary !== undefined
      ? boundaryDelay(boundary, !crossed)
      : typeof delay === "function" ? delay() : delay;
    if (milliseconds == null) return stop();
    const tick = async () => {
      watch.visibility?.abort();
      if (!current()) return stop();
      if (globalThis.document?.hidden) {
        if (boundary === undefined) return schedule();
        watch.visibility = new AbortController();
        document.addEventListener("visibilitychange", tick, {signal:watch.visibility.signal});
        return;
      }
      // The response can arrive after expiry with facts read before expiry.
      // Only a read started after the boundary counts as a catch-up.
      if (boundary != null) crossed = Date.now() >= Date.parse(boundary);
      watch.attempts++;
      try { await refresh(current); }
      catch (_err) { /* A transient read failure must not invalidate the user's draft. */ }
      schedule();
    };
    watch.timer = setTimeout(tick, Math.max(200, milliseconds));
  };
  schedule();
}

export function boundaryDelay(value, catchUp = false) {
  const remaining = Date.parse(value || "") - Date.now();
  return Number.isFinite(remaining) && (remaining > 0 || catchUp)
    ? Math.min(60000, Math.max(0, remaining) + 200) : 60000;
}

function refreshEditor(panel, current) {
  const root = panel.shadowRoot;
  const editing = () => root.activeElement?.matches("input,select,textarea,ha-selector,ha-entity-picker");
  if (!editing()) return panel._render();
  if (deferred.get(panel)?.()) return;
  deferred.set(panel, current);
  const end = () => requestAnimationFrame(() => {
    if (current() && editing()) return;
    root.removeEventListener("focusout", end);
    if (deferred.get(panel) !== current) return;
    deferred.delete(panel);
    if (current()) panel._render();
  });
  root.addEventListener("focusout", end);
}

export function watchTimedFeatureStatus(panel, feature) {
  const view = panel._viewKey?.();
  if (!["capabilities/guest-mode", "capabilities/quiet-hours"].includes(view)) return;
  const guest = view === "capabilities/guest-mode";
  watchLiveStatus(panel, "timed-feature", {
    view,
    delay: () => guest
      ? boundaryDelay(panel._result?.status?.scheduled ? panel._result.status.active_from : panel._result?.status?.active_until)
      : boundaryDelay(panel._result?.period_ends_at),
    refresh: async (current) => {
      const previous = panel._result, read = capturePageRead(panel, view);
      const pending = () => panel._guestOperation || panel._unsavedState?.scopes.get(view)?.pending;
      if (pending()) return;
      const publishGuestUnavailable = () => {
        const mounted = panel._result;
        if (!current() || pending() || panel._loadToken !== read.visit || mounted?.status !== previous?.status) return;
        const status = {...previous?.status, state:"unavailable", currently_active:null};
        panel._result = {...mounted, status, pipeline_conflict_check:false, pipeline_conflicts:[], ...emptyGuestMetrics};
        const agent = panel._selectedAgent?.();
        if (agent) agent.guest_mode = status;
        feature?.refreshTimedStatus(panel);
      };
      let fresh;
      try {
        fresh = await panel._call(guest ? "guest_mode" : "quiet_hours", "get");
      } catch (error) {
        if (!guest) {
          if (current() && !pending() && panel._result === previous) {
            panel._result = {...previous, live_status_unavailable:true};
            feature?.refreshTimedStatus(panel);
          }
          return;
        }
        publishGuestUnavailable();
        return;
      }
      if (!current() || pending() || panel._result !== previous) return;
      if (guest && (!completePolicyResponse(fresh, true) || typeof fresh?.status?.state !== "string"
          || fresh.status.state === "unavailable")) {
        publishGuestUnavailable();
        return;
      }
      let policy = null;
      if (guest && (panel._data?.is_admin || fresh.status?.currently_active || fresh.status?.state?.startsWith("active"))) {
        const detail = await panel._call("guest_mode", "policy").catch(() => null);
        if (!current() || pending() || panel._result !== previous) return;
        if (detail?.revision === fresh.revision) policy = detail;
      }
      const result = guest ? {...previous, policy_repair:[], pipeline_conflicts:[], pipeline_conflict_check:false, ...fresh,
        ...emptyGuestMetrics, ...policy, revision:fresh.revision} : fresh;
      if (!acceptPageRead(panel, result, read, {publish:true})) return;
      if (guest) {
        const agent = panel._selectedAgent?.();
        if (agent) agent.guest_mode = result.status;
      }
      const draft = guest ? "_guestDraft" : "_quietHoursDraft";
      const before = panel[draft];
      initializePageDraft(panel);
      feature?.refreshTimedStatus(panel);
      const remount = feature?.timedStructure
        ? !same(feature.timedStructure(previous), feature.timedStructure(result))
        : !same(before, panel[draft]) || previous?.legacy_policy !== result.legacy_policy
          || !same(previous?.policy_repair || [], result.policy_repair || []);
      if (remount && result.available === false) panel._render();
      else if (remount) {
        refreshEditor(panel, () => current() && panel._loadToken === read.visit
          && panel._cacheGeneration === read.generation);
      }
    },
  });
}
