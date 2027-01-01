import {decodeCollectionId, encodeCollectionId} from "./collection-identifiers.js";

const CONVERSATIONS_VIEW = "data-memory/conversations";
const LIST_PAGE_LIMIT = 50;
const SEARCH_PAGE_LIMIT = 20;
const TURN_PAGE_LIMIT = 20;

function integer(value, fallback = 0) {
  const number = Number(value);
  return Number.isFinite(number) ? Math.max(0, Math.trunc(number)) : fallback;
}

function pageLabel(meta = {}, noun = "items") {
  const offset = integer(meta.offset);
  const returned = integer(meta.returned, Array.isArray(meta.sessions) ? meta.sessions.length : 0);
  const total = Number.isFinite(Number(meta.total)) ? integer(meta.total) : null;
  if (!returned) return total === null ? `No ${noun}` : `0 of ${total.toLocaleString()} ${noun}`;
  const range = `${(offset + 1).toLocaleString()}–${(offset + returned).toLocaleString()}`;
  return total === null ? `${range} ${noun}` : `${range} of ${total.toLocaleString()} ${noun}`;
}

const scopeLabels = new Map([
  ["authenticated_user", "Signed-in user"],
  ["device_mapping", "Device assignment"],
  ["agent_default_user", "Default voice user"],
  ["shared_voice_policy", "Shared household"],
  ["legacy_anonymous", "Legacy anonymous session"],
]);

function conversationMetadata(item) {
  if (item.searchMatch) return "Matching turn";
  const count = integer(item.turn_count);
  const scope = scopeLabels.get(item.scope_source);
  return [count === 1 ? "1 turn" : count + " turns", scope].filter(Boolean).join(" · ");
}

function searchSessionRows(found) {
  return (found?.results || []).map((item) => ({
    ...item,
    last_message_at: item.timestamp,
    searchMatch: true,
  }));
}

function conversationResult(panel) {
  return panel._contentData || panel._result || {};
}

function setSessionResult(target, response, mode) {
  target.sessions = mode === "search"
    ? {...response, sessions: searchSessionRows(response)}
    : response;
}

async function loadConversationPage(panel, offset) {
  const token = (panel._eocHistoryLoadToken || 0) + 1;
  panel._eocHistoryLoadToken = token;
  panel._eocHistoryPagePending = true;
  const mode = panel._eocHistoryMode === "search" ? "search" : "list";
  const query = mode === "search" ? (panel._eocHistoryQuery || "") : "";
  const scopeId = panel._scopeId;
  const agentId = panel._agentId;
  const target = conversationResult(panel);
  const sessions = target.sessions;
  const visit = panel._loadToken;
  // Keep this list-only lazy chunk independent of configuration authoring.
  const authenticationGeneration = panel._eocAuthenticationGeneration || 0;
  const entryId = panel._selectedAgent?.()?.entry_id;
  const userId = panel.hass?.user?.id;
  panel._eocHistoryPendingSessions = sessions;
  panel._eocHistoryPageError = null;
  const stillCurrent = () => panel._eocHistoryLoadToken === token
    && (panel._eocAuthenticationGeneration || 0) === authenticationGeneration
    && panel._selectedAgent?.()?.entry_id === entryId && panel.hass?.user?.id === userId
    && panel._agentId === agentId
    && panel._scopeId === scopeId
    && panel._viewKey?.() === CONVERSATIONS_VIEW
    && panel._loadToken === visit && conversationResult(panel).sessions === sessions
    && panel._eocHistoryMode === mode
    && (mode !== "search" || (panel._eocHistoryQuery || "") === query);
  decorateConversationPager(panel);
  try {
    const extra = {
      scope_id: scopeId,
      offset: integer(offset),
      limit: mode === "search" ? SEARCH_PAGE_LIMIT : LIST_PAGE_LIMIT,
    };
    if (mode === "search") extra.query = query;
    const response = await panel._call("conversations", mode, extra);
    if (!stillCurrent()) return false;
    const current = conversationResult(panel);
    setSessionResult(current, response, mode);
    panel._eocHistoryResult = {sessions:current.sessions, mode, query};
    return true;
  } catch (err) {
    if (stillCurrent()) {
      panel._eocHistoryPageError = {sessions, offset, message:err.message || String(err)};
      panel._toast(`Unable to load conversation history: ${err.message || String(err)}`, true);
    }
    return false;
  } finally {
    if (panel._eocHistoryLoadToken === token) {
      panel._eocHistoryPagePending = false;
      panel._render();
    }
  }
}

