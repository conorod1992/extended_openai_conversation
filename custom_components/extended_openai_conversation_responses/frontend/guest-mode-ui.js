import {adoptKeyedElements, reconcileKeyedChildren, delegateCollectionActions, setText} from "./keyed-collection.js";
import {decodeCollectionId, encodeCollectionId} from "./collection-identifiers.js";
import {embeddedFeatureStatusMarkup, selectedFeatureStatus} from "./management-feature-status-core.js";
import {formatManagementTimestamp, normalizeManagementTimestamp, browserState, memoryCollectionIdentity} from "./management-data-state.js";
export {prepareMemoryBrowser} from "./management-data-state.js";
export {formatManagementTimestamp} from "./management-data-state.js";
export const GUEST_EXCLUSION_KEYS = [
  "guest_excluded_labels", "guest_excluded_areas", "guest_excluded_domains", "guest_excluded_entities",
  "guest_control_excluded_labels", "guest_control_excluded_areas", "guest_control_excluded_domains", "guest_control_excluded_entities",
];

const MEMORY_PAGE_SIZE = 100;
const MEMORY_SEARCH_DEBOUNCE_MS = 250;

export function freshGuestPolicyDraft(config = {}) {
  const draft = JSON.parse(JSON.stringify(config));
  [...GUEST_EXCLUSION_KEYS, "guest_knowledge_source_ids", "guest_allowed_function_names", "guest_allowed_group_ids"]
    .forEach((key) => { draft[key] = []; });
  return Object.assign(draft, {
    guest_mode_enabled: true,
    guest_web_search: false,
    guest_separate_control_restrictions: false,
    guest_knowledge_policy: "off",
    guest_function_policy: "off",
    guest_shared_memory_policy: "off",
  });
}

export function renderGuestWebSearchSetting(config = {}) {
  return `<div class="guest-hosted-capabilities"><label class="toggle"><span>Allow hosted Web Search</span><input id="guest-web-search" type="checkbox" ${config.guest_web_search ? "checked" : ""}></label><p class="help">Off by default. When enabled, Guest Mode may expose hosted Web Search only when this agent's provider, API mode, and Web Search configuration support it.</p></div>`;
}


export function memorySearchProjection(memory) {
  return `${memory?.content ?? ""} ${memory?.category ?? ""} ${memory?.source ?? ""} ${memory?.subject ?? ""} ${memory?.key ?? ""}`.trim().toLocaleLowerCase();
}

const memoryCollections = new WeakMap();
const memoryEntries = records => records.map(memory => [String(memory.memory_id), memory]);

function collectionState(panel) {
  const identity = memoryCollectionIdentity(panel);
  let state = memoryCollections.get(panel);
  if (!state || state.identity !== identity) {
    state = {identity, items: new Map(), browseItems: new Map(), result: null, host: null};
    memoryCollections.set(panel, state);
  }
  if (state.result !== panel._result) {
    // Keep the first browse page available for immediate local filtering.
    state.items = new Map(memoryEntries(panel._result?.memories || []));
    state.browseItems = new Map([...state.items].slice(0, MEMORY_PAGE_SIZE));
    state.result = panel._result;
    state.searchPending = false;
    state.searchError = null;
  }
  return state;
}

function orderedMemoryItems(panel, collection = collectionState(panel)) {
  const page = panel._result?.memories || [];
  const pageIds = new Set(page.map(memory => String(memory.memory_id)));
  let pageIndex = 0;
  // Fill the visible slots in page order. Filtering a list that is already
  // ordered then only changes visibility and does not move keyed DOM nodes.
  return [...collection.items].map(([id, memory]) => pageIds.has(id) ? page[pageIndex++] : memory);
}

export function findPersistentMemory(panel, id) {
  return collectionState(panel).items.get(String(id));
}

function memoryUpdatedInstant(memory) {
  // Match backend UTC interpretation of legacy naive ISO timestamps. Preserve
  // microseconds so JS's millisecond Date precision does not introduce false ties.
  const value = normalizeManagementTimestamp(memory.updated_at);
  const millis = Date.parse(value);
  const fraction = value.match(/\.(\d+)/)?.[1] || "";
  return Number.isFinite(millis) ? millis * 1000 + Number(fraction.slice(3, 6).padEnd(3, "0")) : -Infinity;
}

