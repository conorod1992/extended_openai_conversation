import {tokenCount, tokenBreakdown, formatUsageNumber, formatUsageTimestamp} from "./usage-format.js";
import {readSectionCache, writeSectionCache} from "./management-cache.js";
import {setProseDirection} from "./prose-direction.js";
import {
  DEFAULT_USAGE_WINDOW, USAGE_WINDOW_OPTIONS, dateParts, formatUsageDate,
  localUsageDateKey, normalizeUsageWindow, usageCalendarToday, usageDaysMatchWindow, usageWindowBounds,
} from "./usage-calendar.js";
import {loadUsageWindow} from "./usage-data.js";
export {addUsageCalendarDays, localUsageDateKey, usageWindowBounds} from "./usage-calendar.js";
export {loadAllUsageDays} from "./usage-data.js";
export {tokenBreakdown, formatUsageNumber, formatUsageTimestamp} from "./usage-format.js";

const diagnosticCounters = [
  "run_count", "successful_run_count", "failed_run_count", "api_request_count",
  "successful_request_count", "failed_request_count", "input_tokens", "output_tokens",
  "total_tokens", "cached_input_tokens", "reasoning_tokens", "tool_call_count",
  "web_search_run_count", "total_run_duration_ms", "run_request_count", "run_total_tokens",
  "unattributed_run_count",
];
const breakdownFields = ["provider_breakdown", "model_breakdown", "api_mode_breakdown"];

function tokenMeasurements(totalTokens, cachedInputTokens) {
  const total = tokenCount(totalTokens);
  const cached = tokenCount(cachedInputTokens);
  return {total, cached, uncached: cached && total >= cached ? total - cached : null};
}

function measuredTokens(value) {
  return tokenCount(value) ? formatUsageNumber(value) : "—";
}

function aggregateTokens(value, requests) {
  return value || (requests ? "—" : 0);
}

function roundedUsageAverage(total, count) {
  if (!count) return 0;
  const quotient = Math.floor(total / count);
  const remainder = total % count;
  return quotient + Number(remainder > count / 2 || (remainder === count / 2 && quotient % 2 !== 0));
}

function mergeBreakdown(target, source) {
  if (!source || typeof source !== "object") return;
  for (const [name, value] of Object.entries(source)) {
    const tokens = tokenCount(value);
    if (Object.hasOwn(target, name)) target[name] += tokens;
    else Object.defineProperty(target, name, {value:tokens, writable:true, enumerable:true});
  }
}

export function summarizeUsageDiagnostics(days = []) {
  const summary = Object.fromEntries(diagnosticCounters.map((key) => [key, 0]));
  summary.breakdown_omitted_tokens = {};
  for (const field of breakdownFields) {
    summary[field] = {};
    summary.breakdown_omitted_tokens[field] = 0;
  }
  for (const day of Array.isArray(days) ? days : []) {
    for (const key of diagnosticCounters) summary[key] += tokenCount(day?.[key]);
    if (day?.unattributed_run_count === undefined) summary.unattributed_run_count += tokenCount(day?.run_count);
    for (const field of breakdownFields) {
      mergeBreakdown(summary[field], day?.[field]);
      summary.breakdown_omitted_tokens[field] += tokenCount(day?.breakdown_meta?.[field]?.omitted_total);
    }
  }
  summary.cache_percent = summary.cached_input_tokens && summary.cached_input_tokens <= summary.input_tokens
    ? summary.cached_input_tokens / summary.input_tokens * 100 : null;
  summary.run_success_percent = summary.run_count ? summary.successful_run_count / summary.run_count * 100 : null;
  summary.request_success_percent = summary.api_request_count ? summary.successful_request_count / summary.api_request_count * 100 : null;
  const runAverage = value => summary.unattributed_run_count ? null : value / (summary.run_count || 1);
  summary.average_tokens_per_run = summary.unattributed_run_count ? null
    : roundedUsageAverage(summary.run_total_tokens, summary.run_count);
  summary.average_requests_per_run = runAverage(summary.run_request_count);
  summary.average_duration_ms = summary.run_count ? summary.total_run_duration_ms / summary.run_count : 0;
  return summary;
}

export function selectUsageHistory(days = [], window = DEFAULT_USAGE_WINDOW, today = localUsageDateKey()) {
  const bounds = usageWindowBounds(window, today);
  const byDate = new Map();
  for (const day of Array.isArray(days) ? days : []) {
    const date = String(day?.date || "");
    if (!dateParts(date) || date > bounds.endDate) continue;
    byDate.set(date, day);
  }
  const availableDays = [...byDate.values()].sort((left, right) => String(left.date).localeCompare(String(right.date)));
  const all = bounds.id === "all";
  const selectedDays = all ? availableDays : availableDays.filter((day) => day.date >= bounds.startDate);
  return {
    ...bounds,
    days: selectedDays,
    summary: summarizeUsageDiagnostics(selectedDays),
    allSummary: summarizeUsageDiagnostics(availableDays),
    availableStart: availableDays[0]?.date || null,
    availableEnd: availableDays.at(-1)?.date || null,
    partialStart: Boolean(!all && availableDays[0]?.date && availableDays[0].date > bounds.startDate),
  };
}

