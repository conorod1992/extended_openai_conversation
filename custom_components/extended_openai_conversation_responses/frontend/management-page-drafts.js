import {saveConfiguration, synchronizePersistedConfigurationFields} from "./management-actions.js";
import {processMutationResponse, requireMutationAcknowledgement, captureConfigurationDraftOwner, captureConfigurationOwner, captureConfigurationSubmission, configurationSubmissionIsCurrent, presentAcknowledgedMutation, discardConfigurationDraft} from "./configuration-acknowledgement.js";
import {formatWordingAlternatives, parseWordingAlternatives} from "./wording-alternatives.js";
import {enhancementChanged} from "./management-enhancement-state.js";
import {completePolicyResponse, retainPageSaveAcknowledgement, hasPendingPageSaveRead, PAGE_SAVE_READ_EVENT, PAGE_SAVE_READ_MESSAGE} from "./page-save-acknowledgement.js";
import {UnsavedState, clone, same, mergeAcknowledgedDraft, draftScope, saveBarMarkup} from "./unsaved-state.js";
import {NAVIGATION} from "./frontend-navigation.js";
import {getRouteFeature} from "./management-route.js";

const GUEST = "capabilities/guest-mode";
const QUIET = "capabilities/quiet-hours";
const RULES = "capabilities/request-rules";
const settings = (result) => ({defaults: clone(result.defaults || {}), wording_groups: clone(result.wording_groups || [])});
export const guestPolicyNeedsReview = result => result?.legacy_policy || result?.policy_repair?.length;
export const emptyGuestMetrics = {policy:null, policy_preview:false, unresolved_exclusions:[]};

export function guestDetailsForStatus(panel, status, details) {
  if (panel._result?.status === status && status?.state !== "unavailable") return details;
  const {policy, policy_preview, unresolved_exclusions} = panel._result || {};
  return {...details, policy, policy_preview, unresolved_exclusions};
}

export function pageCoordinator(panel) {
  if (!panel._unsavedState) panel._unsavedState = new UnsavedState();
  const state = panel._unsavedState;
  if (!state.scopes.has("configuration")) state.register("configuration", {
    dirty: () => Boolean(panel._configDirty),
    get pending() { return Boolean(panel._configurationSaving); },
    save: () => saveConfiguration(panel, panel.shadowRoot?.querySelector("#save-config")),
    destinations: () => [...(panel._configurationDirtyDestinations?.() || [])],
    // The selected agent owns this draft. A view change within the management
    // frontend does not change that owner; null represents leaving the frontend
    // or switching agents and must still pass the discard guard.
    owns: (destination) => {
      const [page, section] = destination?.split("/") || [];
      const route = NAVIGATION.find((item) => item.id === page);
      return Boolean(route && (!section || route.sections.some((item) => item.id === section))
        && panel._draftAgentId === panel._agentId);
    },
    discard: () => discardConfigurationDraft(panel),
  });
  return state;
}

export function currentPageScope(panel) {
  return pageCoordinator(panel).scopes.get(panel._viewKey?.());
}

export function acknowledgeGuestConfigurationRevision(panel, submission, revision) {
  const scope = panel._unsavedState?.scopes.get(GUEST);
  if (!scope?.isCurrent() || scope.pending || scope.uncertainSubmission || scope.acknowledgedSave?.owns()
      || !revision || panel._configData?.revision !== revision
      || scope.revision !== submission.revision || scope.result?.revision !== submission.revision
      || submission.fields.some(key => Object.hasOwn(scope.baseline, key))) return;
  // Both editors CAS against the same configuration. The accepted Assistant
  // write proves this Guest baseline is still current and did not change it.
  scope.revision = revision;
  scope.result = {...scope.result, revision};
  if (panel._viewKey?.() === GUEST && panel._result?.revision === submission.revision) {
    panel._result = {...panel._result, revision};
    const refresh = panel._eocGuestPolicyRefresh;
    if (refresh?.scope === scope && refresh.token === panel._loadToken && refresh.revision === submission.revision) {
      refreshSavedGuestPolicy(panel, scope, {submission, token:refresh.token, generation:panel._cacheGeneration, revision});
    }
  }
}

