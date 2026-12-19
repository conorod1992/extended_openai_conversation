import {clone, same} from "./unsaved-state.js";
import {pageCoordinator} from "./management-page-drafts.js";
import {recoverDisconnectedEditor, showRecoveredDraftCopy, reviewRecoveredScope, scopeNeedsRecoveryReview, pendingRetentionFields} from "./management-state-safety.js";
import {mergeConfigurationRead, configurationDraftBaseline, configurationAuthoringBaseline, configurationSubmissionIsCurrent, captureConfigurationOwner, editedRecoverySubmission} from "./configuration-acknowledgement.js";
import {planConfigurationRecovery, combineRecoveredConfiguration, recoveredConfigurationChanges} from "./configuration-draft-recovery.js";
import {hasPageSaveAcknowledgement} from "./page-save-acknowledgement.js";
import {transferVoiceMappingDraft, voiceMappingDraftDirty} from "./voice-mapping-draft.js";
import {discardStoredConfigurationPrefetch} from "./management-route.js";

// HA destroys custom panels during navigation and background suspension. Keep
// the owning instance in document memory, never in persistent browser storage.
// Reading it at recovery time also observes acknowledgements arriving after
// disconnection, rather than resurrecting an already-saved submission.
const retained = new Map();
const recoveryCopies = new Map();
let recoveryCopyId = 0;
const recoveryConfigurationReads = new WeakMap();
const recoveryConfigurationCopies = new WeakMap();
const competingConfigurations = new WeakSet();
const ownScopes = panel => [...pageCoordinator(panel).scopes.entries()]
  .filter(([id]) => id !== "retained-drafts").map(([, scope]) => scope);
const scopeHasChanges = scope => scope.dirty() || Boolean(scope.hasRecoveryIntent?.());
const hasOwnChanges = panel => ownScopes(panel).some(scopeHasChanges);
const hasOwnPendingWork = panel => Boolean(panel._configurationSaving || panel._eocAgentMutations || panel._backupRestoreOperations?.size
  || ownScopes(panel).some(scope => scope.pending));
const hasRetainedWork = panel => hasOwnChanges(panel) || hasOwnPendingWork(panel)
  || Boolean(panel._eocAcknowledgedCollection || panel._eocAcknowledgedConfiguration) || hasPageSaveAcknowledgement(panel);
let unloadBound = false;

function hasRetainedChanges() {
  return recoveryCopies.size > 0 || [...retained].some(([key, sources]) => [...sources].some(source => owner(source) === key && (hasOwnChanges(source) || hasOwnPendingWork(source))));
}

function retainedBeforeUnload(event) {
  if (!hasRetainedChanges()) return;
  event.preventDefault();
  event.returnValue = "";
}

function synchronizeUnloadGuard() {
  const dirty = hasRetainedChanges();
  if (dirty === unloadBound) return;
  if (dirty) window.addEventListener("beforeunload", retainedBeforeUnload);
  else window.removeEventListener("beforeunload", retainedBeforeUnload);
  unloadBound = dirty;
}

function owner(panel) {
  const user = panel._eocPresentationOwnerId ?? panel.hass?.user?.id;
  const agent = panel._selectedAgent?.();
  return user && agent?.entry_id && agent?.subentry_id
    ? JSON.stringify([user, agent.entry_id, agent.subentry_id]) : null;
}

export function retainRecoveryCopy(panel, agent, kind, values) {
  const user = panel._eocPresentationOwnerId ?? panel.hass?.user?.id;
  // A downgrade can be observed before the catalogue reports removal. Dormant
  // configuration and policy drafts still carry their original access level.
  const isAdmin = kind === "permission" || panel._data?.is_admin === true
    || (kind === "removed" && (values.config != null || Object.keys(values.pages).length > 0));
  const copy = {kind, values:clone(values), title:agent?.title, isAdmin};
  if (user && agent?.entry_id && agent?.subentry_id && !panel._eocPresentationBlocked) {
    Object.assign(copy, {id:++recoveryCopyId, user, entryId:agent.entry_id, agentId:agent.subentry_id});
    recoveryCopies.set(copy.id, copy);
    synchronizeUnloadGuard();
  }
  return copy;
}