export function usageLifetimeDiffersFromDaily(lifetime = {}, dailySummary = {}) {
  return [
    ["conversation_count", "run_count"],
    ["api_request_count", "api_request_count"],
    ["successful_request_count", "successful_request_count"],
    ["failed_request_count", "failed_request_count"],
    ["input_tokens", "input_tokens"],
    ["output_tokens", "output_tokens"],
    ["total_tokens", "total_tokens"],
    ["cached_input_tokens", "cached_input_tokens"],
    ["reasoning_tokens", "reasoning_tokens"],
  ].some(([lifetimeKey, dailyKey]) => {
    const lifetimeCount = lifetime?.[lifetimeKey];
    const dailyCount = dailySummary?.[dailyKey];
    return Number.isSafeInteger(lifetimeCount) && Number.isSafeInteger(dailyCount)
      && lifetimeCount !== dailyCount;
  });
}

export function usageChartBuckets(days = [], window = DEFAULT_USAGE_WINDOW) {
  const id = normalizeUsageWindow(window);
  if (!["year", "all"].includes(id)) {
    return (Array.isArray(days) ? days : []).map((day) => ({
      label: String(day?.date || ""),
      firstDate: String(day?.date || ""),
      lastDate: String(day?.date || ""),
      total_tokens: tokenCount(day?.total_tokens),
      cached_input_tokens: tokenCount(day?.cached_input_tokens),
    }));
  }
  const buckets = new Map();
  for (const day of Array.isArray(days) ? days : []) {
    const date = String(day?.date || "");
    if (!dateParts(date)) continue;
    const key = date.slice(0, 7);
    const bucket = buckets.get(key) || {
      label: key,
      firstDate: date,
      lastDate: date,
      total_tokens: 0,
      cached_input_tokens: 0,
    };
    bucket.lastDate = date;
    bucket.total_tokens += tokenCount(day?.total_tokens);
    bucket.cached_input_tokens += tokenCount(day?.cached_input_tokens);
    buckets.set(key, bucket);
  }
  return [...buckets.values()];
}

export function sortedUsageBreakdown(values = {}) {
  return Object.entries(values || {})
    .map(([name, tokens]) => ({name, tokens: tokenCount(tokens)}))
    .sort((a, b) => b.tokens - a.tokens || a.name.localeCompare(b.name));
}

function formatPercent(value) {
  return Number.isFinite(value) ? `${value.toFixed(value >= 99.95 ? 0 : 1)}%` : "—";
}

function formatDuration(value) {
  const milliseconds = Number(value) || 0;
  if (milliseconds < 1000) return `${Math.round(milliseconds)} ms`;
  const seconds = milliseconds / 1000;
  return seconds < 60 ? `${seconds.toFixed(seconds >= 10 ? 1 : 2)} s` : `${(seconds / 60).toFixed(1)} min`;
}

function diagnosticMetric(panel, title, value, detail = "") {
  return `<article class="usage-diagnostic-metric"><span>${panel._e(title)}</span><strong>${panel._e(value)}</strong>${detail ? `<small>${panel._e(detail)}</small>` : ""}</article>`;
}

function breakdownList(panel, title, values, omittedTokens) {
  const rows = sortedUsageBreakdown(values);
  if (omittedTokens > 0) rows.push({name:"Other (omitted from daily breakdowns)", tokens:omittedTokens});
  const total = rows.reduce((sum, row) => sum + row.tokens, 0);
  return `<section class="usage-breakdown"><h3>${panel._e(title)}</h3>${rows.length ? `<div class="usage-breakdown-list">${rows.map((row) => {
    const share = total ? row.tokens / total * 100 : 0;
    return `<div class="usage-breakdown-row"><span title="${panel._e(row.name)}">${panel._e(row.name)}</span><strong>${formatUsageNumber(row.tokens)}</strong><small>${panel._e(formatPercent(share))}</small></div>`;
  }).join("")}</div>` : `<p class="usage-diagnostic-empty">No recorded data in this period.</p>`}</section>`;
}

function historyRangeLabel(history) {
  if (history.id === "all") {
    return history.availableStart
      ? `${history.label} · ${history.availableStart} to ${history.availableEnd}`
      : `${history.label} · no recorded daily usage history`;
  }
  return `${history.label} · ${history.startDate} to ${history.endDate}`;
}