export function initializePageDraft(panel) {
  const state = pageCoordinator(panel), view = panel._viewKey?.(), result = panel._result;
  if (![GUEST, QUIET, RULES].includes(view) || !result || panel._busy || panel._error) return;
  const existing = state.scopes.get(view);
  if (view !== RULES && !completePolicyResponse(result,
    view === GUEST || Boolean(existing?.isCurrent?.() && existing.revision != null),
    view === QUIET && existing?.isCurrent?.() ? existing.baseline : null)) return;
  if (view === GUEST && !existing?.isCurrent?.()) {
    // Reviewing a legacy policy is an explicit choice for this assistant.
    // Same-owner refreshes retain it; a newly owned scope must review its own.
    panel._guestMigrationReview = false;
    panel._guestStartingFresh = false;
  }
  if (existing?.isCurrent?.()) {
    const sameResult = existing.result === result;
    if (view === RULES && existing.result !== result && same(existing.baseline, settings(result))) existing.revision = result.revision;
    // Keep the authoring baseline/revision while retaining the current saved
    // projection for an explicit discard after a refresh or recovered ACK.
    existing.result = result;
    if (sameResult || existing.dirty() || existing.pending || existing.uncertainSubmission || existing.acknowledgedSave?.owns()) return;
  }
  const field = view === GUEST ? "_guestDraft" : view === QUIET ? "_quietHoursDraft" : "_rulesSettingsDraft";
  const baseline = view === RULES ? settings(result) : result.config || {};
  panel[field] = clone(baseline);
  const owner = captureConfigurationDraftOwner(panel);
  const isCurrent = () => {
    const userId = panel.hass?.user?.id;
    // HA can resolve its initial user after a settled page was authored. Bind
    // that first identity before admission, never during a dispatched save.
    // A known user/session or replaced registration cannot be rebound.
    if (owner.userId == null && userId != null && !scope.pending && state.scopes.get(view) === scope
        && configurationSubmissionIsCurrent(panel, {...owner, userId})) owner.userId = userId;
    return configurationSubmissionIsCurrent(panel, owner) && state.scopes.get(view) === scope;
  };
  const scope = draftScope({
    captureSaveGuard:() => {
      const submission = captureConfigurationOwner(panel);
      return () => configurationSubmissionIsCurrent(panel, submission);
    },
    isCurrent,
    baseline, read: () => panel[field], write: (value) => {
      if (scope.isCurrent()) panel[field] = value;
    },
    owns: (destination) => destination === view,
    destinations: () => [view],
    save: async (submitted, current) => {
      if (hasPendingPageSaveRead(panel)) throw new Error(PAGE_SAVE_READ_MESSAGE);
      if (view === GUEST && guestPolicyNeedsReview(current.result) && !panel._guestMigrationReview) {
        throw new Error("Review the replacement Guest policy before saving.");
      }
      if (view === QUIET && panel._result?.available === false) throw new Error("Quiet Hours is unavailable");
      if (view === RULES) return saveRuleSettings(panel, submitted, current);
      if (view === QUIET && !current.revision && !same(current.baseline, current.result?.config || {})) {
        // Without a backend revision, do not overwrite a newer policy this
        // panel has already observed with an older whole-policy draft.
        throw new Error("The saved Quiet Hours policy changed. Your edits are retained. Discard to load the current policy before applying them again.");
      }
      requireMutationAcknowledgement(completePolicyResponse({config:submitted, revision:current.revision}, view === GUEST, view === QUIET ? current.baseline : null), "loading the policy revision before saving");
      // Guest also acknowledges agent configuration fields. Quiet Hours owns
      // only this policy scope and needs no unrelated configuration snapshot.
      const submission = view === GUEST ? captureConfigurationSubmission(panel) : captureConfigurationOwner(panel);
      const saved = await panel._call(view === GUEST ? "guest_mode" : "quiet_hours", view === GUEST ? "save_policy" : "update", {
        config: submitted, ...(current.revision ? {revision: current.revision} : {}),
        ...(view === GUEST && current.result?.policy_repair?.length ? {confirm:true} : {}),
      });
      requireMutationAcknowledgement(completePolicyResponse(saved, view === GUEST || current.revision != null, view === QUIET ? current.baseline : null), "saving the policy");
      current.acknowledgedResponse = saved;
      current.revision = saved.revision;
      retainPageSaveAcknowledgement(panel, current, submission, view);
      processMutationResponse(saved, () => {
        const savedReview = view === GUEST ? {legacy_policy:false, migration_notice:null, policy_repair:[]} : {};
        const savedResult = {...(current.result || result), ...saved, ...savedReview};
        const ownsSave = configurationSubmissionIsCurrent(panel, submission);
        if (ownsSave && scope.isCurrent() && panel._viewKey?.() === view) {
          panel._result = {...panel._result, ...saved, ...savedReview};
        }
        // The mutation acknowledgement owns the baseline and revision. A later
        // capability read must neither undo that commit nor discard newer edits.
        if (ownsSave) current.result = savedResult;
        current.revision = saved.revision;
        current.refreshWarning = null;
        if (view === GUEST) {
          if (ownsSave && scope.isCurrent()) {
            synchronizePersistedConfigurationFields(panel, saved, Object.keys(saved.config), submission);
            panel._guestMigrationReview = false;
            panel._guestStartingFresh = false;
          }
          const token = panel._loadToken;
          current.refreshSavedPolicy = () => refreshSavedGuestPolicy(panel, current, {submission, token, generation:panel._cacheGeneration, revision:saved.revision});
        }
      });
      return saved.config;
    },
  });
  Object.assign(scope, {result, revision: result.revision,
    // A detached current scope must still settle. Ownership is its authoring
    // session and exact registration, not connection or the active route.
    isCurrent});
  scope.discard = () => {
    // Recovery can retain an older baseline/revision while result contains the
    // current saved policy. Explicit discard adopts that acknowledged read.
    scope.baseline = clone(view === RULES ? settings(scope.result) : scope.result.config || {});
    scope.revision = scope.result.revision;
    if (scope.uncertainSubmission) scope.uncertainSubmission = clone(scope.baseline);
    scope.write(clone(scope.baseline));
    if (view === GUEST && scope.isCurrent()) panel._guestMigrationReview = panel._guestStartingFresh = false;
  };
  retainUncertainPolicyDraft(panel, scope, view);
  state.register(view, scope);
}

