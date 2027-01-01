import {bindOverview} from "../custom_components/extended_openai_conversation_responses/frontend/overview-page-impl.js";
import assert from "node:assert/strict";
import {watchLiveStatus, stopLiveStatus} from "../custom_components/extended_openai_conversation_responses/frontend/management-live-status.js";
import {bindOwnedEvent} from "../custom_components/extended_openai_conversation_responses/frontend/management-owned-events.js";
import {hasPendingBroadcast, watchBroadcastStatus} from "../custom_components/extended_openai_conversation_responses/frontend/overview-broadcast.js";
import {ensureRequestRuleTranslations} from "../custom_components/extended_openai_conversation_responses/frontend/request-rules-ui-impl.js";

const target = new EventTarget();
let calls = 0;
for (let i=0;i<10;i++) bindOwnedEvent(target, "click", "assistant-actions", () => calls++);
target.dispatchEvent(new Event("click"));
assert.equal(calls,1);
target.addEventListener("click",()=>calls++);
bindOwnedEvent(target,"click","assistant-actions",()=>calls+=10);
target.dispatchEvent(new Event("click"));
assert.equal(calls,12);

const native = {hass:null};
let loads=0;
const translated = key => `Translated ${key}`;
const translationPanel = {_hass:{language:"en",connection:{},loadFragmentTranslation:async fragment => {assert.equal(fragment,"config");loads++;return translated;}},shadowRoot:{querySelectorAll:()=>[native]}};
await Promise.all([ensureRequestRuleTranslations(translationPanel),ensureRequestRuleTranslations(translationPanel)]);
assert.equal(loads,1);
assert.equal(native.hass.localize,translated);
translationPanel._hass={...translationPanel._hass,language:"de"};
await ensureRequestRuleTranslations(translationPanel);
assert.equal(loads,2);

const timers=new Map();let serial=0;
const realSet=globalThis.setTimeout, realClear=globalThis.clearTimeout;
globalThis.setTimeout=callback=>{timers.set(++serial,callback);return serial;};
globalThis.clearTimeout=id=>timers.delete(id);
const panel={_agentId:"a",_data:{entry_id:"e"},isConnected:true,_viewKey:()=>"overview"};
let reads=0, release;
try {
  const options={view:"overview",delay:1000,refresh:async current=>{reads++;await new Promise(resolve=>release=()=>{assert.equal(current(),false);resolve();});}};
  watchLiveStatus(panel,"broadcast",options);
  watchLiveStatus(panel,"broadcast",options);
  assert.equal(timers.size,1);
  const callback=timers.values().next().value;timers.clear();
  const pending=callback();
  assert.equal(reads,1);
  stopLiveStatus(panel);
  watchLiveStatus(panel,"broadcast",{view:"overview",delay:1000,refresh:async()=>reads++});
  release();await pending;
  assert.equal(timers.size,1);
  stopLiveStatus(panel);
  assert.equal(timers.size,0);
  watchLiveStatus(panel,"bounded",{view:"overview",delay:1000,maxRefreshes:2,refresh:async()=>reads++});
  for(let i=0;i<2;i++){const next=timers.values().next().value;timers.clear();await next();}
  assert.equal(timers.size,0);
  watchLiveStatus(panel,"route",{view:"overview",delay:1000,refresh:async()=>reads++});
  panel._agentId="b";
  const next=timers.values().next().value;timers.clear();await next();
  assert.equal(reads,3);
  assert.equal(timers.size,0);
} finally {stopLiveStatus(panel);globalThis.setTimeout=realSet;globalThis.clearTimeout=realClear;}
assert.equal(hasPendingBroadcast({history:[{deliveries:{speaker:{status:"waiting_idle"}}}]}),true);
assert.equal(hasPendingBroadcast({history:[{deliveries:{speaker:{status:"delivered"}}}]}),false);
assert.equal(hasPendingBroadcast({history:[{deliveries:{speaker:{status:"failed"}}}]}),false);