function usageDependency(result, key, label, dailyMatches = true) {
  const available = key === "days" ? dailyMatches && Array.isArray(result.days?.days) : key === "runs" ? Array.isArray(result.runs?.runs) : Boolean(result.summary);
  const failed = (result.load_errors || []).some(issue => issue.key === key);
  const loading = Boolean(result.loading?.[key]);
  const message = loading ? `${available ? "Refreshing" : "Loading"} ${label.toLowerCase()}…${available ? " Showing the last loaded data." : ""}`
    : failed ? `${label} unavailable.${available ? " Showing the last loaded data; it may be stale." : ""}`
      : !available ? `${label} unavailable.` : "";
  return {available, failed, loading, message};
}

function currentUsageHistory(panel, result, today = usageCalendarToday(panel)) {
  const window = panel._usageHistoryWindow || DEFAULT_USAGE_WINDOW;
  const matches = usageDaysMatchWindow(panel, result.days, window, today);
  const dailyState = usageDependency(result, "days", "Daily usage", matches);
  if (result.days && !matches && !dailyState.loading && !dailyState.failed) {
    dailyState.message = "Daily usage needs to be refreshed for this calendar period.";
  }
  return {
    history: selectUsageHistory(matches ? result.days.days : [], window, today),
    dailyState,
    staleWindow: Boolean(result.days && !matches),
  };
}

