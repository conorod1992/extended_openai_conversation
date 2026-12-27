import {
  DEFAULT_USAGE_WINDOW, FIRST_USAGE_DATE, LAST_USAGE_DATE,
  addUsageCalendarDays, usageWindowProvenance,
} from "./usage-calendar.js";

const DAILY_PAGE_SIZE = 366;
const MAX_DAILY_PAGES = 128;

function usageAgentIdentity(panel) {
  const agent = panel._selectedAgent?.();
  return agent ? {entry_id: agent.entry_id, subentry_id: agent.subentry_id} : {};
}

export async function loadAllUsageDays(callPage, options = {}) {
  // A restore or a new request can replace the accounting snapshot mid-read.
  // Restart once with fresh rows, summary and warnings before publishing anything.
  for (let attempt = 0; attempt < 2; attempt += 1) {
    const history = await readUsagePages(callPage, options);
    if (history) return history;
  }
  throw new Error("Usage changed while loading. Please retry All available.");
}

async function readUsagePages(
  callPage,
  {pageSize = DAILY_PAGE_SIZE, maxPages = MAX_DAILY_PAGES, startDate = FIRST_USAGE_DATE, endDate = LAST_USAGE_DATE} = {},
) {
  const rows = [];
  let localRunSummary;
  let storageWarning;
  let generation;
  let cursor = startDate;
  for (let page = 0; page < maxPages; page += 1) {
    const response = await callPage(cursor, endDate);
    if (!Array.isArray(response?.days)) throw new Error("Daily usage history is unavailable.");
    const current = response.days;
    if (page === 0) generation = response.accounting_generation;
    else if (response.accounting_generation !== generation) return null;
    // Only the first page covers the whole requested range.
    if (page === 0) localRunSummary = response?.local_run_summary;
    rows.push(...current);
    storageWarning ||= response?.storage_warning;
    if (response?.has_more === false || (response?.has_more == null && current.length < pageSize)) {
      return {
        days: rows,
        ...(localRunSummary ? {local_run_summary: localRunSummary} : {}),
        ...(storageWarning ? {storage_warning: storageWarning} : {}),
        ...(generation && response.has_more === false ? {accounting_generation: generation} : {}),
      };
    }
    const lastDate = String(current.at(-1)?.date || "");
    const nextDate = addUsageCalendarDays(lastDate, 1);
    if (!nextDate || nextDate <= cursor || nextDate > endDate) break;
    cursor = nextDate;
  }
  throw new Error(
    "Daily usage history is larger than the bounded management transfer can safely load",
  );
}

export async function loadUsageWindow(
  panel,
  window = DEFAULT_USAGE_WINDOW,
  today,
) {
  const identity = usageAgentIdentity(panel);
  const provenance = usageWindowProvenance(panel, window, today);
  const {requested_window: id, start_date: startDate, end_date: endDate} = provenance;
  const pending = id === "all"
    ? loadAllUsageDays((pageStart, pageEnd) => panel._call("usage", "daily", {
        ...identity,
        start_date: pageStart,
        end_date: pageEnd,
      }), {startDate, endDate})
    : panel._call("usage", "daily", {
        ...identity,
        start_date: startDate,
        end_date: endDate,
      });

  const response = await pending;
  return {
    ...response,
    requested_window: id,
    complete_history: id === "all",
    window_provenance: provenance,
  };
}

export function loadUsageDaily(panel, extra = {}) {
  if (extra.start_date || extra.end_date) {
    return panel._call("usage", "daily", {...extra, ...usageAgentIdentity(panel)});
  }
  // A fresh route read also retires previously selected multi-page history.
  const allDaysKey = `${panel._agentId}|usage-maintenance/usage|all-days`;
  panel._sectionCache?.delete(allDaysKey);
  panel._eocSectionCacheTimes?.delete(allDaysKey);
  return loadUsageWindow(panel, panel._usageHistoryWindow);
}

export function clearedUsageProjection(result, response) {
  const {summary, days, load_errors = []} = result;
  const warning = Object.hasOwn(response, "storage_warning")
    ? {storage_warning: response.storage_warning} : {};
  const current = {
    ...result,
    summary: summary && {...summary, ...warning, latest: null},
    days: days && {
      ...days, ...warning,
      local_run_summary: days.local_run_summary && {...days.local_run_summary, count: 0},
    },
    runs: {...result.runs, runs: [], total: 0},
    load_errors: load_errors.filter(issue => issue.key !== "runs"),
    loading: {...result.loading, runs: false},
  };
  const failed = key => load_errors.some(issue => issue.key === key);
  return {current, cached: {
    summary: failed("summary") ? undefined : current.summary,
    days: failed("days") ? undefined : current.days,
  }};
}
