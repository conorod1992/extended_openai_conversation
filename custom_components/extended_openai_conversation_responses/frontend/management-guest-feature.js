import {GUEST_EXCLUSION_KEYS, guestSwitch, renderGuestWebSearchSetting} from "./guest-mode-ui.js";
import {formatUsageNumber} from "./usage-format.js";
import {captureConfigurationDraftOwner, captureConfigurationOwner, configurationSubmissionIsCurrent, requireMutationAcknowledgement} from "./configuration-acknowledgement.js";
import {clone, same, mergeAcknowledgedDraft} from "./unsaved-state.js";
import {guestPolicyMetrics, guestPolicyNeedsReview, pageCoordinator, paintGuestPolicy} from "./management-page-drafts.js";
import {reviewRecoveredScope, scopeNeedsRecoveryReview} from "./management-state-safety.js";
import {guestIntervalUtc, guestIntervalWallTime} from "./schedule-time.js";

const GUEST_VIEW = "capabilities/guest-mode";
const intervalLabel = (label, local) => local === null ? `${label} (UTC)` : label;
const intervalValues = (panel, status, retainedEnd = "") => ({
  start:guestIntervalWallTime(status, "active_from", value => panel._dateTimeLocal(value)),
  end:status.indefinite ? retainedEnd : guestIntervalWallTime(status, "active_until", value => panel._dateTimeLocal(value)),
  indefinite:Boolean(status.indefinite),
});
const intervalDirty = state => !same(state.values, state.baseline)
  || Boolean(state.uncertainSubmission && !same(state.values, state.uncertainSubmission));
const completeInterval = status => ["active_from", "active_until", "indefinite"].every(key => Object.hasOwn(status || {}, key));
const clearSubmission = state => {state.uncertainSubmission = null;state.adoptUnchangedRead = false;state.submissionImplicitStart = false;};

function adoptIntervalTimestamps(state, status, saved) {
  const displayed = {...state.timestampStatus};
  for (const [key, field] of [["start", "active_from"], ["end", "active_until"]]) {
    if (state.values[key] === saved[key] && (key !== "end" || !status.indefinite)) {
      displayed[field] = status[field];
      displayed[`${field}_local`] = status[`${field}_local`];
      displayed[`${field}_utc`] = status[`${field}_utc`];
    }
  }
  state.timestampStatus = displayed;
}

function reconcileIntervalRead(panel, state, status) {
  if (panel._guestIntervalDraft !== state || !configurationSubmissionIsCurrent(panel, state.owner)
      || panel._guestOperation || !completeInterval(status)) return;
  const current = clone(state.values), submitted = state.uncertainSubmission;
  const saved = intervalValues(panel, status, (submitted || current).end);
  if (!submitted) {
    if (intervalDirty(state) || state.recoveryIntent) return;
    state.values = clone(saved);
  } else {
    // Confirmed partial replies and Discard can normalize untouched inputs. A
    // lost reply may not have committed: explicit inputs remain intent, including
    // a later submission reverting an earlier unresolved write.
    state.values = state.adoptUnchangedRead ? mergeAcknowledgedDraft(current, submitted, saved) : clone(current);
    if (!state.adoptUnchangedRead && state.submissionImplicitStart && current.start === submitted.start) state.values.start = saved.start;
    clearSubmission(state);
  }
  state.baseline = saved;
  adoptIntervalTimestamps(state, status, saved);
  // Timed reads avoid rebuilding the editor. Update only inputs which still
  // show the values used by this reconciliation, preserving newer DOM input.
  for (const [id, key, property] of [["guest-start", "start", "value"], ["guest-end", "end", "value"], ["guest-indefinite", "indefinite", "checked"]]) {
    const control = panel.shadowRoot?.querySelector?.(`#${id}`);
    if (control?.[property] === current[key]) control[property] = state.values[key];
  }
  for (const [key, label, field] of [["start", "Starts", "active_from_local"], ["end", "Ends", "active_until_local"]]) {
    const control = panel.shadowRoot?.querySelector?.(`[data-guest-${key}-label]`);
    if (control && state.values[key] === saved[key]) control.textContent = intervalLabel(label, status[field]);
  }
  const end = panel.shadowRoot?.querySelector?.("#guest-end");
  if (end && panel.shadowRoot?.querySelector?.("#guest-indefinite")?.checked === state.values.indefinite) end.disabled = state.values.indefinite;
}

