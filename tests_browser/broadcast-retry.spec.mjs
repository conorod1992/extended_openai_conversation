import {expect, test} from "@playwright/test";
import {fixtureUrl, trackPageErrors, expectHarnessClean, acceptConfirmation} from "./browser-helpers.mjs";

test("Broadcast completes on admission and a delayed refresh keeps the next draft", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("overview", "&bundle=1"));
  const panel = page.locator("extended-openai-management-panel");
  await panel.locator("#broadcast-enabled").check();
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    let admitted = false;
    host.hass.callWS = async message => {
      if (!message.type.endsWith("/broadcast")) return call(message);
      if (message.action === "send") {
        admitted = true;
        return {id:"admission", targets:message.entity_ids};
      }
      if (message.action !== "snapshot") return call(message);
      if (admitted) await new Promise(resolve => { window.releaseBroadcastHistory = resolve; });
      return {enabled:true, can_manage:true, retry_token:`${"a".repeat(32)}:1234`,
        catalog:{satellites:[{id:"assist_satellite.kitchen", name:"Kitchen"}], areas:[]}, history:[], pending:[]};
    };
  });
  await panel.getByRole("button", {name:"Refresh Overview", exact:true}).click();
  await panel.locator('[data-broadcast-entity="assist_satellite.kitchen"]').check();
  const composer = panel.locator("#broadcast-message");
  await composer.fill("First announcement");
  await panel.locator("#broadcast-send").click();
  await expect.poll(() => page.evaluate(() => Boolean(window.releaseBroadcastHistory))).toBe(true);
  await expect(panel.locator("#toast")).toContainText("Broadcast queued");
  await expect(panel.locator("#broadcast-send")).toBeEnabled();
  await expect(composer).toHaveValue("");
  await composer.fill("Next announcement");
  await composer.evaluate(node => { node.focus(); node.setSelectionRange(4, 4); });
  const epoch = await panel.evaluate(host => host._eocBroadcastEpoch);
  await page.evaluate(() => window.releaseBroadcastHistory());
  await expect.poll(() => panel.evaluate(host => host._eocBroadcastEpoch)).toBeGreaterThan(epoch);
  await expect(composer).toHaveValue("Next announcement");
  await expect(composer).toBeFocused();
  expect(await composer.evaluate(node => node.selectionStart)).toBe(4);
  await expectHarnessClean(page, errors);
});

for (const changed of [false, true]) test(`Broadcast retains an uncertain operation across refresh and ${changed ? "requires a new-send confirmation for edits" : "retries the same admission"}`, async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("overview"));
  const panel = page.locator("extended-openai-management-panel");
  await panel.locator("#broadcast-enabled").check();
  await expect(panel.locator(".broadcast-history")).toBeVisible();
  await panel.evaluate(host => {
    const original = host._hass.callWS.bind(host._hass);
    host._retryRequests = [];
    host._retryAdmissions = new Map();
    host._retrySnapshotReads = 0;
    host._hass.callWS = async request => {
      if (!request.type?.endsWith("/broadcast")) return original(request);
      if (request.action === "snapshot") return {enabled:true, can_manage:true, retry_token:`${"a".repeat(32)}:${1234 + ++host._retrySnapshotReads}`, catalog:{satellites:[{id:"assist_satellite.kitchen", name:"Kitchen", state:"idle"}], areas:[]}, history:[], pending:[]};
      if (request.action === "send") {
        host._retryRequests.push(request);
        if (host._retryAdmissions.has(request.operation_id)) return host._retryAdmissions.get(request.operation_id);
        const result = {id:`admission-${host._retryAdmissions.size + 1}`, targets:request.entity_ids};
        host._retryAdmissions.set(request.operation_id, result);
        if (host._retryRequests.length === 1) throw {code:"unknown_error", message:"Connection lost after admission"};
        return result;
      }
      return original(request);
    };
  });
  await panel.getByRole("button", {name:"Refresh Overview", exact:true}).click();
  await panel.locator('[data-broadcast-entity="assist_satellite.kitchen"]').check();
  await panel.locator("#broadcast-message").fill("Dinner");
  await panel.locator("#broadcast-send").click();
  await expect(panel.locator("#broadcast-message")).toHaveValue("Dinner");
  await expect(panel.locator("#broadcast-retry-status")).toBeVisible();
  await expect(panel.locator("#broadcast-retry-status")).toContainText("Sending as new can repeat");
  expect(await panel.evaluate(host => host._retryRequests[0].operation_id.split(":")[1])).toBe("1236");
  await panel.getByRole("button", {name:"Refresh Overview", exact:true}).click();
  await expect(panel.locator("#broadcast-retry-status")).toBeVisible();
  if (changed) await panel.locator("#broadcast-message").fill("New message");
  await panel.locator("#broadcast-send").click();
  if (changed) {
    await expect(panel.locator("#confirm-message")).toContainText("may already have been queued");
    expect(await panel.evaluate(host => host._retryRequests.length)).toBe(1);
    await acceptConfirmation(panel);
  }
  await expect(panel.locator("#broadcast-message")).toHaveValue("");
  await expect(panel.locator("#broadcast-retry-status")).toBeHidden();
  const state = await panel.evaluate(host => ({ids:host._retryRequests.map(request => request.operation_id), admissions:host._retryAdmissions.size, attempt:host._broadcastAttempt}));
  expect(state.ids).toHaveLength(2);
  expect(state.ids.every(id => typeof id === "string" && id.length > 60)).toBe(true);
  expect(state.ids[0] === state.ids[1]).toBe(!changed);
  expect(state.admissions).toBe(changed ? 2 : 1);
  expect(state.attempt).toBe(null);
  await expectHarnessClean(page, errors);
});

