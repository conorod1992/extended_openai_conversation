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
  pending: "mdi:clock-outline",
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
  return `<button type="button" class="secondary setup-health-action setup-action" data-overview-focus="health:${panel._e(check.id)}" data-page="${panel._e(check.action.page || "")}" data-subsection="${panel._e(check.action.subsection || "")}" data-target="${panel._e(check.action.target || "")}">${panel._e(label)}</button>`;
}

function setupHealthMarkup(panel, health, cards, incomplete, loading, reviewGuest) {
  const {error_count:errors, warning_count:warnings, unknown_count:unknown} = health;
  const issues = errors + warnings;
  const problems = health.checks.filter(check => ["error", "warning"].includes(check.state));
  const state = issues ? health.state : unknown || incomplete || reviewGuest ? "warning"
    : loading ? "pending" : health.state;
  const summaryTitle = issues ? health.summary : unknown || incomplete ? "Status incomplete"
    : reviewGuest ? "Review recommended"
    : state === "pending" ? "Checking setup" : "Core setup ready";
  const summaryDetail = [
    issues && `${issues} ${issues === 1 ? "issue" : "issues"} to review`,
    unknown ? `${unknown} ${unknown === 1 ? "check" : "checks"} unavailable` : (incomplete || reviewGuest) && "See warnings above",
  ].filter(Boolean).join(" · ") || (state === "pending" ? "Loading checks…" : "Checks complete");
  return `<section class="content-card configuration-health setup-health setup-health-${state}" aria-label="Configuration and health">
    <div class="setup-heading">
      <h2>Configuration & health</h2>
      <div class="setup-health-summary setup-summary" role="status"><strong>${panel._e(summaryTitle)}</strong><span>${panel._e(summaryDetail)}</span></div>
    </div>
    ${issues ? `<ul class="notice ${errors ? "error" : "warning"} configuration-health-issues" aria-label="Health issues">${problems.map(check => `<li><strong>${panel._e(check.title)}:</strong> ${panel._e(check.value)}${healthAction(panel, health, check)}</li>`).join("")}</ul>` : ""}
    ${cards}
    <details class="eoc-details-base" id="overview-health-details"><summary data-overview-focus="health-details">Detailed health checks</summary>
    <div class="setup-health-grid setup-grid">
      ${health.checks.map((check) => {
        const checkState = HEALTH_ICONS[check.state] ? check.state : "unknown";
        const actionMarkup = problems.includes(check) ? "" : healthAction(panel, health, check);
        return `<article class="setup-check setup-health-check-${checkState} setup-check-${checkState}" data-health-check="${panel._e(check.id)}"><ha-icon class="setup-icon" icon="${HEALTH_ICONS[checkState]}" aria-hidden="true"></ha-icon><div class="setup-copy"><span>${panel._e(check.title)}</span><strong>${panel._e(check.value)}</strong><p>${panel._e(check.detail)}</p></div>${actionMarkup}</article>`;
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
  return `<button type="button" class="secondary" data-overview-refresh="" data-overview-focus="refresh" ${refreshing ? "aria-disabled=true" : ""}><ha-icon icon="mdi:refresh" aria-hidden="true"></ha-icon>${refreshing ? "Refreshing Overview…" : "Refresh Overview"}</button>`;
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
  const memoryLabel = (panel._data?.is_admin === false ? "personal " : "") + (snapshot.memory_count === 1 ? "memory" : "memories");
  const memoryStatus = checks.memory?.value.toLowerCase() || (loading("memory") ? "loading…" : "status unavailable");
  const knowledgeStatus = checks.knowledge?.value.toLowerCase() || (loading("knowledge") ? "loading…" : "status unavailable");
  const knowledgeCount = snapshot.knowledge_total_source_count ?? snapshot.knowledge_source_count;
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
      .page-intro.overview-page-intro{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;max-width:none;gap:12px}
      .overview-actions{display:flex;flex-wrap:wrap;gap:8px}
      .overview-actions>*{align-items:center;justify-content:center;gap:6px;--mdc-icon-size:19px}
      .overview-actions button{display:inline-flex}
      .overview-actions .broadcast-shortcut{border:1px solid var(--primary-color);border-radius:var(--eoc-control-radius);padding:8px 12px;text-decoration:none}
      .dashboard-grid{grid-template-columns:repeat(auto-fit,minmax(min(100%,max(260px,30%)),1fr))}
      .dashboard-card{flex-direction:column;align-items:stretch;gap:12px;padding:16px;background:color-mix(in srgb,var(--primary-color) 4%,var(--card-background-color))}
      .configuration-health [data-eoc-model-data-card]{grid-column:1/-1;flex-direction:row;align-items:center;justify-content:space-between;flex-wrap:wrap}
      .configuration-health [data-eoc-model-data-card] .dashboard-action{align-self:center;margin:0}
      .dashboard-card-main{display:flex;align-items:start;gap:12px;min-width:0}
      .dashboard-icon{display:grid;place-items:center;flex:0 0 36px;height:36px;border-radius:10px;color:color-mix(in srgb,var(--primary-color) 68%,var(--primary-text-color));background:color-mix(in srgb,currentColor 12%,transparent)}
      .dashboard-icon ha-icon{--mdc-icon-size:23px}
      .dashboard-card h3{margin:0;font-size:15px;font-weight:600}.dashboard-card strong{margin-top:6px;font-size:14px;line-height:1.4}.dashboard-card p{margin:5px 0 0;font-size:13px;line-height:1.45}
      .dashboard-card .dashboard-action{align-self:start;min-height:34px;padding:5px 12px;margin-top:auto}
      .dashboard-tone-warning .dashboard-icon{color:var(--warning-color,#b26a00)}.dashboard-tone-positive .dashboard-icon{color:var(--success-color,#0f9d58)}
      .dashboard-card-main>div{min-width:0}
      .dashboard-card .dashboard-action,.overview-actions>*{color:color-mix(in srgb,var(--primary-color) 40%,var(--primary-text-color))}
      .configuration-health-issues{padding:8px 12px}.configuration-health-issues li{display:flex;align-items:center;flex-wrap:wrap;gap:6px 12px;margin:5px 0}.configuration-health-issues .setup-action{margin-left:auto}
      #overview-health-details{margin:0}#overview-health-details>summary{font-weight:600}#overview-health-details .setup-grid{margin-top:12px}
      .getting-started{margin:0 0 18px;padding:20px;border:1px solid color-mix(in srgb,var(--primary-color) 38%,var(--divider-color));border-left:4px solid var(--primary-color);border-radius:14px;background:color-mix(in srgb,var(--primary-color) 4%,var(--card-background-color))}
      .getting-started-footer{display:flex;align-items:center;justify-content:space-between;gap:14px;margin-top:14px}.getting-started-footer p{margin:0;color:var(--eoc-muted-text);font-size:12px;line-height:1.45}.getting-started-dismiss{flex:0 0 auto}
      .getting-started .setup-grid{margin-top:15px;container-type:inline-size}
      @container(max-width:790px){.getting-started .setup-check{grid-template-columns:auto minmax(0,1fr)}.getting-started .setup-action{grid-column:2;justify-self:start}}
      .section-kicker{display:flex;align-items:center;gap:7px;margin-bottom:7px;color:var(--eoc-accent-text);font-size:13px;font-weight:700;text-transform:uppercase;letter-spacing:.045em}
      .section-kicker ha-icon{--mdc-icon-size:18px}
      .setup-health-ready{--health-color:var(--success-color,#0f9d58)}
      .setup-health-warning{--health-color:var(--warning-color,#b26a00)}
      .setup-health-error{--health-color:var(--error-color,#db4437)}
      .content-card.setup-health{margin:0;padding:16px;display:grid;gap:var(--eoc-peer-gap);border-inline-start:4px solid var(--health-color,var(--divider-color))}
      .setup-health .setup-summary{background:color-mix(in srgb,var(--health-color) 10%,var(--card-background-color));border-color:color-mix(in srgb,var(--health-color) 45%,var(--divider-color))}
      .setup-heading{display:flex;align-items:flex-start;justify-content:space-between;gap:12px}.setup-heading h2{margin:0;font-size:19px}.setup-heading p{margin:5px 0 0;color:var(--eoc-muted-text);line-height:1.45}
      .setup-summary{display:grid;gap:2px;flex:0 0 auto;min-width:150px;padding:10px 13px;border-radius:10px;background:var(--card-background-color);border:1px solid var(--divider-color)}.setup-summary strong{font-size:15px}.setup-summary span{font-size:12px;color:var(--eoc-muted-text)}
      .setup-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.setup-check{display:grid;grid-template-columns:auto minmax(0,1fr) auto;gap:11px;align-items:start;padding:13px;border:1px solid var(--divider-color);border-radius:10px;background:var(--card-background-color)}
      .setup-icon{margin-top:2px;--mdc-icon-size:21px;color:var(--eoc-muted-text)}.setup-check-ready .setup-icon{color:var(--success-color,#0f9d58)}.setup-check-warning .setup-icon{color:var(--warning-color,#b26a00)}.setup-check-error .setup-icon{color:var(--error-color,#db4437)}
      .setup-copy{display:grid;gap:3px;min-width:0}.setup-copy>span{font-size:12px;color:var(--eoc-muted-text)}.setup-copy>strong{font-size:15px;line-height:1.35}.setup-copy p{margin:0;color:var(--eoc-muted-text);font-size:12px;line-height:1.4}.setup-action{align-self:center;min-height:34px;padding:5px 10px;white-space:nowrap}
      .setup-health-footnote{display:flex;align-items:flex-start;gap:7px;margin:13px 0 0;color:var(--eoc-muted-text);font-size:12px;line-height:1.45}.setup-health-footnote ha-icon{flex:0 0 auto;--mdc-icon-size:17px}
      @media (max-width:800px){
        .overview-actions{flex:1 0 100%}
        .overview-actions>*{flex:1 1 auto;padding-inline:8px}
        .dashboard-grid{display:block}
        .dashboard-card{
          display:flex;flex-direction:row;align-items:center;
          padding:10px 0;border:0;border-bottom:1px solid var(--divider-color);border-radius:0;background:transparent;gap:8px;justify-content:space-between
        }
        .dashboard-card:last-child{border-bottom:0}
        .dashboard-card-main{gap:8px}
        .dashboard-card .dashboard-icon{flex-basis:28px;height:28px;border-radius:8px}
        .dashboard-icon ha-icon{--mdc-icon-size:19px}
        .dashboard-tone-neutral p:not([role=status]),
        .dashboard-tone-positive p:not([role=status]){display:none}
        .dashboard-card strong{margin:2px 0 0;font-weight:400;color:var(--eoc-muted-text)}
        .dashboard-card .dashboard-action{flex:none;width:auto;margin:0;align-self:center;max-width:50%;min-height:44px}
        .configuration-health .setup-summary{padding:8px 10px}
        .setup-grid{grid-template-columns:1fr}.setup-heading{display:grid}.setup-summary{min-width:0}.setup-check{grid-template-columns:auto minmax(0,1fr)}.setup-action{grid-column:2;justify-self:start}}
    </style>
    <section class="page-intro overview-page-intro">${overviewTitle}<div class="overview-actions">${broadcastShortcut}${overviewRefreshButton(result.refreshing)}</div></section>
    <section class="overview-warnings" aria-label="Actionable warnings" ${warnings.length || unrestrictedGuest(guest) ? "" : "hidden"}><div data-overview-guest-warning>${guestWarning(guest)}</div>${warnings.map(({key, label, partial}) => `<div class="notice warning"><strong>Review recommended</strong><p>${panel._e(label)} ${partial ? "is partially available." : "could not be loaded."}</p>${loadErrors.some(issue => issue.key === key) ? `<button type="button" class="secondary" data-overview-focus="retry:${panel._e(key)}" data-overview-refresh="${Object.hasOwn(OVERVIEW_DETAILS, key) ? key : ""}" ${loading(key) ? "aria-disabled=true" : ""}>Retry ${panel._e(label)}</button>` : ""}</div>`).join("")}</section>
    ${setupHealthMarkup(panel, setupHealth, `<section class="dashboard-grid" aria-label="Assistant overview">
      ${card(panel,"Assistant",snapshot.title || agent.title,`${runtime?.state === "error" ? "Provider needs attention" : runtime?.state === "ready" ? "Provider runtime loaded" : !panel._result ? "Loading provider status…" : "Provider status unavailable"} · ${checks.instructions?.value || "Instructions unavailable"}`,"assistant","basics","Configure","mdi:robot-outline")}
      ${card(panel,"Capabilities",`${overviewCount(snapshot.effective_function_count)
        ? `${snapshot.effective_function_count.toLocaleString()} configured function${snapshot.effective_function_count === 1 ? "" : "s"}`
        : overviewCount(snapshot.function_count) && !failed("setup_health") ? `${snapshot.function_count.toLocaleString()} individually enabled`
          : loading("setup_health") ? "Loading…" : "Function count unavailable"} · ${overviewCount(snapshot.function_group_count) ? `${snapshot.function_group_count.toLocaleString()} group${snapshot.function_group_count === 1 ? "" : "s"}` : "Group count unavailable"}`,`${checks.home_assistant_exposure?.value || "Assist exposure unavailable"}${repairTools ? ` · ${checks.function_tools.value}` : ""}`,"capabilities","home-assistant","Manage","mdi:tools")}
      ${card(panel,"Memory & Knowledge",`Long-term memory ${memoryStatus} · Knowledge ${knowledgeStatus}`,`${countText("memory", snapshot.memory_count, memoryLabel, "Memory")} · ${countText("knowledge", knowledgeCount, knowledgeCount === 1 ? "Knowledge source" : "Knowledge sources", "Knowledge")}`,"data-memory","memories","Manage","mdi:brain")}
      ${card(panel,"Conversation history",archiveEnabled == null ? "Archive status unavailable" : archiveEnabled ? "Archive enabled" : "Archive disabled",Number.isInteger(retentionDays) ? `Retention: ${retentionDays} days` : "Retention unavailable","data-memory","conversations","View","mdi:message-text-clock-outline",archiveTone)}
      ${card(panel,"Guest Mode",guestStatus,unrestrictedGuest(guest) ? "No Home Assistant exclusions." : "","capabilities","guest-mode","Configure","mdi:account-lock-outline",guestTone)}
      ${panel._data?.is_admin === false || usage.restricted ? "" : card(panel,"Usage",usageStatus,usageDetail,"usage-maintenance","usage","View","mdi:chart-line",usage.storage_warning || usage.totals_available === false ? "warning" : "neutral",usage.storage_warning || (usage.totals_available === false ? "Stored totals could be incomplete." : ""))}
    </section>`, warnings.length, Object.values(result.loading || {}).some(Boolean), unrestrictedGuest(guest))}
    ${broadcastCard}`;
}

async function bindOverviewGuestStatus(panel, refreshOverview) {
  const {watchLiveStatus} = await import("./management-live-status.js");
  if (panel._viewKey?.() !== "overview" || panel.isConnected === false) return;
  const guest = panel._result?.agent?.guest_mode;
  watchLiveStatus(panel, "overview-guest", {
    view: "overview",
    boundary: (guest?.scheduled ? guest.active_from : guest?.currently_active && guest.active_until) || null,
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