function intervalState(panel, status = panel._result?.status || {}) {
  let state = panel._guestIntervalDraft;
  const owner = captureConfigurationDraftOwner(panel);
  // An explicitly retired assistant draft cannot return. A temporary identity
  // transition keeps its authored values private until the same owner returns.
  if (state && ["agentId", "entryId", "draftGeneration"].some(key => state.owner[key] !== owner[key])) state = null;
  if (state && state.owner.userId == null && owner.userId != null) state.owner.userId = owner.userId;
  if (state && !configurationSubmissionIsCurrent(panel, state.owner)) return null;
  if (!state) {
    const baseline = intervalValues(panel, status);
    state = {owner, baseline, values:clone(baseline), timestampStatus:status};
    panel._guestIntervalDraft = state;
    const current = () => panel._guestIntervalDraft === state && configurationSubmissionIsCurrent(panel, state.owner);
    pageCoordinator(panel).register("guest-interval", {
      isCurrent:current, read:() => state.values,
      captureRead:() => state.uncertainSubmission,
      reconcileRead:(status, evidence) => {
        if (evidence === state.uncertainSubmission) reconcileIntervalRead(panel, state, status);
      },
      needsRead:() => current() && Boolean(state.uncertainSubmission),
      get baseline() {return state.baseline;},
      dirty:() => current() && intervalDirty(state),
      hasRecoveryIntent:() => current() && Boolean(state.recoveryIntent),
      settleRecoveryIntent:() => {
        if (!current() || !state.recoveryIntent) return;
        const saved = panel._result?.status;
        if (!intervalDirty(state)) {
          if (!["active_from", "active_until", "indefinite"].every(key => Object.hasOwn(saved || {}, key))) return;
          state.baseline = intervalValues(panel, saved, state.baseline.end);
          adoptIntervalTimestamps(state, saved, state.baseline);
        }
        state.recoveryIntent = false;
      },
      get pending() { return current() && Boolean(panel._guestOperation); },
      owns:destination => Boolean(destination) && current(),
      destinations:() => [GUEST_VIEW],
      discard:() => {
        if (!current()) return;
        const saved = panel._result?.status;
        if (completeInterval(saved)) state.baseline = intervalValues(panel, saved, state.baseline.end);
        state.values = clone(state.baseline);
        if (completeInterval(saved)) adoptIntervalTimestamps(state, saved, state.baseline);
        // Discard authoring, not the read needed to learn what the write did.
        if (state.uncertainSubmission) {
          state.uncertainSubmission = clone(state.baseline);
          state.adoptUnchangedRead = true;
        }
        state.recoveryIntent = false;
      },
      restore:(target, retry) => {
        const targetOwner = captureConfigurationDraftOwner(target);
        if (!current() || target._viewKey?.() !== GUEST_VIEW || !target._data?.is_admin
            || ["agentId", "entryId", "userId"].some(key => state.owner[key] !== targetOwner[key])) return;
        const destination = intervalState(target);
        if (!destination) return;
        if (intervalDirty(destination) || destination.recoveryIntent || scopeNeedsRecoveryReview(pageCoordinator(panel).scopes.get("guest-interval"))) {
          reviewRecoveredScope(target, panel, "guest-interval", "Guest Mode interval", retry);
          return;
        }
        destination.baseline = clone(state.baseline);
        destination.values = clone(state.values);
        destination.timestampStatus = clone(state.timestampStatus);
        destination.uncertainSubmission = clone(state.uncertainSubmission);
        destination.adoptUnchangedRead = state.adoptUnchangedRead;
        destination.submissionImplicitStart = state.submissionImplicitStart;
        destination.recoveryIntent = state.recoveryIntent;
        state.values = clone(state.baseline);
        clearSubmission(state);
        state.recoveryIntent = false;
        target._render();
      },
    });
  } else if (!intervalDirty(state) && !state.recoveryIntent && !state.uncertainSubmission && completeInterval(status)) {
    state.baseline = intervalValues(panel, status, state.values.end);
    state.values = clone(state.baseline);
    adoptIntervalTimestamps(state, status, state.baseline);
  }
  return state;
}

