import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";

import {applyRequestRuleMutation} from "../custom_components/extended_openai_conversation_responses/frontend/request-rules-ui-core.js";
import {renderRequestRules} from "../custom_components/extended_openai_conversation_responses/frontend/request-rules-ui.js";
import {createRequestRuleActionSelector, createRequestRuleConditionSelector, loadRequestRuleActions, readRequestRuleActions, requestRulesDialog, validateRuleText} from "../custom_components/extended_openai_conversation_responses/frontend/request-rules-ui-impl.js";

const escape = (value) => String(value ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
const panel = {
  _e: escape,
  _query: "",
  _result: {
    defaults: {word_forms:true,wording_alternatives:true,fuzzy:false,fuzzy_threshold:90},
    wording_groups: [{canonical:"turn on",alternatives:["switch on"]}],
    rules: [{
      id:"one",name:"Good night",enabled:true,phrases:["good night","bed time"],match_type:"equals",
      action_type:"local_action",action:{actions:[{domain:"script",service:"turn_on",target:{entity_id:["script.goodnight"]},data:{}}],success_response:"Done"},
      matching_behavior:"defaults",matching:{word_forms:true,wording_alternatives:true,fuzzy:false,fuzzy_threshold:90},order:0,
    }, {
      id:"two",name:"Think carefully",enabled:true,phrases:["think carefully"],match_type:"starts_with",
      action_type:"model_routing",action:{model:"gpt-5",reasoning_effort:"high",scope:"conversation",reset:false,success_response:"Updated"},
      matching_behavior:"defaults",matching:{word_forms:true,wording_alternatives:true,fuzzy:false,fuzzy_threshold:90},order:1,
    }],
  },
};

const html = renderRequestRules(panel);
assert.match(html, /local commands that skip the AI call/);
assert.doesNotMatch(html, /class="notice on"/);
assert.match(html, /class="guide-topic-link guide-link" data-guide-topic="request-rules">Learn how routing works/);
assert.doesNotMatch(html, /class="rule-routing-help"/);
assert.ok(html.indexOf('class="rule-list"') < html.indexOf('class="content-card rule-settings"'));
assert.ok(html.indexOf('class="content-card rule-settings"') < html.indexOf('class="content-card rule-wording"'));
assert.ok(html.indexOf('class="content-card rule-wording"') < html.indexOf('class="content-card rule-test-tools"'));
assert.doesNotMatch(html, /request-only reset bypasses a conversation override/);
assert.match(html, /<h2 id="rule-test-title">Test rules<\/h2>/);
assert.match(html, /id="eoc-rule-live-test"/);
assert.match(html, /class="eoc-live-label">Live/);
assert.match(html, /class="rule-safe-label">Safe preview/);
assert.match(html, /Good night/);
assert.match(html, /#1 <span class="rule-group-chip">Ungrouped/);
assert.match(html, /id="rule-group-filter"/);
assert.match(html, /Rules run in order/);
assert.doesNotMatch(html, /rule-group-section/);
const sensitiveRule = {...panel._result.rules[0], sensitive_matching_warning:true,
  matching_behavior:"custom", matching:{word_forms:false,wording_alternatives:false}};
assert.doesNotMatch(renderRequestRules({...panel,_result:{rules:[sensitiveRule]}}), /trigger this sensitive action/);
assert.match(renderRequestRules({...panel,_result:{rules:[{...sensitiveRule,match_type:"sentence_pattern"}]}}), /trigger this sensitive action/);
const reservedGroups = {...panel, _result: {...panel._result,
  groups: [{id:"all",name:"All rooms"}, {id:"ungrouped",name:"Ungrouped rooms"}],
  rules: [{...panel._result.rules[0],group_id:"all"}, {...panel._result.rules[1],group_id:"ungrouped"}],
}};
const reservedGroupOptions = renderRequestRules(reservedGroups);
assert.match(reservedGroupOptions, /value="group:all"[^>]*>All rooms/);
assert.match(reservedGroupOptions, /value="group:ungrouped"[^>]*>Ungrouped rooms/);
assert.doesNotMatch(renderRequestRules({...reservedGroups,_ruleGroupFilter:"group:all"}), /data-rule-key="two"/);
assert.doesNotMatch(renderRequestRules({...reservedGroups,_ruleGroupFilter:"group:ungrouped"}), /data-rule-key="one"/);
const grouped = {...panel, _ruleGroupFilter:"group:lighting", _result:{...panel._result, groups:[{id:"lighting",name:"Lighting"}], rules:[
  {...panel._result.rules[0], group_id:"lighting"},
  {...panel._result.rules[1], group_id:null},
]}};
const groupedHtml=renderRequestRules(grouped);
assert.match(groupedHtml, /#1 <span class="rule-group-chip">Lighting/);
assert.doesNotMatch(groupedHtml, /data-rule-key="two"/);
assert.match(groupedHtml, /Set Group to All and clear Search rules to change priority/);
const ungroupedHtml=renderRequestRules({...grouped,_ruleGroupFilter:"ungrouped"});
assert.match(ungroupedHtml, /#2 <span class="rule-group-chip">Ungrouped/);
assert.doesNotMatch(ungroupedHtml, /data-rule-key="one"/);
assert.match(renderRequestRules({...grouped,_ruleGroupFilter:"group:lighting",_query:"missing"}), /No rules match your search/);
assert.match(html, /Move to top/);
assert.match(html, /Move to bottom/);
assert.match(html, /<h2 id="rules-title">Rules \(2\)<\/h2>/);
assert.match(html, /<bdi>Group:<\/bdi> <select id="rule-group-filter" aria-label="Group filter"><option value="all" >All<\/option><option value="ungrouped" >Ungrouped<\/option>/);
assert.doesNotMatch(html, /<option[^>]*>\+ Create group<\/option>/);
assert.match(html, /id="rule-groups-manage">Manage groups/);
assert.match(html, /<dialog id="rule-groups-dialog"/);
assert.match(html, /Deleting a group moves its rules to Ungrouped\. Their priority and order stay the same/);
assert.match(html, /Default matching/);
assert.match(html, /Create rule/);
assert.match(html, /id="rule-search"/);
assert.match(html, /class="count" aria-live="polite" hidden>Showing 2 of 2 rules/);
assert.doesNotMatch(html, /Fuzzy matching|fuzzy|threshold/);
assert.match(html, /Equivalent phrases/);
assert.match(html, /Used by rules that have not chosen custom matching\./);
assert.match(html, /Defaults apply to text matching/);
assert.match(html, /class="matching-setting"/);
assert.match(html, /class="matching-copy"/);
assert.match(html, /Matches “light” and “lights”/);
assert.match(html, /Matches “switch on” and “turn on” when saved as equivalents/);
assert.match(html, /Main phrase/);
assert.match(html, /Other ways to say it/);
assert.doesNotMatch(html, /Save wording alternatives|Save defaults/);
const zeroHtml = renderRequestRules({...panel, _result: {...panel._result, rules: []}});
assert.match(zeroHtml, /Create your first Request Rule/);
assert.match(zeroHtml, /class="rule-toolbar" hidden/);
assert.match(zeroHtml, /id="rule-empty-add"/);
assert.match(zeroHtml, /id="rule-add">Create rule/);
assert.match(html, /Model: gpt-5 · High reasoning · rest of conversation/);
const resetHtml = renderRequestRules({...panel,_result:{...panel._result,rules:[{...panel._result.rules[1],action:{...panel._result.rules[1].action,reset:true}}]}});
assert.match(resetHtml, /Returns model and reasoning to the assistant's configured defaults for the rest of this conversation/);
assert.doesNotMatch(resetHtml, /high reasoning/);
for (const id of ["rule-name", "rule-ai-input-custom"]) {
  const field = requestRulesDialog(panel).match(new RegExp('<[^>]*id="' + id + '"[^>]*>'))[0];
  assert.doesNotMatch(field, /maxlength/i);
}
for (const prefix of ["A", "\u{1F34E}"]) {
  const name = prefix + "n".repeat(116) + "END";
  const custom = prefix + "c".repeat(2044) + "END";
  assert.doesNotThrow(() => validateRuleText(" " + name + " ", custom));
  assert.throws(() => validateRuleText(name + "!", custom), /Rule name.*120/);
  assert.throws(() => validateRuleText(name, custom + " "), /Custom request.*2048/);
  assert.doesNotThrow(() => validateRuleText(name, undefined));
}
assert.match(requestRulesDialog(panel), /Use the same capture names in each sentence pattern/);
assert.match(requestRulesDialog(panel), /data-rule-response-captures/);
assert.match(requestRulesDialog(panel), /id="rule-action-sequence-host"/);
assert.match(requestRulesDialog(panel), /id="rule-condition-host"/);
assert.match(requestRulesDialog(panel), /id="rule-local-continue-to-ai"/);
assert.match(requestRulesDialog(panel), /id="rule-group"/);
assert.doesNotMatch(requestRulesDialog(panel), /rule-enabled-edit|<span>Enabled<\/span>/);
assert.match(requestRulesDialog(panel), /add a <strong>Set conversation response<\/strong> action/);
assert.doesNotMatch(requestRulesDialog(panel), /id="rule-continue-matching"/);
assert.doesNotMatch(requestRulesDialog(panel), /<ha-selector/);
const bindingSource = await readFile(new URL("../custom_components/extended_openai_conversation_responses/frontend/request-rules-ui-impl.js", import.meta.url), "utf8");
const literalHelpWords = "Home Assistant sentence pattern";
const literalHtml = renderRequestRules({...panel, _result: {...panel._result, rules: [
  {...panel._result.rules[0], name: literalHelpWords, phrases: [literalHelpWords]},
]}});
assert.match(literalHtml, /<h3>Home Assistant sentence pattern<\/h3>/);
assert.match(literalHtml, /<span>Home Assistant sentence pattern<\/span>/);
assert.match(literalHtml, /1 trigger phrase · Equals · Default matching/);
assert.equal((literalHtml.match(/Equals/g) || []).length, 1, "matching method is shown once, not repeated on each phrase");
assert.match(html, /class="rule-move-menu"><summary aria-label="Move Good night">Move or more<\/summary>/);
assert.match(bindingSource, /Captured values:/);
assert.match(bindingSource, /enabled:previous\?\.enabled\?\?true/);
assert.match(bindingSource, /selector = \{action:\{\}\}/);
assert.match(bindingSource, /selector = \{condition:\{\}\}/);
assert.doesNotMatch(requestRulesDialog(panel), /<textarea[^>]*id="rule-condition/);

{
  const selector={addEventListener(){},};
  const host={ownerDocument:{createElement:()=>selector},replaceChildren(child){assert.equal(child,selector);}};
  const hass={};
  assert.equal(createRequestRuleConditionSelector({_hass:hass},host),selector);
  assert.deepEqual(selector.selector,{condition:{}});
  assert.equal(selector.hass,hass);
  assert.deepEqual(selector.value,[]);
}

{
  const hass = {localize: () => "localized"};
  const assignments = [];
  let connected = false;
  let valueChanged;
  const actionSelector = {
    set hass(value) { assignments.push(["hass", connected]); this._hass = value; },
    get hass() { return this._hass; },
    set selector(value) { assignments.push(["selector", connected]); this._selector = value; },
    get selector() { return this._selector; },
    set value(value) { assignments.push(["value", connected]); this._value = value; },
    get value() { return this._value; },
    addEventListener(type, listener) {
      assert.equal(type, "value-changed");
      assignments.push(["listener", connected]);
      valueChanged = listener;
    },
  };
  const host = {
    ownerDocument: {createElement: (tagName) => {
      assert.equal(tagName, "ha-selector");
      return actionSelector;
    }},
    replaceChildren(child) {
      assert.equal(child, actionSelector);
      connected = true;
    },
  };
  assert.equal(createRequestRuleActionSelector({_hass:hass}, host), actionSelector);
  assert.equal(actionSelector.hass, hass);
  assert.deepEqual(actionSelector.selector, {action:{}});
  assert.deepEqual(actionSelector.value, []);
  assert.deepEqual(assignments, [["hass",false],["selector",false],["value",false],["listener",false]]);

  loadRequestRuleActions(actionSelector, null);
  assert.deepEqual(actionSelector.value, []);

  const existingActions = [{action:"light.turn_on",data:{brightness_pct:50}}];
  loadRequestRuleActions(actionSelector, {action:{actions:existingActions}});
  assert.deepEqual(actionSelector.value, existingActions);
  assert.notEqual(actionSelector.value, existingActions);
  actionSelector.value[0].data.brightness_pct = 75;
  assert.equal(existingActions[0].data.brightness_pct, 50);
  const editedActions = [{delay:1}];
  valueChanged({detail:{value:editedActions}});
  assert.equal(readRequestRuleActions(actionSelector), editedActions);
}

assert.match(requestRulesDialog(panel), /This and subsequent requests in the conversation/);
assert.match(requestRulesDialog(panel), /Leave off for a local reply.*answer only or allow tools/);
assert.match(requestRulesDialog(panel), /Sentence pattern/);
assert.doesNotMatch(requestRulesDialog(panel), /Home Assistant sentence pattern/);
const sentenceDialog = requestRulesDialog(panel);
assert.ok(sentenceDialog.indexOf('id="rule-match"') < sentenceDialog.indexOf('id="sentence-pattern-builder"'));
assert.doesNotMatch(sentenceDialog, /script\.turn_on/);
assert.match(requestRulesDialog(panel), /\{room=kitchen\|bedroom\}/);
assert.match(requestRulesDialog(panel), /\{level=0\.\.100\}/);
assert.match(requestRulesDialog(panel), /Advanced matching settings/);
assert.match(requestRulesDialog(panel), /What will you say\?/);
assert.match(requestRulesDialog(panel), /What should the assistant say\?/);
assert.match(requestRulesDialog(panel), /class="matching-setting"/);
assert.match(requestRulesDialog(panel), /Matches “light” and “lights”/);

const diagnosticHtml = renderRequestRules({...panel,_result:{...panel._result,diagnostics:{one:"Sentence pattern is inactive: permutations are not supported"}}});
assert.match(diagnosticHtml, /Rule inactive/);
assert.match(diagnosticHtml, /permutations are not supported/);


const repairPanel = {
  ...panel,
  _render() {},
  _result: {
    ...panel._result,
    diagnostics: {one: "Use a native response variable."},
    matching_diagnostic_ids: ["one"],
  },
};
const repairHtml = renderRequestRules(repairPanel);
assert.match(repairHtml, /Needs repair/);
assert.match(repairHtml, /Requests stop here when this rule’s trigger matches and its conditions pass/);
assert.match(repairHtml, /Disable the rule to let matching continue/);
assert.doesNotMatch(repairHtml, /Rule inactive/);

assert.equal(applyRequestRuleMutation(repairPanel, "update", {
  rule: {...panel._result.rules[0], enabled: false},
  revision: "disabled",
  diagnostics: repairPanel._result.diagnostics,
  matching_diagnostic_ids: [],
}, {ruleId: "one"}), true);
assert.deepEqual(repairPanel._result.matching_diagnostic_ids, []);
assert.match(renderRequestRules(repairPanel), /Rule inactive/);
assert.doesNotMatch(renderRequestRules(repairPanel), /Requests stop here/);