function decorateConversationPager(panel) {
  if (panel._viewKey?.() !== CONVERSATIONS_VIEW) return;
  const input = panel.shadowRoot?.querySelector("#archive-query");
  const card = input?.closest(".content-card");
  if (!input || !card) return;
  const draft = panel._eocHistoryDraft || "";
  if (input.value !== draft) input.value = draft;

  const target = conversationResult(panel);
  const sessions = target.sessions;
  const successful = panel._eocHistoryResult && panel._eocHistoryResult.sessions === target.sessions ? panel._eocHistoryResult : {mode:"list", query:""};
  const pending = panel._eocHistoryPagePending && panel._eocHistoryPendingSessions === target.sessions;
  const error = panel._eocHistoryPageError && panel._eocHistoryPageError.sessions === target.sessions ? panel._eocHistoryPageError : null;
  const existing = card.querySelector(".eoc-history-pager");
  const focusedAction = existing?.contains(panel.shadowRoot.activeElement) ? panel.shadowRoot.activeElement.textContent : null;
  existing?.remove();
  // Only a completed collection can supply a count. The section itself
  // owns initial loading, failure and retry messages.
  if (!sessions || target.loading?.sessions || target.load_errors?.some(issue => issue.key === "sessions")) return;
  // Starting a search only redraws the pager. Retire the last empty
  // message too, including a failed page's retry hint.
  if (pending && !sessions.sessions?.length) card.querySelector(".list > .empty")?.remove();
  const pager = document.createElement("div");
  pager.className = "section-actions eoc-history-pager";

  const status = document.createElement("small");
  status.className = "meta";
  status.tabIndex = -1;
  status.style.marginRight = "auto";
  status.setAttribute("role", "status");
  status.textContent = (pending || error) && !sessions.sessions?.length
    ? pending ? "Loading results…" : "Unable to load results."
    : `${pending ? "Loading; showing previous results. " : error ? "Unable to load results; showing previous results. " : ""}${pageLabel(
    sessions,
    successful.mode === "search" ? "matching turns" : "conversations",
  )}${successful.mode === "search" ? ` for “${successful.query}”` : ""}${sessions.browse_limit_reached ? ". Browse limit reached. Narrow your search to see more results." : ""}`;
  pager.append(status);
  if (error && !pending) {
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "secondary";
    retry.textContent = "Retry";
    retry.addEventListener("click", () => void loadConversationPage(panel, error.offset));
    pager.append(retry);
  }

  if (panel._eocHistoryMode === "search") {
    const clear = document.createElement("button");
    clear.type = "button";
    clear.className = "secondary";
    clear.textContent = "Clear search";
    clear.addEventListener("click", () => {
      panel._eocHistoryMode = "list";
      panel._eocHistoryQuery = "";
      panel._eocHistoryDraft = "";
      void loadConversationPage(panel, 0);
    });
    pager.append(clear);
  }

  const previous = document.createElement("button");
  previous.type = "button";
  previous.className = "secondary";
  previous.textContent = "Previous";
  const offset = integer(sessions.offset);
  const limit = Math.max(1, integer(sessions.limit, panel._eocHistoryMode === "search" ? SEARCH_PAGE_LIMIT : LIST_PAGE_LIMIT));
  const showingDifferentSearch = successful.mode !== (panel._eocHistoryMode || "list")
    || (successful.mode === "search" && successful.query !== panel._eocHistoryQuery);
  previous.disabled = offset === 0 || pending || Boolean(error && showingDifferentSearch);
  previous.addEventListener("click", () => void loadConversationPage(panel, Math.max(0, offset - limit)));
  pager.append(previous);

  const next = document.createElement("button");
  next.type = "button";
  next.className = "secondary";
  next.textContent = "Next";
  next.disabled = !sessions.has_more || pending || Boolean(error);
  const nextOffset = sessions.next_offset == null
    ? offset + integer(sessions.returned, (sessions.sessions || []).length)
    : integer(sessions.next_offset);
  next.addEventListener("click", () => void loadConversationPage(panel, nextOffset));
  pager.append(next);

  card.append(pager);
  if (focusedAction !== null && !panel.shadowRoot.activeElement) {
    const replacement = [...pager.querySelectorAll("button")].find(button => !button.disabled && button.textContent === focusedAction);
    (replacement || status).focus({preventScroll:true});
  }
}

