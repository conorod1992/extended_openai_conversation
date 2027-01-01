import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";

import {buildSetupHealth} from "../custom_components/extended_openai_conversation_responses/frontend/overview-health.js";
import {renderOverviewSnapshot} from "../custom_components/extended_openai_conversation_responses/frontend/overview-page.js";
import {renderOverview} from "../custom_components/extended_openai_conversation_responses/frontend/overview-page-impl.js";
import {enhanceOverviewHealthClarity} from "../custom_components/extended_openai_conversation_responses/frontend/management-overview-health-clarity.js";

const defaultFacts = {
  provider_runtime: {client_loaded: true, provider: "openai", model: "gpt-5-mini"},
  prompt_state: "starter",
  exposed_entity_count: 1,
  memory: {mode: "off", available: true},
  knowledge: {enabled: false, source_count: 0, available: true},
  web_search: {enabled: false, available: false, reason: "requires_responses"},
  can_manage: true,
  live_provider_tested: false,
};

const rejected = buildSetupHealth({
  ...defaultFacts, provider_runtime: {...defaultFacts.provider_runtime, authentication_rejected:true},
}, {provider_key_overridden:true}).checks.find(check => check.id === "provider_runtime");
assert.match(rejected.detail, /Custom HTTP headers/);
assert.doesNotMatch(rejected.detail, /replace the API key/i);

const defaultHealth = buildSetupHealth(defaultFacts);
const defaultChecks = Object.fromEntries(defaultHealth.checks.map((check) => [check.id, check]));
assert.equal(defaultHealth.state, "ready");
assert.equal(defaultHealth.summary, "Ready");
assert.equal(defaultChecks.provider_runtime.state, "ready");
assert.equal(defaultChecks.provider_runtime.title, "Provider connection");
assert.match(defaultChecks.provider_runtime.detail, /provider runtime is loaded/);
const unavailable = buildSetupHealth({...defaultFacts, provider_runtime: {...defaultFacts.provider_runtime, client_loaded: false}}).checks.find(check => check.id === "provider_runtime");
assert.match(unavailable.detail, /provider runtime could not be loaded/);
assert.equal(defaultChecks.instructions.value, "Starter instructions");
assert.equal(defaultChecks.home_assistant_exposure.value, "1 entity exposed to Assist");
assert.equal(defaultChecks.memory.state, "neutral");
assert.equal(defaultChecks.memory.value, "Off by choice");
assert.equal(defaultChecks.memory.title, "Long-term memory");
assert.doesNotMatch(defaultChecks.memory.detail, /Persistent memory/);
assert.equal(defaultChecks.knowledge.state, "neutral");
assert.equal(defaultChecks.web_search.state, "neutral");

const warningFacts = {
  ...defaultFacts,
  prompt_state: "empty",
  exposed_entity_count: 0,
  knowledge: {enabled: true, source_count: 0, available: true},
  web_search: {
    enabled: true,
    available: false,
    reason: "requires_responses",
    message: "Web Search requires the Responses API.",
  },
};
const warningHealth = buildSetupHealth(warningFacts);
const warningChecks = Object.fromEntries(warningHealth.checks.map((check) => [check.id, check]));
assert.equal(warningHealth.state, "warning");
assert.equal(warningHealth.warning_count, 4);
assert.equal(warningChecks.instructions.state, "warning");
assert.equal(warningChecks.home_assistant_exposure.state, "warning");
assert.equal(warningChecks.knowledge.value, "Enabled, no sources");
assert.equal(warningChecks.web_search.action.target, "config-api_mode");

const unknownHealth = buildSetupHealth({
  ...defaultFacts,
  exposed_entity_count: null,
  memory: {mode: "automatic", available: false},
  knowledge: {enabled: true, source_count: 0, available: false},
});
const unknownChecks = Object.fromEntries(unknownHealth.checks.map((check) => [check.id, check]));
assert.equal(unknownHealth.state, "warning");
assert.equal(unknownHealth.unknown_count, 3);
assert.equal(unknownChecks.home_assistant_exposure.state, "unknown");
assert.equal(unknownChecks.memory.state, "unknown");
assert.equal(unknownChecks.knowledge.state, "unknown");
assert.equal(unknownChecks.knowledge.value, "Unable to determine");

