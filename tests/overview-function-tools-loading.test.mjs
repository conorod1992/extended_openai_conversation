import assert from "node:assert/strict";
import {startOverviewDetailReads} from "../custom_components/extended_openai_conversation_responses/frontend/overview-page.js";
import {buildSetupHealth} from "../custom_components/extended_openai_conversation_responses/frontend/overview-health.js";

const cases = [
  [{usable_count:3, enabled_count:3, effective_count:3, invalid_count:0}, "3 functions configured"],
  [{usable_count:3, enabled_count:3, effective_count:0, invalid_count:0}, "0 functions configured"],
  [{usable_count:3, enabled_count:3, invalid_count:0}, "3 functions individually enabled"],
  [{usable_count:3, invalid_count:1, isolatable:true, validation_error:"Invalid tool"}, "1 function needs repair"],
  [{usable_count:0, invalid_count:0, isolatable:false, validation_error:"Invalid YAML"}, "Configuration needs repair"],
];

function panelFor(functionTools) {
  const agent = {entry_id:"entry-a", subentry_id:"agent-a"};
  const pending = new Map();
  const panel = {
    _agentId:agent.subentry_id, _loadToken:1, _cacheGeneration:1,
    _viewKey:()=> "overview", _selectedAgent:()=> agent, _render() {},
    _result:{setup_health:{function_tools:functionTools, memory:{loading:true}}},
    _hass:{callWS:({kind})=> new Promise((resolve, reject)=> pending.set(kind, {resolve, reject}))},
  };
  return {panel, pending};
}

for (const [health, expected] of cases) {
  for (const initial of [{loading:true}, {unavailable:true, loading:false}]) {
    const {panel, pending} = panelFor(initial);
    const reads = startOverviewDetailReads(panel);
    pending.get("setup_health").resolve({setup_health:{function_tools:health}});
    await Promise.resolve();
    assert.equal(panel._result.loading.setup_health, false);
    const card = buildSetupHealth(panel._result.setup_health).checks.find(check=>check.id === "function_tools");
    assert.equal(card.value, expected, "completed health replaces the pending or failed card immediately");
    assert.equal(panel._result.setup_health.memory.loading, true, "unrelated pending facts are preserved");
    for (const [kind, read] of pending) if (kind !== "setup_health") read.resolve({});
    await reads;
  }
}

{
  const {panel, pending} = panelFor({loading:true});
  const reads = startOverviewDetailReads(panel);
  pending.get("setup_health").reject(new Error("Connection lost"));
  await Promise.resolve();
  const card = buildSetupHealth(panel._result.setup_health).checks.find(check=>check.id === "function_tools");
  assert.equal(card.value, "Unable to determine");
  assert.equal(panel._result.setup_health.function_tools.loading, false);
  for (const [kind, read] of pending) if (kind !== "setup_health") read.resolve({});
  await reads;
}

// Old detail responses must not mutate agents, visible results or caches.
for (const change of ["navigation", "new load", "agent", "entry", "generation", "replacement"]) {
  const {panel, pending} = panelFor({loading:true});
  panel._sectionCache = new Map();
  panel._eocSectionCacheTimes = new Map();
  panel._sectionCacheKey = () => "overview";
  const selected = panel._selectedAgent();
  const reads = startOverviewDetailReads(panel);
  if (change === "navigation") panel._viewKey = () => "assistant/basics";
  if (change === "new load") panel._loadToken++;
  if (change === "agent") panel._agentId = "agent-b";
  if (change === "entry") selected.entry_id = "entry-b";
  if (change === "generation") panel._cacheGeneration++;
  if (change === "replacement") panel._eocOverviewDetailState = {};
  const current = {marker:"newer view"};
  panel._result = current;
  for (const read of pending.values()) read.resolve({agent:{memory_count:999}, usage:{today:{total_tokens:999}}});
  await reads;
  assert.equal(panel._result, current, `${change}: stale results cannot overwrite the view`);
  assert.equal(selected.memory_count, undefined, `${change}: stale agent projections are ignored`);
  assert.equal(panel._sectionCache.size, 0, `${change}: stale results cannot populate cache`);
}

console.log("Overview Function Tools loading regressions passed.");


