import {watchLiveStatus, stopLiveStatus} from "./management-live-status.js";
import {captureAuthentication} from "./authentication-presentation.js";
import {captureActionFocus, destinationHeading} from "./management-focus.js";
import {broadcastShortcut, overviewTitle, updateBroadcastShortcut} from "./overview-destination.js";
import {OVERVIEW_DETAILS, overviewCount} from "./overview-snapshot.js";
import {buildSetupHealth} from "./overview-health.js";
import {assistantSetup} from "./assistant-actions-menu.js";

function card(panel, title, status, detail, page, section, action, icon, tone = "neutral", warning = "") {
  return `<article class="dashboard-card dashboard-tone-${tone}" data-overview-section="${section}"><div class="dashboard-card-main"><span class="dashboard-icon" aria-hidden="true"><ha-icon icon="${panel._e(icon)}"></ha-icon></span><div><h3>${panel._e(title)}</h3><strong>${panel._e(String(status))}</strong><p>${panel._e(detail)}</p>${warning ? `<p role="status">${panel._e(warning)}</p>` : ""}</div></div>${panel._canAccessView?.(page, section) === false ? "" : `<button type="button" class="secondary dashboard-action" data-overview-focus="dashboard:${section}" data-page="${page}" data-subsection="${section}">${action}</button>`}</article>`;
}

const HEALTH_ICONS = {
  ready: "mdi:check-circle-outline",
  warning: "mdi:alert-circle-outline",
  error: "mdi:close-circle-outline",
  neutral: "mdi:minus-circle-outline",
  unknown: "mdi:help-circle-outline",
};

function healthAction(panel, health, check) {
  if (!health.can_manage || !check.action) return "";
  const label = {
    provider_runtime: "Run live test",
    model_lifecycle: "Change model",
    instructions: "Review",
    home_assistant_exposure: "Review",
    memory: "Configure",
    knowledge: "Manage",
    web_search: check.state === "warning" ? "Fix" : "Configure",
  }[check.id] || "Review";
  return `<button type="button" class="secondary setup-health-action" data-overview-focus="health:${panel._e(check.id)}" data-page="${panel._e(check.action.page || "")}" data-subsection="${panel._e(check.action.subsection || "")}" data-target="${panel._e(check.action.target || "")}">${panel._e(label)}</button>`;
}

function setupHealthMarkup(panel, health, cards) {
  if (!health?.checks?.length) return "";
  const state = ["ready", "warning", "error"].includes(health.state) ? health.state : "ready";
  const errors = Number(health.error_count || 0);
  const warnings = Number(health.warning_count || 0);
  const unknown = Number(health.unknown_count || 0);
  const issues = errors + warnings;
  const summaryTitle = errors
    ? "Needs attention"
    : warnings
      ? "Review recommended"
      : unknown
        ? "Status incomplete"
        : "Ready";
  const summaryDetail = issues && unknown
    ? `${issues} ${issues === 1 ? "issue" : "issues"} to review · ${unknown} ${unknown === 1 ? "check" : "checks"} unavailable`
    : issues
      ? `${issues} ${issues === 1 ? "issue" : "issues"} to review`
      : unknown
        ? `${unknown} ${unknown === 1 ? "check" : "checks"} unavailable`
        : "Core setup looks ready";
  return `<section class="content-card configuration-health setup-health setup-health-${state}" aria-label="Configuration and health">
    <div class="setup-health-heading">
      <h2>Configuration & health</h2>
      <div class="setup-health-summary" role="status"><strong>${panel._e(summaryTitle)}</strong><span>${panel._e(summaryDetail)}</span></div>
    </div>
    ${health.checks.some(check => ["error", "warning"].includes(check.state)) ? `<ul class="notice ${errors ? "error" : "warning"} configuration-health-issues" aria-label="Health issues">${health.checks.filter(check => ["error", "warning"].includes(check.state)).map(check => `<li><strong>${panel._e(check.title)}:</strong> ${panel._e(check.value)}${healthAction(panel, health, check)}</li>`).join("")}</ul>` : ""}
    ${cards}
    <details class="eoc-details-base" id="overview-health-details"><summary data-overview-focus="health-details">Detailed health checks</summary>
    <div class="setup-health-grid">
      ${health.checks.map((check) => {
        const checkState = HEALTH_ICONS[check.state] ? check.state : "unknown";
        const actionMarkup = ["error", "warning"].includes(check.state) ? "" : healthAction(panel, health, check);
        return `<article class="setup-health-check setup-health-check-${checkState}" data-health-check="${panel._e(check.id)}"><ha-icon class="setup-health-icon" icon="${HEALTH_ICONS[checkState]}" aria-hidden="true"></ha-icon><div class="setup-health-copy"><span>${panel._e(check.title)}</span><strong>${panel._e(check.value)}</strong><p>${panel._e(check.detail)}</p></div>${actionMarkup}</article>`;
      }).join("")}
    </div>
    <p class="setup-health-footnote"><ha-icon icon="mdi:information-outline" aria-hidden="true"></ha-icon> Connection tests only run when you start one from Diagnostics.</p>
    </details>
  </section>`;
}