const deprecatedHealth = buildSetupHealth({
  ...defaultFacts,
  model_lifecycle: {
    model: "gpt-5.1", status: "deprecated", shutdown_at: "2027-04-01",
    shutdown_reached: false, confirmed_unavailable: false,
    lifecycle_note: "Deprecated; migrate before shutdown.",
  },
});
const deprecatedCheck = deprecatedHealth.checks.find(check => check.id === "model_lifecycle");
assert.equal(deprecatedHealth.state, "warning");
assert.equal(deprecatedCheck.value, "Scheduled for shutdown · 2027-04-01");
assert.equal(deprecatedCheck.action.target, "config-chat_model");

const retiredHealth = buildSetupHealth({
  ...defaultFacts,
  model_lifecycle: {
    model: "gpt-5.1", status: "deprecated", shutdown_at: "2027-04-01",
    shutdown_reached: true, confirmed_unavailable: true,
  },
});
const retiredCheck = retiredHealth.checks.find(check => check.id === "model_lifecycle");
assert.equal(retiredHealth.state, "error");
assert.equal(retiredCheck.value, "Retired model unavailable");
assert.match(retiredCheck.detail, /rejected by the provider/);

const unavailableHealth = buildSetupHealth({unavailable: true, can_manage: true});
assert.equal(unavailableHealth.state, "warning");
assert.equal(unavailableHealth.unknown_count, 1);
assert.equal(unavailableHealth.checks[0].id, "setup_health");

const panel = {
  _result: {
    usage: {today: {total_tokens: 0}, month: {total_tokens: 0}},
    conversations: {archive_retention_days: 30},
    load_errors: [],
    setup_health: warningFacts,
  },
  _e(value) {
    return String(value ?? "").replace(/[&<>"']/g, (character) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"})[character]);
  },
  _titleCase(value) {
    return String(value || "").replaceAll("_", " ").replace(/\b\w/g, (letter) => letter.toUpperCase());
  },
};

const agent = {
  title: "Kitchen Assistant",
  provider: "openai",
  model: "gpt-5-mini",
  memory_mode: "off",
  memory_count: 0,
  knowledge_source_count: 0,
  function_count: 0,
  function_group_count: 0,
  archive_enabled: false,
  guest_mode: {state: "inactive", has_home_assistant_exclusions: false},
};

const markup = renderOverview(panel, agent);
assert.match(markup, /Configuration & health/);
assert.match(markup, /<summary[^>]*>Detailed health checks<\/summary>/);
assert.doesNotMatch(markup, /id="overview-health-details" open/);
assert.match(markup, /Long-term memory off by choice · Knowledge enabled, no sources/);
assert.match(markup, /0 Knowledge sources/);
assert.match(renderOverview(panel, {...agent, knowledge_total_source_count: 1}), /1 Knowledge source<\/p>/);
assert.match(markup, /Run live test/);
assert.match(markup, /data-target="config-api_mode"/);
assert.match(markup, /<ha-icon icon="mdi:information-outline" aria-hidden="true"><\/ha-icon> Connection tests only run when you start one from Diagnostics\./);
assert.match(markup, /<strong>Review recommended<\/strong><span>4 issues to review<\/span>/);

panel._result.setup_health = {
  ...defaultFacts,
  exposed_entity_count: null,
  knowledge: {enabled: true, source_count: 0, available: false},
  can_manage: false,
};
const nonAdminMarkup = renderOverview(panel, agent);
assert.match(nonAdminMarkup, /Unable to determine/);
assert.match(nonAdminMarkup, /<strong>Status incomplete<\/strong><span>2 checks unavailable<\/span>/);
assert.match(nonAdminMarkup, /Connection tests only run when you start one from Diagnostics\./);
assert.doesNotMatch(nonAdminMarkup, /<button[^>]*class="[^"]*setup-health-action/);

