import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
globalThis.HTMLElement = class { attachShadow() { this.shadowRoot = {}; } hasAttribute() { return false; } };
globalThis.customElements = {get() {return true;}};
const {ExtendedOpenAIDebugPanel} = await import("../custom_components/extended_openai_conversation_responses/frontend/debug-panel.js");
const deferred = () => {let resolve, reject; const promise = new Promise((a,b) => {resolve=a; reject=b;}); return {promise,resolve,reject};};
function panel() {
  const host = new ExtendedOpenAIDebugPanel();
  host._render = () => {};
  host._toast = () => {};
  host._agents = [{entry_id:"parent",subentry_id:"one"},{entry_id:"parent",subentry_id:"two"}];
  host._agent = host._agents[0];
  host._status = {enabled:false, limit:10, count:0};
  return host;
}
test("Debug discards stale successes and failures across refresh and assistant selection", async () => {
  const host = panel(), pending = [];
  host._hass = {callWS(message) {const held=deferred();pending.push({message,...held});return held.promise;}};
  const first = host._loadRuns(); await Promise.resolve();
  const second = host._loadRuns(); await Promise.resolve();
  pending[1].resolve({enabled:false,runs:[{debug_id:"new"}]});await second;
  pending[0].resolve({enabled:true,runs:[{debug_id:"old"}]});await first;
  assert.equal(host._runs[0].debug_id,"new");
  const stale = host._loadRuns(); await Promise.resolve();
  const selected = host._selectAgent("two");await Promise.resolve();
  pending[3].resolve({enabled:false,runs:[{debug_id:"two"}]});await selected;
  pending[2].reject(new Error("old failure"));await stale;
  assert.equal(host._runs[0].debug_id,"two");assert.equal(host._error,"");
  assert.equal(pending[3].message.subentry_id,"two");
});
test("Debug serializes mutations, invalidates reads, and recovers after failure", async () => {
  const host=panel(), held=deferred(), events=[];
  host._hass={async callWS(message) {events.push(message);if(message.action==="configure"&&message.enabled) return held.promise;if(message.action==="runs")return {enabled:false,runs:[]};return {enabled:false};}};
  const first=host._configure({enabled:true});await Promise.resolve();
  const second=host._configure({enabled:false});await Promise.resolve();
  assert.equal(events.length,1);
  held.reject(new Error("controlled failure"));await Promise.all([first,second]);
  assert.deepEqual(events.map(item=>item.action),["configure","configure","runs"]);
  assert.equal(host._status.enabled,false);
  await host._configure({limit:25});assert.equal(events.at(-2).limit,25);
});
test("Debug clear confirmation remains bound to its assistant and cancellation is inert", async () => {
  const host=panel(), confirmation=deferred(), calls=[];
  host._hass={async callWS(message){calls.push(message);return {runs:[]};}};
  host._confirmClear=()=>confirmation.promise;
  const clear=host._clear();await host._selectAgent("two");confirmation.resolve(true);await clear;
  assert.ok(!calls.some(item=>item.action==="clear"));
  host._confirmClear=async()=>false;await host._clear();assert.ok(!calls.some(item=>item.action==="clear"));
});
test("Debug optional storage access and quota failure preserve backend loading", async () => {
  const host=panel();let reads=0;
  Object.defineProperty(globalThis,"localStorage",{configurable:true,get(){throw new Error("blocked");}});
  host._hass={async callWS(message){if(message.action==="agents")return {agents:host._agents};reads++;return {runs:[],enabled:true};}};
  await host._loadAgents();assert.equal(reads,1);assert.equal(host._status.enabled,true);
  Object.defineProperty(globalThis,"localStorage",{configurable:true,value:{getItem:()=>"two",setItem(){throw new Error("quota");}}});
  await host._loadAgents();assert.equal(host._agent.subentry_id,"two");assert.equal(reads,2);
  delete globalThis.localStorage;
});

for (const aba of [false, true]) test(`Debug retires queued mutations on authentication change (ABA=${aba})`, async () => {
  const host = panel(), held = deferred(), calls = [];
  host.style = {};
  host._loadAgents = async () => {};
  host.hass = {user:{id:"original"}, callWS: async message => {
    calls.push(message);
    if (message.action === "configure" && message.enabled) return held.promise;
    return {enabled:false, runs:[]};
  }};
  const first = host._configure({enabled:true});
  await Promise.resolve();
  const second = host._configure({enabled:false});
  const shared = host._hass;
  shared.user.id = "replacement";
  host.hass = shared;
  if (aba) { shared.user.id = "original"; host.hass = shared; }
  held.resolve({enabled:true});
  await Promise.all([first, second]);
  assert.deepEqual(calls.map(message => message.action), ["configure"]);
});

