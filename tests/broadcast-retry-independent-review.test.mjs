import assert from "node:assert/strict";
import test from "node:test";

import {bindBroadcast} from "../custom_components/extended_openai_conversation_responses/frontend/overview-broadcast.js";

const target = "assist_satellite.kitchen";
const token = `${"a".repeat(32)}:100000`;

async function composer(send) {
  const controls = new Map();
  const control = selector => {
    if (!controls.has(selector)) controls.set(selector, {
      value:"", disabled:false, innerHTML:"", dataset:{},
      addEventListener(name, listener) { this[name] = listener; },
    });
    return controls.get(selector);
  };
  for (const selector of ["#broadcast-card", "#broadcast-message", "#broadcast-send", "#broadcast-retry-unchanged"]) control(selector);
  control("#broadcast-message").value = "Dinner";
  const snapshot = {enabled:true, can_manage:true, retry_token:token,
    catalog:{satellites:[{id:target, name:"Kitchen"}]}, history:[], pending:[]};
  const confirmations = [];
  const connection = {user:{id:"owner"}, callWS:async request => request.action === "snapshot" ? snapshot : send(request)};
  const panel = {
    hass:connection, _hass:connection, _broadcastMessage:"Dinner", _broadcastWholeHome:true,
    _e:String, _titleCase:String, _viewKey:() => "overview", _eocAuthenticationGeneration:0,
    shadowRoot:{querySelector:selector => controls.get(selector) || null, querySelectorAll:() => []},
    _toast() {}, _confirm:async (...args) => { confirmations.push(args); return false; },
  };
  await bindBroadcast(panel, Promise.resolve(snapshot));
  const click = async (selector = "#broadcast-send") => {
    const button = control(selector);
    await button.click({currentTarget:button});
  };
  return {panel, click, confirmations, snapshot};
}

test("an unchanged retry recovers the original admission while Broadcast is off", async () => {
  const requests = [];
  const {panel, click, snapshot} = await composer(async request => {
    requests.push(request);
    if (requests.length === 1) throw Error("acknowledgement lost");
    return {id:"admitted", targets:[target]};
  });
  await click();
  snapshot.enabled = false;
  snapshot.catalog.satellites = [];
  panel._broadcastMessage = "Edited draft";
  await bindBroadcast(panel, Promise.resolve(snapshot));
  const button = panel.shadowRoot.querySelector("#broadcast-retry-unchanged");
  assert.match(panel.shadowRoot.querySelector("#broadcast-card").innerHTML,
    /id="broadcast-retry-unchanged"[^>]*>Retry unchanged/);
  assert.equal(button.disabled, false);
  await click("#broadcast-retry-unchanged");
  assert.deepEqual(requests[1], requests[0]);
  assert.equal(panel._broadcastAttempt, null);
  assert.equal(panel._broadcastMessage, "Edited draft");
});

test("an authoritative retry rejection cannot erase an earlier uncertain admission", async () => {
  const requests = [];
  const {panel, click, confirmations} = await composer(async request => {
    requests.push(request);
    if (requests.length === 1) throw Error("acknowledgement lost after admission");
    if (requests.length === 2) throw {code:"invalid_request", message:"Caller no longer has control permission"};
    return {id:"accidental-repeat", targets:[target]};
  });

  await click();
  const original = panel._broadcastAttempt;
  await click();
  assert.equal(requests[1].operation_id, requests[0].operation_id, "the retry uses the original operation identity");
  assert.equal(panel._broadcastAttempt, original, "a rejected retry does not settle the original lost acknowledgement");

  await click();
  assert.equal(confirmations.length, 1, "sending as a new operation requires explicit intent");
  assert.equal(requests.length, 2, "declining confirmation must not send an intentional repeat");
});