const recovered = renderOverview({
  ...panel,
  _result: {
    ...panel._result,
    usage: {...panel._result.usage, storage_warning: "Usage totals are volatile"},
    loading: {knowledge: false, guest_mode: false},
    load_errors: [{key: "guest_mode", label: "Guest Mode"}],
  },
}, {
  ...agent,
  metadata_errors: [{key: "knowledge", label: "Knowledge catalogue"}, {key: "memory", label: "Memory metadata"}],
});
assert.match(recovered, /Usage totals are volatile/);
assert.match(recovered, /0 this month/);
assert.doesNotMatch(recovered, /Knowledge catalogue could not be loaded/);
assert.match(recovered, /Memory metadata could not be loaded/);
assert.match(recovered, /Guest Mode could not be loaded/);

const source = await readFile(
  new URL("../custom_components/extended_openai_conversation_responses/frontend/overview-page-impl.js", import.meta.url),
  "utf8",
);
assert.match(source, /focus:button\.dataset\.target/);
assert.doesNotMatch(source, /diagnostics.*test_agent/s);

const claritySource = await readFile(
  new URL(
    "../custom_components/extended_openai_conversation_responses/frontend/management-overview-health-clarity.js",
    import.meta.url,
  ),
  "utf8",
);
assert.doesNotMatch(
  claritySource,
  /clarifySetupHealthSummary|setup-health-check-(?:error|warning|unknown)/,
  "Overview health summary should be final at render time, not rewritten from DOM classes",
);
assert.match(
  claritySource,
  /<h3>Model Data<\/h3>/,
  "Overview should surface model catalogue health as its own card",
);
assert.match(claritySource, /status: "Update available"/);
assert.match(claritySource, /The newer catalogue is waiting for approval/);
assert.match(claritySource, /action: Number\.isInteger\(available\) \? `Apply v\$\{available\}` : "Apply update"/);
assert.match(
  claritySource,
  /lookupModelData\(panel, model, "apply", current, \{provider\}\)/,
  "the Overview apply action must explicitly activate the staged catalogue",
);
assert.match(claritySource, /status: "Using the built-in model catalogue"/);
assert.match(claritySource, /status: "Current"/);
assert.match(claritySource, /"Check failed"/);
assert.match(
  claritySource,
  /panel\._navigate\("assistant", "model-responses"\)/,
  "the Model Data card should open the page that contains its catalogue controls",
);
assert.match(
  claritySource,
  /panel\?\._data\?\.is_admin !== true/,
  "the Model Data card should respect the existing admin-only management boundary",
);
let catalogueReads = 0;
const overviewVisit = {
  _page: "overview",
  _loadToken: 1,
  _agentId: "agent",
  _data: {is_admin: true},
  _selectedAgent: () => ({model: "same-model"}),
  _hass: {callWS: async () => ({catalog_version: 1, update_available: ++catalogueReads > 1})},
  shadowRoot: {querySelector: () => null},
};
enhanceOverviewHealthClarity(overviewVisit);
enhanceOverviewHealthClarity(overviewVisit);
await new Promise(resolve => setImmediate(resolve));
assert.equal(catalogueReads, 1);
assert.equal(overviewVisit._modelCatalogData.update_available, false);
overviewVisit._loadToken++;
enhanceOverviewHealthClarity(overviewVisit);
await new Promise(resolve => setImmediate(resolve));
assert.equal(catalogueReads, 2);
assert.equal(overviewVisit._modelCatalogData.update_available, true);

const failedSummary = renderOverview({
  ...panel, _result: {load_errors: [{key: "primary", label: "Overview summary"}]},
}, agent);
assert.match(failedSummary, /Retention unavailable/);
assert.doesNotMatch(failedSummary, /Retention: 30 days/);


const overviewEntrySource = await readFile(
  new URL("../custom_components/extended_openai_conversation_responses/frontend/overview-page.js", import.meta.url),
  "utf8",
);
assert.match(
  overviewEntrySource,
  /import\("\.\/management-overview-health-clarity\.js"\)/,
  "Model Data health should load only after the full Overview implementation is available",
);
assert.match(overviewEntrySource, /renderOverviewSnapshot/);
assert.match(overviewEntrySource, /Detailed health, usage, and stored-data counts are still loading/);
assert.doesNotMatch(
  source,
  /management-overview-health-clarity/,
  "Overview implementation must not statically pull Model Data/catalog work into first useful paint",
);