export function renderUsageDiagnostics(panel, result = {}) {
  const {history, dailyState} = currentUsageHistory(panel, result);
  const summary = history.summary;
  const runsState = usageDependency(result, "runs", "Recent runs");
  const recentRuns = result.runs?.runs || [];
  const failedRuns = recentRuns.filter((run) => run.successful === false).slice(0, 5);
  const localRuns = result.days?.local_run_summary;
  const localRunCount = localRuns && localRuns.end_date === history.endDate && localRuns.start_date === history.startDate
    ? formatUsageNumber(localRuns.count) : "Unavailable";
  const cacheDetail = summary.cache_percent !== null
    ? `${formatUsageNumber(summary.cached_input_tokens)} of ${formatUsageNumber(summary.input_tokens)} input tokens`
    : summary.cached_input_tokens
      ? `${formatUsageNumber(summary.cached_input_tokens)} cached input tokens reported. Cache share unavailable.`
      : "Cache share unavailable.";
  const tokenTotal = value => aggregateTokens(value, summary.api_request_count);

  return `<style>
      .usage-diagnostics{display:grid;gap:22px}
      .usage-diagnostics-heading{display:flex;justify-content:space-between;align-items:start;gap:20px}
      .usage-diagnostics-heading h2,.usage-diagnostics-heading p{margin:0}.usage-diagnostics-heading p{margin-top:6px;color:var(--eoc-muted-text);line-height:1.5}
      .usage-window{white-space:nowrap;color:var(--eoc-muted-text);font-size:13px}
      .usage-diagnostic-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}
      .usage-diagnostic-metric{display:grid;gap:5px;padding:15px;border:1px solid var(--divider-color);border-radius:10px;background:var(--secondary-background-color)}
      .usage-diagnostic-metric span,.usage-diagnostic-metric small{color:var(--eoc-muted-text);font-size:13px}.usage-diagnostic-metric strong{font-size:20px;font-weight:600}
      .usage-diagnostic-columns{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:18px}
      .usage-diagnostic-panel{padding:18px;border:1px solid var(--divider-color);border-radius:11px}.usage-diagnostic-panel h3{margin:0 0 13px;font-size:16px}
      .usage-facts{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}.usage-fact{display:grid;gap:3px}.usage-fact span{color:var(--eoc-muted-text);font-size:13px}.usage-fact strong{font-size:16px}
      .usage-breakdowns{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px}.usage-breakdown{min-width:0;padding:17px;border:1px solid var(--divider-color);border-radius:11px}.usage-breakdown h3{margin:0 0 12px;font-size:15px}
      .usage-breakdown-list{display:grid;gap:9px}.usage-breakdown-row{display:grid;grid-template-columns:minmax(0,1fr) auto auto;gap:9px;align-items:baseline}.usage-breakdown-row span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.usage-breakdown-row small{min-width:48px;text-align:right}.usage-diagnostic-empty{margin:0;color:var(--eoc-muted-text);font-size:13px}
      .usage-failures{display:grid;gap:9px}.usage-failure{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:12px;padding:11px 0;border-top:1px solid var(--divider-color)}.usage-failure:first-child{border-top:0;padding-top:0}.usage-failure p{margin:0}.usage-failure small{display:block;margin-top:4px}.usage-run-details{cursor:pointer;color:var(--eoc-accent-text);background:transparent;border:1px solid var(--primary-color);min-height:36px;padding:6px 10px}
      .usage-request-list{display:grid;gap:12px}.usage-request-card{padding:14px;border:1px solid var(--divider-color);border-radius:10px}.usage-request-card h3,.usage-request-card p{margin:0}.usage-request-card p{margin-top:6px;color:var(--eoc-muted-text)}.usage-request-meta{display:flex;gap:8px 14px;flex-wrap:wrap;margin-top:9px;color:var(--eoc-muted-text);font-size:13px}
      @media(max-width:950px){.usage-diagnostic-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.usage-breakdowns{grid-template-columns:1fr}}
      @media(max-width:680px){.usage-diagnostics-heading{display:grid}.usage-window{white-space:normal}.usage-diagnostic-grid,.usage-diagnostic-columns,.usage-facts{grid-template-columns:1fr}.usage-failure{grid-template-columns:1fr}.usage-run-details{width:100%}}
    </style>
    <section class="content-card usage-diagnostics" aria-label="Usage diagnostics">
      <div class="usage-diagnostics-heading"><div><h2>Usage diagnostics</h2><p>Use these figures to spot repeated provider calls, slow turns, failures, and how much input is being served from cache.</p></div><span class="usage-window">${panel._e(historyRangeLabel(history))}</span></div>
      ${dailyState.message ? `<p class="help" role="status">${panel._e(dailyState.message)}</p>` : ""}
      ${dailyState.available ? `      <div class="usage-diagnostic-grid">
        ${diagnosticMetric(panel, "Cached input", formatPercent(summary.cache_percent), cacheDetail)}
        ${diagnosticMetric(panel, "Run success", formatPercent(summary.run_success_percent), `${formatUsageNumber(summary.failed_run_count)} failed run${summary.failed_run_count === 1 ? "" : "s"}`)}
        ${diagnosticMetric(panel, "Requests per run", summary.average_requests_per_run?.toFixed(summary.average_requests_per_run >= 10 ? 1 : 2) ?? "Unavailable", `${formatUsageNumber(summary.api_request_count)} provider requests`)}
        ${diagnosticMetric(panel, "Average run time", formatDuration(summary.average_duration_ms), `${formatUsageNumber(summary.run_count)} completed runs`)}
      </div>
      <div class="usage-diagnostic-columns">
        <section class="usage-diagnostic-panel"><h3>Token mix</h3><div class="usage-facts">
          <div class="usage-fact"><span>Cached input</span><strong>${formatUsageNumber(tokenTotal(summary.cached_input_tokens))}</strong></div>
          <div class="usage-fact"><span>Reasoning</span><strong>${formatUsageNumber(tokenTotal(summary.reasoning_tokens))}</strong></div>
          <div class="usage-fact"><span>Average total / run</span><strong>${summary.average_tokens_per_run === null || (!summary.run_total_tokens && summary.run_request_count) ? "Unavailable" : formatUsageNumber(summary.average_tokens_per_run)}</strong></div>
          <div class="usage-fact"><span>Request success</span><strong>${panel._e(formatPercent(summary.request_success_percent))}</strong></div>
        </div></section>
        <section class="usage-diagnostic-panel"><h3>Activity</h3><div class="usage-facts">
          <div class="usage-fact"><span>Conversation runs</span><strong>${formatUsageNumber(summary.run_count)}</strong></div>
          <div class="usage-fact"><span>Provider requests</span><strong>${formatUsageNumber(summary.api_request_count)}</strong></div>
          <div class="usage-fact"><span>Tool calls requested</span><strong>${formatUsageNumber(summary.tool_call_count)}</strong><small>Includes calls the model requested even if they never ran.</small></div>
          <div class="usage-fact"><span>Web-search runs</span><strong>${formatUsageNumber(summary.web_search_run_count)}</strong></div>
          <div class="usage-fact"><span>Retained runs without provider requests</span><strong>${localRunCount}</strong><small>Selected period; individual run retention may exclude older runs.</small></div>
          <div class="usage-fact"><span>Failed provider requests</span><strong>${formatUsageNumber(summary.failed_request_count)}</strong></div>
        </div></section>
      </div>
      <div class="usage-breakdowns">
        ${breakdownList(panel, "Models", summary.model_breakdown, summary.breakdown_omitted_tokens.model_breakdown)}
        ${breakdownList(panel, "Providers", summary.provider_breakdown, summary.breakdown_omitted_tokens.provider_breakdown)}
        ${breakdownList(panel, "API modes", summary.api_mode_breakdown, summary.breakdown_omitted_tokens.api_mode_breakdown)}
      </div>
      ` : ""}
      <section class="usage-diagnostic-panel"><h3>Recent failed runs</h3>${runsState.message ? `<p class="help" role="status">${panel._e(runsState.message)}</p>` : ""}${failedRuns.length ? `<div class="usage-failures">${failedRuns.map((run) => {
        const completed = formatUsageTimestamp(run.completed_at, undefined, panel._hass?.config?.time_zone);
        return `<div class="usage-failure"><div><p><strong>${panel._e(run.error_type || "Failed")}</strong></p><small>${panel._e(completed.display)} · ${formatUsageNumber(run.request_count)} request${run.request_count === 1 ? "" : "s"} · ${panel._e(formatDuration(run.duration_ms))}</small></div><button type="button" class="usage-run-details" data-usage-run-id="${panel._e(run.run_id)}">View requests</button></div>`;
      }).join("")}</div>` : `<p class="usage-diagnostic-empty">${runsState.loading || runsState.failed || !runsState.available ? (runsState.available ? "No failures in the last loaded recent runs." : "Failure information is not available yet.") : "No failed runs were found in the saved recent runs."}</p>`}</section>
      <p class="help">Figures use provider-reported usage; they do not estimate API cost or expose prompt, response, tool-argument or reasoning content.</p>
    </section>`;
}

