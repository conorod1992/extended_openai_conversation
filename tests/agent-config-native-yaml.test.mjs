import {completeNativeDocument} from "./frontend-test-helpers.mjs";
import assert from "node:assert/strict";

class FakeTextAreaElement {
  constructor(value = "") {
    this._value = String(value);
    this.dataset = {};
    this.hidden = false;
    this.focusCalls = 0;
    this.inputEvents = 0;
    this.listeners = new Map();
  }

  get value() {
    return this._value;
  }

  set value(value) {
    this._value = String(value ?? "");
  }

  focus() {
    this.focusCalls += 1;
  }

  addEventListener(type, listener) {
    const listeners = this.listeners.get(type) || [];
    listeners.push(listener);
    this.listeners.set(type, listeners);
  }

  removeEventListener(type, listener) {
    this.listeners.set(type, (this.listeners.get(type) || []).filter((item) => item !== listener));
  }

  dispatchEvent(event) {
    if (event?.type === "input") this.inputEvents += 1;
    for (const listener of this.listeners.get(event?.type) || []) listener(event);
    return true;
  }
}

class FakeNativeEditor {
  constructor() {
    this.hidden = true;
    this.isConnected = true;
    this.isValid = false;
    this.inDialog = false;
    this.yaml = "";
    this.values = [];
    this.focusCalls = 0;
    this.listeners = new Map();
  }

  setValue(value) {
    this.values.push(value);
    completeNativeDocument(this, value);
  }

  focus() {
    this.focusCalls += 1;
  }

  addEventListener(type, listener) {
    this.listeners.set(type, listener);
  }

  removeEventListener(type, listener) {
    if (this.listeners.get(type) === listener) this.listeners.delete(type);
  }

  emit(type, detail = {}) {
    this.listeners.get(type)?.({type, detail});
  }
}

const originalDocument = globalThis.document;
const originalCustomElements = globalThis.customElements;
const originalTextAreaElement = globalThis.HTMLTextAreaElement;

globalThis.HTMLTextAreaElement = FakeTextAreaElement;
globalThis.document = {
  createElement(tag) {
    if (tag !== "style") throw new Error(`Unexpected createElement(${tag}) in adapter unit test`);
    return {dataset: {}, textContent: ""};
  },
};

const frontend = (name) => new URL(
  `../custom_components/extended_openai_conversation_responses/frontend/${name}`,
  import.meta.url,
);
const {bindNativeToolYaml} = await import(frontend("agent-config-native-yaml.js"));

const flush = async () => {
  await Promise.resolve();
  await new Promise((resolve) => setImmediate(resolve));
};

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return {promise, resolve, reject};
}

function makeHarness({initialYaml = "", call, defined = true, definitionPromise = null} = {}) {
  const textarea = new FakeTextAreaElement(initialYaml);
  const editor = new FakeNativeEditor();
  const status = {className: "validation", textContent: ""};
  const dialog = {open: true};
  const save = {disabled: false, clicks: 0, click() { this.clicks += 1; }};
  let style = null;

  const root = {
    querySelector(selector) {
      if (selector === "#tool-yaml") return textarea;
      if (selector === "#tool-yaml-native") return editor;
      if (selector === "#tool-error") return status;
      if (selector === "#tool-dialog") return dialog;
      if (selector === "#tool-save") return save;
      if (selector === "style[data-native-tool-yaml]") return style;
      return null;
    },
    append(node) {
      style = node;
    },
  };

  globalThis.customElements = {
    get(tag) {
      assert.equal(tag, "ha-yaml-editor");
      return defined ? FakeNativeEditor : undefined;
    },
    whenDefined(tag) {
      assert.equal(tag, "ha-yaml-editor");
      return definitionPromise || Promise.resolve();
    },
  };

  const calls = [];
  const panel = {
    shadowRoot: root,
    async _call(section, action, payload) {
      calls.push({section, action, payload});
      if (call) return call(section, action, payload, calls.length - 1);
      return {valid: true, config: {name: "default", type: "script"}};
    },
  };

  return {panel, textarea, editor, status, dialog, save, calls, getStyle: () => style};
}