export function visibleRecoveryCopies(panel) {
  if (!panel._data || panel._eocPresentationBlocked || !recoveryCopies.size) return [];
  const user = panel.hass?.user?.id;
  return [...recoveryCopies.values()].filter(copy => copy.user === user
    && (!copy.isAdmin || panel._data.is_admin === true));
}

export function dismissRecoveryCopy(panel, id) {
  const copy = visibleRecoveryCopies(panel).find(item => item.id === id);
  if (!copy) return false;
  recoveryCopies.delete(id);
  synchronizeUnloadGuard();
  return true;
}

export function retainPanelDrafts(panel) {
  const key = owner(panel);
  if (!key) return;
  const sources = retained.get(key) || new Set();
  if (hasRetainedWork(panel)) sources.add(panel);
  else sources.delete(panel);
  if (sources.size) retained.set(key, sources);
  else retained.delete(key);
  synchronizeUnloadGuard();
}

export function restorePanelDrafts(panel) {
  if (panel._eocPresentationBlocked || panel._eocRemovedAssistant) return;
  const key = owner(panel), sources = retained.get(key);
  for (const source of sources || []) {
    if (owner(source) !== key) { sources.delete(source); continue; }
    restoreDraftSource(panel, source, key);
    if (!hasRetainedWork(source)) sources.delete(source);
  }
  if (sources?.size) pageCoordinator(panel).register("retained-drafts", {
    dirty: () => owner(panel) === key && [...sources].some(source => source !== panel && hasOwnChanges(source)),
    owns: destination => Boolean(destination),
    destinations: () => [...sources].filter(hasOwnChanges).flatMap(source => ownScopes(source)
      .filter(scopeHasChanges).flatMap(scope => scope.destinations?.() || [source._viewKey()])),
    // A dispatched write remains pending after HA replaces its owning panel.
    // Discarding the detached editor cannot cancel that backend operation.
    get pending() { return [...sources].some(hasOwnPendingWork); },
    discard: () => {
      for (const source of sources) {
        competingConfigurations.delete(source);
        const configuration = pageCoordinator(source).scopes.get("configuration");
        // Discard consumed configuration too: independent Voice rows must not
        // revive its old authoring when they recompute dirty state.
        for (const scope of ownScopes(source)) if (scope === configuration || scopeHasChanges(scope)) scope.discard?.();
        // A discarded model choice or lookup cannot own later recovery.
        source._eocModelChangeToken = (source._eocModelChangeToken || 0) + 1;
        source._eocPendingModelPreparation = null;
        source._eocModelIntent = null;
        source._eocReasoningChoiceRevision = 0;
        // Discard authoring, while preserving committed cleanup and read
        // obligations which the individual scopes deliberately retain.
        if (!hasRetainedWork(source)) sources.delete(source);
      }
      for (const scope of ownScopes(panel)) if (scope.hasRecoveryIntent?.()) scope.discard?.();
      if (!sources.size) retained.delete(key);
      recoveryConfigurationCopies.delete(panel);
      synchronizeUnloadGuard();
    },
  });
  if (![...(sources || [])].some(source => source !== panel && hasRetainedWork(source))) {
    for (const scope of ownScopes(panel)) scope.settleRecoveryIntent?.();
    if (sources?.has(panel) && !hasRetainedWork(panel)) sources.delete(panel);
  }
  if (!sources?.size) retained.delete(key);
  synchronizeUnloadGuard();
}