{
  const due = new Map();
  const realNow = Date.now;
  const realDocument = globalThis.document;
  let now = 0;
  globalThis.setTimeout = (callback, delay) => {
    due.set(++serial, {callback, delay});
    return serial;
  };
  globalThis.clearTimeout = id => due.delete(id);
  Date.now = () => now;
  const overview = {_viewKey:()=>"overview", isConnected:true};
  const pending = id => ({id, deliveries:{speaker:{status:"delivering"}}});
  let snapshot = {pending:[pending("long")]};
  let broadcastReads = 0;
  const refresh = async () => { broadcastReads++; return snapshot; };
  const advance = async target => {
    while (now < target) {
      assert.equal(due.size, 1);
      const {callback, delay} = due.values().next().value;
      due.clear();
      now += delay;
      await callback();
    }
  };
  try {
    watchBroadcastStatus(overview, snapshot, refresh);
    // Wait a maximum queue TTL and announcement interval.
    await advance((3600 + 632) * 1000);
    assert.equal(due.size, 1);
    // A fresh admission observed by the existing watcher renews its budget.
    snapshot = {pending:[pending("overlap")]};
    await advance(now + 1);
    await advance(now + 3600 * 1000);
    assert.equal(due.size, 1);
    snapshot = {pending:[]};
    await advance(now + 1);
    assert.equal(due.values().next().value.delay, 20000);
    globalThis.document = {hidden:true};
    const readsWhileHidden = broadcastReads;
    await advance(now + 1);
    assert.equal(broadcastReads, readsWhileHidden);
    globalThis.document = {hidden:false};
    snapshot = {pending:[pending("external")]};
    await advance(now + 1);
    assert.equal(broadcastReads, readsWhileHidden + 1);
    assert.equal(due.values().next().value.delay, 1000);
  } finally {
    stopLiveStatus(overview);
    Date.now = realNow;
    if (realDocument === undefined) delete globalThis.document;
    else globalThis.document = realDocument;
    globalThis.setTimeout = realSet;
    globalThis.clearTimeout = realClear;
  }
}

// An accepted manual refresh can replace a minute-long watch with an imminent
// start or expiry. Unrelated detail renders must leave the new timer alone.
{
  const savedDocument = globalThis.document;
  const savedNow = Date.now;
  const due = new Map();
  const view = {...panel, _selectedAgent:()=>true, _result:{agent:{}},
    shadowRoot:{querySelectorAll:()=>[], querySelector:()=>null}};
  let now = 0;
  let calls = 0;
  const render = async guest => {
    view._result.agent.guest_mode = guest;
    bindOverview(view, async (host, kind, options) => {
      assert.equal(host, view);
      assert.equal(kind, "guest_mode");
      assert.deepEqual(options, {live:true});
      calls++;
    });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(due.size, 1);
    return due.values().next().value;
  };
  try {
    globalThis.document = new EventTarget();
    Date.now = () => now;
    globalThis.setTimeout = (tick, delay) => {
      due.set(++serial, {tick, delay});
      return serial;
    };
    globalThis.clearTimeout = id => due.delete(id);
    for (const scheduled of [true, false]) {
      const idle = await render({});
      assert.equal(idle.delay, 60000);
      const guest = {scheduled, currently_active:!scheduled, [scheduled ? "active_from" : "active_until"]:new Date(now + 5000).toISOString()};
      const next = await render(guest);
      assert.equal(next.delay, 5200);
      assert.equal(await render(guest), next);
      now += next.delay;
      due.clear();
      document.hidden = !scheduled;
      await next.tick();
      if (document.hidden) {
        assert.equal(calls, 1);
        document.hidden = false;
        document.dispatchEvent(new Event("visibilitychange"));
        await new Promise(resolve => setImmediate(resolve));
      }
      assert.equal(calls, scheduled ? 1 : 2);
    }
    // A routine refresh can begin before expiry and deliver its old snapshot
    // afterwards. This still needs one prompt check on the far side of expiry.
    const expiry = now + 60500;
    const before = await render({currently_active:true, active_until:new Date(expiry).toISOString()});
    assert.equal(before.delay, 60000);
    now += before.delay;
    due.clear();
    const inFlight = before.tick();
    now = expiry + 100;
    await inFlight;
    const after = due.values().next().value;
    assert.equal(after.delay, 200);
    now += after.delay;
    due.clear();
    await after.tick();
    assert.equal(due.values().next().value.delay, 60000);

    const late = await render({scheduled:true, active_from:new Date(now - 1000).toISOString()});
    assert.equal(late.delay, 200);
    due.clear();
    await late.tick();
    assert.equal(due.size, 1);
    assert.equal(due.values().next().value.delay, 60000);
  } finally {
    stopLiveStatus(view);
    Date.now = savedNow;
    globalThis.setTimeout = realSet;
    globalThis.clearTimeout = realClear;
    if (savedDocument === undefined) delete globalThis.document;
    else globalThis.document = savedDocument;
  }
}