function retainUncertainPolicyDraft(panel, scope, view) {
  const save = scope.save.bind(scope), dirty = scope.dirty.bind(scope);
  scope.dirty = () => dirty() || Boolean(
    (view === GUEST && scope.isCurrent() && panel._guestMigrationReview && guestPolicyNeedsReview(scope.result))
    || (scope.uncertainSubmission && !same(scope.read(), scope.uncertainSubmission)));
  scope.reconcileUncertainRead = result => {
    if (!scope.uncertainSubmission || !scope.isCurrent() || scope.pending) return;
    const saved = view === RULES ? settings(result) : result.config;
    const current = clone(scope.read()), submitted = scope.uncertainSubmission;
    const next = mergeAcknowledgedDraft(current, scope.committedSubmission ? submitted : scope.baseline, saved);
    // A reversion can equal the old baseline while still being newer than the
    // uncertain submission. Preserve both kinds of authoring against the read.
    for (const key of new Set([...Object.keys(current), ...Object.keys(submitted)])) {
      if (Object.hasOwn(current, key) === Object.hasOwn(submitted, key) && same(current[key], submitted[key])) continue;
      if (Object.hasOwn(current, key)) next[key] = clone(current[key]);
      else delete next[key];
    }
    scope.baseline = clone(saved);
    scope.revision = result.revision;
    scope.result = result;
    scope.uncertainSubmission = null;
    scope.committedSubmission = false;
    if (view === GUEST && !guestPolicyNeedsReview(result)) panel._guestMigrationReview = panel._guestStartingFresh = false;
    scope.write(next);
  };
  scope.save = async () => {
    if (scope.pending) return false;
    const owner = captureConfigurationDraftOwner(panel), submitted = clone(scope.read());
    try {
      const result = await save();
      scope.uncertainSubmission = null;
      scope.committedSubmission = false;
      return result;
    } catch (error) {
      const committed = error?.mutationOutcome === "committed";
      if (committed || error?.mutationOutcome === "uncertain") {
        scope.uncertainSubmission = submitted;
        scope.committedSubmission = committed;
        retainPageSaveAcknowledgement(panel, scope, owner, view, {uncertain:true, committed});
      }
      throw error;
    }
  };
}

export function guestPolicyMetrics(panel, policy, fallback = "—") {
  return panel._metric("Guest-visible entities", policy?.readable_entity_count ?? fallback)
    + panel._metric("Guest-controllable entities", policy?.controllable_entity_count ?? fallback)
    + panel._metric("Guest functions", policy?.configured_tool_count ?? fallback);
}