test("Debug suppresses pending Copy errors after the owner retires", async () => {
  const host = panel(), held = deferred(), toasts = [];
  host._getRun = () => held.promise;
  host._toast = text => toasts.push(text);
  host.isConnected = true;
  const pending = host._copyRun("private-run");
  host._revision++;
  held.reject(Error("original user's private diagnostic"));
  await pending;
  assert.deepEqual(toasts, []);
});

test("Debug keeps queued same-user actions across ordinary HA updates", async () => {
  const host = panel(), held = deferred(), calls = [];
  host.style = {};
  host._loadAgents = async () => {};
  host.hass = {user:{id:"original"}, callWS:async message => {
    calls.push(message);
    if (message.action === "configure" && message.enabled) return held.promise;
    return {enabled:false, runs:[]};
  }};
  const first = host._configure({enabled:true});
  await Promise.resolve();
  const second = host._configure({enabled:false});
  host.hass = {...host._hass, user:{id:"original"}};
  held.resolve({enabled:true});
  await Promise.all([first, second]);
  assert.deepEqual(calls.filter(message => message.action === "configure").map(message => message.enabled), [true, false]);
  assert.equal(host._status.enabled, false);
});

test("Debug Copy survives a routine same-user HA payload replacement", async () => {
  const host = panel(), held = deferred(), copied = [], toasts = [];
  host.style = {};
  host.isConnected = true;
  host._loadAgents = async () => {};
  host.hass = {user:{id:"original"}};
  host._getRun = () => held.promise;
  host._copyText = text => copied.push(text);
  host._toast = text => toasts.push(text);
  const pending = host._copyRun("private-run");
  host.hass = {...host._hass, user:{id:"original"}, states:{updated:true}};
  const trace = {debug_id:"private-run", result:"original user's requested trace"};
  held.resolve({trace});
  await pending;
  assert.deepEqual(copied.map(JSON.parse), [trace]);
  assert.deepEqual(toasts, ["First debug page copied"]);
});

test("Debug distinguishes capture loss, presentation limits, and unavailable diagnostics", async () => {
  const host = panel();
  host.hasAttribute = name => name === "embedded";
  const dialog = {open: true};
  const status = {};
  const nodes = {
    "#debug-dialog": dialog,
    "#debug-dialog-title": {},
    "#debug-json": {},
    "#copy-debug-log": {dataset: {}},
    "#debug-provider-status": status,
  };
  host.shadowRoot.querySelector = selector => nodes[selector];
  const trace = {
    capture_incomplete: true,
    management_projection: {truncated: true, presentation_truncated: false},
  };
  host._getRun = async () => ({trace});
  await host._viewRun("run-id");
  assert.equal(status.textContent, "No provider requests · Capture incomplete");

  trace.capture_incomplete = false;
  trace.management_projection.presentation_truncated = true;
  trace.management_projection.diagnostics_incomplete = true;
  await host._viewRun("run-id");
  assert.equal(status.textContent, "No provider requests · Management view truncated · Some diagnostics unavailable");
  const guide = readFileSync(new URL("../docs/features/request-debugging.md", import.meta.url), "utf8");
  assert.ok(guide.includes("**Management view truncated**"));
  assert.ok(guide.includes("**Capture incomplete**"));
});

