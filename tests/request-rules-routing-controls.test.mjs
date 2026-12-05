import assert from "node:assert/strict";

import {syncRequestRuleRoutingControls} from "../custom_components/extended_openai_conversation_responses/frontend/request-rules-ui.js";

const actionType = {value: "model_routing"};
const scope = {hidden:false};
const model = {value:""};
const reset = {checked:false};
const elements = new Map([
  ["#rule-action-type", actionType],
  ["#rule-routing-scope-label", scope],
  ["#rule-model", model],
  ["#rule-reset", reset],
]);
const root = {querySelector: (selector) => elements.get(selector) ?? null};

const {syncRequestRuleRoutingControls: actualEditorControls} = await import("../custom_components/extended_openai_conversation_responses/frontend/request-rules-ui-impl.js");
for (const controls of [actualEditorControls, syncRequestRuleRoutingControls]) {
  reset.checked = false;
  actionType.value = "model_routing";
  model.value = "";
  controls(root);
  assert.equal(scope.hidden, true);
  model.value = "deployment";
  controls(root);
  assert.equal(scope.hidden, false);
  actionType.value = "conversation_settings";
  controls(root);
  assert.equal(scope.hidden, true);
  assert.equal(model.value, "deployment");
  reset.checked = true;
  controls(root);
  assert.equal(model.disabled, true);
  assert.equal(model.value, "deployment");
  reset.checked = false;
  controls(root);
  assert.equal(model.disabled, false);
  const reasoning = {value: "high", ownerDocument:{createElement:()=>({})}, replaceChildren(...options){this.options=options;}};
  elements.set("#rule-reasoning", reasoning);
  controls(root, []);
  assert.equal(reasoning.value, "");
  assert.deepEqual(reasoning.options.map(option => option.value), [""]);
  reasoning.value = "{effort}";
  controls(root, ["low", "high", "{style}"]);
  assert.equal(reasoning.value, "{effort}");
  assert.deepEqual(reasoning.options.map(option => option.value), ["", "low", "high", "{effort}"]);
  assert.equal(reasoning.options.at(-1).disabled, true);
  assert.match(reasoning.options.at(-1).textContent, /Previous capture.*replace/);
  reasoning.value = "high";
  controls(root, ["low", "high"]);
  assert.deepEqual(reasoning.options.map(option => option.value), ["", "low", "high"]);
  assert.equal(reasoning.value, "high");
  elements.set("#rule-reasoning", null);
}
