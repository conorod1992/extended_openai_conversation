import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";

const frontend = (name) => new URL(
  `../custom_components/extended_openai_conversation_responses/frontend/${name}`,
  import.meta.url,
);

const source = await readFile(frontend("management-route.js"), "utf8") + await readFile(frontend("management-renderer.js"), "utf8");
assert.match(source, /panel\?\._data !== null/);
assert.match(source, /main\.dataset\.eocInitialLoading/);
assert.match(source, /panel\._loading\?\.\(\)/);
assert.match(source, /Promise\.allSettled\(\[/);
assert.match(source, /section: "overview"/);
assert.match(source, /action: "primary"/);
assert.match(source, /type: WS_TYPE, action: "agents"/);
assert.match(source, /extended-openai-agent-entry/);

const module = {...await import(frontend("management-route.js")), ...await import(frontend("management-renderer.js"))};
assert.equal(module.needsFullConfiguration("data-memory/memory-settings"), true);
assert.equal(module.needsFullConfiguration("capabilities/home-assistant"), true);
assert.equal(module.needsFullConfiguration("data-memory/conversations", false), false);
assert.equal(module.needsFullConfiguration("usage-maintenance/retention"), false);
assert.equal(module.needsFullConfiguration("overview"), false);

const loadingMain = {
  innerHTML: "<div class=\"empty\">No conversation agents configured.</div>",
  dataset: {},
  attributes: {},
  setAttribute(name, value) { this.attributes[name] = value; },
};
const loadingPanel = {
  _data: null,
  _loading: () => '<div class="loading">Loading…</div>',
  shadowRoot: {querySelector: (selector) => selector === "main" ? loadingMain : null},
};
assert.equal(module.showInitialLoading(loadingPanel), true);
assert.match(loadingMain.innerHTML, /Loading/);
assert.equal(loadingPanel._eocMainMarkup, loadingMain.innerHTML,
  "a successful empty catalogue must differ from the actual initial loading markup");
assert.equal(loadingMain.attributes["aria-busy"], "true");
assert.equal("eocInitialLoading" in loadingMain.dataset, true);
loadingPanel._error = "Catalogue failed";
loadingMain.innerHTML = '<section role="alert">Catalogue failed</section>';
assert.equal(module.showInitialLoading(loadingPanel), false);
assert.match(loadingMain.innerHTML, /Catalogue failed/);

const emptyMain = {
  innerHTML: '<div class="empty">No conversation agents configured.</div>',
  dataset: {},
  setAttribute() {},
};
const emptyPanel = {
  _data: {agents: []},
  _loading: () => '<div class="loading">Loading…</div>',
  shadowRoot: {querySelector: () => emptyMain},
};
assert.equal(module.showInitialLoading(emptyPanel), false);
assert.match(emptyMain.innerHTML, /No conversation agents configured/);

const storage = new Map([
  [module.AGENT_KEY, "agent-a"],
  [module.ENTRY_KEY, "entry-a"],
]);
globalThis.localStorage = {
  getItem(key) { return storage.get(key) || null; },
  setItem(key, value) { storage.set(key, value); },
};

let resolveAgents;
let resolveOverview;
let resolveBroadcast;
const calls = [];
const agentsPromise = new Promise((resolve) => { resolveAgents = resolve; });
const overviewPromise = new Promise((resolve) => { resolveOverview = resolve; });
const broadcastPromise = new Promise((resolve) => { resolveBroadcast = resolve; });
const selectedAgent = {entry_id: "entry-a", subentry_id: "agent-a", title: "A"};
const panel = {
  _hass: {
    callWS(payload) {
      calls.push(payload);
      if (payload.action === "agents") return agentsPromise;
      if (payload.action === "snapshot") return broadcastPromise;
      return overviewPromise;
    },
  },
  _viewKey: () => "overview",
  _agentId: null,
  _scopeCatalogCache: new Map(),
  _scopeCatalogKey: () => null,
  _applyScopes() {},
  _selectedAgent() { return this._data?.agents?.find((item) => item.subentry_id === this._agentId); },
  _render() { this.rendered = true; },
  async _loadSection() { this.fallbackLoads = (this.fallbackLoads || 0) + 1; },
};

const load = module.loadAgentsWithOverviewPrefetch(panel);
await Promise.resolve();
assert.equal(calls.length, 2);
assert.equal(calls.some((item) => item.action === "agents"), true);
assert.equal(calls.some((item) => item.section === "overview" && item.action === "primary"), true);
assert.equal(calls.some((item) => item.action === "snapshot"), false,
  "secondary Broadcast does not compete with the initial Overview reads");


const assistantStorage = new Map([
  [module.AGENT_KEY, "agent-a"],
  [module.ENTRY_KEY, "entry-a"],
]);
globalThis.localStorage = {
  getItem(key) { return assistantStorage.get(key) || null; },
  setItem(key, value) { assistantStorage.set(key, value); },
};

let resolveAssistantAgents;
let resolveAssistantConfig;
const assistantCalls = [];
const assistantAgentsPromise = new Promise((resolve) => { resolveAssistantAgents = resolve; });
const assistantConfigPromise = new Promise((resolve) => { resolveAssistantConfig = resolve; });
const assistantPanel = {
  _hass: {
    callWS(payload) {
      assistantCalls.push(payload);
      if (payload.action === "agents") return assistantAgentsPromise;
      if (payload.section === "configuration" && payload.action === "get") return assistantConfigPromise;
      throw new Error(`Unexpected Assistant bootstrap call: ${JSON.stringify(payload)}`);
    },
  },
  _viewKey: () => "assistant/model-responses",
  _agentId: null,
  _loadToken: 0,
  _scopeCatalogCache: new Map(),
  _scopeCatalogKey: () => null,
  _applyScopes() {},
  _setConfigDirty(value) { this.configDirty = value; },
  _selectedAgent() { return this._data?.agents?.find((item) => item.subentry_id === this._agentId); },
  async _loadSection() { this.sectionLoads = (this.sectionLoads || 0) + 1; },
};

const assistantLoad = module.loadAgentsWithOverviewPrefetch(assistantPanel);
await Promise.resolve();
assert.equal(assistantCalls.some((item) => item.action === "agents"), true);
assert.equal(
  assistantCalls.some((item) => item.section === "configuration" && item.action === "get"),
  true,
  "Assistant configuration should start alongside the agent catalogue",
);
resolveAssistantConfig({
  title: "A",
  revision: "r1",
  config: {chat_model: "gpt-test"},
  defaults: {},
  options: {},
  model_capabilities: {},
  function_types: [],
});
resolveAssistantAgents({agents: [{entry_id:"entry-a",subentry_id:"agent-a",title:"A"}], is_admin: true});
await assistantLoad;
assert.equal(assistantPanel._configData.config.chat_model, "gpt-test");
assert.equal(assistantPanel._draft.chat_model, "gpt-test");
assert.equal(assistantPanel._draftAgentId, "agent-a");
assert.equal(assistantPanel.sectionLoads, 1);
assert.deepEqual(
  [assistantPanel._eocConfigurationReadDiagnostics.prefetch.action,
    assistantPanel._eocConfigurationReadDiagnostics.prefetch.status],
  ["get", "consumed"],
);

// A Memory Settings deep link begins the same full configuration read before
// the catalogue settles, then reuses that authoritative selected-agent result.
const memoryCalls = [];
let finishMemoryAgents;
const memoryPanel = {
  ...assistantPanel,
  _viewKey: () => "data-memory/memory-settings",
  _data: null,
  _agentId: null,
  _configData: null,
  sectionLoads: 0,
  _hass: {callWS(payload) {
    memoryCalls.push(payload);
    if (payload.action === "agents") return new Promise((resolve) => { finishMemoryAgents = resolve; });
    if (payload.section === "configuration") return Promise.resolve({title:"Memory", revision:"mem-r1", config:{memory_mode:"manual"}});
    throw new Error("Unexpected Memory request");
  }},
};
const memoryLoad = module.loadAgentsWithOverviewPrefetch(memoryPanel);
assert.equal(memoryCalls.some((item) => item.section === "configuration" && item.action === "get"), true);
finishMemoryAgents({agents:[selectedAgent], is_admin:true});
await memoryLoad;
assert.equal(memoryPanel._draft.memory_mode, "manual");
assert.equal(memoryPanel.sectionLoads, 1);

// A Retention deep link starts its small projection alongside the agent catalogue
// instead of waiting for the catalogue and then beginning another round trip.
const retentionCalls = [];
let finishRetentionAgents;
let finishRetentionConfig;
const retentionPanel = {
  ...assistantPanel,
  _viewKey: () => "usage-maintenance/retention",
  _data: null,
  _agentId: null,
  _configData: null,
  _draft: null,
  _draftAgentId: null,
  sectionLoads: 0,
  _hass: {callWS(payload) {
    retentionCalls.push(payload);
    if (payload.action === "agents") return new Promise((resolve) => { finishRetentionAgents = resolve; });
    if (payload.section === "configuration" && payload.action === "retention_get") {
      return new Promise((resolve) => { finishRetentionConfig = resolve; });
    }
    throw new Error(`Unexpected Retention request: ${JSON.stringify(payload)}`);
  }},
};
const retentionLoad = module.loadAgentsWithOverviewPrefetch(retentionPanel);
await Promise.resolve();
assert.equal(retentionCalls.some((item) => item.action === "agents"), true);
assert.equal(
  retentionCalls.some((item) => item.section === "configuration" && item.action === "retention_get"),
  true,
  "Retention projection should start alongside the agent catalogue",
);
finishRetentionConfig({
  title: "A",
  revision: "retention-r1",
  projection: "retention",
  config: {usage_request_retention_days:30, usage_run_retention_days:90},
  options: {},
});
finishRetentionAgents({agents:[selectedAgent], is_admin:true});
await retentionLoad;
assert.equal(retentionPanel._configData.projection, "retention");
assert.equal(retentionPanel._draft.usage_request_retention_days, 30);
assert.equal(retentionPanel.sectionLoads, 1);
assert.equal(retentionPanel._eocConfigurationReadDiagnostics.prefetch.action, "retention_get");

let resolveStaleAgents;
let resolveStaleConfig;
const staleAgentsPromise = new Promise((resolve) => { resolveStaleAgents = resolve; });
const staleConfigPromise = new Promise((resolve) => { resolveStaleConfig = resolve; });
const stalePanel = {
  ...assistantPanel,
  _data: null,
  _agentId: null,
  _configData: null,
  _draft: null,
  _draftAgentId: null,
  sectionLoads: 0,
  _hass: {
    callWS(payload) {
      if (payload.action === "agents") return staleAgentsPromise;
      if (payload.section === "configuration" && payload.action === "get") return staleConfigPromise;
      throw new Error("Unexpected stale-prefetch call");
    },
  },
};
const staleLoad = module.loadAgentsWithOverviewPrefetch(stalePanel);
resolveStaleConfig({title:"A", config:{chat_model:"stale"}});
resolveStaleAgents({agents:[{entry_id:"entry-b",subentry_id:"agent-b",title:"B"}],is_admin:true});
await staleLoad;
assert.equal(stalePanel._configData, null, "stale stored Assistant config must not be applied");
assert.equal(stalePanel._agentId, "agent-b");
assert.equal(stalePanel.sectionLoads, 1);
assert.equal(stalePanel._eocConfigurationReadDiagnostics.prefetch.reason, "stored-agent-mismatch");

// History starts its list while a matching stored configuration request is
// still in flight, then the settings loader consumes that request once.
assistantStorage.set(module.AGENT_KEY, "agent-a");
assistantStorage.set(module.ENTRY_KEY, "entry-a");
globalThis.localStorage = {
  getItem(key) { return assistantStorage.get(key) || null; },
  setItem(key, value) { assistantStorage.set(key, value); },
};
let finishHistoryConfig;
const historyCalls = [];
const historyPanel = {
  ...assistantPanel,
  _viewKey: () => "data-memory/conversations",
  _data: null, _agentId: null, _configData: null, _draftAgentId: null,
  _eocConfigurationReadDiagnostics: undefined,
  _eocStoredConfigPrefetch: null,
  sectionLoads: 0,
  _hass: {callWS(payload) {
    historyCalls.push(payload);
    if (payload.action === "agents") return Promise.resolve({agents:[selectedAgent], is_admin:true});
    if (payload.section === "configuration" && payload.action === "get") {
      return new Promise((resolve) => { finishHistoryConfig = resolve; });
    }
    throw new Error(`Unexpected History request ${JSON.stringify(payload)}`);
  }},
};
await module.loadAgentsWithOverviewPrefetch(historyPanel);
assert.equal(historyPanel.sectionLoads, 1, "History list starts before configuration resolves");
assert.equal(historyCalls.filter((item) => item.section === "configuration").length, 1);
const historyPrefetch = module.consumeStoredConfigurationPrefetch(historyPanel, "get");
assert.ok(historyPrefetch);
assert.equal(module.consumeStoredConfigurationPrefetch(historyPanel, "get"), null);
finishHistoryConfig({title:"A", revision:"r1", config:{archive_enabled:true}});
assert.equal((await historyPrefetch).status, "fulfilled");
assert.deepEqual(
  [historyPanel._eocConfigurationReadDiagnostics.prefetch.status,
    historyPanel._eocConfigurationReadDiagnostics.prefetch.requestStatus],
  ["consumed", "fulfilled"],
);

let currentBootstrapView = "assistant/model-responses";
let finishRouteAgents;
const routeChangedPanel = {
  ...assistantPanel,
  _viewKey: () => currentBootstrapView,
  _data: null, _agentId: null, _configData: null, _draftAgentId: null,
  _eocConfigurationReadDiagnostics: undefined,
  _eocStoredConfigPrefetch: null,
  _render() {},
  _hass: {callWS(payload) {
    if (payload.action === "agents") return new Promise((resolve) => { finishRouteAgents = resolve; });
    if (payload.section === "configuration") return Promise.resolve({title:"A", config:{chat_model:"old"}});
    throw new Error("Unexpected route-change request");
  }},
};
const routeChangedLoad = module.loadAgentsWithOverviewPrefetch(routeChangedPanel);
currentBootstrapView = "overview";
finishRouteAgents({agents:[selectedAgent], is_admin:true});
await routeChangedLoad;
assert.equal(routeChangedPanel._eocConfigurationReadDiagnostics.prefetch.reason, "route-changed");

let finishAgentChangeConfig;
const agentChangedPanel = {
  ...assistantPanel,
  _data: null, _agentId: null, _configData: null, _draftAgentId: null,
  _eocConfigurationReadDiagnostics: undefined,
  _eocStoredConfigPrefetch: null,
  _hass: {callWS(payload) {
    if (payload.action === "agents") return Promise.resolve({agents:[selectedAgent,
      {entry_id:"entry-b", subentry_id:"agent-b", title:"B"}], is_admin:true});
    if (payload.section === "configuration") return new Promise((resolve) => { finishAgentChangeConfig = resolve; });
    throw new Error("Unexpected agent-change request");
  }},
};
const agentChangedLoad = module.loadAgentsWithOverviewPrefetch(agentChangedPanel);
await Promise.resolve();
await Promise.resolve();
agentChangedPanel._agentId = "agent-b";
finishAgentChangeConfig({title:"A", config:{chat_model:"stale"}});
await agentChangedLoad;
assert.equal(agentChangedPanel._configData, null);
assert.equal(agentChangedPanel._eocConfigurationReadDiagnostics.prefetch.reason, "stored-agent-mismatch");

// Duplicate-agent selection and catalogue fallback also cross assistant ownership.
for (const preferred of ["agent-b", "deleted-agent"]) {
  const switchedPanel = {
    ...panel,
    _viewKey: () => "capabilities/request-rules",
    _agentId: "agent-a",
    _ruleGroupFilter: "agent-a-only-group",
    _hass: {callWS: async () => ({agents: [{entry_id: "entry-b", subentry_id: "agent-b", title: "B"}], is_admin:true})},
    async _loadSection() {},
  };
  await module.loadAgentsWithOverviewPrefetch(switchedPanel, preferred);
  assert.equal(switchedPanel._agentId, "agent-b");
  assert.equal(switchedPanel._ruleGroupFilter, "all", "catalogue selection must clear the previous assistant's group filter");
  switchedPanel._ruleGroupFilter = "agent-b-group";
  await module.loadAgentsWithOverviewPrefetch(switchedPanel, "agent-b");
  assert.equal(switchedPanel._ruleGroupFilter, "agent-b-group", "refreshing the same assistant preserves its selected filter");
}

{
  const revisions = [];
  const target = {
    ...panel, _agentId:null, _data:null, _viewKey:() => "usage-maintenance/usage",
    _hass:{async callWS(message) {
      if (message.action !== "agents") return {};
      revisions.push(message.revision);
      return message.revision
        ? {unchanged:true, catalog_revision:"r1", is_admin:true}
        : {agents:[{...selectedAgent, title:"Saved"}], catalog_revision:"r1", is_admin:true};
    }},
  };
  await module.loadAgentsWithOverviewPrefetch(target);
  target._data.agents[0].title = "Local edit";
  await module.loadAgentsWithOverviewPrefetch(target);
  assert.equal(target._data.agents[0].title, "Saved");
  target._eocAuthenticationGeneration = 2;
  await module.loadAgentsWithOverviewPrefetch(target);
  assert.deepEqual(revisions, ["", "r1", ""]);
}