export async function applyPersistentMemoryMutation(panel, response, {deletedId = null, sourceScope = panel._scopeId} = {}) {
  if (!panel._result || !Array.isArray(panel._result.memories)) return false;
  if (deletedId && response?.deleted !== 1) return false;
  const memory = response?.memory;
  if (!deletedId && !memory?.memory_id) return false;
  const id = String(deletedId || memory.memory_id);
  const collection = collectionState(panel);
  const search = browserState(panel);
  clearTimeout(search.memorySearchTimer);
  search.memorySearchSequence++;
  const remainsHere = !deletedId && response.scope_id === sourceScope;
  if (remainsHere) collection.items.set(id, memory);
  else collection.items.delete(id);
  if (collection.browseItems.has(id)) {
    if (remainsHere) collection.browseItems.set(id, memory);
    else collection.browseItems.delete(id);
  }
  const query = browserState(panel).memoryQuery;
  const matchesQuery = !query || memorySearchProjection(memory).includes(query.toLocaleLowerCase());
  const oldPage = panel._result.memories || [];
  const wasInPage = oldPage.some(item => String(item.memory_id) === id);
  // Replace in place before a stable sort to retain backend order on equal instants.
  let page = oldPage.flatMap(item => String(item.memory_id) === id ? (remainsHere && matchesQuery ? [memory] : []) : [item]);
  if (remainsHere && matchesQuery && !wasInPage) page.push(memory);
  const instants = new Map(page.map(item => [item, memoryUpdatedInstant(item)]));
  page.sort((left, right) => instants.get(right) - instants.get(left));
  const limit = Number(panel._result.limit) || MEMORY_PAGE_SIZE;
  const wasPartial = Boolean(panel._result.has_more);
  if (wasPartial) page = page.slice(0, Math.max(limit, oldPage.length));
  const pageDelta = Number(remainsHere && matchesQuery) - Number(wasInPage);
  const total = Number.isFinite(panel._result.total)
    ? (wasPartial ? Math.max(0, panel._result.total + pageDelta) : page.length)
    : undefined;
  const hasMore = wasPartial && (total === undefined || total > page.length);
  panel._result = {
    ...panel._result, memories: page, has_more: hasMore,
    ...(total === undefined ? {} : {total}),
  };
  collection.result = panel._result;
  if (!query) {
    collection.browseItems = new Map(memoryEntries(page.slice(0, MEMORY_PAGE_SIZE)));
  }
  // The backend owns Unicode casefold matching; JS lowercasing is insufficient.
  if (query && panel._query.trim() === query) {
    const addedToCompletePage = remainsHere && !wasInPage && !wasPartial;
    await runMemorySearch(panel, oldPage.length + Number(addedToCompletePage));
  }
  if (panel._query.trim() !== search.memoryQuery) scheduleMemorySearch(panel);
  return true;
}

function currentMemoryMatch(panel) {
  const query = panel._query.trim();
  if (query === browserState(panel).memoryQuery) {
    const ids = new Set((panel._result?.memories || []).map(item => String(item.memory_id)));
    return (memory, id = String(memory.memory_id)) => ids.has(id);
  }
  const localQuery = query.toLocaleLowerCase();
  return memory => memorySearchProjection(memory).includes(localQuery);
}

function memoryCard(panel, memory, matches) {
  const id = panel._e(encodeCollectionId(memory.memory_id));
  return `<article class="list-card" data-memory-id="${id}" ${matches ? "" : "hidden"}><div class="card-main clickable edit-memory" tabindex="0" role="button" data-id="${id}"><p class="primary-copy">${panel._e(memory.content)}</p><p class="meta">${panel._e(memory.category)} · ${panel._e(memory.source)} · Updated ${panel._e(panel._formatDate(memory.updated_at))}</p></div><div class="actions"><button type="button" class="secondary memory-edit-button" data-id="${id}">Edit</button>${panel._data?.is_admin && panel._scopeId === "__anonymous__" ? `<button type="button" class="secondary reassign-memory" data-id="${id}">Assign to user</button>` : ""}<button type="button" class="danger delete-memory" data-id="${id}">Delete</button></div></article>`;
}

