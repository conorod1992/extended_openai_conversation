import assert from "node:assert/strict";

import {syncRequestRuleRoutingControls} from "../custom_components/extended_openai_conversation_responses/frontend/request-rules-ui.js";
import {requestRulesDialog} from "../custom_components/extended_openai_conversation_responses/frontend/request-rules-ui-impl.js";

function makeSelect(value, optionValues = []) {
  const options = optionValues.map((optionValue) => ({value:optionValue,disabled:false,textContent:optionValue}));
  return {
    value,
    disabled:false,
    options,
    ownerDocument:{createElement:() => ({value:"",disabled:false,textContent:""})},
    querySelector(selector) {
      const match = selector.match(/^option\[value="(.*)"\]$/);
      return match ? this.options.find((option) => option.value === match[1]) || null : null;
    },
    replaceChildren(...nextOptions) { this.options = nextOptions; },
  };
}

const actionType = makeSelect("conversation_settings");
const scope = {hidden:false};
const model = {value:"gpt-6-astra"};
const reasoning = makeSelect("max", ["", "low", "medium", "high"]);
const reset = {checked:false};
const elements = {
  "#rule-action-type": actionType,
  "#rule-routing-scope-label": scope,
  "#rule-model": model,
  "#rule-reasoning": reasoning,
  "#rule-reset": reset,
};
const root = {querySelector:(selector) => elements[selector] || null};

syncRequestRuleRoutingControls(root, ["low", "medium", "high", "xhigh", "max"]);
assert.equal(scope.hidden, true);
assert.deepEqual(reasoning.options.map((option) => option.value), ["", "low", "medium", "high", "xhigh", "max"]);
assert.equal(reasoning.querySelector('option[value="max"]').disabled, false);
actionType.value = "model_routing";
syncRequestRuleRoutingControls(root);
assert.equal(scope.hidden, false);
reset.checked = true;
syncRequestRuleRoutingControls(root);
assert.equal(model.disabled, true);
assert.equal(reasoning.disabled, true);
assert.equal(reasoning.value, "max");
reset.checked = false;
syncRequestRuleRoutingControls(root);
assert.equal(reasoning.disabled, false);

model.value = "gpt-5.6";
reasoning.value = "max";
syncRequestRuleRoutingControls(root, ["low", "medium", "high"]);
assert.equal(reasoning.querySelector('option[value="xhigh"]'), null);
assert.equal(reasoning.querySelector('option[value="max"]'), null);
assert.equal(reasoning.value, "");

model.value = "";
syncRequestRuleRoutingControls(root, ["low", "medium", "high", "xhigh", "max"]);
assert.equal(reasoning.querySelector('option[value="max"]').disabled, false);

const dialog = requestRulesDialog({});
assert.match(dialog, /role="switch"/);
assert.match(dialog, /rule-routing-scope-help/);
