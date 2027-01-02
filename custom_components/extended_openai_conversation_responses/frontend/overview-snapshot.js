export const OVERVIEW_DETAILS = {
  usage: "Usage",
  memory: "Memory",
  knowledge: "Knowledge",
  guest_mode: "Guest Mode",
  setup_health: "Setup health",
};
const detailKinds = Object.keys(OVERVIEW_DETAILS);
const object = value => Boolean(value && typeof value === "object" && !Array.isArray(value));
export const overviewCount = value => Number.isSafeInteger(value) && value >= 0;
const countOrNull = value => value === null || overviewCount(value);
const guestStates = new Set(["inactive", "scheduled", "active", "active_indefinitely"]);
const carriedKinds = ["usage", "memory", "knowledge"];

export function overviewIssue(kind, reason) {
  return {key: kind, label: OVERVIEW_DETAILS[kind] || "Overview summary",
    message: reason?.message || String(reason || "Incomplete response")};
}

export function overviewSnapshotMatches(snapshot, agent) {
  return snapshot?.agent?.entry_id === agent?.entry_id
    && snapshot?.agent?.subentry_id === agent?.subentry_id;
}

export function startOverviewSnapshot(agent, previous, primary, failure, canManage) {
  const valid = !failure && object(primary?.agent) && overviewSnapshotMatches(primary, agent)
    && typeof primary.agent.title === "string" && typeof primary.agent.model === "string"
    && typeof primary.agent.provider === "string" && object(primary.conversations)
    && typeof primary.conversations.archive_enabled === "boolean" && object(primary.setup_health)
    && (primary.setup_health.unavailable === true || typeof primary.setup_health.prompt_state === "string");
  const known = overviewSnapshotMatches(previous, agent) ? previous : null;
  const snapshot = {
    agent: valid ? {...primary.agent} : {
      entry_id: agent.entry_id, subentry_id: agent.subentry_id,
      title: agent.title, provider: agent.provider, model: agent.model,
    },
    conversations: valid ? primary.conversations : {},
    observedAt: valid && !primary.setup_health.unavailable ? Date.now() : undefined,
    setup_health: valid ? {...primary.setup_health} : {unavailable: true, can_manage: canManage === true},
    loading: Object.fromEntries(detailKinds.map(kind => [kind, true])),
    load_errors: !valid || primary.setup_health.unavailable
      ? [overviewIssue("primary", failure || "Overview configuration could not be loaded")] : [],
    stale: {},
  };
  // Catalogue data can be cheap preview metadata. Only accepted details own these counts.
  for (const kind of carriedKinds) {
    const countField = kind === "memory" ? "memory_count" : "knowledge_source_count";
    const canKeepCount = kind !== "usage" && overviewCount(known?.agent?.[countField]);
    const canKeepUsage = kind === "usage" && (overviewCount(known?.usage?.today?.total_tokens)
      || overviewCount(known?.usage?.month?.total_tokens));
    if (canKeepCount || canKeepUsage) {
      snapshot.stale[kind] = true;
      if (kind === "usage") snapshot.usage = known.usage;
      else {
        snapshot.agent[countField] = known.agent[countField];
        if (kind === "knowledge") snapshot.agent.knowledge_total_source_count = known.agent.knowledge_total_source_count;
      }
    } else {
      delete snapshot.agent[kind === "memory" ? "memory_count" : kind === "usage" ? "tokens_today" : "knowledge_source_count"];
      if (kind === "knowledge") delete snapshot.agent.knowledge_total_source_count;
    }
  }
  return snapshot;
}

export function reconcileOverviewCatalogue(panel, snapshot) {
  const agent = panel._selectedAgent?.();
  if (!agent || !overviewSnapshotMatches(snapshot, agent) || snapshot.load_errors.some(issue => issue.key === "primary")) return;
  const {title, model, provider, azure_model: azureModel} = snapshot.agent;
  const changed = agent.title !== title || agent.model !== model || agent.provider !== provider
    || agent.azure_model !== azureModel;
  Object.assign(agent, {title, model, provider, archive_enabled:snapshot.conversations.archive_enabled});
  if (panel._data?.is_admin === true && typeof azureModel === "string") agent.azure_model = azureModel;
  else delete agent.azure_model;
  if (changed) panel._invalidateCleanConfiguration?.(agent.subentry_id);
}