function currentSearch(panel, identity, sequence, query) {
  return identity === memoryCollectionIdentity(panel)
    && sequence === browserState(panel).memorySearchSequence
    && panel._viewKey() === "data-memory/memories" && panel._memoryKind === "persistent"
    && panel._query.trim() === query;
}

function applySearchResult(panel, result, query) {
  const collection = collectionState(panel);
  collection.searchPending = false;
  collection.searchError = null;
  const page = result.memories || [];
  const entries = memoryEntries(page);
  if (!query) {
    collection.browseItems = new Map(entries.slice(0, MEMORY_PAGE_SIZE));
  } else {
    // Authoritative search results also refresh any corresponding browse row.
    for (const [id, memory] of entries) {
      if (collection.browseItems.has(id)) collection.browseItems.set(id, memory);
    }
  }
  // Keep the current result (including explicitly loaded pages) and the first
  // browse page. Superseded search cards are released by keyed reconciliation.
  collection.items = new Map([...collection.browseItems, ...entries]);
  panel._result = result;
  collection.result = result;
  browserState(panel).memoryQuery = query;
  // Use the renderer's existing editor-deferral mechanism, not a second editor
  // lifecycle. Search completion never enters the whole-route render path.
  if (panel.shadowRoot.querySelector("dialog[open]")) panel._eocDeferredEditorRender = true;
  else reconcilePersistentMemories(panel);
}

async function runMemorySearch(panel, extent = MEMORY_PAGE_SIZE) {
  const state = browserState(panel);
  const query = panel._query.trim();
  const sequence = ++state.memorySearchSequence;
  const identity = memoryCollectionIdentity(panel);
  const action = query ? "search" : "list";
  const collection = collectionState(panel);
  collection.searchPending = true;
  collection.searchError = null;
  applyMemoryFilter(panel);
  try {
    let result;
    let offset = 0;
    const memories = new Map();
    do {
      result = await panel._call("memories", action, {
        scope_id: panel._scopeId, query, limit: MEMORY_PAGE_SIZE, offset,
      });
      if (!currentSearch(panel, identity, sequence, query)) return;
      const page = result.memories || [];
      for (const memory of page) memories.set(String(memory.memory_id), memory);
      if (!page.length) break;
      offset += page.length;
    } while (result.has_more && offset < extent);
    applySearchResult(panel, {...result, memories: [...memories.values()]}, query);
  } catch (err) {
    if (currentSearch(panel, identity, sequence, query)) {
      collection.searchPending = false;
      collection.searchError = err.message || String(err);
      applyMemoryFilter(panel);
      panel._toast(`Unable to search memories: ${err.message || String(err)}`, true);
    }
  }
}

function scheduleMemorySearch(panel) {
  const state = browserState(panel);
  clearTimeout(state.memorySearchTimer);
  // Invalidate in-flight work immediately, including A -> B -> A typing.
  state.memorySearchSequence++;
  const identity = memoryCollectionIdentity(panel), query = panel._query.trim();
  const sequence = state.memorySearchSequence;
  const collection = collectionState(panel);
  collection.searchError = null;
  collection.searchPending = query !== state.memoryQuery;
  if (!collection.searchPending) return;
  state.memorySearchTimer = setTimeout(() => {
    if (currentSearch(panel, identity, sequence, query)) void runMemorySearch(panel);
  }, MEMORY_SEARCH_DEBOUNCE_MS);
}

async function loadMoreMemories(panel, button) {
  if (button.disabled) return;
  const state = browserState(panel);
  const current = panel._result?.memories || [];
  const query = panel._query.trim();
  if (query !== state.memoryQuery) return;
  const sequence = state.memorySearchSequence, identity = memoryCollectionIdentity(panel);
  panel._setSaving(button, true, "Loading…");
  try {
    const result = await panel._call("memories", query ? "search" : "list", {
      scope_id: panel._scopeId, query, limit: MEMORY_PAGE_SIZE, offset: current.length,
    });
    if (!currentSearch(panel, identity, sequence, query)) return;
    const memories = [...new Map(memoryEntries([...current, ...(result.memories || [])])).values()];
    applySearchResult(panel, {...result, memories}, query);
  } catch (err) {
    if (currentSearch(panel, identity, sequence, query)) panel._toast(`Unable to load more memories: ${err.message || String(err)}`, true);
  } finally {
    panel._setSaving(button, false);
    if (hasPersistentMemoryCollection(panel)) applyMemoryFilter(panel);
  }
}

