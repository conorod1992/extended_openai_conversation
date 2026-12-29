import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const chunks=[];for await(const chunk of process.stdin)chunks.push(chunk);
const result=JSON.parse(Buffer.concat(chunks).toString('utf8'));
const rule=result.rules[0];
const node={dataset:{ruleKey:rule.id},querySelector:()=>null,querySelectorAll:()=>[],matches:()=>true,nextElementSibling:null};
const handlers={};
const list={dataset:{},children:[node],firstElementChild:node,querySelector:()=>null,querySelectorAll:selector=>selector==='[data-rule-key]'?[node]:[],addEventListener:(event,handler)=>{handlers[event]=handler;}};
const toggle={dataset:{id:rule.id},checked:false,disabled:false,matches:selector=>selector==='.rule-enabled'};
const root={contains:control=>[list,node,toggle].includes(control),querySelector:selector=>selector==='.rule-list'?list:null,querySelectorAll:()=>[],addEventListener:()=>{}};
let sent;
const panel={shadowRoot:root,_result:result,_call:async(section,action,payload)=>{assert.equal(section,'request_rules');assert.equal(action,'update');sent=payload;return {};},_toast:()=>{}};
// Production helpers share a chunk with the panel custom element.
globalThis.HTMLElement = class {};
globalThis.Element = class {replaceChildren() {}};
globalThis.customElements = {get: () => HTMLElement};
const {bindRequestRules}=await import(pathToFileURL(process.argv[2]).href);
// The checkbox works before the browser's idle editor preload runs.
globalThis.requestIdleCallback=()=>{};
bindRequestRules(panel);
await handlers.change({target:toggle});
assert.ok(sent);
process.stdout.write(JSON.stringify(sent));


