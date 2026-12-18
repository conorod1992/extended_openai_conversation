import assert from "node:assert/strict";

import {
  formatUsageNumber,
  formatUsageTimestamp,
  renderUsageDiagnostics,
  sortedUsageBreakdown,
  summarizeUsageDiagnostics,
  tokenBreakdown,
} from "../custom_components/extended_openai_conversation_responses/frontend/usage-chart.js";
import {loadUsageWindow} from "../custom_components/extended_openai_conversation_responses/frontend/usage-data.js";

assert.deepEqual(tokenBreakdown(100, 25), { total: 100, cached: 25, uncached: 75 });
assert.deepEqual(tokenBreakdown(100, 0), { total: 100, cached: 0, uncached: 100 });
assert.deepEqual(tokenBreakdown(100, 125), { total: 100, cached: 100, uncached: 0 });
assert.deepEqual(tokenBreakdown(undefined, undefined), { total: 0, cached: 0, uncached: 0 });
assert.equal(formatUsageNumber(2017442, "en-US"), "2,017,442");
assert.equal(formatUsageNumber("not-a-number", "en-US"), "not-a-number");

const timestamp = "2026-08-17T18:43:58.806979+00:00";
const friendly = formatUsageTimestamp(timestamp, "en-US", "UTC");
const naive = "2026-09-13T18:00:00";
assert.deepEqual(formatUsageTimestamp(naive, "en-GB", "Europe/Dublin"),
  formatUsageTimestamp(naive + "Z", "en-GB", "Europe/Dublin"));
assert.equal(friendly.datetime, timestamp);
assert.notEqual(friendly.display, timestamp);
assert.match(friendly.display, /2026/);
const dateBoundary = "2026-08-17T12:30:00+00:00";
assert.match(formatUsageTimestamp(dateBoundary, "en-US", "Pacific/Kiritimati").display, /Aug 18/);
assert.match(formatUsageTimestamp(dateBoundary, "en-US", "Pacific\/Honolulu").display, /Aug 17/);
assert.deepEqual(formatUsageTimestamp("not-a-date", "en-US", "UTC"), {display:"not-a-date",datetime:"not-a-date"});

const diagnostics = summarizeUsageDiagnostics([
  {
    date:"2026-08-28",run_count:2,successful_run_count:2,failed_run_count:0,
    run_request_count:2,run_total_tokens:750,unattributed_run_count:0,
    api_request_count:3,successful_request_count:3,failed_request_count:0,
    input_tokens:1000,output_tokens:200,total_tokens:1200,cached_input_tokens:400,
    reasoning_tokens:50,tool_call_count:2,web_search_run_count:1,total_run_duration_ms:5000,
    provider_breakdown:{OpenAI:1200},model_breakdown:{"gpt-test":1200},api_mode_breakdown:{responses:1200},
  },
  {
    date:"2026-08-29",run_count:1,successful_run_count:0,failed_run_count:1,
    run_request_count:1,run_total_tokens:450,unattributed_run_count:0,
    api_request_count:1,successful_request_count:0,failed_request_count:1,
    input_tokens:500,output_tokens:100,total_tokens:600,cached_input_tokens:100,
    reasoning_tokens:25,tool_call_count:0,web_search_run_count:0,total_run_duration_ms:4000,
    provider_breakdown:{OpenAI:600},model_breakdown:{"gpt-test":300,"gpt-other":300},api_mode_breakdown:{responses:600},
  },
]);
assert.equal(diagnostics.run_count, 3);
assert.equal(diagnostics.total_tokens, 1800);
assert.equal(diagnostics.cached_input_tokens, 500);
assert.equal(diagnostics.cache_percent, 500 / 1500 * 100);
assert.equal(diagnostics.run_success_percent, 2 / 3 * 100);
assert.equal(diagnostics.average_requests_per_run, 1);
assert.equal(diagnostics.average_tokens_per_run, 400);
assert.equal(summarizeUsageDiagnostics([{run_count: 2}]).average_tokens_per_run, null);
for (const [tokens, rounded] of [[5, 2], [7, 4], [8, 4]]) {
  assert.equal(summarizeUsageDiagnostics([{
    run_count: 2, run_total_tokens: tokens, unattributed_run_count: 0,
  }]).average_tokens_per_run, rounded);
}
assert.equal(diagnostics.average_duration_ms, 3000);
assert.deepEqual(diagnostics.provider_breakdown, {OpenAI:1800});
for (const field of ["model_breakdown", "provider_breakdown", "api_mode_breakdown"]) {
  const breakdown = summarizeUsageDiagnostics([
    {[field]:JSON.parse('{"constructor":120,"toString":60,"__proto__":20,"normal":100}')},
    {[field]:JSON.parse('{"constructor":30,"toString":10,"__proto__":12,"normal":40}')},
  ])[field];
  assert.deepEqual(breakdown, JSON.parse('{"constructor":150,"toString":70,"__proto__":32,"normal":140}'));
  assert.deepEqual(sortedUsageBreakdown(breakdown).map(({name}) => name), ["constructor", "normal", "toString", "__proto__"]);
}
assert.deepEqual(sortedUsageBreakdown({beta:20,alpha:20,gamma:40}), [
  {name:"gamma",tokens:40},{name:"alpha",tokens:20},{name:"beta",tokens:20},
]);