export async function finishMemoryBrowserLoad(panel) {
  if (panel._viewKey() === "data-memory/memories" && panel._memoryKind === "persistent" && !panel._busy && !panel._error) {
    const query = panel._query.trim();
    if (query && query !== browserState(panel).memoryQuery) await runMemorySearch(panel);
  }
}

const memoryStatusMarkup = panel => {
  const current = selectedFeatureStatus(panel, "memory");
  const mode = String(current?.mode || panel._selectedAgent?.()?.memory_mode || "").toLowerCase();
  const status = {
    state: current?.state || (mode === "off" ? "disabled" : mode ? "enabled" : "unknown"),
    label: current?.label || ({automatic:"Automatic", manual:"Manual", off:"Off"}[mode] || "View settings"),
    detail: current?.enabled === false || mode === "off"
      ? "Stored memories remain available to manage, but this assistant cannot use them."
      : "The assistant can use long-term memories when the request scope permits it.",
  };
  return embeddedFeatureStatusMarkup(panel, "Long-term memory", status, {page:"data-memory", subsection:"memory-settings", label:"Configure"});
};

export function renderPersistentMemories(panel) {
  const items = orderedMemoryItems(panel);
  const matches = currentMemoryMatch(panel);
  return `<section class="content-card" data-persistent-memories data-collection-identity="${panel._e(memoryCollectionIdentity(panel))}"><div class="section-heading"><div><h2>Long-term memories</h2><p>Long-term facts the assistant can reuse in future conversations. <button type="button" class="guide-topic-link guide-link" data-guide-topic="memory">Learn more</button></p></div><button type="button" id="add-memory">+ Add memory</button></div><div data-memory-feature-status>${memoryStatusMarkup(panel)}</div><nav class="config-jumps memory-kind-nav" aria-label="Memory view"><button type="button" class="secondary memory-kind" data-kind="persistent" aria-current="page">Long-term</button><button type="button" class="secondary memory-kind" data-kind="temporary">Short-term</button></nav><input id="list-search" class="search" type="search" value="${panel._e(panel._query)}" placeholder="Search memories" aria-label="Search memories"><p class="help" role="status" data-memory-search-status></p><button type="button" class="secondary" id="retry-memory-search" hidden>Retry search</button><div class="list memory-list">${items.map(memory => memoryCard(panel, memory, matches(memory))).join("")}<div data-memory-empty>${panel._empty(panel._query.trim() ? "No memories match this search." : "No long-term memories yet.")}</div></div><div class="section-actions" data-memory-pagination ${panel._result?.has_more ? "" : "hidden"}><button type="button" class="secondary" id="load-more-memories">Load more ${browserState(panel).memoryQuery ? "matches" : "memories"}</button></div></section>`;
}

function applyMemoryFilter(panel) {
  const collection = collectionState(panel);
  if (!collection.host?.isConnected) return;
  const query = panel._query.trim();
  const backendQuery = browserState(panel).memoryQuery;
  const matches = currentMemoryMatch(panel);
  let visible = 0;
  for (const [key, record] of collection.cards) {
    const id = decodeCollectionId(key);
    const memory = collection.items.get(id);
    const show = matches(memory, id);
    if (record.node.hidden === show) record.node.hidden = !show;
    if (show) visible++;
  }
  const pending = collection.searchPending || query !== backendQuery && !collection.searchError;
  const failure = collection.searchError;
  collection.empty.hidden = visible > 0 || Boolean(pending || failure);
  const status = collection.host.querySelector("[data-memory-search-status]");
  setText(status, pending ? "Searching all memories… Showing any matches from loaded records." : failure ? "Search failed. Any visible matches are from loaded records; the full search is unavailable." : "");
  collection.host.querySelector("#retry-memory-search").hidden = !failure;
  const message = query ? "No memories match this search." : "No long-term memories yet.";
  setText(collection.empty.firstElementChild || collection.empty, message);
  collection.host.querySelector("[data-memory-pagination]").hidden = !panel._result?.has_more || query !== backendQuery || Boolean(pending || failure);
  const button = collection.host.querySelector("#load-more-memories");
  if (!button.disabled) setText(button, `Load more ${backendQuery ? "matches" : "memories"}`);
}

