import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import {CONFIGURATION_CONTROLS, configurationControlValue, applyConfigurationControl, readConfigurationDraft, readConfigurationPreview, restoreDisabledTimeout} from "../custom_components/extended_openai_conversation_responses/frontend/configuration-controls.js";

import {saveConfiguration} from "../custom_components/extended_openai_conversation_responses/frontend/management-actions.js";

const cases = [
  [{dataset:{config:"skills"}, value:"weather, indoor\r\n calendar\n\nlocal notes "}, ["weather, indoor","calendar","local notes"]],
  [{dataset:{config:"guest_readable_entities"}, value:"light.one, light.two ,"}, ["light.one","light.two"]],
  [{dataset:{config:"web_search",type:"boolean"}, checked:false, value:"on"}, false],
  [{dataset:{memoryConfig:"memory_auto_retrieve_limit",type:"number"}, value:"3"}, 3],
  [{dataset:{config:"temperature",type:"number"}, value:"0"}, 0],
  [{dataset:{config:"temperature",type:"number"}, type:"number", value:""}, null],
  [{dataset:{config:"temperature",type:"number"}, type:"number", value:"", validity:{badInput:true}}, ""],
  ...[["true", true], ["false", false], ["0", 0], ["0.25", 0.25], ["", null],
      ["  ", "  "], ["typo", "typo"], ["1e999", "1e999"]].map(([value, expected]) =>
    [{dataset:{config:"temperature",type:"number"}, type:"text", value}, expected]),
  ...[["0,1", 0.1], [",25", 0.25], [".7500", 0.75], ["٠٫٠", 0], ["۰٫۲۵", 0.25],
      ["０.９０", 0.9], ["1e-7", 1e-7], [" 0,1 ", 0.1], ["+0.0", 0], ["0", 0],
      ...["0,7.1", "1.00000000000000001", "0x1", "0,", "1e-999", "1 0", "⅕", "١٬٠٠٠", "1_0", "٫"].map(value => [value, value])]
    .map(([value, expected]) => [{dataset:{config:"top_p", type:"number"}, type:"text", value}, expected]),
  ...[["١٢", 12], ["15.0", 15], ["۹۰", 90], ["001", 1], ["10,1", "10,1"], ["1e2", "1e2"],
      ["9007199254740993", "9007199254740993"], ["", ""]]
    .map(([value, expected]) => [{dataset:{config:"max_tokens", type:"number"}, type:"text", value}, expected]),
  [{dataset:{config:"prompt"}, value:"  exact prompt\n"}, "  exact prompt\n"],
  [{dataset:{config:"__title"}, value:"New title"}, "New title"],
  [{dataset:{}, id:"voice-mappings", value:'{"device":"user"}'}, {device:"user"}],
  [{dataset:{}, id:"voice-mappings", value:'{unfinished'}, undefined],
];
for (const [control, expected] of cases) {
  assert.deepEqual(configurationControlValue(control), expected);
  const initial = {unrelated:{retained:true}};
  const incremental = {_draft:structuredClone(initial), _draftTitle:"Old"};
  const full = {_draft:structuredClone(initial), _draftTitle:"Old", shadowRoot:{querySelector:() => null, querySelectorAll:(selector) => { assert.equal(selector, CONFIGURATION_CONTROLS); return [control]; }}};
  const original = incremental._draft;
  assert.equal(applyConfigurationControl(incremental, control).changed, expected !== undefined);
  assert.equal(applyConfigurationControl(incremental, control).changed, false, "input + change must not assign twice");
  readConfigurationDraft(full);
  assert.equal(incremental._draft, original);
  assert.deepEqual(incremental._draft, full._draft);
  assert.equal(incremental._draftTitle, full._draftTitle);
}