test("refreshing a snapshot cannot replace an uncertain operation's identity", async () => {
  const requests = [];
  const {panel, click, snapshot} = await composer(async request => {
    requests.push(request);
    throw Error("connection lost");
  });
  await click();
  snapshot.retry_token = `${"b".repeat(32)}:200000`;
  await bindBroadcast(panel, Promise.resolve(snapshot));
  await click();
  assert.equal(requests.length, 2);
  assert.equal(requests[1].operation_id, requests[0].operation_id);
  assert.deepEqual(requests[1], requests[0]);
});

test("a malformed acknowledgement remains bound to the original retry identity", async () => {
  const requests = [];
  const {panel, click} = await composer(async request => {
    requests.push(request);
    return requests.length === 1 ? {status:"queued"} : {id:"first-admission", targets:[target]};
  });
  await click();
  assert.equal(panel._broadcastMessage, "Dinner");
  await click();
  assert.equal(requests[1].operation_id, requests[0].operation_id);
  assert.equal(panel._broadcastMessage, "");
  assert.equal(panel._broadcastAttempt, null);
});

test("an authentication round trip cannot silently turn an uncertain retry into a new send", async () => {
  const requests = [];
  const {panel, click, confirmations} = await composer(async request => {
    requests.push(request);
    throw Error("acknowledgement lost after admission");
  });
  await click();
  // Management keeps authored drafts through a temporary owner transition.
  // Returning to the original user establishes a new authentication lifetime.
  panel._eocAuthenticationGeneration = 2;
  await click();

  assert.equal(confirmations.length, 1);
  assert.equal(requests.length, 1, "declining a new send preserves the original ambiguity");
  assert.equal(panel._broadcastMessage, "Dinner");
});

test("a late admitted result across an authentication round trip cannot rearm the retained message", async () => {
  const requests = [];
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  const {panel, click, confirmations} = await composer(async request => {
    requests.push(request);
    return pending;
  });
  const sending = click();
  for (let turn = 0; turn < 10 && !requests.length; turn++) await Promise.resolve();
  assert.equal(requests.length, 1);
  const original = panel._broadcastAttempt;
  panel.hass.user.id = "other";
  panel._eocAuthenticationGeneration = 1;
  panel.hass.user.id = "owner";
  panel._eocAuthenticationGeneration = 2;
  release({id:"admitted-before-account-change", targets:[target]});
  await sending;
  assert.equal(panel._broadcastMessage, "Dinner", "old authentication cannot retire the retained authoring draft");
  await click();
  assert.equal(confirmations.length, 1, "the retained message needs explicit new-send intent after its old admission");
  assert.equal(requests.length, 1, "declining must not repeat the spoken announcement");
  assert.equal(panel._broadcastAttempt.payload.message, original.payload.message);
});

test("a first send from an idle page obtains its own current server retry window", async () => {
  const requests = [];
  const {panel, click} = await composer(async request => {
    requests.push(request);
    return {id:"fresh-admission", targets:[target]};
  });
  const fresh = `${"b".repeat(32)}:200000`;
  const send = panel._hass.callWS;
  let reads = 0;
  panel._hass.callWS = request => {
    if (request.action === "snapshot") { reads++; return {retry_token:fresh}; }
    return send(request);
  };
  await click();
  assert.equal(reads, 2, "new admission refreshes its token, then committed presentation refreshes history");
  assert.equal(requests.length, 1);
  assert.ok(requests[0].operation_id.startsWith(`${fresh}:`), "the page's original token must not authorize a fresh send");
});

for (const fault of ["offline", "missing token", "edited while reading"]) {
  test(`a fresh Broadcast cannot dispatch after ${fault}`, async () => {
    const requests = [];
    const {panel, click} = await composer(async request => {
      requests.push(request);
      return {id:"unexpected", targets:[target]};
    });
    const send = panel._hass.callWS;
    panel._hass.callWS = async request => {
      if (request.action !== "snapshot") return send(request);
      if (fault === "offline") throw Error("Snapshot unavailable");
      if (fault === "edited while reading") panel._broadcastDraftRevision = 1;
      return fault === "missing token" ? {} : {retry_token:token};
    };
    await click();
    assert.equal(requests.length, 0, "no mutation was dispatched");
    assert.equal(panel._broadcastMessage, "Dinner");
    assert.ok(!panel._broadcastAttempt, "a read failure cannot fabricate an uncertain admission");
  });
}