export function hasPersistentMemoryCollection(panel) {
  const collection = memoryCollections.get(panel);
  return Boolean(collection?.identity === memoryCollectionIdentity(panel) && collection.host?.isConnected
    && collection.host === panel.shadowRoot.querySelector("[data-persistent-memories]"));
}

export function reconcilePersistentMemories(panel) {
  const collection = collectionState(panel);
  if (!collection.host || collection.host !== panel.shadowRoot.querySelector("[data-persistent-memories]")) return false;
  const items = orderedMemoryItems(panel, collection);
  const matches = currentMemoryMatch(panel);
  reconcileKeyedChildren(collection.list, collection.cards, items, memory => encodeCollectionId(memory.memory_id),
    memory => JSON.stringify([memory.content, memory.category, memory.source, memory.updated_at, panel._data?.is_admin]),
    memory => memoryCard(panel, memory, matches(memory)), [collection.empty]);
  // This small status region is independent of the large card collection.
  const markup = memoryStatusMarkup(panel);
  if (collection.statusMarkup !== markup) {
    const statusHost = panel.shadowRoot.querySelector("[data-memory-feature-status]");
    statusHost.innerHTML = markup;
    statusHost.querySelector(".inline-route")?.addEventListener("click", () => panel._navigate("data-memory", "memory-settings"));
    collection.statusMarkup = markup;
  }
  applyMemoryFilter(panel);
  return true;
}

function bindPersistentMemories(panel) {
  if (panel._viewKey() !== "data-memory/memories" || panel._memoryKind !== "persistent") return;
  const host = panel.shadowRoot.querySelector("[data-persistent-memories]");
  if (!host) return;
  const collection = collectionState(panel);
  if (collection.host !== host) {
    collection.host = host;
    collection.statusMarkup = memoryStatusMarkup(panel);
    collection.list = host.querySelector(".memory-list");
    collection.cards = adoptKeyedElements(collection.list, "[data-memory-id]", "memoryId");
    collection.empty = collection.list.querySelector("[data-memory-empty]");
    reconcilePersistentMemories(panel);
    host.querySelector("#list-search").addEventListener("input", event => { panel._query = event.target.value; filterPersistentMemories(panel); });
  }
  delegateCollectionActions(host, "#add-memory,.edit-memory,.memory-edit-button,.delete-memory,.reassign-memory,.memory-kind,#load-more-memories,#retry-memory-search", control => {
    if (control.matches(".delete-memory")) void panel._deleteMemory(decodeCollectionId(control.dataset.id), false, control);
    else if (control.matches(".reassign-memory")) panel._openReassign(decodeCollectionId(control.dataset.id));
    else if (control.matches("#load-more-memories")) void loadMoreMemories(panel, control);
    else if (control.matches("#retry-memory-search")) {
      const query = panel._query.trim();
      const extent = query === browserState(panel).memoryQuery ? panel._result?.memories?.length : undefined;
      void runMemorySearch(panel, extent);
    }
    else if (control.matches(".memory-kind")) {
      if (control.dataset.kind === panel._memoryKind) return;
      panel._memoryKind = control.dataset.kind; panel._query = "";
      void panel._loadSection();
    } else void panel._openMemory(decodeCollectionId(control.dataset.id));
  });
}


export function filterPersistentMemories(panel) {
  scheduleMemorySearch(panel);
  applyMemoryFilter(panel);
}

export function bindMemoryBrowser(panel) {
  bindPersistentMemories(panel);
  const guest = panel.shadowRoot.querySelector("#guest-web-search");
  if (guest && !guest.__eocMemoryBrowserBound) {
    guest.__eocMemoryBrowserBound = true;
    guest.addEventListener("change", event => {
      if (panel._guestDraft) panel._guestDraft.guest_web_search = Boolean(event.currentTarget.checked);
    });
  }
}