for (const flag of [undefined,null,true,false]) {
  const markup=renderOverview(panel,{...agent,guest_mode:{currently_active:true,state:"active_indefinitely",has_home_assistant_exclusions:flag}});
  assert.equal(markup.includes("Guest Mode is active without configured Home Assistant exclusions."),flag===false);
}

const degradedMarkup = renderOverview(panel, {...agent, function_group_count:null, knowledge_source_count:null,
  guest_mode:{state:"unavailable",currently_active:null}, metadata_errors:[{key:"guest_mode",label:"Guest Mode"},{key:"knowledge",label:"Knowledge Library"}]});
assert.match(degradedMarkup,/Group count unavailable/);
assert.match(degradedMarkup,/Knowledge count unavailable/);
assert.match(degradedMarkup,/Status unavailable/);
assert.match(degradedMarkup,/data-subsection="home-assistant"/);


const budgetDisabledCheck = buildSetupHealth({
  ...defaultFacts,
  function_tools: {enabled_count: 3, effective_count: 0, usable_count: 3},
}).checks.find(check => check.id === "function_tools");
assert.equal(budgetDisabledCheck.value, "0 functions configured");

for (const count of [0, 1, 2]) {
  const overview = renderOverview({...panel, _result:{
    agent:{...agent, effective_function_count:count, knowledge_total_source_count:count},
    setup_health:defaultFacts,
  }}, agent);
  const suffix = count === 1 ? "" : "s";
  const preview = renderOverviewSnapshot(panel, {...agent, effective_function_count:count, function_group_count:count});
  assert.ok(preview.includes(`${count} available function${suffix} · ${count} group${suffix}<`));
  assert.ok(overview.includes(`${count} configured function${suffix} ·`));
  assert.ok(overview.includes(`${count} Knowledge source${suffix}<`));
}
const pendingFacts = {
  ...defaultFacts, exposed_entity_count_loading:true, function_tools:{loading:true},
  memory:{mode:"off", loading:true}, knowledge:{enabled:true, loading:true},
};
for (const facts of [{}, pendingFacts]) {
  const health = buildSetupHealth(facts);
  assert.equal(health.state, "pending");
  assert.equal(health.unknown_count, 0);
}
const mixed = renderOverview({...panel, _result:{
  setup_health:pendingFacts, loading:{knowledge:true},
  load_errors:[{key:"guest_mode", label:"Guest Mode"}],
}}, agent);
assert.match(mixed, /setup-health-warning/);
assert.match(mixed, /Status incomplete/);
assert.match(mixed, /Retry Guest Mode/);

const unrestricted = renderOverview({...panel, _result:{
  setup_health:defaultFacts,
  agent:{...agent, guest_mode:{state:"active", currently_active:true, has_home_assistant_restrictions:false}},
}}, agent);
assert.match(unrestricted, /setup-health-warning/);
assert.match(unrestricted, /See warnings above/);
assert.doesNotMatch(unrestricted, /Restrictions are in effect|Core setup ready/);
assert.match(mixed, /setup-health-check-pending/);

{
  const {overviewDetailPatch, settleOverviewDetail} = await import("../custom_components/extended_openai_conversation_responses/frontend/overview-snapshot.js");
  const restricted = overviewDetailPatch("usage", {usage:{restricted:true, latest:null}});
  const personal = overviewDetailPatch("memory", {
    agent:{personal_memory_count:2},
    setup_health:{memory:{mode:"manual", available:true}},
  });
  const result = settleOverviewDetail({...panel._result, agent}, "usage", restricted);
  assert.deepEqual(result.load_errors, []);
  const view = renderOverview({...panel, _data:{is_admin:false},
    _result:settleOverviewDetail(result,"memory",personal)}, agent);
  assert.match(view, /2 personal memories/);
  assert.doesNotMatch(view, /tokens today|Usage unavailable|data-overview-section="usage"/);
}
