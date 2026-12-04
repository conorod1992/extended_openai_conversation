import assert from "node:assert/strict";
import {bindTools, openTool} from "../custom_components/extended_openai_conversation_responses/frontend/agent-config-tools-base.js";
import {deferred, TestEventTarget} from "./frontend-test-helpers.mjs";

class Control extends TestEventTarget {
  constructor(id) {
    super();
    this.id = id; this.value = ""; this.dataset = {};
    this.parentElement = {inert: false}; this.attributes = new Map(); this.disabled = false;
  }
  setAttribute(name, value) { this.attributes.set(name, value); }
  showModal() { this.open = true; }
  close() { this.open = false; void this.emit("close"); }
  focus() { this.focused = true; }
}
function harness() {
  const ids = ["tool-dialog", "tool-dialog-title", "tool-dialog-meta", "tool-yaml", "tool-error", "built-in-picker", "built-in-function", "tool-save", "tool-validate", "tool-cancel", "add-tool"];
  const controls = Object.fromEntries(ids.map((id) => [id, new Control(id)]));
  const edit = new Control("edit-tool"); edit.dataset.index = "0";
  const calls = [];
  const loadStarted = new Map();
  function nextLoad(action) {
    const started = deferred();
    const pending = loadStarted.get(action) || [];
    pending.push(started);
    loadStarted.set(action, pending);
    return started.promise;
  }
  const panel = {
    _agentId: "agent-a", _e: String, _toast() {}, _render() {}, _syncConfigDirty() {},
    _draft: {functions: [{spec: {name: "example", description: "original"}, function: {type: "native"}}]},
    _configData: {revision: "rev-a", config: {}},
    _setSaving(button, saving) { button.disabled = saving; },
    shadowRoot: {
      querySelector(selector) { return controls[selector.replace(/^#/, "")] || null; },
      querySelectorAll(selector) { return selector === ".edit-tool" ? [edit] : []; },
    },
    async _call(section, action, params) {
      calls.push({section, action, params});
      if (["serialize", "starter", "built_in_catalog"].includes(action)) {
        const load = deferred();
        loadStarted.get(action)?.shift()?.resolve(load);
        return load.promise;
      }
      if (action === "validate_yaml") return {valid: true, config: {spec: {name: "example", description: params.yaml}}, name: "example", type: "native"};
      if (action === "save") return {functions: [{spec: {name: "example", description: params.yaml}}], function_groups: [], revision: "rev-b"};
      throw new Error(`Unexpected ${section}/${action}`);
    },
  };
  bindTools(panel);
  // Exercise the editor lifecycle directly; real-browser collection tests cover
  // delegated dispatch from cards (including current keys after deletions).
  edit.addEventListener("click", () => openTool(panel, 0));
  controls["add-tool"].addEventListener("click", () => openTool(panel));
  return {panel, controls, edit, calls, nextLoad};
}

// A visible dialog is not necessarily ready: no typing, presets or save before hydration.
{
  const {controls: c, edit, calls, nextLoad} = harness();
  const requested = nextLoad("serialize");
  const opened = edit.emit("click");
  assert.equal(calls.filter((call) => call.action === "serialize").length, 1,
    "request YAML immediately while the editor module import is still pending");
  assert.deepEqual(calls.find((call) => call.action === "serialize").params,
    {name: "example", revision: "rev-a"}, "existing tools use authoritative YAML, not a JSON-decoded draft");
  assert.equal(c["tool-dialog"].open, true);
  assert.equal(c["tool-yaml"].readOnly, true);
  assert.equal(c["tool-yaml"].parentElement.inert, true, "native editor descendants must also be inert");
  for (const id of ["tool-save", "tool-validate", "built-in-function"]) assert.equal(c[id].disabled, true, id);
  assert.equal(c["tool-cancel"].disabled, false);
  await c["tool-save"].emit("click");
  assert.equal(calls.filter((call) => call.action === "save").length, 0);
  (await requested).resolve({yaml: "original YAML"});
  await opened;
  assert.equal(c["tool-yaml"].value, "original YAML");
  assert.equal(c["tool-yaml"].readOnly, false);
  assert.equal(c["tool-yaml"].parentElement.inert, false);
  assert.equal(c["tool-save"].disabled, false);
  c["tool-yaml"].value = "edited YAML";
  await c["tool-save"].emit("click");
  assert.equal(calls.find((call) => call.action === "save").params.yaml, "edited YAML");
  assert.equal(calls.filter((call) => call.action === "save").length, 1);
  assert.equal(calls.filter((call) => call.action === "validate_yaml").length, 0);
  assert.equal(c["tool-dialog"].open, false);
}

// Closing and reopening the same DOM must invalidate both old success and error replies.
for (const staleFails of [false, true]) {
  const {controls: c, edit, nextLoad} = harness();
  const firstRequested = nextLoad("serialize");
  const first = edit.emit("click");
  const firstLoad = await firstRequested;
  c["tool-dialog"].close();
  const secondRequested = nextLoad("serialize");
  const second = edit.emit("click");
  (await secondRequested).resolve({yaml: "second session YAML"});
  await second;
  c["tool-yaml"].value = "second session user edit";
  if (staleFails) firstLoad.reject(new Error("old session failed"));
  else firstLoad.resolve({yaml: "STALE YAML"});
  await first;
  assert.equal(c["tool-yaml"].value, "second session user edit");
  assert.equal(c["tool-error"].textContent, "Edit the YAML, then save the function.");
  assert.equal(c["tool-save"].disabled, false);
}

// Loading failures cannot offer a blank replacement; cancellation releases shared controls.
{
  const {controls: c, edit, nextLoad} = harness();
  const requested = nextLoad("serialize");
  const opened = edit.emit("click");
  (await requested).reject(new Error("Unable to load YAML"));
  await opened;
  assert.equal(c["tool-error"].textContent, "Unable to load YAML");
  assert.equal(c["tool-save"].disabled, true);
  assert.equal(c["tool-dialog"].attributes.get("aria-busy"), "false");
  c["tool-dialog"].close();
  assert.equal(c["tool-save"].disabled, false, "a following invalid-tool repair editor must remain usable");
  assert.equal(c["tool-yaml"].readOnly, false);
  assert.equal(c["tool-yaml"].parentElement.inert, false);
}

// Agent changes and dialog replacement invalidate unfinished editor initialization.
for (const change of ["agent", "dialog"]) {
  const {panel, controls: c, edit, nextLoad} = harness();
  const oldEditor = c["tool-yaml"];
  const requested = nextLoad("serialize");
  const opened = edit.emit("click");
  const load = await requested;
  if (change === "agent") panel._agentId = "agent-b";
  else c["tool-dialog"] = new Control("tool-dialog");
  load.resolve({yaml: "wrong session"});
  await opened;
  assert.equal(oldEditor.value, "");
}

// A close event queued before navigation/re-render must not touch newer controls.
for (const change of ["removed", "replaced", "reopened"]) {
  const {panel, controls: c, edit, nextLoad} = harness();
  const oldDialog = c["tool-dialog"];
  const requested = nextLoad("serialize");
  const opened = edit.emit("click");
  const load = await requested;
  const currentToken = panel._toolEditorLoad;
  if (change === "removed") {
    delete c["tool-dialog"];
    delete c["tool-yaml"];
  } else if (change === "replaced") {
    c["tool-dialog"] = new Control("tool-dialog");
  }
  await oldDialog.emit("close");
  assert.equal(panel._toolEditorLoad, currentToken);
  assert.equal(c["tool-save"].disabled, true);
  load.resolve({yaml: "finished"});
  await opened;
}

// Validate can show the local migration preview without persisting the draft.
{
  const {panel, controls: c, edit, calls, nextLoad} = harness();
  const requested = nextLoad("serialize");
  const opened = edit.emit("click");
  (await requested).resolve({yaml: "Composite YAML"});
  await opened;
  const call = panel._call.bind(panel);
  const message = "Deferred scheduling sets when the workflow starts.";
  panel._call = async (...args) => ({
    ...await call(...args),
    type: "composite",
    scheduling_preview: {message},
  });
  await c["tool-validate"].emit("click");
  assert.ok(c["tool-error"].textContent.includes(message));
  assert.equal(c["tool-yaml"].value, "Composite YAML");
  assert.equal(calls.filter(item => item.action === "save").length, 0);
}

// The optional catalog cannot delay editing or saving the starter.
{
  const {controls: c, nextLoad} = harness();
  const starterRequested = nextLoad("starter");
  const catalogRequested = nextLoad("built_in_catalog");
  const opened = c["add-tool"].emit("click");
  const [starter, catalog] = await Promise.all([starterRequested, catalogRequested]);
  starter.resolve({yaml: "starter YAML"});
  await opened;
  assert.equal(c["tool-save"].disabled, false);
  assert.equal(c["built-in-function"].disabled, true);
  catalog.resolve({functions: []});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(c["tool-yaml"].value, "starter YAML");
  assert.equal(c["tool-save"].disabled, false);
}
// A Save completion belongs to its originating editor, even when the same DOM is reused.
for (const fails of [false, true]) {
  const phase = "save";
  const {panel, controls: c, edit, calls, nextLoad} = harness();
  const hydrate = nextLoad("serialize");
  const opened = edit.emit("click");
  (await hydrate).resolve({yaml: "Alpha YAML"});
  await opened;
  c["tool-yaml"].value = "Alpha renamed implementation";
  const entered = deferred(), release = deferred();
  const originalCall = panel._call.bind(panel);
  panel._call = async (section, action, params) => {
    const result = await originalCall(section, action, params);
    if (action === phase) { entered.resolve(params); await release.promise; }
    return result;
  };
  const saving = c["tool-save"].emit("click");
  const submitted = await entered.promise;
  assert.equal(c["tool-dialog"].open, true, "keep the dialog open until persistence completes");
  assert.equal(c["tool-save"].disabled, true);
  assert.equal(submitted.yaml, "Alpha renamed implementation");
  assert.equal(submitted.original_name, "example");
  assert.equal(submitted.revision, "rev-a");
  await c["tool-cancel"].emit("click");
  panel._draft.functions.push({spec:{name:"beta", description:"Beta original"}, function:{type:"template"}});
  const betaHydrate = nextLoad("serialize");
  const betaOpened = openTool(panel, 1);
  (await betaHydrate).resolve({yaml:"Beta YAML"});
  await betaOpened;
  c["tool-yaml"].value = "Beta unsaved draft";
  // A newer operation owns this disabled state; old finally must not enable it.
  c["tool-save"].disabled = true;
  const status = c["tool-error"].textContent;
  if (fails) release.reject(new Error("Old operation failed")); else release.resolve();
  await saving;
  assert.equal(c["tool-dialog"].open, true);
  assert.equal(c["tool-yaml"].value, "Beta unsaved draft");
  assert.equal(c["tool-error"].textContent, status);
  assert.equal(c["tool-save"].disabled, true);
  assert.equal(calls.filter(call => call.action === "save").length, 1);
  assert.ok(!calls.some(call => call.action === "save" && call.params.original_name === "beta"));
  assert.equal(panel._draft.functions[1].spec.name, "beta", "stale result cannot publish a different collection");
}

// A save is scoped to its originating assistant even if the agent changes.
{
  const {panel, controls: c, edit, calls, nextLoad} = harness();
  panel._selectedAgent = () => ({entry_id:"entry-alpha", subentry_id:panel._agentId});
  const hydrate = nextLoad("serialize");
  const opened = edit.emit("click");
  (await hydrate).resolve({yaml:"Alpha submitted"});
  await opened;
  const entered = deferred(), release = deferred(), originalCall = panel._call.bind(panel);
  panel._call = async (section, action, params) => {
    const result = await originalCall(section, action, params);
    if (action === "save") {entered.resolve(params); await release.promise;}
    return result;
  };
  const saving = c["tool-save"].emit("click");
  const params = await entered.promise;
  assert.equal(params.entry_id, "entry-alpha");
  assert.equal(params.subentry_id, "agent-a");
  panel._agentId = "agent-beta";
  c["tool-error"].textContent = "Beta status";
  release.resolve();
  await saving;
  assert.equal(calls.filter(call => call.action === "save").length, 1);
  assert.equal(c["tool-error"].textContent, "Beta status");
}
// Invalid YAML keeps the dialog open; Validate remains a separate action.
{
  const {panel, controls: c, edit, nextLoad, calls} = harness();
  const hydrate = nextLoad("serialize"), opened = edit.emit("click");
  (await hydrate).resolve({yaml:"Invalid YAML"});
  await opened;
  const originalCall = panel._call.bind(panel);
  let notifications = 0;
  panel._toast = () => { notifications++; };
  panel._call = (section, action, params) => action === "save"
    ? Promise.resolve({valid:false, errors:{yaml:"invalid syntax"}})
    : originalCall(section, action, params);
  await c["tool-save"].emit("click");
  assert.equal(c["tool-dialog"].open, true);
  assert.equal(c["tool-yaml"].value, "Invalid YAML");
  assert.match(c["tool-error"].textContent, /yaml: invalid syntax/);
  assert.equal(c["tool-save"].disabled, false);
  assert.equal(notifications, 0);
  await c["tool-validate"].emit("click");
  assert.equal(calls.at(-1).action, "validate_yaml");
}
console.log("Function Tool editor hydration, stale sessions, failure and save tests passed");