for (const bundled of [false, true]) test(`Broadcast retains admitted send ownership across account changes (${bundled ? "bundle" : "source"})`, async ({page}) => {
  const errors = trackPageErrors(page);
  for (const whileAway of [false, true]) {
    await page.goto(fixtureUrl("overview", bundled ? "&bundle=1" : ""));
    const panel = page.locator("extended-openai-management-panel");
    await panel.locator("#broadcast-enabled").check();
    await expect(panel.locator("#broadcast-message")).toBeVisible();
    await panel.evaluate(host => {
      host.hass = {...host.hass, user:{id:"broadcast-owner", is_admin:true}};
      const original = host.hass.callWS.bind(host.hass);
      window.heldBroadcast = {owner:host.hass.user.id, sends:0};
      host.hass.callWS = async request => {
        if (!request.type?.endsWith("/broadcast")) return original(request);
        if (request.action === "snapshot") return {enabled:true, can_manage:true, retry_token:`${"a".repeat(32)}:1234`, catalog:{satellites:[{id:"assist_satellite.kitchen", name:"Kitchen"}], areas:[]}, history:[], pending:[]};
        if (request.action !== "send") return original(request);
        heldBroadcast.sends++;
        return new Promise(resolve => { heldBroadcast.finish = () => resolve({id:"held-admission", targets:request.entity_ids}); });
      };
    });
    await panel.getByRole("button", {name:"Refresh Overview", exact:true}).click();
    await panel.locator('[data-broadcast-entity="assist_satellite.kitchen"]').check();
    await panel.locator("#broadcast-message").fill("Retained admitted announcement");
    await panel.locator("#broadcast-send").click();
    await expect.poll(() => page.evaluate(() => heldBroadcast.sends)).toBe(1);
    await panel.evaluate(host => { host.hass.user.id = "different-account"; host.hass = host.hass; });
    await expect(panel.locator("#broadcast-message")).toHaveCount(0);
    if (whileAway) {
      await page.evaluate(() => heldBroadcast.finish());
      await expect.poll(() => panel.evaluate(host => host._broadcastSending)).toBe(false);
    }
    await panel.evaluate(host => { host.hass.user.id = heldBroadcast.owner; host.hass = host.hass; });
    if (!whileAway) await page.evaluate(() => heldBroadcast.finish());
    await expect.poll(() => panel.evaluate(host => host._broadcastSending)).toBe(false);
    // Account changes retire cached catalogues. An authoritative refresh makes
    // the retained composer actionable without replacing its operation owner.
    await panel.getByRole("button", {name:"Refresh Overview", exact:true}).click();
    await expect(panel.locator("#broadcast-send")).toBeEnabled();
    await expect(panel.locator("#broadcast-message")).toHaveValue("Retained admitted announcement");
    await panel.locator("#broadcast-send").click();
    await expect(panel.locator("#confirm-message")).toContainText("may already have been queued");
    await panel.locator("#confirm-cancel").click();
    await expect(panel.locator("#broadcast-retry-status")).toBeVisible();
    expect(await page.evaluate(() => heldBroadcast.sends)).toBe(1);
  }
  await expectHarnessClean(page, errors);
});