export function captureGuestInterval(panel, field = null) {
  const state = intervalState(panel);
  const root = panel.shadowRoot;
  if (!state || !root.querySelector("#guest-start")) return null;
  state.values = {start:root.querySelector("#guest-start").value, end:root.querySelector("#guest-end").value, indefinite:root.querySelector("#guest-indefinite").checked};
  // An explicit reaffirmation can equal the saved value while competing with a
  // retained editor. Keep that decision available without inventing a save.
  const retained = pageCoordinator(panel).scopes.get("retained-drafts");
  if (field && (retained?.dirty() || retained?.pending)) state.recoveryIntent = true;
  return {state, values:clone(state.values)};
}

export function guestIntervalUpdatePayload(panel, submission, now) {
  const root = panel.shadowRoot;
  const indefinite = root.querySelector("#guest-indefinite")?.checked ?? true;
  const startInput = root.querySelector("#guest-start");
  const endInput = root.querySelector("#guest-end");
  // Omission asks the backend to start now, independently of browser time.
  const start = now ? undefined : startInput?.value;
  const end = endInput?.value;
  if (!now && startInput?.validity?.badInput) {
    startInput.focus();
    throw new Error("Complete the start time or leave it empty to start now.");
  }
  if (!indefinite && (!end || !endInput.checkValidity())) {
    throw new Error("Choose an end time or select Remain active indefinitely.");
  }
  const displayed = submission.state.timestampStatus || panel._result?.status || {};
  const localTimes = {};
  const instant = (field, value) => {
    const original = displayed[field];
    if (original && value === guestIntervalWallTime(displayed, field, value => panel._dateTimeLocal(value))) return original;
    if (displayed[`${field}_local`] === null) return `${value}Z`;
    localTimes[field] = value;
    return value;
  };
  submission.implicitStart = now || !start;
  return {
    ...(start ? {active_from: instant("active_from", start)} : {}),
    ...(!indefinite && end ? {active_until: instant("active_until", end)} : {}),
    indefinite,
    local_times: localTimes,
  };
}

export function acknowledgeGuestInterval(panel, submission, status) {
  const state = submission?.state;
  if (!state || panel._guestIntervalDraft !== state || !configurationSubmissionIsCurrent(panel, state.owner)) return;
  // Older/partial replies can confirm an action without supplying an interval.
  // Missing fields must not canonicalize authored values to empty or false.
  if (!completeInterval(status)) {
    state.uncertainSubmission = clone(submission.values);
    state.adoptUnchangedRead = true;
    state.submissionImplicitStart = Boolean(submission.implicitStart);
    return;
  }
  // An indefinite interval does not submit Ends. Keep that inactive input so
  // toggling indefinite off does not silently erase an authored finite end.
  const saved = intervalValues(panel, status, submission.values.end);
  state.values = mergeAcknowledgedDraft(state.values, submission.values, saved);
  state.baseline = saved;
  adoptIntervalTimestamps(state, status, saved);
  clearSubmission(state);
}

export function retainUncertainGuestInterval(panel, submission, error) {
  // Record evidence on its original private draft even across an authentication
  // transition. This neither presents a result nor authorizes another owner.
  if (error?.mutationOutcome === "uncertain" && submission?.state === panel._guestIntervalDraft) {
    submission.state.uncertainSubmission = clone(submission.values);
    submission.state.adoptUnchangedRead = false;
    submission.state.submissionImplicitStart = Boolean(submission.implicitStart);
  }
}

export function bindGuestInterval(panel) {
  refreshTimedStatus(panel);
  for (const id of ["guest-start", "guest-end", "guest-indefinite"]) {
    const control = panel.shadowRoot.querySelector(`#${id}`);
    for (const type of ["input", "change"]) control?.addEventListener(type, () => captureGuestInterval(panel, id));
  }
}

export function disableGuestMode(panel) {
  return panel._runGuestOperation(async release => {
    const agentId = panel._agentId;
    const owner = panel._retainedMutationOwner();
    const submission = captureConfigurationOwner(panel);
    if (!await panel._confirm("End Guest Mode?", "End the active interval or cancel the future schedule.", "End Guest Mode")) return;
    if (!configurationSubmissionIsCurrent(panel, submission) || !panel._ownsRetainedMutation(owner)) return;
    try {
      const result = await panel._call("guest_mode", "disable");
      requireMutationAcknowledgement(result?.status && typeof result.status.state === "string", "ending Guest Mode");
      release();
      await panel._presentGuestModeAcknowledgement(agentId, submission, "Guest Mode ended", result);
    } catch (err) {
      if (!configurationSubmissionIsCurrent(panel, submission)) return;
      const outcome = err?.mutationOutcome;
      if (outcome === "committed" || outcome === "uncertain") {
        panel._toast(outcome === "committed" ? err.message : "Guest Mode end unconfirmed. Checking saved status…", true);
        await panel._recoverSavedGuestSchedule(agentId, submission);
      } else panel._toast(`Unable to end Guest Mode: ${err.message || String(err)}`, true);
    }
  });
}