{
  assert.deepEqual(buildSetupHealth().checks.map(check => [check.id, check.value]), [["setup_health", "Loading…"]]);
  const {panel, pending} = panelFor({loading:true});
  panel._result.setup_health.unavailable = true;
  panel._result.setup_health.memory.failed = true;
  const reads = startOverviewDetailReads(panel);
  pending.get("memory").resolve({agent:{memory_count:4}, setup_health:{memory:{mode:"automatic", available:true, failed:false, keyword_fallback:true, loading:false}}});
  pending.get("knowledge").resolve({agent:{knowledge_source_count:null}, setup_health:{knowledge:{enabled:true, available:true, repair_required:true, loading:false}}});
  pending.get("setup_health").resolve({setup_health:{function_tools:{usable_count:0, enabled_count:0, effective_count:0, invalid_count:0}, exposed_entity_count:0}});
  pending.get("usage").resolve({});
  pending.get("guest_mode").resolve({});
  await reads;
  const checks = Object.fromEntries(buildSetupHealth(panel._result.setup_health).checks.map(check => [check.id, check]));
  assert.equal(checks.setup_health.state, "unknown");
  assert.equal(checks.provider_runtime, undefined);
  assert.equal(checks.memory.value, "Keyword fallback");
  assert.equal(checks.knowledge.value, "Storage needs repair");
  assert.equal(checks.function_tools.value, "0 functions configured");
}

{
  const {panel, pending} = panelFor({loading:true});
  const agent = panel._selectedAgent();
  panel._result.agent = {...agent, memory_count:6, function_count:9, effective_function_count:12,
    guest_mode:{state:"active",currently_active:true,has_home_assistant_restrictions:false}};
  panel._result.setup_health.memory = {
    mode:"automatic", available:true, hybrid_reason:"embedding_provider_timeout",
    hybrid_partial_coverage:true, hybrid_capacity_limited:true, hybrid_cache_persistence_failed:true,
  };
  panel._sectionCache = new Map();
  panel._sectionCacheKey = () => "overview";
  panel._eocSectionCacheTimes = new Map();
  const originalRender = panel._render;
  panel._render = () => {
    panel._render = originalRender;
    throw new Error("Injected publication failure");
  };
  const error = console.error;
  const reports = [];
  console.error = (...args) => reports.push(args);
  try {
    const reads = startOverviewDetailReads(panel, {kinds:["memory", "guest_mode", "setup_health"]});
    pending.get("memory").resolve({agent:{memory_count:0},setup_health:{memory:{mode:"automatic",available:true}}});
    await Promise.resolve();
    pending.get("guest_mode").reject(Error("Guest Mode unavailable"));
    pending.get("setup_health").reject(Error("Tool count unavailable"));
    assert.deepEqual((await reads).map(read => read.status), ["fulfilled","fulfilled","fulfilled"]);
    assert.equal(panel._result.agent.memory_count, 0);
    assert.deepEqual(panel._result.setup_health.memory, {mode:"automatic",available:true,loading:false});
    assert.equal(panel._result.agent.guest_mode.state, "unavailable");
    assert.equal(panel._result.agent.function_count, null);
    assert.equal(panel._result.agent.effective_function_count, null);
    assert.deepEqual(panel._result.load_errors.map(issue => issue.key), ["memory","guest_mode","setup_health"]);
    assert.equal(panel._eocOverviewDetailState.remaining.size, 0);
    assert.equal(panel._eocSectionCacheTimes.size, 0);
    assert.equal(reports.length, 1);
  } finally {
    console.error = error;
  }
}

{
  const {panel,pending} = panelFor({loading:true});
  let renders = 0;
  panel._render = () => renders++;
  const reads = startOverviewDetailReads(panel);
  for (const [kind, request] of pending) if (kind !== "knowledge") request.resolve({});
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(renders, 1, "ready replies share a render without waiting for Knowledge");
  pending.get("knowledge").resolve({});
  await reads;
  assert.equal(renders, 2, "staggered replies still publish immediately");
}
{
  const {panel,pending} = panelFor({loading:true});
  let renders = 0;
  panel._render = () => renders++;
  const reads = startOverviewDetailReads(panel, {kinds:["usage"]});
  pending.get("usage").resolve({});
  await Promise.resolve();
  panel._loadToken++;
  await reads;
  assert.equal(renders, 0, "queued publication loses ownership on navigation");
}