for (const bundled of [false, true]) test(`Built-in Broadcast setting persists independently (${bundled ? "bundle" : "source"})`, async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("overview", bundled ? "&bundle=1" : ""));
  const panel = page.locator("extended-openai-management-panel");
  const shortcut = panel.locator("#broadcast-builtin-voice-command");
  await expect(shortcut).toBeChecked();
  await expect(panel.locator("#broadcast-enabled")).not.toBeChecked();
  await shortcut.uncheck();
  await expect(shortcut).not.toBeChecked();
  await panel.locator("#broadcast-enabled").check();
  await expect(shortcut).not.toBeChecked();
  await panel.locator("#broadcast-message").fill("Retained draft");
  await shortcut.check();
  await expect(shortcut).toBeChecked();
  await expect(panel.locator("#broadcast-message")).toHaveValue("Retained draft");
  await expect(panel.locator("#broadcast-enabled")).toBeChecked();
  expect(await page.evaluate(() => window.browserHarness.calls.filter(call => call.action === "set_builtin_voice_command").map(call => call.enabled))).toEqual([false, true]);
  await expectHarnessClean(page, errors);
});
test("Broadcast recovers monitoring after losing the first post-admission read", async ({page}) => {
  await page.goto(fixtureUrl("overview"));
  const panel = page.locator("extended-openai-management-panel");
  await panel.locator("#broadcast-enabled").check();
  await expect(panel.locator("#broadcast-message")).toBeVisible();
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    window.broadcastReadFault = {sends:0, recovered:false};
    host.hass.callWS = async request => {
      if (!request.type.endsWith("/broadcast")) return call(request);
      if (request.action === "send") {
        broadcastReadFault.sends++;
        return {id:"admitted", targets:request.entity_ids};
      }
      const snapshot = {enabled:true, can_manage:true, retry_token:`${"a".repeat(32)}:1234`,
        catalog:{satellites:[{id:"assist_satellite.kitchen", name:"Kitchen"}], areas:[]}, history:[], pending:[]};
      if (!broadcastReadFault.sends) return snapshot;
      if (!broadcastReadFault.recovered) throw new Error("Connection lost");
      return {...snapshot, history:[{id:"admitted", message:"Dinner", created_at:new Date().toISOString(),
        deliveries:{
          "assist_satellite.kitchen":{status:"uncertain", detail:"announce_timeout"},
          "assist_satellite.hall":{status:"failed", detail:"authorization_refused"},
        }}]};
    };
  });
  await panel.getByRole("button", {name:"Refresh Overview", exact:true}).click();
  await panel.locator('[data-broadcast-entity="assist_satellite.kitchen"]').check();
  const message = panel.locator("#broadcast-message");
  await message.fill("Dinner");
  await panel.locator("#broadcast-send").click();
  await expect(message).toHaveValue("");
  const stale = panel.locator("[data-broadcast-load-error]");
  await expect(stale).toContainText("out of date");
  await message.fill("Next draft");
  await page.evaluate(() => { window.broadcastReadFault.recovered = true; });
  await expect(panel.locator(".broadcast-history")).toContainText("Playback uncertain");
  await expect(panel.locator(".broadcast-history")).toContainText("timed out");
  await expect(panel.locator(".broadcast-history")).toContainText("The sender no longer has permission to announce to this satellite.");
  await expect(stale).toBeHidden();
  await expect(message).toHaveValue("Next draft");
  expect(await page.evaluate(() => window.broadcastReadFault.sends)).toBe(1);
});