for(const value of ['{unfinished', '"diagnostic text"', '[]', '42', 'null']) {
  const canonical={office:"user:owner",living:"shared:household"};
  const panel={_draft:{voice_device_mappings:structuredClone(canonical)}};
  assert.equal(applyConfigurationControl(panel,{id:"voice-mappings",dataset:{},value}).changed,false);
  assert.deepEqual(panel._draft.voice_device_mappings,canonical,"diagnostics and invalid JSON never replace the persisted mapping draft");
}

const exclusions = {_draft:{local_intent_exclusions:["B","A"]}, _configData:{config:{local_intent_exclusions:["B","A"]}}};
const choice = {dataset:{localIntentExclusion:""}, type:"checkbox", value:"B", checked:false, matches:(selector) => selector === "[data-local-intent-exclusion]"};
applyConfigurationControl(exclusions, choice);
assert.deepEqual(exclusions._draft.local_intent_exclusions, ["A"]);
choice.checked = true;
applyConfigurationControl(exclusions, choice);
assert.deepEqual(exclusions._draft.local_intent_exclusions, ["B","A"]);

const rules = [{pattern:"a",replacement:"b"}, {pattern:"c",replacement:"d"}];
const regex = {_draft:{speech_regex_replacements:rules}};
const input = {dataset:{}, value:"edited", matches:(selector) => selector === ".regex-pattern,.regex-replacement", classList:{contains:(name) => name === "regex-pattern"}, closest:() => ({dataset:{regexIndex:"0"}})};
assert.deepEqual(applyConfigurationControl(regex, input), {key:"speech_regex_replacements", changed:true});
assert.equal(regex._draft.speech_regex_replacements, rules);
assert.deepEqual(rules, [{pattern:"edited",replacement:"b"}, {pattern:"c",replacement:"d"}]);
input.closest = () => ({dataset:{regexIndex:"-1"}});
assert.equal(applyConfigurationControl(regex, input), null);

for (const file of ["configuration-inputs.js", "agent-config-editor-model-v2.js", "management-renderer.js"]) {
  const source = await readFile(new URL(`../custom_components/extended_openai_conversation_responses/frontend/${file}`, import.meta.url), "utf8");
  assert.doesNotMatch(source, /stopImmediatePropagation/, `${file} must not suppress competing configuration handlers`);
}

// Full readers and read-only preview snapshots must preserve untouched native
// textarea representations, including imported mixed CR/LF and leading lines.
for (const key of ["prompt", "current_datetime_template", "exposed_entities_template"]) {
  const original="\nFirst\r\nSecond\rThird";
  const control={dataset:{config:key},value:original.replace(/\r\n?/g,"\n")};
  let rebinds=0;
  const draft={[key]:original,unrelated:42};
  const panel={_draft:draft,_draftTitle:"Original",_configData:{config:structuredClone(draft)},
    _eocPendingModelPreparation:{rebindDraft(){rebinds++;}},
    shadowRoot:{querySelector:()=>null,querySelectorAll:()=>[control]}};
  assert.deepEqual(applyConfigurationControl(panel,control),{key,changed:false});
  const explicit={_draft:{[key]:original}};
  assert.deepEqual(applyConfigurationControl(explicit,control,false),{key,changed:true});
  assert.equal(explicit._draft[key],control.value,"An explicit reset may intentionally replace equivalent CRLF bytes");
  assert.deepEqual(applyConfigurationControl(explicit,control,false),{key,changed:false},"An exact reset remains idempotent");
  const snapshot=readConfigurationDraft(panel,false);
  assert.notEqual(snapshot,draft);
  assert.deepEqual(snapshot,draft);
  assert.equal(panel._draft,draft);
  assert.equal(rebinds,0);
  control.value="Authored new text\n";
  assert.equal(readConfigurationDraft(panel,false)[key],control.value);
  assert.equal(panel._draft[key],original);
  assert.equal(rebinds,0);
  assert.equal(readConfigurationDraft(panel)[key],control.value);
  assert.equal(rebinds,1);
}