function renderTurns(panel, data) {
  return (data.turns || []).map((turn) => `<article class="turn"><div class="message user"><strong>You</strong><p>${panel._e(turn.user_text)}</p></div><div class="message assistant"><strong>Assistant</strong><p>${panel._e(turn.assistant_text)}</p></div><small>${panel._e(panel._formatDate(turn.timestamp))}</small></article>`).join("") || panel._empty("No turns retained on this page.");
}

function renderTurnPager(data, history, future, current, navigate) {
  const pager = document.createElement("div");
  pager.className = "section-actions eoc-turn-pager";
  const status = document.createElement("small");
  status.className = "meta";
  status.style.marginRight = "auto";
  status.textContent = pageLabel(data, "turns")
    + (integer(data.text_offset) ? " · Starts mid-turn" : "")
    + (integer(data.next_text_offset) ? " · Turn continues" : "");
  pager.append(status);

  const hasEarlier = integer(data.start_turn) > 0 || integer(data.text_offset) > 0;
  if (hasEarlier) {
    const start = document.createElement("button");
    start.type = "button";
    start.className = "secondary";
    start.textContent = "Start of conversation";
    start.addEventListener("click", () => void navigate({mode: "get", start_turn: 0, text_offset: 0}, [], []));
    pager.append(start);
  }

  const previous = document.createElement("button");
  previous.type = "button";
  previous.className = "secondary";
  previous.textContent = "Previous turns";
  previous.disabled = !history.length && !hasEarlier;
  previous.addEventListener("click", () => {
    if (history.length) {
      void navigate(history.at(-1), history.slice(0, -1), [current, ...future]);
    } else if (hasEarlier) {
      // Search hits have no visited history. Request the nearest earlier
      // content rather than assuming a fixed number of turns per page.
      void navigate(
        {mode: "before", start_turn: integer(data.start_turn), text_offset: integer(data.text_offset)},
        [], [current, ...future],
      );
    }
  });
  pager.append(previous);

  const next = document.createElement("button");
  next.type = "button";
  next.className = "secondary";
  next.textContent = "Next turns";
  next.disabled = !future.length && !data.has_more;
  next.addEventListener("click", () => {
    if (future.length) {
      void navigate(future[0], [...history, current], future.slice(1));
    } else if (data.has_more) {
      void navigate(
        {mode: "get", start_turn: integer(data.next_start_turn), text_offset: integer(data.next_text_offset)},
        [...history, current], [],
      );
    }
  });
  pager.append(next);
  return pager;
}

function appendSessionStatus(body, message, retry) {
  const status = document.createElement("div");
  status.className = "section-actions";
  const text = document.createElement("span");
  text.setAttribute("role", retry ? "alert" : "status");
  text.textContent = message;
  status.append(text);
  if (retry) {
    text.className = "inline-error";
    const button = document.createElement("button");
    button.type = "button";
    button.className = "secondary";
    button.textContent = "Retry loading turns";
    button.addEventListener("click", retry);
    status.append(button);
  }
  body.append(status);
  return status;
}

