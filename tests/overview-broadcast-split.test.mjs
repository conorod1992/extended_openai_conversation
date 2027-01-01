import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";

const overview = await readFile(
  new URL("../custom_components/extended_openai_conversation_responses/frontend/overview-page-impl.js", import.meta.url),
  "utf8",
);
const broadcast = await readFile(
  new URL("../custom_components/extended_openai_conversation_responses/frontend/overview-broadcast.js", import.meta.url),
  "utf8",
);

assert.match(overview, /import\("\.\/overview-broadcast\.js"\)/);
assert.match(overview, /id="broadcast-card"/);
assert.match(overview, /Loading Broadcast…/);
assert.doesNotMatch(overview, /function broadcastMarkup/);
assert.doesNotMatch(overview, /function bindBroadcastControls/);
assert.doesNotMatch(overview, /const WS_BROADCAST/);
assert.doesNotMatch(overview, /\.broadcast-toggle-row\{/);

assert.match(broadcast, /const WS_BROADCAST/);
assert.match(broadcast, /function broadcastMarkup/);
assert.match(broadcast, /formatManagementTimestamp\(item\.created_at, panel\._hass\?\.config\?\.time_zone\)/);
assert.match(broadcast, /function bindBroadcastControls/);
assert.match(broadcast, /export function bindBroadcast/);
assert.match(broadcast, /panel\._viewKey\?\.\(\) !== "overview"/);


// Execute the real handler with a rejected module load, including stale views.
const bindSource = overview.slice(overview.indexOf("export function bindOverviewBroadcast"))
  .replace("export function", "function")
  .replace('import("./overview-broadcast.js")', 'Promise.reject(new Error("chunk unavailable"))');
const bindOverviewBroadcast = new Function(`${bindSource}; return bindOverviewBroadcast;`)();
const host = {innerHTML: "Loading Broadcast…"};
const panel = {
  shadowRoot: {querySelectorAll: () => [], querySelector: selector => selector === "#broadcast-card" ? host : null},
  _viewKey: () => "overview", _e: (text) => text,
};
const current = () => panel._viewKey() === "overview";
bindOverviewBroadcast(panel, Promise.resolve({}), current);
await new Promise((resolve) => setImmediate(resolve));
assert.match(host.innerHTML, /Unable to load Broadcast: chunk unavailable/);
host.innerHTML = "Other page";
panel._viewKey = () => "other";
bindOverviewBroadcast(panel, Promise.resolve({}), current);
await new Promise((resolve) => setImmediate(resolve));
assert.equal(host.innerHTML, "Other page");

// Exercise promotion without browser timers or importing the full composer.
const shortcutSource = overview.slice(overview.indexOf("export function watchBroadcastShortcut"),
  overview.indexOf("export function bindOverviewBroadcast")).replace("export function", "function");
for (const scenario of ["pending", "retired", "opened", "unsupported", "late", "late-error"]) {
  let resolveStatus, refresh, authenticated = true, promotions = 0, labels = 0;
  const card = {};
  const panel = {_hass:{callWS:request => {
    assert.equal(request.action, "status");
    return new Promise(resolve => { resolveStatus = resolve; });
  }}};
  const watch = new Function("watchLiveStatus", "stopLiveStatus", "captureAuthentication",
    "bindOverviewBroadcast", "updateBroadcastShortcut", `${shortcutSource}; return watchBroadcastShortcut;`)(
    (_, key, options) => { assert.equal(key, "broadcast"); refresh = options.refresh; },
    () => {}, () => () => authenticated, () => { promotions++; }, () => { labels++; });
  watch(panel, card, () => true, "broadcast");
  const open = card.openBroadcast;
  if (scenario.startsWith("late")) {
    // A slow initial read can still be unresolved at the first timed poll.
    const first = resolveStatus;
    const poll = refresh();
    resolveStatus({enabled:true, has_pending:false});
    await poll;
    first(scenario === "late" ? {enabled:false, has_pending:false} : Promise.reject(Error("stale")));
    await new Promise(resolve => setTimeout(resolve, 0));
    assert.equal(labels, 1, "late status cannot replace the fresh shortcut");
    assert.equal(promotions, 0, "a stale failure cannot start a full history read");
    continue;
  }
  if (scenario === "retired") authenticated = false;
  if (scenario === "opened") open();
  resolveStatus(scenario === "unsupported" ? {} : {enabled:true, has_pending:false});
  await Promise.resolve();
  if (scenario === "pending") {
    const poll = refresh();
    resolveStatus({enabled:true, has_pending:true});
    await poll;
  }
  open();
  assert.equal(promotions, scenario === "retired" ? 0 : 1, scenario);
  assert.equal(labels, scenario === "pending" ? 1 : 0, scenario);
}