export function paintGuestPolicy(panel, loading = false) {
  const unavailable = panel._result?.status?.state === "unavailable";
  const {policy, policy_preview, unresolved_exclusions} = unavailable ? emptyGuestMetrics : panel._result || {};
  const root = panel.shadowRoot;
  const grid = root?.querySelector(".metric-grid");
  const label = root?.querySelector("[data-guest-policy-label]");
  const missing = root?.querySelector("[data-guest-unresolved]");
  if (unavailable) grid?.removeAttribute("aria-busy");
  if (grid) grid.innerHTML = guestPolicyMetrics(panel, policy, loading && !unavailable && !policy ? "Refreshing…" : "—");
  if (label) label.textContent = policy_preview ? "Saved policy preview · applies when Guest Mode is active" : "";
  if (missing) {
    missing.hidden = !unresolved_exclusions?.length;
    missing.textContent = missing.hidden ? "" : `Saved exclusions kept for missing resources (${unresolved_exclusions.join(", ")}).`;
  }
}

function refreshSavedGuestPolicy(panel, scope, owner) {
  const state = {scope, token:owner.token, revision:owner.revision};
  const status = panel._result?.status;
  const metrics = () => panel.shadowRoot?.querySelector(".metric-grid");
  const ownsVisit = () => configurationSubmissionIsCurrent(panel, owner.submission)
    && panel._loadToken === owner.token && panel._viewKey?.() === GUEST
    && panel._unsavedState?.scopes.get(GUEST) === scope;
  const current = () => panel._eocGuestPolicyRefresh === state
    && ownsVisit() && panel._cacheGeneration === owner.generation && scope.revision === owner.revision
    && panel._result?.status === status;
  if (!ownsVisit() || panel._cacheGeneration !== owner.generation || scope.revision !== owner.revision
      || status?.state === "unavailable") return;
  panel._eocGuestPolicyRefresh = state;
  panel._result = {...panel._result, ...emptyGuestMetrics};
  metrics()?.setAttribute("aria-busy", "true");
  paintGuestPolicy(panel, true);
  const reloadDetails = Boolean(panel._result?.loading?.details);
  scope.refreshPromise = panel._call("guest_mode", reloadDetails ? "details" : "policy").then((details) => {
    if (!current()) return;
    const revision = reloadDetails ? details?.policy_revision : details?.revision;
    if (revision && revision !== owner.revision) throw new Error("Policy changed; reload the latest saved metrics");
    if (reloadDetails) {
      panel._result = {...panel._result, ...details, loading:{...panel._result.loading, details:false},
        load_errors:(panel._result.load_errors || []).filter(issue => issue.key !== "details")};
      scope.result = panel._result;
      panel._render();
      return;
    }
    const {policy, policy_preview, unresolved_exclusions} = details;
    panel._result = {...panel._result, policy, policy_preview, unresolved_exclusions};
    scope.result = panel._result;
    paintGuestPolicy(panel);
  }).catch((err) => {
    if (!current()) return;
    scope.refreshWarning = `Saved policy metrics could not be refreshed: ${err.message || String(err)}`;
    if (reloadDetails) {
      panel._result = {...panel._result, loading:{...panel._result.loading, details:false},
        load_errors:[...(panel._result.load_errors || []).filter(issue => issue.key !== "details"),
          {key:"details", label:"Guest Mode capabilities", message:scope.refreshWarning}]};
      scope.result = panel._result;
      panel._render();
    }
    const grid = metrics();
    if (grid) grid.innerHTML = panel._metric("Saved policy metrics", "Unavailable");
    panel._toast?.(`Changes saved. ${scope.refreshWarning}`, true);
  }).finally(() => {
    if (panel._eocGuestPolicyRefresh !== state) return;
    const mounted = ownsVisit();
    const invalidated = mounted && scope.revision === owner.revision && panel._result?.status === status
      && panel._cacheGeneration !== owner.generation;
    // Invalidation can reach this callback before the Assistant acknowledgement
    // advances the revision. Leave its refresh eligible to restart in that gap.
    if (!invalidated) panel._eocGuestPolicyRefresh = null;
    if (!mounted) return;
    const grid = metrics();
    grid?.removeAttribute("aria-busy");
    if (invalidated && grid) grid.innerHTML = panel._metric("Saved policy metrics", "Needs refresh");
  });
}