export function bindConversationActions(panel) {
  const root = panel.shadowRoot;
  const host = root.querySelector("#archive-query")?.closest(".content-card");
  if (!host || host.__eocHistoryActionsBound) return;
  host.__eocHistoryActionsBound = true;
  root.querySelectorAll(".open-session, .view-session").forEach(element => panel._activate(element, () => openSession(panel, decodeCollectionId(element.dataset.id), element.dataset.startTurn, element.dataset.textOffset)));
  root.querySelectorAll(".delete-session").forEach(button => button.addEventListener?.("click", event => {
    event.stopPropagation();
    panel._deleteSession(decodeCollectionId(button.dataset.id), button);
  }));
  root.querySelector("#archive-search")?.addEventListener("click", () => searchArchive(panel));
  const input = root.querySelector("#archive-query");
  input?.addEventListener("input", () => { panel._eocHistoryDraft = input.value; });
  input?.addEventListener("keydown", event => {
    if (event.key !== "Enter" || event.isComposing || root.querySelector("#archive-search").disabled) return;
    event.preventDefault();
    void searchArchive(panel);
  });
}

async function searchArchive(panel) {
  const input = panel.shadowRoot.querySelector("#archive-query");
  panel._eocHistoryDraft = input?.value || "";
  const query = panel._eocHistoryDraft.trim();
  if (!query) {
    panel._eocHistoryMode = "list";
    panel._eocHistoryQuery = "";
    await loadConversationPage(panel, 0);
    return;
  }
  panel._eocHistoryMode = "search";
  panel._eocHistoryQuery = query;
  await loadConversationPage(panel, 0);
}

async function openSession(panel, sessionId, startTurn = 0, textOffset = 0) {
  const agentId = panel._agentId;
  const scopeId = panel._scopeId;
  const authenticationGeneration = panel._eocAuthenticationGeneration || 0;
  const entryId = panel._selectedAgent?.()?.entry_id;
  const userId = panel.hass?.user?.id;
  panel._ensureOwnedDialog("session-dialog");
  const root = panel.shadowRoot;
  const dialog = root.querySelector("#session-dialog");
  const title = root.querySelector("#session-title");
  const body = root.querySelector("#session-body");
  const token = (panel._eocSessionLoadToken || 0) + 1;
  panel._eocSessionLoadToken = token;
  const stillCurrent = () => panel._eocSessionLoadToken === token
    && dialog.open && root.querySelector("#session-dialog") === dialog
    && panel._agentId === agentId && panel._scopeId === scopeId
    && panel._selectedAgent?.()?.entry_id === entryId && panel.hass?.user?.id === userId
    && (panel._eocAuthenticationGeneration || 0) === authenticationGeneration;
  let hasPage = false;
  let pending = false;
  let feedback;
  const navigate = async (current, history, future) => {
    if (pending || !stillCurrent()) return;
    pending = true;
    feedback?.remove();
    if (hasPage) {
      feedback = appendSessionStatus(body, "Loading turns…");
    } else {
      title.textContent = "Loading conversation…";
      body.innerHTML = panel._loading();
    }
    try {
      const before = current.mode === "before";
      const cursor = before
        ? {before_turn: current.start_turn, before_text_offset: current.text_offset}
        : {start_turn: current.start_turn, text_offset: current.text_offset};
      const data = await panel._call("conversations", before ? "get_before" : "get", {
        scope_id: scopeId,
        session_id: sessionId,
        ...cursor,
        limit: TURN_PAGE_LIMIT,
      });
      if (!stillCurrent()) return;
      const turns = renderTurns(panel, data);
      const pager = renderTurnPager(data, history, future, current, navigate);
      title.textContent = data.session?.title || "Untitled conversation";
      body.innerHTML = turns;
      body.append(pager);
      feedback = undefined;
      hasPage = true;
    } catch (err) {
      if (!stillCurrent()) return;
      feedback?.remove();
      if (!hasPage) {
        title.textContent = "Unable to load conversation";
        body.innerHTML = "";
      }
      feedback = appendSessionStatus(body, `Unable to load turns. ${err?.message || String(err)}`,
        () => void navigate(current, history, future));
    } finally {
      pending = false;
    }
  };
  if (!dialog.open) dialog.showModal();
  await navigate({mode: "get", start_turn: integer(startTurn), text_offset: integer(textOffset)}, [], []);
}

export {
  decorateConversationPager,
  LIST_PAGE_LIMIT,
  SEARCH_PAGE_LIMIT,
  TURN_PAGE_LIMIT,
  pageLabel,
  searchSessionRows,
  loadConversationPage,
  searchArchive,
  openSession,
};