try {
  {
    const harness = makeHarness();
    bindNativeToolYaml(harness.panel);
    await flush();
    const adapter = harness.panel._toolYamlEditorAdapter;
    const exact = JSON.stringify({name:"default", type:"script"});
    const draft = `# Keep this comment\n${exact}\n`;
    await adapter.setYaml(draft, undefined, {preserveText:true});
    adapter.retryNative();
    await flush();
    assert.equal(harness.editor.hidden, true);
    assert.equal(harness.textarea.hidden, false);
    assert.equal(harness.textarea.value, draft);
    harness.editor.emit("value-changed");
    assert.equal(adapter.getYaml(), draft, "hidden native updates cannot replace the original text");
    await adapter.setYaml(exact, undefined, {preserveText:true});
    assert.equal(harness.editor.hidden, false, "an exact native document can be used");
    await adapter.setYaml(draft);
    assert.equal(harness.editor.hidden, false, "subsequent ordinary loads keep their native behavior");
  }

  {
    const yaml = "name: Existing tool\ntype: script\nsequence: []\n";
    const harness = makeHarness({
      initialYaml: yaml,
      call: async (_section, _action, payload) => ({
        valid: true,
        config: {name: payload.yaml.includes("Existing") ? "Existing tool" : "Unexpected", type: "script"},
      }),
    });

    bindNativeToolYaml(harness.panel);
    await flush();

    assert.equal(harness.textarea.hidden, true, "native editor should replace the fallback after activation");
    assert.equal(harness.editor.hidden, false);
    assert.equal(harness.editor.inDialog, true);
    assert.deepEqual(harness.editor.values.at(-1), {name: "Existing tool", type: "script"});
    assert.deepEqual(harness.calls, [{section: "tools", action: "validate_yaml", payload: {yaml}}]);
    assert.match(harness.getStyle().textContent, /#tool-yaml-native/);

    harness.panel._toolYamlEditorAdapter.focus();
    assert.equal(harness.editor.focusCalls, 1, "adapter focus should target the native editor");
    assert.equal(harness.textarea.focusCalls, 0);
    assert.equal(Object.hasOwn(harness.textarea, "value"), false, "native mode must not redefine textarea.value");
    assert.equal(harness.textarea.focus, FakeTextAreaElement.prototype.focus, "native mode must not shadow textarea.focus");
  }

  {
    const harness = makeHarness({
      initialYaml: "",
      call: async (_section, _action, payload) => ({
        valid: true,
        config: {name: payload.yaml.includes("Starter") ? "Starter" : "Replacement", type: "script"},
      }),
    });
    bindNativeToolYaml(harness.panel);
    await flush();

    assert.deepEqual(harness.editor.values.at(-1), {}, "new/empty Function Tools should initialise as an empty native document");
    assert.equal(harness.editor.isValid, true);
    assert.equal(harness.calls.length, 0, "empty YAML should not require a backend validation round trip");

    const starterYaml = "name: Starter\ntype: script\nsequence: []\n";
    harness.panel._toolYamlEditorAdapter.setYaml(starterYaml);
    await flush();
    assert.equal(harness.textarea.value, starterYaml, "programmatic starter/preset replacement must preserve exact raw YAML");
    assert.deepEqual(harness.editor.values.at(-1), {name: "Starter", type: "script"});
    assert.deepEqual(harness.calls.at(-1), {section: "tools", action: "validate_yaml", payload: {yaml: starterYaml}});

    const replacementYaml = "name: Replacement\ntype: script\nsequence:\n  - stop: done\n";
    harness.panel._toolYamlEditorAdapter.setYaml(replacementYaml);
    await flush();
    assert.equal(harness.textarea.value, replacementYaml);
    assert.deepEqual(harness.editor.values.at(-1), {name: "Replacement", type: "script"});
  }

  {
    const first = deferred();
    const second = deferred();
    const harness = makeHarness({
      initialYaml: "",
      call: async (_section, _action, payload) => {
        if (payload.yaml.includes("First")) return first.promise;
        if (payload.yaml.includes("Second")) return second.promise;
        throw new Error("Unexpected YAML");
      },
    });
    bindNativeToolYaml(harness.panel);
    await flush();

    harness.panel._toolYamlEditorAdapter.setYaml("name: First\ntype: script\n");
    harness.panel._toolYamlEditorAdapter.setYaml("name: Second\ntype: script\n");
    second.resolve({valid: true, config: {name: "Second", type: "script"}});
    await flush();
    assert.deepEqual(harness.editor.values.at(-1), {name: "Second", type: "script"});

    first.resolve({valid: true, config: {name: "First", type: "script"}});
    await flush();
    assert.deepEqual(
      harness.editor.values.at(-1),
      {name: "Second", type: "script"},
      "a late validation from a previously opened/replaced tool must not overwrite newer YAML",
    );
  }

  {
    const harness = makeHarness({
      initialYaml: "",
      call: async (_section, _action, {yaml}) => yaml.includes("[broken")
        ? {valid:false, error:"bad yaml"} : {valid:true, config:{name:"valid"}},
    });
    bindNativeToolYaml(harness.panel);
    await flush();

    const invalidYaml = "name: [broken\n";
    harness.panel._toolYamlEditorAdapter.setYaml(invalidYaml);
    await flush();
    assert.equal(harness.textarea.value, invalidYaml, "invalid raw YAML must remain available to the authoritative backend validator");
    assert.deepEqual(harness.calls.at(-1), {section: "tools", action: "validate_yaml", payload: {yaml: invalidYaml}});
    assert.deepEqual(harness.editor.values.at(-1), {}, "invalid backend YAML must not replace the native editor value with a partial config");

    await harness.panel._toolYamlEditorAdapter.setYaml("name: valid\n");

    const nativeInvalidYaml = "name: still [broken\n";
    harness.editor.yaml = nativeInvalidYaml;
    harness.editor.emit("value-changed", {isValid: false, errorMsg: "Expected closing bracket"});
    assert.equal(harness.textarea.value, nativeInvalidYaml, "native edits must synchronise back to the raw textarea contract");
    assert.equal(harness.textarea.inputEvents, 0, "native edits must not synthesize textarea input events");
    assert.equal(harness.status.className, "validation invalid");
    assert.equal(harness.status.textContent, "Expected closing bracket");

    harness.editor.yaml = "name: valid again\ntype: script\n";
    harness.editor.emit("value-changed", {isValid: true});
    assert.equal(harness.textarea.value, "name: valid again\ntype: script\n");
    assert.equal(harness.textarea.inputEvents, 0);
    assert.equal(harness.status.className, "validation");
    assert.equal(harness.status.textContent, "YAML changed; validate to refresh metadata.");

    harness.editor.emit("editor-save");
    assert.equal(harness.save.clicks, 1, "native Ctrl/Cmd+S should use the existing Save function button");
    harness.save.disabled = true;
    harness.editor.emit("editor-save");
    harness.dialog.open = false;
    harness.save.disabled = false;
    harness.editor.emit("editor-save");
    assert.equal(harness.save.clicks, 1, "editor-save must not submit a disabled or closed dialog");
  }

  {
    const harness = makeHarness({
      initialYaml: "name: Broken persisted tool\ntype: script\n",
      call: async () => { throw new Error("validation service unavailable"); },
    });
    bindNativeToolYaml(harness.panel);
    await flush();
    assert.equal(harness.editor.hidden, true, "failed native hydration should fall back safely");
    assert.equal(harness.textarea.hidden, false);
    harness.panel._toolYamlEditorAdapter.focus();
    assert.equal(harness.textarea.focusCalls, 1, "fallback adapter should focus the real textarea");
  }

  {
    const harness = makeHarness({initialYaml: ""});
    harness.editor.setValue = () => { throw new Error("native editor setValue failed"); };
    bindNativeToolYaml(harness.panel);
    await flush();
    assert.equal(harness.editor.hidden, true, "a throwing native editor must be hidden rather than breaking the Function Tool dialog");
    assert.equal(harness.textarea.hidden, false, "the raw textarea must remain usable when native initialization throws");
    harness.panel._toolYamlEditorAdapter.focus();
    assert.equal(harness.textarea.focusCalls, 1);
  }

  {
    const definition = deferred();
    const yaml = "name: Delayed definition\ntype: script\n";
    const harness = makeHarness({
      initialYaml: yaml,
      defined: false,
      definitionPromise: definition.promise,
      call: async () => ({valid: true, config: {name: "Delayed definition", type: "script"}}),
    });
    bindNativeToolYaml(harness.panel);
    assert.equal(harness.textarea.hidden, false);
    assert.equal(harness.editor.hidden, true);
    assert.equal(harness.calls.length, 0);

    definition.resolve();
    await flush();
    assert.equal(harness.textarea.hidden, true, "late custom-element registration should activate the native editor");
    assert.equal(harness.editor.hidden, false);
    assert.deepEqual(harness.editor.values.at(-1), {name: "Delayed definition", type: "script"});
  }

  for (const scalar of ["2026-10-17", "!!binary SGVsbG8=", "1.0", "-0.0", "{z: first, '2': second, '1': third}"]) {
    const yaml = `spec:\n  name: typed_tool\nfunction:\n  type: script\n  variables:\n    marker: ${scalar}\n  sequence: []\n`;
    const harness = makeHarness({initialYaml: yaml, call: async () => ({valid: true, config: {
      spec: {name: "typed_tool"}, function: {type: "script", variables: {
        marker: {__eoai_management_yaml_v1__: `${scalar}\n`},
      }, sequence: []},
    }})});
    bindNativeToolYaml(harness.panel);
    await flush();
    assert.equal(harness.textarea.hidden, false, "typed values retain the raw YAML editor");
    assert.equal(harness.editor.hidden, true);
    assert.equal(harness.editor.values.length, 0, "transport tags must never hydrate a JSON-backed native editor");
    assert.equal(harness.panel._toolYamlEditorAdapter.getYaml(), yaml);
    harness.textarea.value = `${yaml}# harmless edit\n`;
    harness.textarea.dispatchEvent({type: "input"});
    assert.equal(harness.panel._toolYamlEditorAdapter.getYaml(), `${yaml}# harmless edit\n`);
  }
  console.log("Native Function Tool YAML adapter unit tests passed");
} finally {
  if (originalDocument === undefined) delete globalThis.document;
  else globalThis.document = originalDocument;
  if (originalCustomElements === undefined) delete globalThis.customElements;
  else globalThis.customElements = originalCustomElements;
  if (originalTextAreaElement === undefined) delete globalThis.HTMLTextAreaElement;
  else globalThis.HTMLTextAreaElement = originalTextAreaElement;
}
