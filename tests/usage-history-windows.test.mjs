import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";

import {loadAllUsageDays, loadUsageWindow, loadUsageDaily} from "../custom_components/extended_openai_conversation_responses/frontend/usage-data.js";

import {
  addUsageCalendarDays,
  bindUsageDiagnostics,
  localUsageDateKey,
  renderUsagePage,
  selectUsageHistory,
  usageChartBuckets,
  usageLifetimeDiffersFromDaily,
  usageWindowBounds,
} from "../custom_components/extended_openai_conversation_responses/frontend/usage-chart.js";

const tablePanel = {_data: {is_admin: true}, _e: String, _metric: () => "", _empty: () => ""};
const runs = Array.from({length: 7}, (_, nth) => ({
  run_id: `run-${nth}`, successful: nth === 0, request_count: 1,
  completed_at: "2026-09-07T18:00:00Z",
}));
const tableContent = renderUsagePage(tablePanel, {runs: {runs}})
  .split("<tbody data-eoc-usage-runs>")[1].split("</tbody>")[0];
for (const run of runs) assert.ok(tableContent.includes(`data-usage-recent-run-id="${run.run_id}"`));
assert.match(renderUsagePage(tablePanel), /Browse retained requests/);

const today = "2026-09-07";
assert.deepEqual(usageWindowBounds("7", today), {
  id:"7", label:"7 days", startDate:"2026-09-01", endDate:today,
});
assert.deepEqual(usageWindowBounds("30", today), {
  id:"30", label:"30 days", startDate:"2026-08-09", endDate:today,
});
assert.deepEqual(usageWindowBounds("90", today), {
  id:"90", label:"90 days", startDate:"2026-06-10", endDate:today,
});
assert.deepEqual(usageWindowBounds("year", today), {
  id:"year", label:"Year to date", startDate:"2026-01-01", endDate:today,
});
assert.deepEqual(usageWindowBounds("all", today), {
  id:"all", label:"All available", startDate:"0000-01-01", endDate:"9999-12-31",
});

// Calendar-date arithmetic is deliberately timezone-free once HA's local date key
// has been chosen, so DST transitions cannot skip or duplicate a calendar day.
assert.equal(addUsageCalendarDays("2026-03-28", 1), "2026-03-29");
assert.equal(addUsageCalendarDays("2026-03-29", 1), "2026-03-30");
assert.equal(addUsageCalendarDays("2026-10-24", 1), "2026-10-25");
assert.equal(addUsageCalendarDays("2026-10-25", 1), "2026-10-26");
assert.equal(addUsageCalendarDays("0001-01-02", 1), "0001-01-03");
assert.equal(localUsageDateKey(new Date("2026-03-29T23:30:00Z"), "Europe/Dublin"), "2026-03-30");
assert.equal(localUsageDateKey(new Date("2026-10-24T23:30:00Z"), "Europe/Dublin"), "2026-10-25");

const makeDay = (date, total = 10) => ({
  date,
  run_count:1, successful_run_count:1, failed_run_count:0,
  api_request_count:1, successful_request_count:1, failed_request_count:0,
  input_tokens:8, output_tokens:2, total_tokens:total, cached_input_tokens:4,
  reasoning_tokens:1, tool_call_count:1, web_search_run_count:0,
  total_run_duration_ms:1000,
  provider_breakdown:{OpenAI:total},
  model_breakdown:{"gpt-test":total},
  api_mode_breakdown:{responses:total},
});

const days = Array.from({length:120}, (_, index) => makeDay(addUsageCalendarDays("2026-05-11", index)));
for (const [window, expectedDays] of [["7",7],["30",30],["90",90],["year",120],["all",120]]) {
  const history = selectUsageHistory(days, window, today);
  assert.equal(history.days.length, expectedDays, `${window} day count`);
  assert.equal(history.summary.total_tokens, expectedDays * 10, `${window} totals use the selected rows`);
  assert.deepEqual(history.summary.provider_breakdown, {OpenAI:expectedDays * 10});
  assert.deepEqual(history.summary.model_breakdown, {"gpt-test":expectedDays * 10});
  assert.deepEqual(history.summary.api_mode_breakdown, {responses:expectedDays * 10});
}

const empty = selectUsageHistory([], "30", today);
assert.equal(empty.days.length, 0);
assert.equal(empty.summary.total_tokens, 0);
assert.equal(empty.availableStart, null);
assert.equal(empty.availableEnd, null);