export function requestDetailsDialog() {
  return `<dialog id="usage-request-dialog" class="editor-dialog wide" aria-labelledby="usage-request-title"><div class="dialog-header"><h2 id="usage-request-title">Provider requests</h2><button type="button" class="icon close-usage-requests" aria-label="Close">×</button></div><div id="usage-request-body" class="dialog-body"></div><div class="dialog-actions"><button type="button" class="secondary close-usage-requests">Close</button></div></dialog>`;
}

function renderRequestDetails(panel, requests, offset = 0, all = false) {
  if (!requests.length) return `<div class="empty">${all ? "No retained provider-request details are available." : "No saved provider-request details are available for this run."}</div>`;
  return `<div class="usage-request-list">${requests.map((request, index) => {
    const tokens = tokenMeasurements(request.total_tokens, request.cached_input_tokens);
    const timestamp = formatUsageTimestamp(request.timestamp, undefined, panel._hass?.config?.time_zone);
    const providerMeasurements = Object.entries(request.details || {}).map(([name, count]) =>
      `<span>${panel._e(name)}: ${panel._e(formatUsageNumber(count))}</span>`).join("");
    const omitted = request.details_meta?.has_more ? "<span>Some provider measurements were omitted.</span>" : "";
    return `<article class="usage-request-card"><h3>Request ${offset + index + 1} · ${panel._e(request.successful ? "Success" : request.error_type || "Failed")}</h3><p>${panel._e(request.provider || "Unknown provider")} · ${panel._e(request.model || "Unknown model")} · ${panel._e(request.api_mode || "Unknown API mode")}</p><div class="usage-request-meta"><span>${panel._e(timestamp.display)}</span><span>${panel._e(request.request_stage || "other")}</span><span>${measuredTokens(tokens.total)} total tokens</span><span>${measuredTokens(request.input_tokens)} input</span><span>${measuredTokens(request.output_tokens)} output</span><span>${measuredTokens(tokens.cached)} cached</span><span>${measuredTokens(request.reasoning_tokens)} reasoning</span><span>${panel._e(formatDuration(request.duration_ms))}</span>${request.tool_calls_requested ? `<span>${formatUsageNumber(request.tool_calls_requested)} tool call${request.tool_calls_requested === 1 ? "" : "s"} requested</span>` : ""}${request.web_search_used ? `<span>Web search</span>` : ""}${providerMeasurements}${omitted}</div></article>`;
  }).join("")}</div>`;
}

function renderUsageBar(panel, bucket, max) {
  const {total, cached, uncached} = tokenBreakdown(bucket.total_tokens, bucket.cached_input_tokens);
  const reported = tokenMeasurements(bucket.total_tokens, bucket.cached_input_tokens);
  const height = Math.max(2, total / max * 100);
  const cachedShare = total ? cached / total * 100 : 0;
  const uncachedShare = total ? uncached / total * 100 : 0;
  const period = bucket.firstDate === bucket.lastDate ? bucket.firstDate : `${bucket.firstDate} to ${bucket.lastDate}`;
  const details = `${period} · ${measuredTokens(reported.total)} total · ${measuredTokens(reported.cached)} cached input · ${reported.uncached === null ? "Uncached unavailable" : `${formatUsageNumber(reported.uncached)} uncached`}`;
  return `<span class="chart-column" role="img" tabindex="0" aria-label="${panel._e(details)}" data-tooltip="${panel._e(details)}" style="height:${height}%"><span class="chart-segment cached" style="height:${cachedShare}%"></span><span class="chart-segment uncached" style="height:${uncachedShare}%"></span></span>`;
}

function usageWarnings(panel, result) {
  const storage = result.summary?.storage_warning || result.days?.storage_warning;
  return (storage ? `<p class="notice warning" role="status">${panel._e(storage)}</p>` : "") + (result.load_errors || []).map((issue) => `<div class="notice warning"><strong>${panel._e(issue.label)} unavailable</strong><p>${panel._e(issue.message)}</p><button type="button" class="secondary" data-usage-retry>Retry usage loading</button></div>`).join("");
}