test("a rejected preparation read for a confirmed new send cannot settle its predecessor", async () => {
  const requests = [];
  const {panel, click} = await composer(async request => {
    requests.push(request);
    throw Error("Original admission reply lost");
  });
  await click();
  const original = panel._broadcastAttempt;
  panel._broadcastMessage = "Changed message";
  panel._broadcastDraftRevision = 1;
  panel._confirm = async () => true;
  const send = panel._hass.callWS;
  panel._hass.callWS = request => {
    if (request.action === "snapshot") throw {code:"invalid_request", message:"Read refused"};
    return send(request);
  };
  await click();
  assert.equal(panel._broadcastAttempt, original);
  assert.equal(original.uncertain, true);
  assert.equal(requests.length, 1, "preparing new intent neither sends it nor certifies the earlier admission");
});


test("a failed Broadcast refresh preserves the composer and leaves recovery available", async () => {
  const {panel, click, snapshot} = await composer(async () => { throw Error("lost acknowledgement"); });
  await click();
  const attempt = panel._broadcastAttempt;
  const host = panel.shadowRoot.querySelector("#broadcast-card");
  const notice = {hidden:true};
  host.querySelector = selector => selector === "[data-broadcast-load-error]" ? notice : null;
  const previousMarkup = host.innerHTML;
  await bindBroadcast(panel, Promise.reject(Error("temporarily unavailable")));
  assert.equal(host.innerHTML, previousMarkup);
  assert.equal(panel._broadcastMessage, "Dinner");
  assert.equal(panel._broadcastAttempt, attempt);
  assert.equal(notice.hidden, false);
  assert.match(notice.textContent, /temporarily unavailable/);
  await bindBroadcast(panel, Promise.resolve(snapshot));
  assert.match(host.innerHTML, /id="broadcast-send"/);
});

test("pending Broadcasts do not displace completed history", async () => {
  const {panel, snapshot} = await composer(async () => {});
  const item = (id, message) => ({id, message, created_at:"2026-01-01T00:00:00Z", deliveries:{}});
  snapshot.pending = Array.from({length:12}, (_, i) => item(`pending-${i}`, `Pending message ${i}`));
  snapshot.history = [snapshot.pending[0], item("completed-1", "Completed announcement")];
  await bindBroadcast(panel, Promise.resolve(snapshot));
  const markup = panel.shadowRoot.querySelector("#broadcast-card").innerHTML;
  assert.match(markup, /Pending message 11/);
  assert.match(markup, /Recent broadcasts[\s\S]*Completed announcement/);
  assert.equal(markup.match(/Pending message 0</g)?.length, 1);
});


test("the first failed Broadcast read offers a working retry", async () => {
  const {panel, snapshot} = await composer(async () => {});
  const host = panel.shadowRoot.querySelector("#broadcast-card");
  delete panel._eocBroadcastSnapshotIsCurrent;
  const notice = {};
  const retry = {addEventListener(name, listener) { this[name] = listener; }};
  host.querySelector = selector => {
    if (!host.innerHTML.includes("Refresh Broadcast")) return null;
    return selector === "#broadcast-refresh" ? retry : notice;
  };
  host.innerHTML = "Loading Broadcast";
  await bindBroadcast(panel, Promise.reject(Error("connection failed")));
  assert.match(host.innerHTML, /id="broadcast-refresh"/);
  assert.match(notice.textContent, /connection failed/);
  assert.equal(await retry.click(), snapshot);
  assert.match(host.innerHTML, /id="broadcast-message"/);
  assert.equal(panel._eocBroadcastSnapshot, snapshot);
});