const escape = (value) => String(value ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;");
const diagnosticHtml = renderUsageDiagnostics({
  _e:escape,
  _usageHistoryWindow:"all",
  _hass:{config:{time_zone:"UTC"}},
}, {
  days:await loadUsageWindow({_call:async () => ({days:[{
    date:"2026-08-29",run_count:2,successful_run_count:1,failed_run_count:1,
    api_request_count:3,successful_request_count:2,failed_request_count:1,
    input_tokens:1000,output_tokens:250,total_tokens:1250,cached_input_tokens:500,
    reasoning_tokens:40,tool_call_count:2,web_search_run_count:1,total_run_duration_ms:5000,
    provider_breakdown:{OpenAI:1250},model_breakdown:{"gpt-test":1250},api_mode_breakdown:{responses:1250},
  }]})}, "all"),
  runs:{runs:[{run_id:"run-1",completed_at:"2026-08-29T12:00:00+00:00",successful:false,error_type:"TimeoutError",request_count:2,duration_ms:3000}]},
});
assert.match(diagnosticHtml, /Usage diagnostics/);
assert.match(diagnosticHtml, /Tool calls requested<\/span><strong>2<\/strong>/);
assert.match(diagnosticHtml, /even if they never ran/);
assert.match(diagnosticHtml, /Cached input/);
assert.match(diagnosticHtml, /50\.0%/);
assert.match(diagnosticHtml, /Models/);
assert.match(diagnosticHtml, /gpt-test/);
assert.match(diagnosticHtml, /Recent failed runs/);
assert.match(diagnosticHtml, /data-usage-run-id="run-1"/);
assert.match(diagnosticHtml, /do not estimate API cost/);

const truncatedDays = [
  {date:"2026-08-28", model_breakdown:{"gpt-test":40}, provider_breakdown:{OpenAI:50}, breakdown_meta:{model_breakdown:{omitted_total:20}}},
  {date:"2026-08-29", model_breakdown:{"gpt-test":20}, api_mode_breakdown:{responses:50}, breakdown_meta:{model_breakdown:{omitted_total:20}, api_mode_breakdown:{omitted_total:50}}},
];
const truncatedSummary = summarizeUsageDiagnostics(truncatedDays);
assert.deepEqual(truncatedSummary.model_breakdown, {"gpt-test":60});
assert.deepEqual(truncatedSummary.breakdown_omitted_tokens, {model_breakdown:40, provider_breakdown:0, api_mode_breakdown:50});
const truncatedHtml = renderUsageDiagnostics({_e:escape, _usageHistoryWindow:"all"}, {
  days:await loadUsageWindow({_call:async () => ({days:truncatedDays})}, "all"),
});
assert.match(truncatedHtml, /gpt-test<\/span><strong>60<\/strong><small>60\.0%/);
assert.match(truncatedHtml, /Other \(omitted from daily breakdowns\)<\/span><strong>40<\/strong><small>40\.0%/);
assert.match(truncatedHtml, /OpenAI<\/span><strong>50<\/strong><small>100%/);
assert.match(truncatedHtml, /responses<\/span><strong>50<\/strong><small>50\.0%/);

const panelSource = await (await import("node:fs/promises")).readFile(new URL("../custom_components/extended_openai_conversation_responses/frontend/management-panel.js", import.meta.url), "utf8");
const usageSource = await (await import("node:fs/promises")).readFile(new URL("../custom_components/extended_openai_conversation_responses/frontend/usage-chart.js", import.meta.url), "utf8");
assert.match(usageSource, /<time datetime=/);
assert.match(usageSource, /Cached input<\/strong> is input recognised as cached by the provider/);
assert.match(usageSource, /included in total tokens/);
assert.match(usageSource, /may be billed at a lower rate/);
assert.match(usageSource, /formatUsageTimestamp\(run\.completed_at, undefined, panel\._hass\?\.config\?\.time_zone\)/);
assert.match(usageSource, /measuredTokens\(tokens\.total\)/);
assert.match(panelSource, /Promise\.allSettled/);
assert.match(usageSource, /_call\("usage", "requests"/);
assert.match(usageSource, /usage-request-dialog/);
assert.match(usageSource, /cached_input_tokens \/ summary\.input_tokens/);
const calendarSource = await (await import("node:fs/promises")).readFile(new URL("../custom_components/extended_openai_conversation_responses/frontend/usage-calendar.js", import.meta.url), "utf8");
assert.match(calendarSource, /const usageDateKeyFormatters = new Map\(\)/);
assert.match(calendarSource, /const usageDisplayFormatters = new Map\(\)/);
assert.match(calendarSource, /cachedDateTimeFormat\(usageDateKeyFormatters/);
assert.match(calendarSource, /cachedDateTimeFormat\(usageDisplayFormatters/);