function intervalSummary(panel, status, state) {
  if (status.state === "unavailable") return "Status unavailable · Current interval unknown";
  const date = key => {
    if (status[`${key}_local`] === null) {
      const utc = guestIntervalUtc(status, key);
      return utc ? `${utc.replace("T", " ")} UTC` : status[key];
    }
    return status[`${key}_local`]?.replace("T", " ") || panel._formatDate(status[key]);
  };
  const interval = status.active_from ? "Starts " + date("active_from")
    + (status.active_until ? " · Ends " + date("active_until") : " · No expiry") : "No interval configured";
  return panel._titleCase(state) + " · " + interval;
}

function guestActivationActions(status) {
  const unknown = status.state === "unavailable";
  const hasInterval = unknown || status.currently_active || status.scheduled || status.active_from || status.active_until;
  const update = `<button type="button" ${hasInterval ? "" : 'class="secondary" '}id="guest-update">Update interval</button>`;
  const now = `<button type="button" ${hasInterval ? 'class="secondary" ' : ""}id="guest-now">Activate now</button>`;
  return hasInterval ? update + now + `<button type="button" class="danger secondary-danger" id="guest-disable">${unknown ? "End or cancel Guest Mode" : status.scheduled ? "Cancel schedule" : "End Guest Mode"}</button>` : now + update;
}

export function refreshTimedStatus(panel) {
  const status = panel._result?.status || {}, root = panel.shadowRoot;
  paintGuestPolicy(panel, Boolean(panel._eocGuestPolicyRefresh));
  const notice = root.querySelector("[data-guest-pipelines]");
  if (notice) {
    const markup = pipelineNotice(panel);
    if (notice.innerHTML !== markup) notice.innerHTML = markup;
  }
  const label = root.querySelector("[data-guest-live-status]");
  if (label) label.textContent = intervalSummary(panel, status, String(status.state || "inactive").replaceAll("_", " "));
  const actions = root.querySelector("[data-guest-actions]");
  if (!actions) return;
  const html = guestActivationActions(status);
  if (actions.innerHTML !== html) {
    const focused = actions.contains(root.activeElement) ? root.activeElement.id : null;
    actions.innerHTML = html;
    if (focused) actions.querySelector("#" + focused)?.focus({preventScroll:true});
  }
  actions.querySelector("#guest-update").onclick = () => panel._updateGuestMode(false);
  actions.querySelector("#guest-now").onclick = () => panel._updateGuestMode(true);
  const end = actions.querySelector("#guest-disable");
  if (end) end.onclick = () => panel._disableGuestMode();
}

export function warnAboutGuestBroadening(panel, baseline) {
  const notice = panel.shadowRoot?.querySelector("[data-guest-broadening]");
  const draft = panel._guestDraft;
  if (!notice || !draft) return;
  const excludes = (config, prefix) => GUEST_EXCLUSION_KEYS.some(key => key.startsWith(prefix) && config[key]?.length);
  notice.hidden = !((excludes(baseline, "guest_excluded") && !excludes(draft, "guest_excluded"))
    || (baseline.guest_separate_control_restrictions && excludes(baseline, "guest_control")
      && (!draft.guest_separate_control_restrictions || !excludes(draft, "guest_control")))
    || ["guest_knowledge_policy", "guest_function_policy", "guest_shared_memory_policy"].some(
      key => draft[key] !== baseline[key] && ["on", "read_write"].includes(draft[key]))
    || draft.guest_web_search && !baseline.guest_web_search);
}

