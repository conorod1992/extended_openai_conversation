import assert from 'node:assert/strict';
globalThis.window = {location: {pathname:'/extended-openai/usage-maintenance/usage'}, addEventListener(){}, removeEventListener(){}};
globalThis.history={pushState(){}};
globalThis.localStorage={getItem(){return null},setItem(){}};
globalThis.HTMLElement=class{attachShadow(){this.shadowRoot={querySelector:()=>null,querySelectorAll:()=>[],hasChildNodes:()=>false}}};
let defined;
globalThis.customElements={get(){return defined},define(_name,value){defined=value},whenDefined(){return Promise.resolve()}};
const path='../custom_components/extended_openai_conversation_responses/frontend/';
const {ExtendedOpenAIManagementPanel}=await import(path+'management-panel.js');
const {loadUsageWindow,loadUsageDaily}=await import(path+'usage-data.js');
const {renderUsageDiagnostics,bindUsageDiagnostics,localUsageDateKey}=await import(path+'usage-chart.js');
const today=localUsageDateKey(new Date(),'UTC');
const start=new Date(today+'T00:00Z'); start.setUTCDate(start.getUTCDate()-29);
const startDate=start.toISOString().slice(0,10);
let count=46;
let remainingWarning=null;
const p=new ExtendedOpenAIManagementPanel();
p._page='usage-maintenance';p._subsection='usage';p._agentId='one';p._scopeId='user:alice';p._usageHistoryWindow='30';
p._data={is_admin:true,agents:[{entry_id:'entry',subentry_id:'one'}],scopes:[]};
p._hass={user:{id:'alice'},config:{time_zone:'UTC'},callWS:async message=>{
 if(message.action==='clear_details'){count=0;return {deleted_runs:46,deleted_requests:0,storage_warning:remainingWarning}}
 if(message.action==='daily')return {days:[],local_run_summary:{count,start_date:message.start_date,end_date:message.end_date,retention_days:30}};
 return {};
}};
p._render=()=>{};p._toast=()=>{};p._confirm=async()=>true;
p._result={summary:{today:{date:today}},days:await loadUsageWindow(p,'30',today),runs:{runs:[{request_count:0}]}};
p._result.summary.storage_warning = p._result.days.storage_warning = "Usage details need storage repair";
const countInUI=()=>renderUsageDiagnostics(p,p._result).match(/Retained runs without provider requests<\/span><strong>([^<]+)/)[1];
assert.equal(countInUI(),'46');
// A response started before clearing cannot restore the cached count.
const call = p._call.bind(p);
let finish;
p._call = () => new Promise(resolve => { finish = resolve; });
const stale = loadUsageWindow(p, '90', today);
p._call = call;
const generation = p._usageWindowGeneration || 0;
await p._clearUsageDetails();
assert.ok(p._usageWindowGeneration > generation);
finish({days:[], local_run_summary:{count:46}});
await stale;
assert.equal(count,0);
console.log(JSON.stringify({case:'clear details',backendCount:count,visibleCount:countInUI(),cachedCount:(await loadUsageWindow(p,'30',today)).local_run_summary.count}));
assert.equal(countInUI(),'0');
assert.equal((await loadUsageWindow(p,'30',today)).local_run_summary.count,0);
assert.equal(p._result.days.local_run_summary.retention_days,30);
assert.equal(p._sectionCache.get(p._sectionCacheKey()).days.local_run_summary.count,0);
assert.equal(p._sectionCache.get(p._sectionCacheKey()).days.storage_warning,null);
assert.equal(p._sectionCache.get(p._sectionCacheKey()).summary.storage_warning,null);
remainingWarning="The latest Usage totals checkpoint failed";
await p._clearUsageDetails();
assert.equal(p._result.summary.storage_warning,remainingWarning);
assert.equal(p._result.days.storage_warning,remainingWarning);

const retry = new ExtendedOpenAIManagementPanel();
Object.assign(retry, {
  _page: "usage-maintenance", _subsection: "usage", _agentId: "one",
  _scopeId: "user:alice", _data: p._data, _render() {}, _toast() {},
  _confirm: async () => true,
});
let healthy = false;
const actions = [];
retry._hass = {
  user: {id: "alice"}, config: {time_zone: "UTC"},
  callWS: async ({action}) => {
    actions.push(action);
    if (!healthy && ["summary", "daily", "runs", "retention"].includes(action)) throw new Error("Unavailable");
    if (action === "summary") return {lifetime: {total_tokens: 133}};
    if (action === "daily") return {days: []};
    if (action === "runs") return {runs: [{run_id: "one"}]};
    if (action === "clear_details") return {deleted_runs: 1, deleted_requests: 0};
    return {};
  },
};
const errorKeys = () => retry._result.load_errors.map(({key}) => key).sort();
await retry._loadSectionData(true);
assert.deepEqual(errorKeys(), ["days", "retention", "runs", "summary"]);
await retry._clearUsageDetails();
assert.deepEqual(errorKeys(), ["days", "retention", "summary"]);
assert.deepEqual(retry._result.runs.runs, []);
assert.equal(retry._result.loading.runs, false);
healthy = true;
actions.length = 0;
await retry._loadSectionData(true);
assert.ok(actions.includes("summary"));
assert.ok(actions.includes("daily"));
assert.equal(retry._result.summary.lifetime.total_tokens, 133);
assert.deepEqual(retry._result.days.days, []);
assert.deepEqual(retry._result.load_errors, []);