function restoreDraftSource(panel, source, key) {
  if (!source || owner(source) !== key || source.isConnected || !panel.isConnected || panel._busy || panel._error
      || source._data?.is_admin === true && panel._data?.is_admin === false) return;
  // Do not transfer ownership of a mutation still awaiting acknowledgement.
  if ([source, panel].some(value => hasOwnPendingWork(value)
      || pageCoordinator(value).scopes.get("retained-drafts")?.pending)) {
    if (!panel._eocDraftRecoveryTimer) panel._eocDraftRecoveryTimer = setTimeout(() => {
      panel._eocDraftRecoveryTimer = null;
      restorePanelDrafts(panel);
    }, 100);
    return;
  }
  const acknowledgement = source._eocAcknowledgedCollection;
  if (acknowledgement) {
    const result = acknowledgement(panel);
    if (result.accepted && source._eocAcknowledgedCollection === acknowledgement) source._eocAcknowledgedCollection = null;
    // Publish an authoritative collection before reopening an editor against
    // its newly acknowledged identity/revision. Other routes only invalidate.
    if (result.refreshing) return;
  }
  const configurationAcknowledgement = source._eocAcknowledgedConfiguration;
  if (configurationAcknowledgement) {
    const result = configurationAcknowledgement(panel, () => restorePanelDrafts(panel));
    if (!result.accepted) return;
    if (source._eocAcknowledgedConfiguration === configurationAcknowledgement) source._eocAcknowledgedConfiguration = null;
  }
  const configuration = source._configDirty && source._draftAgentId === panel._agentId && panel._data?.is_admin;
  if (configuration && panel._configDirty && panel._draftAgentId !== panel._agentId) return;
  // Finish a destination overwrite, or a cold partial Retention read, before
  // receiving configuration or an independently retained Voice row scope.
  if ((configuration || voiceMappingDraftDirty(source)) && panel._data?.is_admin
      && prepareFullRecoveryBaseline(panel, source, key)) return;
  let configurationConflict = false;
  if (configuration) {
    const fresh = panel._configData?.config ? panel._configData : null;
    const target = {draft:panel._draft, title:panel._draftTitle};
    const targetBaseline = configurationDraftBaseline(panel);
    const sourceBaseline = configurationAuthoringBaseline(source);
    const targetComparison = configurationAuthoringBaseline(panel);
    const targetOwnsModel = Boolean(panel._eocModelIntent || panel._eocPendingModelPreparation || panel._eocReasoningChoiceRevision);
    const plan = (panel._configDirty || targetOwnsModel) && target.draft && targetBaseline?.config
      ? planConfigurationRecovery({draft:source._draft, title:source._draftTitle}, sourceBaseline, target, targetComparison, {targetOwnsModel}) : null;
    configurationConflict = Boolean(plan?.conflicts.length || competingConfigurations.has(source));
    if (configurationConflict) {
      showConfigurationRecoveryConflict(panel, source, key, sourceBaseline);
    } else {
      panel._configData = fresh || clone(source._configData);
      panel._configDataStale = !fresh;
      const sourceDraft = source._draft;
      const merged = mergeConfigurationRead(source, {draft:sourceDraft, title:source._draftTitle}, source._configData, panel._configData);
      source._eocPendingModelPreparation?.rebindDraft?.(sourceDraft, sourceDraft,
        {savedConfig:panel._configData.projection === "retention" ? undefined : panel._configData.config});
      const recovered = plan ? combineRecoveredConfiguration(target, targetBaseline, merged) : merged;
      if (plan?.preserveTargetModel) panel._eocPendingModelPreparation?.rebindDraft?.(target.draft, recovered.draft);
      panel._draft = recovered.draft;
      panel._draftTitle = recovered.title;
      if (source._eocConfigurationConflictFields?.length) {
        panel._eocConfigurationConflictFields = [...new Set([...(panel._eocConfigurationConflictFields || []),
          ...source._eocConfigurationConflictFields])];
        source._eocConfigurationConflictFields = null;
      }
      panel._draftAgentId = panel._agentId;
      if (!plan?.preserveTargetModel) {
        if (source._eocPendingModelPreparation) source._eocPendingModelPreparation.transferTo?.(panel);
        else source._eocModelIntent?.transferTo?.(source, panel);
      }
      transferVoiceMappingDraft(panel, source, () => restorePanelDrafts(panel));
      const retention = pendingRetentionFields(source);
      if (retention.length) {
        // A committed policy has no authored delta, but deletion may still need
        // retrying. The lifecycle gates verified this destination; bind its own
        // session rather than transferring the detached source's authority.
        panel._eocPendingRetention = {...captureConfigurationOwner(panel),
          fields:[...new Set([...pendingRetentionFields(panel), ...retention])]};
        source._eocPendingRetention = null;
      }
      panel._syncConfigDirty();
      source._eocRecoverySubmission = null;
      source._setConfigDirty(false);
      recoveryConfigurationCopies.get(panel)?.delete(source);
      panel._render();
    }
  }
  for (const [id, scope] of pageCoordinator(source).scopes) {
    // Configuration conflicts still defer their Voice rows and editors. The
    // independently saved Guest interval can continue through its own gates.
    if (id !== "retained-drafts" && (!configurationConflict || id === "guest-interval") && scopeHasChanges(scope) && scope.restore) scope.restore(panel, () => restorePanelDrafts(panel));
  }
  // Page drafts and editors keep their original route, baseline and revision.
  // Restore only after that route has passed the new panel's access checks.
  if (source._viewKey() === panel._viewKey() && source._scopeId === panel._scopeId
      && (panel._viewKey() !== "data-memory/memories" || source._memoryKind === panel._memoryKind)) {
    const from = pageCoordinator(source).scopes.get(source._viewKey());
    const acknowledgement = from?.acknowledgedSave;
    if (acknowledgement) {
      const result = acknowledgement(panel, () => restorePanelDrafts(panel));
      if (result.accepted && from.acknowledgedSave === acknowledgement) from.acknowledgedSave = null;
      if (!result.accepted) return;
    }
    const to = pageCoordinator(panel).scopes.get(panel._viewKey());
    if (from?.dirty() && (to?.dirty() || scopeNeedsRecoveryReview(from)) && ["capabilities/guest-mode", "capabilities/quiet-hours", "capabilities/request-rules"].includes(panel._viewKey())) {
      const label = {"capabilities/guest-mode":"Guest Mode policy", "capabilities/quiet-hours":"Quiet Hours policy", "capabilities/request-rules":"Request Rules settings"}[panel._viewKey()];
      reviewRecoveredScope(panel, source, panel._viewKey(), label, () => restorePanelDrafts(panel));
    }
    if (from?.dirty() && to?.write && !to.dirty() && !scopeNeedsRecoveryReview(from) && panel._data?.is_admin) {
      const field = {"capabilities/guest-mode":"_guestDraft", "capabilities/quiet-hours":"_quietHoursDraft", "capabilities/request-rules":"_rulesSettingsDraft"}[panel._viewKey()];
      if (field) {
        // A recovered policy keeps the revision against which its edits were
        // authored. Rebasing onto a fresh read would bypass conflict checks.
        to.baseline = clone(from.baseline);
        to.revision = from.revision;
        to.write(clone(source[field]));
        if (field === "_guestDraft") {
          // Keep the recovered legacy policy editable. Its authoring mode is
          // transferred with the same owner, access and revision gates.
          panel._guestMigrationReview = Boolean(source._guestMigrationReview);
          panel._guestStartingFresh = Boolean(source._guestStartingFresh);
        }
        from.discard();
        panel._render();
      }
    }
    // A newer HA panel can arrive while an older destination awaits imports.
    // Retry through the complete lifecycle gate, including ownership, access,
    // pending mutations and the current route, rather than bypassing it.
    if (!configurationConflict) void recoverDisconnectedEditor(panel, source, () => restorePanelDrafts(panel)).catch(() => panel._toast?.("Unsaved editor recovery is pending. Return to its original page to retry.", true));
  }
}

