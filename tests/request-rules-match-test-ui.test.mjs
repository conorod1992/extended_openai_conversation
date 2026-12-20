import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";

import {
  formatRequestRuleMatchResult,
  renderRequestRuleMatchTester,
  REQUEST_RULE_MATCH_MAX_CHARS,
} from "../custom_components/extended_openai_conversation_responses/frontend/request-rules-match-test-ui.js";

const panel = {
  _e: (value) => String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;"),
};

const tester = renderRequestRuleMatchTester();
assert.equal(REQUEST_RULE_MATCH_MAX_CHARS, 2048);
assert.match(tester, /Preview rule match \(safe\)/);
assert.match(tester, /Safe preview — nothing executes/);
assert.match(tester, /using the real matcher/);
assert.match(tester, /No Home Assistant action runs/);
assert.match(tester, /AI provider is not called/i);
assert.match(tester, /maxlength="2048"/);
assert.match(tester, /256 words/);
assert.match(tester, /id="rule-match-test"/);
assert.match(tester, />Preview match</);
assert.doesNotMatch(tester, /Process request/);

const noMatch = formatRequestRuleMatchResult(panel, {matched:false});
assert.match(noMatch, /No Request Rule matched/);
assert.match(noMatch, /processing would continue normally/);
assert.match(noMatch, /original request could reach the AI provider/);

const localMatch = formatRequestRuleMatchResult(panel, {
  matched:true,
  rule:{name:"Kitchen <night>",match_type:"sentence_pattern",action_type:"local_action"},
  matched_phrase:"good night {room}",
  fuzzy:false,
  score:100,
  captured_values:{room:"kitchen"},
  would_do:{type:"local_action",action_count:2,consumed:true,provider_input:"none"},
});
assert.match(localMatch, /Matched: Kitchen &lt;night&gt;/);
assert.match(localMatch, /Sentence pattern/);
assert.match(localMatch, /room → kitchen/);
assert.match(localMatch, /Configured: 2 local actions/);
assert.match(localMatch, /command would be consumed locally/);

const continued = formatRequestRuleMatchResult(panel, {
  matched:true,rule:{name:"Battery",match_type:"equals",action_type:"local_action"},
  matched_phrase:"battery",fuzzy:false,score:100,captured_values:{},
  skipped_conditions:[{name:"Earlier rule",reason:"conditions_false"}],
  would_do:{type:"local_action",action_count:1,consumed:false,provider_input:"original",functions:[{name:"get_battery"}]},
});
assert.match(continued, /get_battery/);
assert.match(continued, /After success, AI would handle the selected input/);
assert.match(continued, /Earlier rule: Only when conditions were false/);

const broadRouting = formatRequestRuleMatchResult(panel, {
  matched:true,
  rule:{name:"Think carefully",match_type:"starts_with",action_type:"model_routing"},
  matched_phrase:"think carefully",
  fuzzy:false,
  score:100,
  captured_values:{},
  would_do:{type:"model_routing",reset:false,model:"gpt-5",reasoning_effort:"high",scope:"conversation",consumed:false,provider_input:"original"},
});
assert.match(broadRouting, /model gpt-5 and high reasoning/);
assert.match(broadRouting, /send the selected AI input/);
assert.match(broadRouting, /this request and later requests in this conversation/);

const exactRouting = formatRequestRuleMatchResult(panel, {
  matched:true,
  rule:{name:"Use Astra",match_type:"equals",action_type:"model_routing"},
  matched_phrase:"use astra",
  fuzzy:false,
  score:100,
  captured_values:{},
  would_do:{type:"model_routing",reset:false,model:"gpt-6-astra",reasoning_effort:"max",scope:"conversation",consumed:true,provider_input:"none"},
});
assert.match(exactRouting, /consume this command locally/);

const requestReset = formatRequestRuleMatchResult(panel, {
  matched:true,
  rule:{name:"Default just this",match_type:"starts_with",action_type:"model_routing"},
  matched_phrase:"default just this",
  fuzzy:false,
  score:100,
  captured_values:{},
  would_do:{type:"model_routing",reset:true,model:null,reasoning_effort:null,scope:"request",consumed:false,provider_input:"original"},
});
assert.match(requestReset, /configured model settings for this request only/);
assert.match(requestReset, /Saved settings apply again on the next request/);

const source = await readFile(
  new URL("../custom_components/extended_openai_conversation_responses/frontend/request-rules-match-test-ui.js", import.meta.url),
  "utf8",
);
assert.match(source, /panel\._call\("request_rules", "test_match", \{text\}\)/);
assert.doesNotMatch(source, /"process"/);

const conditional = formatRequestRuleMatchResult(panel, {
  matched:true, conditional:true,
  execution:{status:"unchecked", diagnostics:["Service test.<missing> is currently unavailable."]},
  rule:{name:"Local <possible>",match_type:"equals",action_type:"local_action"},
  matched_rules:[
    {rule:{name:"Local <possible>"},status:"conditional",ai_input:{conditional:true,mode:"capture",capture:"question",provider_input:"what <next>"}},
  ],
  would_do:{type:"local_action",action_count:1,conditional:true,consumed:null,provider_input:"conditional",functions:[{name:"battery"}]},
});
assert.match(conditional, /Matched: Local &lt;possible&gt;/);
assert.match(conditional, /Execution readiness/);
assert.match(conditional, /Service test.&lt;missing&gt; is currently unavailable/);
assert.match(conditional, /Possible AI input/);
assert.match(conditional, /question → what &lt;next&gt;/);
assert.match(conditional, /including battery/);
assert.match(conditional, /Actions may stop or fail/);

const terminal = formatRequestRuleMatchResult(panel, {
  matched:true,rule:{name:"First",match_type:"equals",action_type:"local_action"},
  matched_rules:[{rule:{name:"First"},status:"stopped",ai_input:null}],
  would_do:{type:"local_action",action_count:1,terminal:true,consumed:true,provider_input:"none"},
});
assert.match(terminal, /Matched: First/);
assert.match(terminal, /command would be consumed locally/);
assert.doesNotMatch(terminal, /AI input|Second/);

for (const type of ["local_action", "model_routing"]) {
  const repair = formatRequestRuleMatchResult(panel, {
    matched:true,rule:{name:"Legacy rule",match_type:"equals",action_type:type},
    execution:{status:"blocked",diagnostics:["This rule needs repair."]},
    would_do:{type,action_count:0,terminal:true,consumed:true,needs_repair:true,provider_input:"none"},
  });
  assert.match(repair, /needs repair/);
  assert.match(repair, /request would stop here/);
}


const restricted = {
  matched:true, rule:{name:"Local", action_type:"local_action"},
  would_do:{conditional:true, request_skips:["function_tools","<unknown>"]},
  matched_rules:[{ai_input:{conditional:true, provider_input:"hello"}}],
};
const possible = formatRequestRuleMatchResult(panel, restricted);
assert.match(possible, /Skipped if sent to AI/);
assert.match(possible, /Function Tools/);
assert.doesNotMatch(possible, /unknown/);
for (const change of [{matched_rules:[]}, {execution:{status:"blocked", diagnostics:[]}}]) {
  assert.doesNotMatch(formatRequestRuleMatchResult(panel, {...restricted, ...change}), /Function Tools/);
}