function usageRecentRows(panel, result) {
  const rows = (result.runs?.runs || []).map((run) => {
    const tokens = tokenMeasurements(run.total_tokens, run.cached_input_tokens);
    const completed = formatUsageTimestamp(run.completed_at, undefined, panel._hass?.config?.time_zone);
    const details = run.request_count > 0 && run.run_id
      ? `<button type="button" class="secondary" data-usage-recent-run-id="${panel._e(run.run_id)}" aria-label="Provider requests for run at ${panel._e(completed.display)}">Requests</button>`
      : "";
    return `<tr><td><time datetime="${panel._e(completed.datetime)}" title="${panel._e(completed.datetime)}">${panel._e(completed.display)}</time></td><td>${formatUsageNumber(aggregateTokens(tokens.total, run.request_count))}</td><td>${formatUsageNumber(aggregateTokens(tokens.cached, run.request_count))}</td><td>${tokens.uncached === null ? "—" : formatUsageNumber(tokens.uncached)}</td><td>${formatUsageNumber(run.request_count)}</td><td>${panel._e(`${formatUsageNumber(run.duration_ms)} ms`)}</td><td>${panel._e(run.successful ? "Success" : run.error_type || "Failed")}</td><td>${details}</td></tr>`;
  }).join("");
  const state = usageDependency(result, "runs", "Recent runs");
  const notice = state.message ? `<tr><td colspan="8" role="status">${panel._e(state.message)}</td></tr>` : "";
  return notice + (rows || (state.loading || state.failed || !state.available ? "" : `<tr><td colspan="8">No saved recent runs.</td></tr>`));
}

export function reconcileUsageSecondary(panel, key) {
  if (panel._viewKey?.() !== "usage-maintenance/usage" || panel._busy) return false;
  const root = panel.shadowRoot;
  const warnings = root?.querySelector?.("[data-eoc-usage-warnings]");
  if (!warnings) return false;
  warnings.innerHTML = usageWarnings(panel, panel._result || {});
  setProseDirection(warnings);
  if (key === "runs") {
    const diagnostics = root.querySelector("[data-eoc-usage-diagnostics]");
    const rows = root.querySelector("[data-eoc-usage-runs]");
    if (!diagnostics || !rows) return false;
    diagnostics.innerHTML = renderUsageDiagnostics(panel, panel._result || {});
    rows.innerHTML = usageRecentRows(panel, panel._result || {});
    setProseDirection(diagnostics);
    setProseDirection(rows);
  }
  bindUsageDiagnostics(panel);
  return true;
}