function pipelineNotice(panel) {
  if (!panel._data?.is_admin) return "";
  const conflicts = (panel._result?.pipeline_conflicts || []).map(({name}) => panel._e(name));
  return conflicts.length
    ? `<section class="notice warning" aria-label="Assist pipeline warning"><strong>Home Assistant can handle commands before Guest Mode</strong><p><strong>Prefer handling commands locally</strong> is on for ${conflicts.join(", ")}. Turn it off for pipelines that rely on Guest Mode. Home Assistant evaluates sentence triggers separately.</p>${panel._result?.pipeline_conflict_check !== true ? "<p>Other Assist pipelines could not be checked. Verify their local handling settings as well.</p>" : ""}</section>`
    : panel._result?.pipeline_conflict_check === true
      ? '<p class="help">No Assist pipeline conflicts found. Guest Mode applies to requests that reach Extended OpenAI.</p>'
      : '<p class="help">Assist pipelines could not be checked. Verify that Prefer handling commands locally is off for pipelines that rely on Guest Mode.</p>';
}

export function guestMode(panel) {
  const status = panel._result?.status || {};
  const state = String(status.state || "inactive").replaceAll("_", " ");
  const warning = panel._data?.is_admin ? `<div data-guest-pipelines role="status">${pipelineNotice(panel)}</div>` : "";
  return `<section class="page-intro guest-intro"><h1>Guest Mode</h1><button type="button" class="guide-topic-link guide-link" data-guide-topic="guest-mode">Learn about Guest Mode</button></section>${warning}${guestPolicyView(panel, status, state)}`;
}