test("Broadcast settings restore confirmed values and show uncertainty until readback", async ({page}) => {
  await page.goto(fixtureUrl("overview"));
  const panel = page.locator("extended-openai-management-panel");
  const enabled = panel.locator("#broadcast-enabled");
  await expect(enabled).not.toBeChecked();
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    window.broadcastSettingsFault = {mode:"reject", recovering:false, saved:false};
    host.hass.callWS = async request => {
      if (!request.type.endsWith("/broadcast")) return call(request);
      const state = window.broadcastSettingsFault;
      if (request.action === "set_enabled") {
        if (state.mode === "reject") throw {code:"invalid_request", message:"Settings rejected"};
        state.saved = true;
        throw new Error("Connection lost during save");
      }
      if (!state.recovering) throw new Error("Readback unavailable");
      return {...await call(request), enabled:state.saved};
    };
  });
  await enabled.click();
  await expect(panel.locator("#toast")).toContainText("Settings rejected");
  await expect(enabled).not.toBeChecked();
  await expect(enabled).toBeEnabled();

  await page.evaluate(() => { window.broadcastSettingsFault.mode = "uncertain"; });
  await enabled.click();
  const status = panel.locator("[data-broadcast-settings-status]");
  await expect(status).toContainText("could not be confirmed");
  await expect(enabled).not.toBeChecked();
  await expect(enabled).toBeDisabled();
  await page.evaluate(() => { window.broadcastSettingsFault.recovering = true; });
  await panel.getByRole("button", {name:"Refresh Overview", exact:true}).click();
  await expect(enabled).toBeChecked();
  await expect(enabled).toBeEnabled();
  await expect(status).toBeHidden();
});

for (const loseBeforeSwitch of [true, false]) {
  test(`Broadcast keeps global settings ownership across an assistant switch (loss before switch: ${loseBeforeSwitch})`, async ({page}) => {
    await page.goto(fixtureUrl("overview", "&bundle=1"));
    const panel = page.locator("extended-openai-management-panel");
    const enabled = panel.locator("#broadcast-enabled");
    const status = panel.locator("[data-broadcast-settings-status]");
    await expect(enabled).toBeVisible();
    await panel.evaluate(host => {
      host._data.agents.push({...host._data.agents[0], subentry_id:"agent-2", title:"Second assistant"});
      const call = host.hass.callWS.bind(host.hass);
      const state = window.globalBroadcastSettings = {writes:0, committed:false, readable:false};
      host.hass.callWS = async request => {
        if (!request.type.endsWith("/broadcast")) return call(request);
        if (request.action === "set_enabled") {
          state.writes++;
          state.committed = request.enabled;
          return new Promise((_resolve, reject) => { state.loseAck = () => reject(Error("Connection lost")); });
        }
        if (state.writes && !state.readable) throw Error("Snapshot unavailable");
        return {...await call(request), enabled:state.committed};
      };
      host._render();
    });
    await enabled.click();
    await expect(status).toContainText("Saving Broadcast settings");
    if (loseBeforeSwitch) {
      await page.evaluate(() => globalBroadcastSettings.loseAck());
      await expect(status).toContainText("could not be confirmed");
    }
    await panel.locator("#agent").selectOption("agent-2");
    await expect(panel.locator("#agent")).toHaveValue("agent-2");
    if (!loseBeforeSwitch) {
      await expect(status).toContainText("Saving Broadcast settings");
      await expect(enabled).toBeDisabled();
      await page.evaluate(() => globalBroadcastSettings.loseAck());
    }
    await expect(status).toContainText("could not be confirmed");
    await expect(enabled).not.toBeChecked();
    await expect(enabled).toBeDisabled();
    await expect(panel.locator("#broadcast-builtin-voice-command")).toBeDisabled();
    await page.evaluate(() => { globalBroadcastSettings.readable = true; });
    await expect(enabled).toBeChecked();
    await expect(enabled).toBeEnabled();
    await expect(status).toBeHidden();
    expect(await page.evaluate(() => globalBroadcastSettings.writes)).toBe(1);
  });
}