const tier = {dataset:{config:"service_tier"}, value:"default"};
const tierDraft = {chat_model:"gpt-4o", service_tier:"default", prompt:"New prompt"};
const tierPanel = {
  _draft:tierDraft,
  _configData:{config:{...tierDraft, prompt:"Saved prompt"}},
  shadowRoot:{querySelector:() => null, querySelectorAll:() => [tier]},
};
assert.deepEqual(readConfigurationPreview(tierPanel), {prompt:"New prompt"});
tier.value = "auto";
assert.deepEqual(readConfigurationPreview(tierPanel), {prompt:"New prompt", service_tier:"auto"});
assert.equal(tierPanel._draft, tierDraft);
assert.equal(tierDraft.service_tier, "default");

const savedRepair = {current_datetime_enabled:null};
const repairSwitch = {dataset:{config:"current_datetime_enabled", type:"boolean"}, checked:false};
const repairPanel = {
  _draft:{...savedRepair},
  _configData:{config:savedRepair, configuration_repair:{current_datetime_enabled:"must be a bool"}},
  shadowRoot:{querySelector:() => null, querySelectorAll:() => [repairSwitch]},
};
assert.deepEqual(readConfigurationPreview(repairPanel), {});
assert.deepEqual(readConfigurationDraft(repairPanel), savedRepair);
repairSwitch.checked = true;
assert.equal(applyConfigurationControl(repairPanel, repairSwitch).changed, true);
assert.deepEqual(readConfigurationPreview(repairPanel), {current_datetime_enabled:true});


let validityPrompts = 0;
const unfinishedNumber = {
  dataset:{memoryConfig:"memory_auto_retrieve_limit",type:"number"},
  validity:{badInput:true}, value:"", reportValidity(){validityPrompts++;}
};
const invalidSave = {
  _draft:{memory_auto_retrieve_limit:2},
  _selectedAgent:()=>({entry_id:"entry"}),
  shadowRoot:{querySelectorAll:()=>[unfinishedNumber]},
  _call(){assert.fail("Malformed native numbers must never be submitted");},
};
applyConfigurationControl(invalidSave, unfinishedNumber);
assert.equal(invalidSave._draft.memory_auto_retrieve_limit, "");
await saveConfiguration(invalidSave, {});
assert.equal(validityPrompts, 1);
unfinishedNumber.validity.badInput = false;
unfinishedNumber.value = "3";
assert.equal(applyConfigurationControl(invalidSave, unfinishedNumber).changed, true);
assert.equal(invalidSave._draft.memory_auto_retrieve_limit, 3);

for (const [key, parent, enabled, disabled] of [
  ["archive_session_timeout_minutes", "archive_enabled", true, false],
  ["conversation_timeout_minutes", "conversation_continuity", "device", "ha_default"],
]) {
  const control = {dataset:{config:key,type:"number"}, value:"10,1"};
  const config = {[key]:30, [parent]:enabled};
  const panel = {_configData:{config}, _draft:{...config,[key]:47}, shadowRoot:{
    getElementById:()=>control, querySelector:()=>null, querySelectorAll:()=>[control],
  }};
  assert.equal(applyConfigurationControl(panel, control).changed, true);
  assert.equal(panel._draft[key], "10,1");
  assert.equal(restoreDisabledTimeout(panel, parent), null);
  assert.deepEqual(readConfigurationPreview(panel), {[key]:"10,1"});
  readConfigurationDraft(panel);
  panel._draft[parent] = disabled;
  assert.equal(restoreDisabledTimeout(panel, parent), key);
  assert.equal(control.value, "47");
  assert.deepEqual(panel._draft, {[key]:47,[parent]:disabled});
  // Replacement and discarded drafts cannot inherit a previous assistant's edit.
  panel._draft = {[key]:"", [parent]:disabled};
  assert.equal(restoreDisabledTimeout(panel,parent), key);
  assert.equal(control.value, "30");
  assert.equal(panel._draft[key], 30);
}