function guestPolicyView(panel, status, state) {
  const config = panel._guestDraft || panel._result?.config || {};
  const draft = intervalState(panel, status);
  const interval = draft?.values || intervalValues(panel, status);
  const displayed = draft?.timestampStatus || status;
  const startLabel = intervalLabel("Starts", displayed.active_from_local);
  const endLabel = intervalLabel("Ends", displayed.active_until_local);
  const selector = (key, type, label) => type === "knowledge" && panel._result?.knowledge_catalogue_unavailable
    ? '<p class="notice warning">Knowledge choices unavailable. Saved selections are kept.</p>'
    : `<label class="setting"><span>${label}</span><ha-selector data-guest-key="${key}" data-guest-selector="${type}"></ha-selector></label>`;
  const manager = (key, type, label, description) => `<details class="guest-manager eoc-details-base"><summary><span><strong>${label}</strong><small>${formatUsageNumber((config[key] || []).length)} excluded · ${description}</small></span><span class="manage-label">Manage</span></summary><div class="guest-manager-body">${selector(key,type,`Choose ${label.toLowerCase()}`)}</div></details>`;
  const mode = (key, label, values) => `<label>${label}<select data-guest-mode="${key}">${values.map(([value,text]) => `<option value="${value}" ${config[key] === value ? "selected" : ""}>${text}</option>`).join("")}</select></label>`;
  const {legacy_policy, migration_notice, policy_repair, policy} = panel._result || {};
  const review = guestPolicyNeedsReview(panel._result);
  const canEditPolicy = panel._data?.is_admin && (!review || panel._guestMigrationReview);
  const assistantPermission = canEditPolicy ? `<details class="guest-advanced eoc-details-base"><summary>Assistant activation permission</summary>${guestSwitch("guest-controls-enabled", "Allow the assistant to activate Guest Mode", config.guest_mode_enabled)}<p class="help">Existing intervals stay in effect.</p></details>` : "";
  const activation = `<section class="content-card"><div class="section-heading"><div><h2>Guest Mode activation</h2><p class="meta" data-guest-live-status>${panel._e(intervalSummary(panel, status, state))}</p><p>The assistant can only activate or extend Guest Mode. Admins and automations can change or end it.</p></div></div>${panel._data?.is_admin ? `<div class="form-grid"><label><span data-guest-start-label>${startLabel}</span><input id="guest-start" type="datetime-local" value="${panel._e(interval.start)}"></label><label><span data-guest-end-label>${endLabel}</span><input id="guest-end" type="datetime-local" value="${panel._e(interval.end)}" ${interval.indefinite ? "disabled" : ""}></label></div>${guestSwitch("guest-indefinite", "Remain active indefinitely", interval.indefinite)}<div class="section-actions" data-guest-actions>${guestActivationActions(status)}</div>` : ""}${assistantPermission}</section>`;
  const baseSelectors = `${manager("guest_excluded_labels","label","Labels","Group exclusions")}${manager("guest_excluded_areas","area","Areas","Hide by area")}${manager("guest_excluded_domains","domain","Domains","Hide types such as cameras")}${manager("guest_excluded_entities","entity","Individual entities","Hide by entity")}`;
  const controlSelectors = `${manager("guest_control_excluded_labels","label","Labels","Read-only by label")}${manager("guest_control_excluded_areas","area","Areas","Read-only by area")}${manager("guest_control_excluded_domains","domain","Domains","Read-only by domain")}${manager("guest_control_excluded_entities","entity","Individual entities","Read-only by entity")}`;
  const reviewNotice = panel._data?.is_admin && review ? `<section class="notice warning legacy-migration"><strong>${legacy_policy ? "Previous Guest Mode settings found" : "Guest policy needs repair"}</strong><p>${panel._e(legacy_policy ? migration_notice || "The old allow-list remains enforced until you save. Exclusions can allow entities exposed to Assist in the future." : `Guest access is blocked. Replace ${policy_repair.map(key => key.slice(6).replaceAll("_", " ")).join(", ")}.`)}</p>${panel._guestMigrationReview ? "" : `<div class="section-actions"><button type="button" id="guest-review-converted">${legacy_policy ? "Review converted settings" : "Review repair"}</button>${legacy_policy ? '<button type="button" class="secondary" id="guest-start-fresh">Start fresh</button>' : ""}</div>`}</section>` : "";
  const editor = canEditPolicy ? `<section class="content-card"><div class="section-heading"><div><h2>Home Assistant exclusions</h2><p>Guests can use exposed entities unless excluded.</p></div></div><p class="help"><strong>Tip:</strong> Use a shared label such as <code>Guest restricted</code> for sensitive entities.</p><div class="guest-managers">${baseSelectors}</div><details class="guest-advanced eoc-details-base" data-keep-disclosure="guest-advanced"><summary>Advanced</summary>${guestSwitch("guest-separate-control", "Make some visible entities read-only", config.guest_separate_control_restrictions)}<p class="help">With this off, visible entities can still be controlled.</p>${config.guest_separate_control_restrictions ? `<div class="guest-managers">${controlSelectors}</div>` : ""}</details></section><section class="content-card"><div class="section-heading"><div><h2>Guest capabilities</h2><p>Personal memory and owner conversation archives are always unavailable.</p></div></div><div class="form-grid">${mode("guest_knowledge_policy","Allow Knowledge Library reads",[["off","Off"],["on","On"],["custom","Custom"]])}${mode("guest_function_policy","Allow custom functions",[["off","Off"],["on","On"],["custom","Custom"]])}${mode("guest_shared_memory_policy","Shared household memory",[["off","Off"],["read_only","Read only"],["read_write","Read & write"]])}</div>${config.guest_knowledge_policy === "on" ? `<p class="help">Includes future Knowledge sources. Choose Custom for a fixed list.</p>` : ""}${config.guest_function_policy === "on" ? `<p class="help">Includes future eligible functions. Choose Custom for a fixed list.</p>` : ""}${config.guest_knowledge_policy === "custom" ? selector("guest_knowledge_source_ids","knowledge","Allowed Knowledge sources") : ""}${config.guest_function_policy === "custom" ? `${selector("guest_allowed_function_names","function","Allowed functions")}${selector("guest_allowed_group_ids","group","Allowed Function Groups")}` : ""}${renderGuestWebSearchSetting(config)}</section>` : "";
  const detailsState = panel._result?.loading?.details ? `<p class="help" role="status">Loading Guest capability details…</p>` : (panel._result?.load_errors || []).some((issue) => issue.key === "details") ? `<div class="notice warning"><strong>Guest details unavailable</strong><p>Reload to retry.</p></div>` : "";
  const content = `${activation}${detailsState}<p class="meta" data-guest-policy-label></p><section class="metric-grid compact" data-guest-policy-metrics>${guestPolicyMetrics(panel, status.state === "unavailable" ? null : policy)}</section>${reviewNotice}${canEditPolicy ? '<p class="notice warning" data-guest-broadening hidden>Saving this draft broadens Guest access.</p><p class="notice warning" data-guest-unresolved hidden></p>' : ""}${editor}<section class="notice"><strong>Voice and model safety</strong><p>New Guest Mode restrictions apply immediately to actions. Information already sent to the AI for the current response cannot be taken back.</p><p><strong>Capability safety</strong> · Capabilities with unrestricted side effects are unavailable.</p></section>`;
  return content;
}