function showConfigurationRecoveryConflict(panel, source, key, baseline) {
  const baselineSnapshot = clone(baseline);
  const current = {draft:clone(source._draft), title:source._draftTitle};
  const values = recoveredConfigurationChanges(current, baseline);
  const copies = recoveryConfigurationCopies.get(panel) || new WeakMap();
  recoveryConfigurationCopies.set(panel, copies);
  const previous = copies.get(source);
  if (previous?.visit === panel._loadToken && same(previous.values, values)) return;
  if (panel.shadowRoot?.querySelector("dialog[open]")) return;
  competingConfigurations.add(source);
  const visit = panel._loadToken, generation = panel._cacheGeneration;
  copies.set(source, {visit, values});
  const dialog = showRecoveredDraftCopy(panel, {
    title:"Recovered unsaved configuration", label:"Recovered configuration values", values,
    description:"The retained configuration conflicts with your current draft. Copy its recovered changes before discarding either draft.",
    canDiscard:() => panel.isConnected && !source.isConnected && panel._data?.is_admin && owner(panel) === key && owner(source) === key
      && panel._loadToken === visit && panel._cacheGeneration === generation
      && same(source._draft, current.draft) && source._draftTitle === current.title
      && same(configurationAuthoringBaseline(source), baselineSnapshot),
    onDiscard:() => {
      competingConfigurations.delete(source);
      pageCoordinator(source).scopes.get("configuration")?.discard();
      copies.delete(source);
      retainPanelDrafts(source);
      queueMicrotask(() => restorePanelDrafts(panel));
    },
  });
  dialog.addEventListener("close", () => queueMicrotask(() => {if (panel.isConnected) restorePanelDrafts(panel);}), {once:true});
}