test("A camera preview requires current debug access and export opt-in resets per run", async () => {
  const host = panel();
  const image = {hidden: false, src: "previous", removeAttribute() { delete this.src; }};
  const include = {checked: true};
  const camera = {hidden: false, querySelector: selector => selector === "img" ? image : include};
  const nodes = {
    "#debug-dialog": {open: true},
    "#debug-dialog-title": {},
    "#debug-json": {},
    "#copy-debug-log": {dataset: {}},
    "#debug-camera": camera,
    "#debug-camera img": image,
    "#debug-provider-status": {},
    "#debug-download-status": {},
  };
  host.shadowRoot.querySelector = selector => nodes[selector];
  host._getRun = async () => ({trace: {capture_incomplete:true}, camera_frame_available: true});
  await host._viewRun("allowed");
  assert.equal(camera.hidden, false);
  assert.equal(image.src, undefined);
  assert.equal(image.hidden, true);
  assert.equal(include.checked, false);

  const calls = [];
  globalThis.location = {origin: "https://home.example"};
  const downloads = [];
  const path = "/api/extended_openai_conversation_responses/request_debug/entry/assistant/allowed";
  globalThis.document = {createElement: () => ({click() {
    assert.equal(this.download, "");
    assert.equal(this.referrerPolicy, "no-referrer");
    downloads.push(this.href);
  }})};
  host._call = async (action, options) => {
    calls.push({action, ...options});
    return {path: path + (action === "camera_preview" ? "/camera_preview" : options.include_camera_frame ? "/with_camera_frame" : "")};
  };
  const button = {isConnected: true};
  try {
    await host._previewCamera(button);
    assert.match(image.src, /camera_preview$/);
    await host._download(button);
    include.checked = true;
    await host._download(button);
    assert.deepEqual(calls, [
      {action: "camera_preview", debug_id: "allowed"},
      {action: "download", debug_id: "allowed"},
      {action: "download", debug_id: "allowed", include_camera_frame: true},
    ]);
    assert.match(nodes["#debug-provider-status"].textContent, /Capture incomplete/);
    assert.deepEqual(downloads, [location.origin + path, location.origin + path + "/with_camera_frame"]);
    host._call = async () => ({path});
    await host._download(button);
    assert.match(nodes["#debug-download-status"].textContent, /uncheck Include camera frame/);
    host._call = async () => ({path: path + "/with_camera_frame"});
    const pending = host._download(button);
    include.checked = false;
    await pending;
    assert.match(nodes["#debug-download-status"].textContent, /selection changed/);
    assert.equal(button.disabled, false);
    await host._download(button);
    assert.equal(downloads.length, 2);
    include.checked = true;
    const superseded = host._download(button);
    await host._viewRun("allowed");
    await superseded;
    assert.equal(downloads.length, 2);
    host._getRun = async () => ({trace: {}});
    await host._viewRun("denied");
    assert.equal(camera.hidden, true);
    assert.equal(image.src, undefined);
  } finally {
    delete globalThis.location;
    delete globalThis.document;
  }
});


test("Embedded debugging follows the exact Management owner across late catalogues", async () => {
  const host = panel(), catalogues = [], calls = [];
  host.style = {};
  host.hasAttribute = name => name === "embedded";
  const first = {entry_id:"first", subentry_id:"shared-id"};
  const second = {entry_id:"second", subentry_id:"shared-id"};
  const hass = {user:{id:"admin"}, callWS:async message => {
    if (message.action === "agents") {
      const result = deferred();
      catalogues.push(result);
      return result.promise;
    }
    calls.push(message);
    return {enabled:true, runs:[], ...message};
  }};
  let loaded;
  const load = host._loadAgents.bind(host);
  host._loadAgents = () => loaded = load();
  const select = agent => {
    host._managementAgent = agent;
    host.hass = hass;
    return loaded;
  };
  const stale = select(first);
  const current = select(second);
  catalogues[1].resolve({agents:[first]});
  await current;
  catalogues[0].resolve({agents:[first, second]});
  await stale;
  assert.equal(host._agent, null);
  assert.match(host._error, /selected assistant is unavailable/);
  await host._configure({capture_camera_frames:true});
  assert.deepEqual(calls, []);

  const refresh = host._loadAgents();
  catalogues[2].resolve({agents:[first, second]});
  await refresh;
  await host._configure({capture_camera_frames:true});
  assert.deepEqual(calls.map(m => [m.action, m.entry_id, m.subentry_id]), [
    ["runs", "second", "shared-id"], ["configure", "second", "shared-id"], ["runs", "second", "shared-id"],
  ]);
  const missing = select(null);
  catalogues[3].resolve({agents:[first, second]});
  await missing;
  assert.equal(host._agent, null);
  assert.equal(calls.length, 3);
});

test("An unconfirmed frame capture change refreshes state without claiming success", async () => {
  const host = panel(), messages = [];
  host._status = {enabled:false, capture_camera_frames:true};
  host._toast = (message, error) => messages.push({message, error});
  host._hass = {callWS:async message => message.action === "runs"
    ? {enabled:false, capture_camera_frames:true, runs:[]} : {enabled:false}};
  await host._configure({capture_camera_frames:false});
  assert.equal(host._status.capture_camera_frames, true);
  assert.equal(messages.length, 1);
  assert.equal(messages[0].error, true);
  assert.match(messages[0].message, /outcome is unknown/);
  assert.doesNotMatch(messages[0].message, /Camera frame capture disabled|Unable to update/);
});