export function overviewDetailPatch(kind, response, facts = {}) {
  const agent = response?.agent;
  const health = response?.setup_health;
  const require = condition => {
    if (!condition) throw new Error("Incomplete Overview detail response");
  };
  require(object(response) && (response.kind == null || response.kind === kind));
  if (kind === "usage") {
    const usage = response.usage;
    if (usage?.restricted === true) return {usage:{restricted:true}};
    require(object(usage) && [usage.today, usage.month, usage.lifetime].some(period => overviewCount(period?.total_tokens)));
    return {usage};
  }
  if (kind === "memory" || kind === "knowledge") {
    const detail = health?.[kind];
    const configField = kind === "memory" ? "mode" : "enabled";
    const countField = kind === "memory" ? "memory_count" : "knowledge_source_count";
    const source = kind === "memory" && Object.hasOwn(agent || {}, "personal_memory_count")
      ? "personal_memory_count" : countField;
    const configured = detail?.[configField] ?? facts[kind]?.[configField];
    require(object(detail) && (kind === "memory" ? typeof configured === "string" : typeof configured === "boolean")
      && typeof detail.available === "boolean" && (overviewCount(agent?.[source]) || detail.available === false
        || detail.repair_required === true && agent?.[source] === null));
    const count = detail.repair_required || !detail.available ? null : agent[source];
    const counts = {[countField]: count};
    if (kind === "knowledge") {
      const total = agent?.knowledge_total_source_count;
      require(total == null || overviewCount(total) && total >= count);
      counts.knowledge_total_source_count = count == null ? null : total;
    }
    return {agent: counts, setup_health: {[kind]: {...detail, [configField]: configured, loading: false}}};
  }
  if (kind === "guest_mode") {
    const status = agent?.guest_mode;
    require(object(status) && guestStates.has(status.state)
      && status.currently_active === status.state.startsWith("active"));
    return {agent: {guest_mode: status}};
  }
  const tools = health?.function_tools;
  require(object(tools) && overviewCount(tools.usable_count) && overviewCount(tools.invalid_count)
    && (tools.enabled_count == null || overviewCount(tools.enabled_count))
    && (tools.effective_count == null || overviewCount(tools.effective_count))
    && (tools.invalid_group_count == null || overviewCount(tools.invalid_group_count))
    && (tools.validation_error == null || typeof tools.validation_error === "string")
    && (agent?.function_group_count === undefined || countOrNull(agent.function_group_count)));
  return {
    agent: {
      function_count: tools.enabled_count,
      effective_function_count: tools.effective_count,
      configuration_issue: agent?.configuration_issue,
      ...(agent && Object.hasOwn(agent, "function_group_count") ? {function_group_count: agent.function_group_count} : {}),
    },
    setup_health: {
      function_tools: {...tools, loading: false, unavailable: false},
      exposed_entity_count: overviewCount(health.exposed_entity_count) ? health.exposed_entity_count : null,
      exposed_entity_count_loading: false,
    },
  };
}

export function settleOverviewDetail(snapshot, kind, patch, failure) {
  const next = {
    ...snapshot,
    ...patch,
    agent: {...snapshot.agent, ...patch?.agent},
    setup_health: {...snapshot.setup_health, ...patch?.setup_health},
    loading: {...snapshot.loading, [kind]: false},
    load_errors: (snapshot.load_errors || []).filter(issue => issue.key !== kind),
    stale: {...snapshot.stale},
  };
  if (!failure) {
    delete next.stale[kind];
    if (kind === "setup_health" && overviewCount(patch.agent.function_group_count)) {
      next.agent.metadata_errors = (next.agent.metadata_errors || []).filter(issue => issue.key !== "function_groups");
    }
    const partial = kind === "usage" && !next.usage.restricted && (!overviewCount(next.usage.today?.total_tokens)
      || !overviewCount(next.usage.month?.total_tokens) || next.usage.totals_available === false)
      || kind === "setup_health" && next.setup_health.exposed_entity_count === null;
    if (partial) next.load_errors.push({...overviewIssue(kind, "Partial response"), partial: true});
  } else {
    next.load_errors.push(overviewIssue(kind, failure));
    if (kind === "guest_mode") {
      next.agent.guest_mode = {state: "unavailable"};
    } else if (kind === "setup_health") {
      next.agent.function_count = null;
      next.agent.effective_function_count = null;
      next.agent.configuration_issue = undefined;
      next.setup_health.function_tools = {unavailable: true, loading: false};
      next.setup_health.exposed_entity_count = null;
      next.setup_health.exposed_entity_count_loading = false;
    } else if (kind === "memory" || kind === "knowledge") {
      const config = kind === "memory" ? {mode: next.setup_health.memory?.mode} : {enabled: next.setup_health.knowledge?.enabled};
      next.setup_health[kind] = {...config, available: false, loading: false};
    }
  }
  return next;
}

export function cacheOverviewSnapshot(panel, snapshot) {
  const key = panel._sectionCacheKey?.("overview");
  if (!key || !panel._sectionCache || !panel._eocSectionCacheTimes
      || !overviewSnapshotMatches(snapshot, panel._selectedAgent?.())
      || (snapshot.catalogueEpoch || 0) !== (panel._eocModelCatalogueEpoch || 0)) return;
  panel._sectionCache.set(key, snapshot);
  if (typeof snapshot.observedAt !== "number" || snapshot.load_errors.length || Object.keys(snapshot.stale || {}).length
      || (!snapshot.usage?.restricted && (snapshot.usage?.totals_available === false
        || !overviewCount(snapshot.usage?.today?.total_tokens) || !overviewCount(snapshot.usage?.month?.total_tokens)))
      || snapshot.setup_health?.memory?.repair_required || snapshot.setup_health?.knowledge?.repair_required
      || snapshot.setup_health?.exposed_entity_count == null) {
    panel._eocSectionCacheTimes.delete(key);
  } else panel._eocSectionCacheTimes.set(key, snapshot.observedAt);
}