async function saveRuleSettings(panel, submitted, scope) {
  const invalid = submitted.wording_groups.find((group) => group.validation_error);
  if (invalid) throw new Error(invalid.validation_error);
  const submission = {...captureConfigurationOwner(panel), view:panel._viewKey?.()};
  const result = await panel._call("request_rules", "settings", {
    defaults: submitted.defaults,
    wording_groups: submitted.wording_groups,
    revision: scope.revision,
  });
  requireMutationAcknowledgement(result?.defaults && Array.isArray(result?.wording_groups), "saving Request Rules settings");
  scope.acknowledgedResponse = result;
  scope.revision = result.revision;
  retainPageSaveAcknowledgement(panel, scope, submission, RULES);
  processMutationResponse(result, () => {
    scope.revision = result.revision;
    const acknowledged = {
      defaults: clone(result.defaults),
      wording_groups: clone(result.wording_groups),
      revision: result.revision,
    };
    const ownsSave = configurationSubmissionIsCurrent(panel, submission);
    if (ownsSave) scope.result = {...scope.result, ...acknowledged};
    if (ownsSave && scope.isCurrent() && panel._viewKey?.() === submission.view) {
      panel._result = {...panel._result, ...acknowledged};
      scope.result = panel._result;
    }
  });
  return settings(result);
}

export function readRuleSettings(panel) {
  if (panel._viewKey?.() !== RULES || !panel._rulesSettingsDraft) return;
  const root = panel.shadowRoot, q = (selector) => root.querySelector(selector);
  if (!root?.querySelector) return;
  if (!q("#rules-default-word-forms")) return;
  panel._rulesSettingsDraft = {
    defaults: {
      word_forms: q("#rules-default-word-forms").checked,
      wording_alternatives: q("#rules-default-wording").checked,
    },
    wording_groups: [...root.querySelectorAll(".wording-group")].map((row) => {
      const canonical = row.querySelector(".wording-canonical").value.trim();
      const input = row.querySelector(".wording-alternatives");
      let group;
      try { group = {canonical, alternatives: parseWordingAlternatives(input.value)}; }
      catch (err) { group = {canonical, alternatives: [], alternatives_raw: input.value, validation_error: err.message || String(err)}; }
      input.setCustomValidity?.(group.validation_error || "");
      input.setAttribute?.("aria-invalid", String(Boolean(group.validation_error)));
      let error = row.querySelector(".wording-error");
      if (group.validation_error && !error) {
        input.insertAdjacentHTML?.("afterend", '<small class="wording-error" role="alert"></small>');
        error = row.querySelector(".wording-error");
      }
      if (error) error.textContent = group.validation_error || "";
      return group;
    }),
  };
}

export function refreshPageSaveBar(panel) {
  const scope = currentPageScope(panel), root = panel.shadowRoot;
  if (!scope || !root?.querySelector) return;
  const dirty = scope.dirty();
  getRouteFeature(GUEST)?.warnAboutGuestBroadening(panel, scope.baseline);
  const refreshing = hasPendingPageSaveRead(panel);
  const invalid = panel._viewKey?.() === RULES && panel._rulesSettingsDraft?.wording_groups.some((group) => group.validation_error);
  if (!enhancementChanged(panel, "page-save-bar", [scope, dirty, scope.pending, invalid, refreshing])) return;
  let bar = root.querySelector("#save-page")?.closest(".save-bar");
  if (!dirty) { bar?.remove(); root.dispatchEvent?.(new Event("eoc-config-dirty-changed")); return; }
  if (!bar) {
    root.querySelector("main")?.insertAdjacentHTML("beforeend", saveBarMarkup({pending:scope.pending, quiet:panel._viewKey() === QUIET}));
    bar = root.querySelector("#save-page")?.closest(".save-bar");
  }
  const save = bar?.querySelector("#save-page"), discard = bar?.querySelector("#discard-page");
  if (save) { save.disabled = scope.pending || invalid || refreshing; save.textContent = scope.pending ? "Saving…" : refreshing ? "Refreshing saved policy…" : save.dataset.label; }
  if (discard) discard.disabled = scope.pending;
  root.dispatchEvent?.(new Event("eoc-config-dirty-changed"));
}