function prepareFullRecoveryBaseline(panel, source, key) {
  const previous = recoveryConfigurationReads.get(panel);
  const recoveryOwner = captureConfigurationOwner(panel);
  const completed = previous && configurationSubmissionIsCurrent(panel, previous.owner) ? previous.completed : new WeakSet();
  // An ordinary full refresh can also finish a previously failed recovery read.
  if (previous?.sourceRecovery && configurationSubmissionIsCurrent(panel, previous.owner) && panel._configData?.config && !panel._configDataStale
      && panel._configData?.projection !== "retention" && (panel._eocConfigurationReadEpoch || 0) > previous.epoch) completed.add(previous.sourceRecovery);
  const restored = panel._eocRestoredConfiguration;
  const replacement = restored && configurationSubmissionIsCurrent(panel, restored) ? restored : null;
  // A precommit destination still sees the reverted value as clean. Read
  // again before consuming the source or a later refresh can erase the edit.
  const submission = editedRecoverySubmission(source)?.submission;
  const precommit = submission && (!panel._configData?.config || panel._configDataStale
    || panel._configData.revision === submission.revision) ? submission : null;
  const sourceRecovery = [source._eocRestoredConfiguration, source._eocPendingRetention, precommit]
    .find(value => value && configurationSubmissionIsCurrent(source, value));
  // An existing full destination may predate the source's committed import or
  // retention save. Its mere presence cannot certify the transferred retry.
  const unreadSource = sourceRecovery && !completed.has(sourceRecovery) && (source._configDataStale
    || panel._configDataStale || source._configData?.revision !== panel._configData?.revision);
  if (!replacement && !unreadSource && (!source._configData?.config || source._configData.projection === "retention"
      || panel._configData?.projection !== "retention")) return false;
  if (previous?.key === key && (previous.running || configurationSubmissionIsCurrent(panel, previous.owner)
      && previous.replacement === replacement && previous.sourceRecovery === sourceRecovery
      && previous.visit === panel._loadToken && previous.generation === panel._cacheGeneration)) return true;
  const state = {key, owner:recoveryOwner, replacement, sourceRecovery, completed, epoch:panel._eocConfigurationReadEpoch || 0,
    running:true, visit:panel._loadToken, generation:panel._cacheGeneration, view:panel._viewKey()};
  recoveryConfigurationReads.set(panel, state);
  void Promise.resolve().then(() => {
    if (panel.isConnected && owner(panel) === key && panel._data?.is_admin && panel._viewKey() === state.view
        && panel._loadToken === state.visit && panel._cacheGeneration === state.generation) {
      // Finish an unread destination overwrite before receiving another draft.
      // Otherwise its retired values could hide an equal incoming authored edit.
      if (replacement || unreadSource) {
        panel._invalidateCleanConfiguration?.(panel._agentId);
        discardStoredConfigurationPrefetch(panel, "committed-recovery");
      }
      return panel._loadConfigDraft({preserveResult:true, full:true});
    }
  }).catch(() => {
    // Keep the original source intact and avoid retrying a failed read on every
    // render. A new visit or invalidation can retry through the normal gates.
    if (panel.isConnected && owner(panel) === key && panel._loadToken === state.visit) {
      panel._toast?.("Unsaved configuration is retained. Refresh this section to retry loading the complete settings.", true);
    }
  }).finally(() => {
    state.running = false;
    if (panel.isConnected && owner(panel) === key && (panel._configData?.projection !== "retention"
        || panel._loadToken !== state.visit || panel._cacheGeneration !== state.generation)) restorePanelDrafts(panel);
  });
  return true;
}

export function stopDraftRecovery(panel) {
  clearTimeout(panel._eocDraftRecoveryTimer);
  panel._eocDraftRecoveryTimer = null;
}