const broadcastCard = '<section id="broadcast-card" class="content-card" aria-label="Broadcast"><p class="empty">Loading Broadcast…</p></section>';
const activeGuest = status => ["active", "active_indefinitely"].includes(status.state);
const unrestrictedGuest = status => activeGuest(status)
  && (status.has_home_assistant_restrictions ?? status.has_home_assistant_exclusions) === false;
const guestLabel = (panel, status) => !status.state || status.state === "unavailable"
  ? "Status unavailable" : panel._titleCase(String(status.state || "inactive").replaceAll("_"," "));
const guestInEffect = status => activeGuest(status) || status.state === "scheduled";
const guestWarning = status => unrestrictedGuest(status)
  ? '<div class="notice warning"><strong>Review recommended</strong><p>Guest Mode is active without configured Home Assistant exclusions.</p></div>'
  : "";

function overviewRefreshButton(refreshing = false) {
  return `<button type="button" class="secondary" data-overview-refresh="" data-overview-focus="refresh" ${refreshing ? "aria-disabled=true" : ""}>${refreshing ? "Refreshing Overview…" : "Refresh Overview"}</button>`;
}

export function renderOverview(panel, agent) {
  if (!agent) {
    return `<section class="page-intro overview-page-intro">${overviewTitle}${assistantSetup(panel)}${broadcastShortcut}${overviewRefreshButton()}</section>${broadcastCard}`;
  }
  const result = panel._result || {};
  const snapshot = result.agent || agent;
  const usage = result.usage || {};
  const conversations = result.conversations || {};
  const retentionDays = conversations.archive_retention_days;
  const setupHealth = buildSetupHealth(result.setup_health, agent);
  const checks = Object.fromEntries(setupHealth.checks.map(check => [check.id, check]));
  const guest = result.loading?.guest_mode ? {} : snapshot.guest_mode || {};
  const loadErrors = result.load_errors || [];
  const metadataErrors = (snapshot.metadata_errors || []).filter(issue =>
    !["knowledge", "guest_mode"].includes(issue.key));
  const warnings = [...new Map([...metadataErrors, ...loadErrors].map(issue => [issue.key, issue])).values()];
  const loading = kind => !panel._result || result.loading?.[kind];
  const failed = kind => loadErrors.some(issue => issue.key === kind);
  const stale = kind => result.stale?.[kind] ? (loading(kind) ? " · refreshing" : " · last available") : "";
  const memoryStatus = checks.memory?.value.toLowerCase() || (loading("memory") ? "loading…" : "status unavailable");
  const knowledgeStatus = checks.knowledge?.value.toLowerCase() || (loading("knowledge") ? "loading…" : "status unavailable");
  const countText = (kind, count, label, title) => {
    if (overviewCount(count) && (!loading(kind) || result.stale?.[kind])) return `${count.toLocaleString()} ${label}${stale(kind)}`;
    return loading(kind) ? `Loading ${title.toLowerCase()} count…` : `${title} count unavailable`;
  };
  const usageCount = (value, label, missing) => overviewCount(value)
    ? `${value.toLocaleString()} ${label}${stale("usage")}` : missing;
  const usageStatus = usage.totals_available === false ? "Partial usage"
    : usageCount(usage.today?.total_tokens, "tokens today", loading("usage") ? "Loading usage…" : "Usage unavailable");
  const usageDetail = [usage.totals_available === false && usageCount(usage.today?.total_tokens, "tokens today", ""),
    usageCount(usage.month?.total_tokens, "this month", loading("usage") ? "Loading monthly total…" : "Monthly total unavailable")].filter(Boolean).join(" · ");
  const archiveEnabled = conversations.archive_enabled ?? (!panel._result ? agent.archive_enabled : null);
  const archiveTone = archiveEnabled === true ? "positive" : "neutral";
  const guestTone = guestInEffect(guest) ? "warning" : "neutral";
  const guestStatus = loading("guest_mode") ? "Loading…" : guestLabel(panel, guest);
  const repairTools = checks.function_tools?.state === "warning" || checks.function_tools?.state === "error";
  const runtime = checks.provider_runtime;
  return `<style>
      .configuration-health .dashboard-grid{grid-template-columns:repeat(auto-fit,minmax(min(260px,100%),1fr));gap:var(--eoc-peer-gap)}
      .configuration-health .dashboard-card{display:flex;flex-direction:column;align-items:stretch;gap:12px;padding:16px;box-shadow:none}
      .configuration-health .dashboard-card-main{display:flex;align-items:start;gap:12px;min-width:0}
      .configuration-health .dashboard-icon{display:grid;place-items:center;flex:0 0 32px;width:32px;height:32px;color:var(--eoc-accent-text)}
      .configuration-health .dashboard-icon ha-icon{--mdc-icon-size:23px}
      .configuration-health .dashboard-card h3{margin:0;font-size:15px;font-weight:600}.configuration-health .dashboard-card strong{margin-top:6px;font-size:14px;line-height:1.4}.configuration-health .dashboard-card p{margin:5px 0 0;font-size:13px;line-height:1.45}
      .configuration-health .dashboard-action{align-self:start;min-height:34px;padding:5px 12px;margin-top:auto}
      .configuration-health .dashboard-tone-warning .dashboard-icon{color:var(--warning-color,#b26a00)}.configuration-health .dashboard-tone-positive .dashboard-icon{color:var(--success-color,#0f9d58)}
      .configuration-health-issues{padding:8px 12px}.configuration-health-issues li{display:flex;align-items:center;flex-wrap:wrap;gap:6px 12px;margin:5px 0}.configuration-health-issues .setup-health-action{margin-left:auto}
      #overview-health-details>summary{font-weight:600}#overview-health-details .setup-health-grid{margin-top:12px}
      .section-kicker{display:flex;align-items:center;gap:7px;margin-bottom:7px;color:var(--eoc-accent-text);font-size:13px;font-weight:700;text-transform:uppercase;letter-spacing:.045em}
      .section-kicker ha-icon{--mdc-icon-size:18px}
      .setup-health{margin:0;padding:16px;display:grid;gap:var(--eoc-peer-gap)}
      .setup-health-heading{display:flex;align-items:flex-start;justify-content:space-between;gap:12px}.setup-health-heading h2{margin:0;font-size:19px}.setup-health-heading p{margin:5px 0 0;color:var(--eoc-muted-text);line-height:1.45}
      .setup-health-summary{display:grid;gap:2px;flex:0 0 auto;min-width:150px;padding:10px 13px;border-radius:10px;background:var(--card-background-color);border:1px solid var(--divider-color)}.setup-health-summary strong{font-size:15px}.setup-health-summary span{font-size:12px;color:var(--eoc-muted-text)}
      .setup-health-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.setup-health-check{display:grid;grid-template-columns:auto minmax(0,1fr) auto;gap:11px;align-items:start;padding:13px;border:1px solid var(--divider-color);border-radius:10px;background:var(--card-background-color)}
      .setup-health-icon{margin-top:2px;--mdc-icon-size:21px;color:var(--eoc-muted-text)}.setup-health-check-ready .setup-health-icon{color:var(--success-color,#0f9d58)}.setup-health-check-warning .setup-health-icon{color:var(--warning-color,#b26a00)}.setup-health-check-error .setup-health-icon{color:var(--error-color,#db4437)}
      .setup-health-copy{display:grid;gap:3px;min-width:0}.setup-health-copy>span{font-size:12px;color:var(--eoc-muted-text)}.setup-health-copy>strong{font-size:15px;line-height:1.35}.setup-health-copy p{margin:0;color:var(--eoc-muted-text);font-size:12px;line-height:1.4}.setup-health-action{align-self:center;min-height:34px;padding:5px 10px;white-space:nowrap}
      .setup-health-footnote{display:flex;align-items:flex-start;gap:7px;margin:13px 0 0;color:var(--eoc-muted-text);font-size:12px;line-height:1.45}.setup-health-footnote ha-icon{flex:0 0 auto;--mdc-icon-size:17px}
      @media (max-width:800px){
        .configuration-health .dashboard-grid{display:block}
        .configuration-health .dashboard-card{
          display:flex;flex-direction:row;align-items:center;
          padding:8px 0;border:0;border-bottom:1px solid var(--divider-color);border-radius:0
        }
        .configuration-health .dashboard-card .dashboard-icon,
        .configuration-health .dashboard-tone-neutral p:not([role=status]),
        .configuration-health .dashboard-tone-positive p:not([role=status]){display:none}
        .configuration-health .dashboard-card strong{margin:2px 0 0;font-weight:400;color:var(--eoc-muted-text)}
        .configuration-health .dashboard-action{flex:none;width:auto;margin:0;align-self:center;max-width:50%}
        .configuration-health .setup-health-summary{padding:0;border:0}
        .setup-health-grid{grid-template-columns:1fr}.setup-health-heading{display:grid}.setup-health-summary{min-width:0}.setup-health-check{grid-template-columns:auto minmax(0,1fr)}.setup-health-action{grid-column:2;justify-self:start}}
    </style>
    <section class="page-intro overview-page-intro">${overviewTitle}<div class="overview-actions">${broadcastShortcut}${panel._data?.is_admin ? '<button type="button" class="quiet inline-route" data-page="capabilities" data-subsection="scheduled-actions">Scheduled Actions</button>' : ""}${overviewRefreshButton(result.refreshing)}</div></section>
    <section class="overview-warnings" aria-label="Actionable warnings" ${warnings.length || unrestrictedGuest(guest) ? "" : "hidden"}><div data-overview-guest-warning>${guestWarning(guest)}</div>${warnings.map(({key, label, partial}) => `<div class="notice warning"><strong>Review recommended</strong><p>${panel._e(label)} ${partial ? "is partially available." : "could not be loaded."}</p>${loadErrors.some(issue => issue.key === key) ? `<button type="button" class="secondary" data-overview-focus="retry:${panel._e(key)}" data-overview-refresh="${Object.hasOwn(OVERVIEW_DETAILS, key) ? key : ""}" ${loading(key) ? "aria-disabled=true" : ""}>Retry ${panel._e(label)}</button>` : ""}</div>`).join("")}</section>
    ${setupHealthMarkup(panel, setupHealth, `<section class="dashboard-grid" aria-label="Assistant overview">
      ${card(panel,"Assistant",snapshot.title || agent.title,`${runtime?.state === "error" ? "Provider needs attention" : runtime?.state === "ready" ? "Provider runtime loaded" : !panel._result ? "Loading provider status…" : "Provider status unavailable"} · ${checks.instructions?.value || "Instructions unavailable"}`,"assistant","basics","Configure","mdi:robot-outline")}
      ${card(panel,"Capabilities",`${overviewCount(snapshot.effective_function_count)
        ? `${snapshot.effective_function_count.toLocaleString()} configured functions`
        : overviewCount(snapshot.function_count) && !failed("setup_health") ? `${snapshot.function_count.toLocaleString()} individually enabled`
          : loading("setup_health") ? "Loading…" : "Function count unavailable"} · ${overviewCount(snapshot.function_group_count) ? `${snapshot.function_group_count.toLocaleString()} group${snapshot.function_group_count === 1 ? "" : "s"}` : "Group count unavailable"}`,`${checks.home_assistant_exposure?.value || "Assist exposure unavailable"}${repairTools ? ` · ${checks.function_tools.value}` : ""}`,"capabilities","home-assistant","Manage","mdi:tools")}
      ${card(panel,"Memory & Knowledge",`Long-term memory ${memoryStatus} · Knowledge ${knowledgeStatus}`,`${countText("memory", snapshot.memory_count, snapshot.memory_count === 1 ? "memory" : "memories", "Memory")} · ${countText("knowledge", snapshot.knowledge_total_source_count ?? snapshot.knowledge_source_count, "Knowledge sources", "Knowledge")}`,"data-memory","memories","Manage","mdi:brain")}
      ${card(panel,"Conversation history",archiveEnabled == null ? "Archive status unavailable" : archiveEnabled ? "Archive enabled" : "Archive disabled",Number.isInteger(retentionDays) ? `Retention: ${retentionDays} days` : "Retention unavailable","data-memory","conversations","View","mdi:message-text-clock-outline",archiveTone)}
      ${card(panel,"Guest Mode",guestStatus,guest.currently_active ? "Restrictions are in effect." : "","capabilities","guest-mode","Configure","mdi:account-lock-outline",guestTone)}
      ${card(panel,"Usage",usageStatus,usageDetail,"usage-maintenance","usage","View","mdi:chart-line",usage.storage_warning || usage.totals_available === false ? "warning" : "neutral",usage.storage_warning || (usage.totals_available === false ? "Stored totals could be incomplete." : ""))}
    </section>`)}
    ${broadcastCard}`;
}