const partialDays = days.slice(-5);
const partial = selectUsageHistory(partialDays, "30", today);
assert.equal(partial.days.length, 5);
assert.equal(partial.partialStart, true);
assert.equal(partial.availableStart, "2026-09-03");
assert.equal(partial.availableEnd, today);

const allHistory = selectUsageHistory(days, "all", today);
const laterDay = makeDay("2026-09-08", 25);
const allWithLaterDay = selectUsageHistory([...days, laterDay], "all", today);
assert.equal(allWithLaterDay.availableEnd, laterDay.date);
assert.equal(allWithLaterDay.summary.total_tokens, 1225);
assert.equal(allWithLaterDay.partialStart, false);
for (const window of ["7", "30", "90", "year"]) {
  const selected = selectUsageHistory([...days, laterDay], window, today);
  assert.equal(selected.availableEnd, today);
  assert.equal(selected.days.at(-1).date, today);
}
const matchingLifetime = {
  conversation_count:120, api_request_count:120, successful_request_count:120,
  failed_request_count:0, input_tokens:960, output_tokens:240, total_tokens:1200,
  cached_input_tokens:480, reasoning_tokens:120,
};
assert.equal(usageLifetimeDiffersFromDaily(matchingLifetime, allHistory.allSummary), false);
assert.equal(usageLifetimeDiffersFromDaily({...matchingLifetime,total_tokens:1300}, allHistory.allSummary), true);

const shortBuckets = usageChartBuckets(selectUsageHistory(days, "90", today).days, "90");
assert.equal(shortBuckets.length, 90);
assert.equal(shortBuckets.reduce((sum, bucket) => sum + bucket.total_tokens, 0), 900);
const yearHistory = selectUsageHistory(days, "year", today);
const monthBuckets = usageChartBuckets(yearHistory.days, "year");
assert.ok(monthBuckets.length <= 12);
assert.equal(monthBuckets.reduce((sum, bucket) => sum + bucket.total_tokens, 0), yearHistory.summary.total_tokens);

// All-available history is transferred in ordered, non-overlapping bounded pages.
const pagedDays = ["2026-09-01","2026-09-02","2026-09-03","2026-09-04","2026-09-05"].map((date) => makeDay(date));
const pages = [];
const paged = await loadAllUsageDays(async (startDate, endDate) => {
  pages.push([startDate, endDate]);
  return {
    days:pagedDays.filter((day) => day.date >= startDate).slice(0, 2),
    local_run_summary:pages.length > 1 ? {count:1, start_date:startDate, end_date:endDate} : null,
    storage_warning:pages.length === 2 ? "Usage storage is unavailable" : undefined,
  };
}, {pageSize:2,maxPages:4});
assert.deepEqual(paged.days.map((day) => day.date), pagedDays.map((day) => day.date));
assert.deepEqual(pages, [
  ["0000-01-01", "9999-12-31"], ["2026-09-03", "9999-12-31"], ["2026-09-05", "9999-12-31"],
]);
assert.equal(paged.local_run_summary, undefined, "later pages cannot supply a full-range summary");
assert.equal(paged.storage_warning, "Usage storage is unavailable");
for (const [before, after] of [[7, 19], [19, 7]]) {
  const starts = [];
  const replaced = await loadAllUsageDays(async start => {
    starts.push(start);
    const count = starts.length === 1 ? before : after;
    return {
      days:pagedDays.filter(day => day.date >= start).slice(0, 3).map(day => ({
        ...day, total_tokens:count, model_breakdown:{["model-" + count]:count},
      })),
      has_more:start < pagedDays[0].date,
      accounting_generation:String(count),
      local_run_summary:{count},
      storage_warning:count === before ? "old warning" : undefined,
    };
  }, {pageSize:3,maxPages:3});
  assert.deepEqual(starts, ["0000-01-01", "2026-09-04", "0000-01-01", "2026-09-04"]);
  assert.equal(replaced.accounting_generation, String(after));
  assert.deepEqual(replaced.local_run_summary, {count:after});
  assert.equal(replaced.storage_warning, undefined);
  assert.equal(replaced.days.reduce((sum, day) => sum + day.total_tokens, 0), 5 * after);
  for (const day of replaced.days) assert.deepEqual(day.model_breakdown, {["model-" + after]:after});
}
const noEndProof = await loadAllUsageDays(async () => ({
  days:[pagedDays[0]], accounting_generation:"ordinary",
}));
assert.equal(noEndProof.accounting_generation, undefined);