function activeConversationMarkup(panel, result) {
  const active = result.active?.active || [];
  const loading = result.loading || {};
  return `${loading.active ? '<p class="help">Loading active conversations…</p>' : ""}${historyErrors(panel, result, ["active"])}${panel._data?.is_admin && active.length ? `<section class="content-card"><div class="section-heading"><div><h2>Active conversations</h2><p>Recent conversations that can continue when the same user or voice device speaks again.</p></div></div><div class="list">${active.map((item) => `<article class="list-card"><div class="card-main"><h3>${panel._e(item.label)}</h3><p class="meta">Last active ${panel._e(panel._formatDate(item.last_active))} · Expires ${panel._e(panel._formatDate(item.expires_at))}</p></div><div class="actions"><button type="button" class="danger end-active" data-key="${panel._e(item.key)}">Start fresh next time</button></div></article>`).join("")}</div></section>` : ""}`;
}

function historyErrors(panel, result, keys) {
  return (result.load_errors || []).filter(issue => keys.includes(issue.key)).map(issue =>
    `<div class="notice" role="alert"><strong>${panel._e(issue.label)} unavailable</strong><p>${panel._e(issue.message)}</p><button type="button" class="secondary" data-history-retry="${panel._e(issue.key)}">Retry ${panel._e(issue.label.toLowerCase())}</button></div>`,
  ).join("");
}

export function reconcileActiveConversations(panel) {
  if (panel._viewKey?.() !== "data-memory/conversations" || panel._busy) return false;
  const host = panel.shadowRoot?.querySelector?.("[data-eoc-active-conversations]");
  if (!host) return false;
  host.innerHTML = activeConversationMarkup(panel, panel._contentData || {});
  panel._bindActiveConversationActions?.();
  return true;
}

export function renderConversations(panel) {
  const result = panel._contentData || panel._result || {};
  const completedMode = panel._eocHistoryResult && panel._eocHistoryResult.sessions === result.sessions ? panel._eocHistoryResult.mode : "list";
  const emptyMessage = panel._eocHistoryPageError && panel._eocHistoryPageError.sessions === result.sessions ? "No previous results to display. Retry loading conversations."
    : panel._eocHistoryPagePending && panel._eocHistoryPendingSessions === result.sessions ? "Loading results…"
      : result.loading?.sessions ? "Loading retained conversations…"
        : completedMode === "search" ? "No conversations match this search." : "No retained conversations in this scope.";
  const errors = historyErrors(panel, result, ["scopes", "sessions"]);
  const canSearch = !result.loading?.sessions && Boolean(result.sessions)
    && !result.load_errors?.some(issue => issue.key === "sessions");
  const content = `<div data-eoc-active-conversations>${activeConversationMarkup(panel, result)}</div>
    <section class="content-card"><div class="section-heading"><div><h2>Retained conversations</h2><p>Search and review conversations for the selected scope.</p></div></div>${errors}<div class="search-row"><input id="archive-query" type="search" placeholder="Search retained conversations" aria-label="Search retained conversations"><button type="button" id="archive-search" ${canSearch ? "" : "disabled"}>Search</button></div><div class="list">${(result.sessions?.sessions || []).map((item) => {
      const id = panel._e(encodeCollectionId(item.session_id));
      const cursor = `data-start-turn="${integer(item.turn_index)}" data-text-offset="${integer(item.text_offset)}" data-id="${id}"`;
      return `<article class="list-card"><div class="card-main clickable open-session" tabindex="0" role="button" ${cursor}><h3>${panel._e(item.title || "Untitled conversation")}</h3><p class="meta">${panel._e(panel._formatDate(item.last_message_at))} · ${panel._e(conversationMetadata(item))}</p>${item.excerpt ? `<p class="search-excerpt">${panel._e(item.excerpt)}</p>` : ""}</div><div class="actions"><button type="button" class="secondary view-session" ${cursor}>View</button><button type="button" class="danger delete-session" data-id="${id}">Delete</button></div></article>`;
    }).join("") || (errors && !canSearch ? "" : panel._empty(emptyMessage))}</div></section>`;
  return content;
}