async function bindOverviewGuestStatus(panel, refreshOverview) {
  const {boundaryDelay, watchLiveStatus} = await import("./management-live-status.js");
  if (panel._viewKey?.() !== "overview" || panel.isConnected === false) return;
  watchLiveStatus(panel, "overview-guest", {
    view: "overview",
    delay: () => {
      const guest = panel._result?.agent?.guest_mode;
      return boundaryDelay(guest?.scheduled ? guest.active_from : guest?.active_until);
    },
    refresh: () => refreshOverview(panel, "guest_mode", {live: true}),
  });
}

export function bindOverview(panel, refreshOverview) {
  if (panel._selectedAgent?.()) void bindOverviewGuestStatus(panel, refreshOverview).catch(() => {});
  panel.shadowRoot.querySelectorAll("[data-overview-refresh]").forEach(button => button.addEventListener("click", () => {
    if (button.getAttribute("aria-disabled") !== "true") refreshOverview(panel, button.dataset.overviewRefresh);
  }));
  const details = panel.shadowRoot.querySelector("#overview-health-details");
  if (details) {
    details.open = panel._overviewHealthExpanded === panel._agentId;
    details.addEventListener("toggle", () => { if (details.isConnected) panel._overviewHealthExpanded = details.open ? panel._agentId : null; });
  }
  panel.shadowRoot.querySelectorAll(".dashboard-action, .setup-health-action").forEach((button) => button.addEventListener("click", async () => {
    const restore = captureActionFocus(panel, button);
    let landed = false;
    try {
      landed = await panel._navigate(button.dataset.page, button.dataset.subsection || null, {focus:button.dataset.target});
    } finally {
      restore(landed && !button.dataset.target && destinationHeading(panel.shadowRoot));
    }
  }));
}