export function renderUsagePage(panel, result = {}) {
  const {history, dailyState, staleWindow} = currentUsageHistory(panel, result);
  const summary = history.summary;
  const summaryState = usageDependency(result, "summary", "Usage summary");
  const lifetime = result.summary?.lifetime || {};
  const latest = result.summary?.latest || null;
  const lifetimeDiffers = history.id === "all" && !dailyState.message && !summaryState.message
    && !result.summary?.storage_warning && !result.days?.storage_warning
    && result.days.accounting_generation && result.days.accounting_generation === result.summary.accounting_generation
    && usageLifetimeDiffersFromDaily(lifetime, history.allSummary);
  const buckets = usageChartBuckets(history.days, history.id);
  const chartMax = Math.max(1, ...buckets.map((bucket) => bucket.total_tokens));
  const chartByMonth = ["year", "all"].includes(history.id);
  const chartAxis = buckets.length ? `<div class="chart-axis" aria-hidden="true"><span>${panel._e(formatUsageDate(buckets[0].label, undefined, chartByMonth))}</span><span>${panel._e(formatUsageDate(buckets[Math.floor((buckets.length - 1) / 2)].label, undefined, chartByMonth))}</span><span>${panel._e(formatUsageDate(buckets.at(-1).label, undefined, chartByMonth))}</span></div>` : "";
  const cachedMeta = (value, requests) => `${formatUsageNumber(aggregateTokens(value, requests))} cached input`;
  const availableText = !dailyState.available ? dailyState.message : history.availableStart
    ? `${formatUsageDate(history.availableStart)} to ${formatUsageDate(history.availableEnd)}`
    : "No daily usage history yet";
  const selectedText = history.id === "all"
    ? availableText
    : `${formatUsageDate(history.startDate)} to ${formatUsageDate(history.endDate)}`;
  const options = USAGE_WINDOW_OPTIONS.map((item) => `<option value="${item.id}" ${item.id === history.id ? "selected" : ""}>${panel._e(item.label)}</option>`).join("");

  return `<style>
      .usage-range-card{display:grid;gap:var(--eoc-peer-gap)}.usage-range-header{display:flex;align-items:end;justify-content:space-between;gap:12px}.usage-range-copy{display:grid;gap:6px}.usage-range-copy h2,.usage-range-copy p{margin:0}.usage-range-copy p{color:var(--eoc-muted-text)}.usage-range-control{min-width:190px}.usage-range-control select{width:100%;min-height:42px}.usage-history-note{line-height:1.5}.usage-history-note strong{display:block;margin-bottom:4px}
      @media(max-width:680px){.usage-range-header{display:grid}.usage-range-control{min-width:0;width:100%}}
    </style><section class="page-intro page-actions"><h1>Usage</h1>${panel._data?.is_admin ? '<button type="button" class="secondary inline-route" data-page="usage-maintenance" data-subsection="retention" aria-label="Manage usage data retention">Usage data retention</button>' : ""}</section><div data-eoc-usage-warnings>${usageWarnings(panel, result)}</div>
    <section class="content-card usage-range-card"><div class="usage-range-header"><div class="usage-range-copy"><h2>Usage period</h2><small>${panel._e(historyRangeLabel(history))}</small></div><label class="usage-range-control">History window<select id="usage-window">${options}</select></label></div>
    ${(dailyState.message || summaryState.message) ? `<p class="help" role="status">${panel._e([dailyState.message, summaryState.message].filter(Boolean).join(" "))}${staleWindow && !dailyState.loading && !dailyState.failed ? ' <button type="button" class="secondary" data-usage-retry>Refresh usage history</button>' : ""}</p>` : ""}
    <div class="metric-grid compact summary-metrics">
      ${panel._metric("Total tokens", dailyState.available ? aggregateTokens(summary.total_tokens, summary.api_request_count) : "—", dailyState.available ? cachedMeta(summary.cached_input_tokens, summary.api_request_count) : "Daily usage unavailable")}
      ${panel._metric("Input tokens", dailyState.available ? aggregateTokens(summary.input_tokens, summary.api_request_count) : "—", dailyState.available ? `${formatUsageNumber(aggregateTokens(summary.output_tokens, summary.api_request_count))} output` : "Daily usage unavailable")}
      ${panel._metric("Provider requests", dailyState.available ? summary.api_request_count || 0 : "—", dailyState.available ? `${formatUsageNumber(summary.run_count || 0)} conversation runs` : "Daily usage unavailable")}
      ${panel._metric("Lifetime tokens", summaryState.available ? aggregateTokens(lifetime.total_tokens, lifetime.api_request_count) : "—", summaryState.available ? "Separate cumulative counter" : "Usage summary unavailable")}
      ${panel._metric("Latest response", latest ? aggregateTokens(latest.total_tokens, latest.request_count) : "—", latest ? cachedMeta(latest.cached_input_tokens, latest.request_count) : "Saved individual run")}
    </div></section>
    ${lifetime.details_meta?.collection_omitted ? '<p class="help">Some provider-specific measurements were omitted from lifetime history.</p>' : ""}
    <section class="content-card"><div class="card-heading"><h2>Tokens by ${chartByMonth ? "month" : "recorded day"}</h2><div class="chart-legend" role="group" aria-label="Token categories"><span><i class="legend-swatch uncached"></i>Remaining total</span><span><i class="legend-swatch cached"></i>Cached input</span></div></div><div class="chart" tabindex="0" role="region" aria-label="Token usage for the selected period">${buckets.map((bucket) => renderUsageBar(panel, bucket, chartMax)).join("") || panel._empty(dailyState.available ? "No daily usage is recorded in this period." : dailyState.message)}</div>${chartAxis}<p class="chart-note">Dates follow Home Assistant’s local calendar. <strong>Cached input</strong> is input recognised as cached by the provider. It is included in total tokens and may be billed at a lower rate. A dash indicates a measurement that could be zero or unavailable.</p></section>
    <section class="usage-history-note help"><strong>Daily usage history: ${panel._e(availableText)}</strong><p>You’re viewing ${panel._e(selectedText)}. Older daily history is loaded only when you choose a longer history range. “All available” means all stored daily history.</p>${lifetimeDiffers ? "<p>The saved daily history and cumulative lifetime counters differ. Older activity can be present in lifetime totals without a daily record.</p>" : ""}</section>
    <div data-eoc-usage-diagnostics>${renderUsageDiagnostics(panel, result)}</div>
    <section class="content-card"><div class="card-heading"><div><h2 id="recent-runs">Recent runs</h2><p>This table shows saved individual runs. Changing the history range above does not load additional detailed records.</p></div>${panel._data?.is_admin ? `<button type="button" class="secondary" data-usage-all-requests>Browse retained requests</button>` : ""}</div><div class="table" role="region" aria-labelledby="recent-runs"><table><thead><tr>${["Completed", "Total", "Cached input", "Uncached", "Requests", "Duration", "Result", "Details"].map((header) => `<th>${header}</th>`).join("")}</tr></thead><tbody data-eoc-usage-runs>${usageRecentRows(panel, result)}</tbody></table></div></section>
    ${panel._data?.is_admin ? `<section class="content-card"><div class="card-heading"><h2>Manage usage history</h2></div><div class="section-actions"><button type="button" id="clear-details" class="danger secondary-danger">Clear recent details</button></div><small>Deleting detailed records keeps daily and lifetime usage totals.</small></section>` : ""}`;
}