function syncRequestRulesSavedDom(panel) {
  const root = panel.shadowRoot;
  const draft = panel._rulesSettingsDraft;
  if (!root || !draft) return true;
  const q = (selector) => root.querySelector(selector);
  const defaults = draft.defaults || {};
  const controls = [
    ["#rules-default-word-forms", "checked", Boolean(defaults.word_forms)],
    ["#rules-default-wording", "checked", Boolean(defaults.wording_alternatives)],
  ];
  for (const [selector, property, value] of controls) {
    const control = q(selector);
    if (control) control[property] = value;
  }

  const rows = [...root.querySelectorAll(".wording-group")];
  const groups = draft.wording_groups || [];
  if (rows.length !== groups.length) return false;
  rows.forEach((row, index) => {
    const group = groups[index] || {};
    const canonical = row.querySelector(".wording-canonical");
    const alternatives = row.querySelector(".wording-alternatives");
    if (canonical) canonical.value = group.canonical || "";
    if (alternatives) alternatives.value = group.alternatives_raw ?? formatWordingAlternatives(group.alternatives || []);
  });
  return true;
}

function syncGuestSavedDom(panel) {
  const root = panel.shadowRoot;
  root?.querySelector(".legacy-migration")?.remove();
}

function syncSavedPageDom(panel, previous) {
  const view = panel._viewKey?.();
  if (view === RULES) return syncRequestRulesSavedDom(panel);
  if (view === QUIET) return getRouteFeature(view)?.reconcileSavedPolicy(panel, previous);
  if (view === GUEST) syncGuestSavedDom(panel);
  return true;
}

function renderDiscardedDraft(panel) {
  panel._eocMainMarkup = null;
  panel._render();
}

export async function savePageChanges(panel) {
  // Read the visible form synchronously, including edits whose input microtask
  // has not run yet. Invalid raw wording remains a dirty, unsavable draft.
  readRuleSettings(panel);
  const scope = currentPageScope(panel);
  if (!scope || scope.pending || !scope.dirty()) return false;
  if (hasPendingPageSaveRead(panel)) {
    panel._toast(PAGE_SAVE_READ_MESSAGE, true);
    return false;
  }
  const submission = {...captureConfigurationOwner(panel), view:panel._viewKey?.()};
  const previous = panel._result;
  const operation = scope.save();
  refreshPageSaveBar(panel);
  try {
    await operation;
    return await presentAcknowledgedMutation(panel, submission, "Changes saved", () => {
      if (panel._viewKey?.() !== submission.view) return;
      // Keep the live editor when normalization preserves its structure.
      if (!syncSavedPageDom(panel, previous)) panel._render();
      const refresh = scope.refreshSavedPolicy;
      scope.refreshSavedPolicy = null;
      refresh?.();
    }, scope.acknowledgedResponse);
  } catch (err) {
    const message = err.message || String(err);
    if (configurationSubmissionIsCurrent(panel, submission)) {
      const committed = err?.mutationOutcome === "committed";
      panel._toast(committed ? `${submission.view === QUIET ? "Quiet Hours" : "Guest"} policy saved. ${message}` : `Unable to save changes: ${message}`, true);
      if (committed && submission.view === GUEST && panel._viewKey?.() === GUEST && panel.isConnected !== false) {
        void panel._loadSection(true).catch(() => {});
      }
    }
    return false;
  } finally { refreshPageSaveBar(panel); }
}

export function bindPageDrafts(panel) {
  const root = panel.shadowRoot;
  if (!root || root.__eocPageDraftsBound) return;
  root.__eocPageDraftsBound = true;
  root.addEventListener(PAGE_SAVE_READ_EVENT, () => refreshPageSaveBar(panel));
  const sync = () => {
    if (![GUEST, QUIET, RULES].includes(panel._viewKey?.())) return;
    queueMicrotask(() => {
      if (![GUEST, QUIET, RULES].includes(panel._viewKey?.())) return;
      readRuleSettings(panel);
      refreshPageSaveBar(panel);
    });
  };
  for (const type of ["input", "change", "value-changed"]) root.addEventListener(type, sync);
  root.addEventListener("click", (event) => {
    const button = event.target?.closest?.("button");
    if (button?.id === "save-page") void savePageChanges(panel);
    if (button?.id === "discard-page") {
      const scope = currentPageScope(panel);
      if (scope?.pending) return;
      scope?.discard();
      renderDiscardedDraft(panel);
    }
    if (button?.matches("#wording-add,.wording-remove")) sync();
  });
}