// A collapsed mobile shortcut has no composer or history to reconcile yet.
// Promote once on navigation, resize or active delivery, then keep the usual
// full watch so drafts, uncertain sends and settings always reconcile.
export function watchBroadcastShortcut(panel, card, owns, type) {
  stopLiveStatus(panel, "broadcast");
  const authenticated = captureAuthentication(panel);
  const current = () => owns() && authenticated() && card.openBroadcast === open;
  const open = () => {
    if (!current()) return;
    card.restoreBroadcastShortcut = card.openBroadcast = null;
    stopLiveStatus(panel, "broadcast");
    bindOverviewBroadcast(panel, null, () => owns() && authenticated());
  };
  card.openBroadcast = open;
  let sequence = 0;
  const refresh = async (active = () => true) => {
    if (!active() || !current()) return;
    const request = ++sequence;
    try {
      const status = await panel._hass.callWS({type, action:"status"});
      if (request !== sequence || !current() || !active()) return;
      if (status?.has_pending !== false || typeof status.enabled !== "boolean") return open();
      card.restoreBroadcastShortcut = () => {
        if (current()) updateBroadcastShortcut(panel, status);
      };
      card.restoreBroadcastShortcut();
    } catch {
      if (request === sequence && active()) open();
    }
  };
  watchLiveStatus(panel, "broadcast", {view:"overview", delay:20000, refresh});
  void refresh();
}

export function bindOverviewBroadcast(panel, broadcastPromise, current) {
  void import("./overview-broadcast.js")
    .then((module) => { if (current()) return module.bindBroadcast(panel, broadcastPromise, current); })
    .catch((err) => {
      if (!current()) return;
      const host = panel.shadowRoot.querySelector("#broadcast-card");
      if (host) host.innerHTML = `<div class="error" role="alert">Unable to load Broadcast: ${panel._e(err.message || String(err))}</div>`;
    });
}