export function bindUsageDiagnostics(panel) {
  const root = panel.shadowRoot;
  root.querySelectorAll("[data-usage-retry]").forEach(button => { button.onclick = () => panel._loadSection(true); });
  const selector = root.querySelector("#usage-window");
  if (selector) selector.onchange = async () => {
    const previous = normalizeUsageWindow(panel._usageHistoryWindow || DEFAULT_USAGE_WINDOW);
    const next = normalizeUsageWindow(selector.value);
    if (next === previous) return;
    const agentId = panel._agentId;
    const generation = panel._usageWindowGeneration = (panel._usageWindowGeneration || 0) + 1;
    const visit = panel._loadToken, epoch = panel._usageEpoch;
    const current = () => visit === panel._loadToken && generation === panel._usageWindowGeneration
      && panel._agentId === agentId && panel._viewKey?.() === "usage-maintenance/usage";
    selector.disabled = true;
    try {
      // Only All can require multiple WebSocket pages. Its short-lived snapshot
      // uses the route cache and is independent of today's local date.
      const allDaysKey = next === "all" && panel._sectionCache
        ? `${agentId}|usage-maintenance/usage|all-days` : null;
      const cached = allDaysKey ? readSectionCache(panel, "usage-maintenance/usage", allDaysKey) : null;
      const reuse = cached?.fresh && usageDaysMatchWindow(panel, cached.result, next);
      const days = reuse ? cached.result : await loadUsageWindow(panel, next);
      if (!current()) return;
      if (allDaysKey && !reuse && epoch === panel._usageEpoch) writeSectionCache(panel, allDaysKey, days);
      panel._usageHistoryWindow = next;
      panel._result = {
        ...(panel._result || {}),
        days,
        load_errors: (panel._result?.load_errors || []).filter(issue => issue.key !== "days"),
        loading: {...(panel._result?.loading || {}), days: false},
      };
      panel._render();
    } catch (err) {
      if (current()) {
        selector.disabled = false;
        selector.value = previous;
        panel._toast?.(`Unable to load usage history: ${err?.message || String(err)}`, true);
      }
    }
  };
  root.querySelectorAll(".close-usage-requests").forEach((button) => {
    button.onclick = () => {
      panel._usageRequestGeneration = (panel._usageRequestGeneration || 0) + 1;
      root.querySelector("#usage-request-dialog")?.close();
    };
  });
  const dialog = root.querySelector("#usage-request-dialog");
  if (dialog) dialog.oncancel = (event) => {
    event.preventDefault();
    panel._usageRequestGeneration = (panel._usageRequestGeneration || 0) + 1;
    dialog.close();
  };
  const loadRequests = async (runId, position = {offset:0}, previous = []) => {
    const {offset} = position;
    const dialog = root.querySelector("#usage-request-dialog");
    const body = root.querySelector("#usage-request-body");
    if (!dialog || !body) return;
    const generation = panel._usageRequestGeneration = (panel._usageRequestGeneration || 0) + 1;
    const agentId = panel._agentId;
    const current = () => dialog.isConnected && dialog.open && generation === panel._usageRequestGeneration && agentId === panel._agentId;
    body.innerHTML = panel._loading();
    if (!dialog.open) dialog.showModal();
    try {
      const response = await panel._call("usage", "requests", { ...(runId ? {run_id: runId} : {all_requests: true}), limit: 100, ...position });
      if (!current()) return;
      const requests = response?.requests || [];
      const nextOffset = response?.next_offset ?? offset + requests.length;
      body.innerHTML = `${requests.length ? `<p id="usage-request-range" role="status">Requests ${offset + 1}–${offset + requests.length}</p>` : ""}${renderRequestDetails(panel, requests, offset, !runId)}<div class="dialog-actions"><button type="button" class="secondary" id="usage-request-previous" ${previous.length ? "" : "disabled"}>Previous</button><button type="button" class="secondary" id="usage-request-next" ${response?.has_more && nextOffset > offset ? "" : "disabled"}>Next</button></div>`;
      setProseDirection(body);
      body.querySelector("#usage-request-previous").onclick = () => { void loadRequests(runId, previous.at(-1), previous.slice(0,-1)); };
      body.querySelector("#usage-request-next").onclick = () => {
        // Older backends only accept offset. Send anchors when advertised.
        const next = {offset:nextOffset};
        const back = {offset};
        if (response.next_request_anchor) {
          next.request_anchor = response.next_request_anchor;
          back.request_anchor = requests[0].request_id;
        }
        void loadRequests(runId, next, [...previous, back]);
      };
    } catch (err) {
      if (current()) {
        body.innerHTML = `<div class="error" role="alert">${panel._e(err.message || String(err))}</div><button type="button" class="secondary" id="usage-request-retry">Retry</button>`;
        body.querySelector("#usage-request-retry").onclick = () => { void loadRequests(runId, position, previous); };
      }
    }
  };
  root.querySelectorAll("[data-usage-run-id], [data-usage-recent-run-id]").forEach((button) => {
    button.onclick = () => loadRequests(button.dataset.usageRunId ?? button.dataset.usageRecentRunId);
  });
  const browse = root.querySelector("[data-usage-all-requests]");
  if (browse) browse.onclick = () => loadRequests(null);
}