const usageDataImplementation = await readFile(
  new URL("../custom_components/extended_openai_conversation_responses/frontend/usage-data.js", import.meta.url),
  "utf8",
);
assert.doesNotMatch(
  usageDataImplementation,
  /new Map\(rows\.map|unique\.values|localeCompare/,
  "ordered non-overlapping backend pages should not be deduplicated or resorted in the frontend",
);

// The cold Usage load is bounded to 30 days; wider history is fetched only when selected.
const usageSource = await readFile(new URL("../custom_components/extended_openai_conversation_responses/frontend/usage-chart.js", import.meta.url), "utf8");
const usageDataSource = await readFile(new URL("../custom_components/extended_openai_conversation_responses/frontend/usage-data.js", import.meta.url), "utf8");
// Section-read retirement is exercised against the live loader in
// management-ownership-sequences.test.mjs, including success and failure.
assert.match(usageDataSource, /const agent = panel\._selectedAgent\?\.\(\)/);
assert.match(usageDataSource, /entry_id: agent\.entry_id, subentry_id: agent\.subentry_id/);
assert.match(usageSource, /await loadUsageWindow\(panel, next/);
assert.doesNotMatch(usageDataSource, /panel\._call\("usage", "footprint"\)/);

const usageCalls = [];
const usagePanel = {
  _agentId:"agent-a",
  _hass:{config:{time_zone:"Europe/Dublin"}},
  _selectedAgent:() => ({entry_id:"entry-a", subentry_id:"agent-a"}),
  _call:async (_section, _action, extra) => {
    usageCalls.push(extra);
    return {days:[]};
  },
};
await loadUsageWindow(usagePanel, "30", "2026-09-07");
assert.deepEqual(usageCalls[0], {
  entry_id:"entry-a", subentry_id:"agent-a",
  start_date:"2026-08-09", end_date:"2026-09-07",
});
await loadUsageWindow(usagePanel, "30", "2026-09-07");
assert.equal(usageCalls.length, 2, "in-page window revisits read the current aggregate range");
usagePanel._usageHistoryWindow = "7";
await loadUsageDaily(usagePanel);
assert.equal(usageCalls.at(-1).end_date >= usageCalls.at(-1).start_date, true);
const sevenDayStart = usageCalls.at(-1).start_date;
const sevenDayEnd = usageCalls.at(-1).end_date;
assert.equal((Date.parse(sevenDayEnd) - Date.parse(sevenDayStart)) / 86_400_000, 6,
  "initial route read uses the selected seven-day window");

const defaultWindow = await loadUsageWindow(usagePanel, undefined, "2026-09-07");
assert.equal(defaultWindow.requested_window, "30");
assert.equal(usageCalls.at(-1).start_date, "2026-08-09");
const fullWindow = await loadUsageWindow(usagePanel, "all", "2026-09-07");
assert.equal(fullWindow.complete_history, true);
assert.deepEqual(usageCalls.at(-1), {
  entry_id:"entry-a", subentry_id:"agent-a",
  start_date:"0000-01-01", end_date:"9999-12-31",
});

const windowSelector = {value: "90", disabled: false};
const freshDays = {days: [makeDay(localUsageDateKey(new Date(), "UTC"), 25)]};
const summaryError = {key: "summary", message: "Summary read failed"};
const recoveryPanel = {
  ...tablePanel,
  ...usagePanel,
  _hass: {config: {time_zone: "UTC"}},
  _usageHistoryWindow: "30",
  _viewKey: () => "usage-maintenance/usage",
  _call: async () => freshDays,
  _result: {
    load_errors: [{key: "days", message: "Daily usage read failed"}, summaryError],
    loading: {days: true, runs: true},
  },
  shadowRoot: {
    querySelectorAll: () => [],
    querySelector: selector => selector === "#usage-window" ? windowSelector : null,
  },
  _render() {
    this.rendered = renderUsagePage(this, this._result);
  },
};
bindUsageDiagnostics(recoveryPanel);
await windowSelector.onchange({target: windowSelector});
assert.deepEqual(recoveryPanel._result.days.days, freshDays.days);
assert.deepEqual(recoveryPanel._result.load_errors, [summaryError]);
assert.deepEqual(recoveryPanel._result.loading, {days: false, runs: true});
assert.doesNotMatch(recoveryPanel.rendered, /Daily usage unavailable|may be stale/);
assert.match(recoveryPanel.rendered, /Usage summary unavailable/);

// Repeated changes leave the last usable range intact and offer a retry.
let reads = 0;
const previousResult = recoveryPanel._result;
const changingPanel = {
  ...recoveryPanel, _sectionCache:new Map(), _eocSectionCacheTimes:new Map(),
  _call:async () => ({days:[pagedDays[reads % 2]], has_more:++reads % 2 === 1, accounting_generation:String(reads)}),
  _toast(message) { this.error = message; },
};
windowSelector.value = "all";
bindUsageDiagnostics(changingPanel);
await windowSelector.onchange();
assert.equal(reads, 4);
assert.match(changingPanel.error, /changed.*retry/);
assert.equal(windowSelector.value, "90");
assert.equal(windowSelector.disabled, false);
assert.equal(changingPanel._result, previousResult);
assert.equal(changingPanel._sectionCache.size, 0);

const allPanel = {...tablePanel, _usageHistoryWindow: "all", _call:async () => ({
  days: [{...makeDay("0001-01-02", 0), input_tokens:0, cached_input_tokens:41}],
  has_more:false, accounting_generation:"same",
})};
const fullDays = await loadUsageWindow(allPanel, "all");
const lifetime = {...matchingLifetime, total_tokens:22};
const fullResult = {days:fullDays, summary:{lifetime, accounting_generation:"same"}, runs:{runs:[
  {request_count:1, run_id:"partial", total_tokens:0, cached_input_tokens:41},
]}};
const partialTokens = renderUsagePage(allPanel, fullResult);
assert.match(partialTokens, /saved daily history and cumulative lifetime counters differ/);
assert.match(partialTokens, /41 cached input · Uncached unavailable/);
assert.match(partialTokens, /<td>—<\/td><td>41<\/td><td>—<\/td>/);
assert.match(partialTokens, /41 cached input tokens reported\. Cache share unavailable/);
for (const state of [
  {...fullResult, days:{...fullDays, complete_history:false}},
  {...fullResult, days:{...fullDays, accounting_generation:undefined}},
  {...fullResult, summary:{lifetime, accounting_generation:"cached-older"}},
  {...fullResult, days:{...fullDays, storage_warning:"Usage storage unavailable"}},
  {...fullResult, load_errors:[{key:"summary", message:"Unavailable"}]},
  {...fullResult, loading:{days:true}},
]) {
  assert.doesNotMatch(renderUsagePage(allPanel, state), /cumulative lifetime counters differ/);
}

const requestButton = {};
const requestDialog = {isConnected:true, open:false, showModal() { this.open = true; }};
const requestBody = {querySelector: () => ({})};
const requestsPanel = {
  ...tablePanel, _loading:() => "",
  shadowRoot:{
    querySelector: selector => ({
      "#usage-request-dialog": requestDialog, "#usage-request-body": requestBody,
      "[data-usage-all-requests]": requestButton,
    })[selector],
    querySelectorAll: selector => selector === "[data-usage-all-requests]" ? [requestButton] : [],
  },
  _call:async () => ({requests:[{
    input_tokens:34, output_tokens:6, total_tokens:0, cached_input_tokens:17,
    reasoning_tokens:2, tool_calls_requested:1, duration_ms:4, successful:false,
    details:{"input_audio_tokens":8}, details_meta:{has_more:true},
  }]}),
};
bindUsageDiagnostics(requestsPanel);
await requestButton.onclick();
assert.match(requestBody.innerHTML, /34 input.*6 output.*17 cached.*2 reasoning/);
assert.match(requestBody.innerHTML, /— total tokens/);
assert.match(requestBody.innerHTML, /1 tool call requested/);
assert.match(requestBody.innerHTML, /input_audio_tokens: 8/);
assert.match(requestBody.innerHTML, /Some provider measurements were omitted/);

// The management-window feature must not replace or reinterpret Today / Month sensor semantics.
const sensorSource = await readFile(new URL("../custom_components/extended_openai_conversation_responses/sensor.py", import.meta.url), "utf8");
assert.match(sensorSource, /return self\._usage\.today_summary\(\)/);
assert.match(sensorSource, /return self\._usage\.month_summary\(\)/);
assert.match(sensorSource, /resolve_wall_time\(tomorrow, time\.min, zone\)/);
assert.match(sensorSource, /async_track_point_in_utc_time\(\s*self\.hass, self\._handle_period_rollover, boundary/);
