import {expect, test} from "@playwright/test";
import {fixtureUrl, expectHarnessClean, trackPageErrors} from "./browser-helpers.mjs";

async function openGuest(page, bundled) {
  const errors=trackPageErrors(page);
  await page.goto(fixtureUrl("capabilities/guest-mode",bundled ? "&bundle=1" : ""));
  const panel=page.locator("extended-openai-management-panel");
  await expect(panel.locator("#guest-web-search")).toBeAttached();
  await panel.evaluate(host => {host.hass={...host.hass,user:{id:"guest-save-owner",is_admin:true}};});
  await panel.locator("#guest-web-search").evaluate(input => {for(let p=input.parentElement;p;p=p.parentElement) if(p.tagName === "DETAILS") p.open=true;});
  return {panel,errors};
}

async function holdReply(panel, action, reply) {
  await panel.evaluate((host,{action,reply}) => {
    const send=host.hass.callWS.bind(host.hass);
    window.guestSave={source:host,writes:[],notices:[]};
    const toast=host._toast.bind(host);
    host._toast=(message,warning) => {guestSave.notices.push({message,warning});toast(message,warning);};
    host.hass.callWS=async request => {
      const result=await send(request);
      if (request.section === "guest_mode" && request.action === "get" && action === "disable" && guestSave.committed) {
        if (guestSave.failStatus) throw Error("Status read failed");
        return {...result,status:{state:"inactive", currently_active:false, active_from:null,active_until:null,indefinite:false}};
      }
      if(request.section !== "guest_mode" || request.action !== action) return result;
      if(action === "update") result.status={...result.status,active_from:request.active_from || null,active_until:request.active_until || null,indefinite:request.indefinite};
      guestSave.writes.push(structuredClone(request));
      if(guestSave.writes.length !== 1) return result;
      guestSave.committed=true;
      await new Promise(resolve => {guestSave.release=resolve;});
      if(reply === "lost") throw {code:3,message:"Connection lost"};
      if(reply === "committed") throw {code:"eoai_mutation_committed",message:"Reply could not be built"};
      return reply === "malformed" ? {} : result;
    };
  },{action,reply});
}

test("committed Guest policy recovery reads saved state and keeps newer edits", async ({page}) => {
  const {panel,errors}=await openGuest(page,true);
  await holdReply(panel,"save_policy","committed");
  await panel.locator("#guest-web-search").check();
  await panel.locator("#save-page").click();
  await expect.poll(() => page.evaluate(() => guestSave.committed)).toBe(true);
  const memory=panel.locator('[data-guest-mode="guest_shared_memory_policy"]');
  await memory.selectOption("read_only");
  await page.evaluate(() => guestSave.release());
  await expect.poll(() => panel.evaluate(host => host._unsavedState.scopes.get("capabilities/guest-mode").baseline.guest_web_search)).toBe(true);
  await expect(panel.locator("#guest-web-search")).toBeChecked();
  await expect(memory).toHaveValue("read_only");
  await expect(panel.locator("#save-page")).toBeEnabled();
  expect(await page.evaluate(() => guestSave.notices.some(({message}) => message.includes("Guest policy saved")))).toBe(true);
  expect(await page.evaluate(() => guestSave.writes.length)).toBe(1);
  await expectHarnessClean(page,errors);
});

test("unconfirmed Guest deactivation checks saved status without replacing drafts", async ({page}) => {
  const {panel,errors}=await openGuest(page,true);
  await panel.locator("#guest-indefinite").check();
  await panel.locator("#guest-now").click();
  await expect(panel.locator("[data-guest-live-status]")).toContainText("Active");
  await panel.locator("#guest-start").fill("2028-04-04T10:00");
  await panel.locator("#guest-web-search").check();
  await holdReply(panel,"disable","lost");
  await panel.evaluate(host => {host._confirm=async () => true;void host._disableGuestMode();});
  await expect.poll(() => page.evaluate(() => guestSave.committed)).toBe(true);
  await page.evaluate(() => guestSave.release());
  await expect(panel.locator("[data-guest-live-status]")).toContainText("Inactive");
  await expect(panel.locator("#guest-start")).toHaveValue("2028-04-04T10:00");
  await expect(panel.locator("#guest-web-search")).toBeChecked();
  expect(await page.evaluate(() => guestSave.notices.map(entry => entry.message))).toEqual([
    expect.stringContaining("unconfirmed"),
  ]);
  expect(await page.evaluate(() => {
    const calls = browserHarness.calls.filter(call => call.section === "guest_mode");
    const disable = calls.findIndex(call => call.action === "disable");
    return calls[disable + 1]?.action;
  })).toBe("get");
  await expectHarnessClean(page,errors);
});

for (const cause of ["status refresh", "unconfirmed deactivation"]) {
  test(`Guest metrics disappear after failed ${cause} and recover with both drafts`, async ({page}) => {
    await page.clock.install();
    const {panel,errors} = await openGuest(page,true);
    const status = panel.locator("[data-guest-live-status]");
    const metrics = panel.locator("[data-guest-policy-metrics]");
    const label = panel.locator("[data-guest-policy-label]");
    const missing = panel.locator("[data-guest-unresolved]");
    await panel.evaluate(async host => {
      const send = host.hass.callWS.bind(host.hass);
      window.guestRead = {outage:false, recovered:false};
      host.hass.callWS = async request => {
        const result = await send(request);
        if (request.section !== "guest_mode") return result;
        if (request.action === "get") {
          if (guestRead.outage) throw Error("Status read failed");
          return {...result, status:{state:"scheduled", scheduled:true, currently_active:false,
            active_from:"2099-01-01T10:00:00Z", active_until:null, indefinite:true}};
        }
        if (["details","policy"].includes(request.action)) {
          return {...result, policy_preview:true, unresolved_exclusions:[guestRead.recovered ? "light.new_missing" : "light.old_missing"],
            policy:{readable_entity_count:guestRead.recovered ? 64 : 27, controllable_entity_count:0, configured_tool_count:0}};
        }
        return result;
      };
      await host._loadSectionData();
    });
    await expect(metrics).toContainText("27");
    await expect(label).toContainText("Saved policy preview");
    await expect(missing).toContainText("light.old_missing");
    await panel.locator("#guest-start").fill("2028-04-04T10:00");
    await panel.locator('[data-guest-mode="guest_function_policy"]').selectOption("custom");
    if (cause === "unconfirmed deactivation") {
      await holdReply(panel,"disable","lost");
      await panel.evaluate(host => {
        guestSave.failStatus = true;
        host._confirm = async () => true;
        void host._disableGuestMode();
      });
      await expect.poll(() => page.evaluate(() => guestSave.committed)).toBe(true);
      await page.evaluate(() => guestSave.release());
    } else {
      await page.evaluate(() => { guestRead.outage = true; });
      await page.clock.fastForward(61000);
    }

    await expect(status).toContainText("Status unavailable");
    await expect(metrics).toContainText("—");
    await expect(metrics).not.toContainText(/27|Refreshing/);
    await expect(label).toBeEmpty();
    await expect(missing).toBeHidden();
    await expect(missing).toBeEmpty();
    expect(await panel.evaluate(host => [host._result.policy, host._result.policy_preview, host._result.unresolved_exclusions])).toEqual([null, false, []]);
    await expect(panel.locator("#guest-start")).toHaveValue("2028-04-04T10:00");
    await expect(panel.locator('[data-guest-mode="guest_function_policy"]')).toHaveValue("custom");

    await page.evaluate(() => {
      guestRead.outage = false;
      guestRead.recovered = true;
      if (window.guestSave) guestSave.failStatus = false;
    });
    await page.clock.fastForward(61000);
    await expect(status).toContainText(cause === "status refresh" ? "Scheduled" : "Inactive");
    await expect(metrics).toContainText("64");
    await expect(label).toContainText("Saved policy preview");
    await expect(missing).toContainText("light.new_missing");
    await expect(panel.locator("#guest-start")).toHaveValue("2028-04-04T10:00");
    await expect(panel.locator('[data-guest-mode="guest_function_policy"]')).toHaveValue("custom");
    await expectHarnessClean(page,errors);
  });
}

test("Guest details started before a status outage cannot replace recovered metrics", async ({page}) => {
  await page.clock.install();
  const {panel,errors} = await openGuest(page,true);
  const metrics = panel.locator("[data-guest-policy-metrics]");
  await panel.evaluate(async host => {
    const send = host.hass.callWS.bind(host.hass);
    window.guestRead = {outage:false};
    host.hass.callWS = async message => {
      const response = await send(message);
      if (message.section !== "guest_mode") return response;
      if (message.action === "get") {
        if (guestRead.outage) throw Error("Status read failed");
        return {...response, status:{state:"inactive", currently_active:false}};
      }
      if (message.action === "details") {
        await new Promise(resolve => {guestRead.release = resolve;});
        return {...response, policy_preview:true, policy:{readable_entity_count:27}};
      }
      if (message.action === "policy") return {...response, policy_preview:true, policy:{readable_entity_count:64}};
      return response;
    };
    await host._loadSectionData();
  });
  await expect.poll(() => page.evaluate(() => Boolean(guestRead.release))).toBe(true);
  await page.evaluate(() => { guestRead.outage = true; });
  await page.clock.fastForward(61000);
  await expect(panel.locator("[data-guest-live-status]")).toContainText("Status unavailable");
  await page.evaluate(() => { guestRead.outage = false; });
  await page.clock.fastForward(61000);
  await expect(metrics).toContainText("64");
  await page.evaluate(() => guestRead.release());
  await expect(panel.getByText("Loading Guest capability details…")).toHaveCount(0);
  await expect(metrics).toContainText("64");
  await expectHarnessClean(page,errors);
});

async function replacePanel(panel) {
  await panel.evaluate(host => {
    const parent=host.parentElement, next=document.createElement("extended-openai-management-panel");
    next.hass=host.hass;host.remove();parent.append(next);browserHarness.panel=next;
  });
}

for(const bundled of [false,true]) for(const reply of ["malformed","lost","success"]) for(const detached of ["pending","settled"]) test(`newer Guest policy reversion survives ${reply} after panel replacement; bundle=${bundled}, detached=${detached}`,async ({page}) => {
  const {panel,errors}=await openGuest(page,bundled);
  await holdReply(panel,"save_policy",reply);
  await panel.locator("#guest-web-search").check();
  await panel.locator("#save-page").click();
  await expect.poll(() => page.evaluate(() => guestSave.committed)).toBe(true);
  await panel.locator("#guest-web-search").uncheck();
  if(detached === "settled") {
    await page.evaluate(() => guestSave.release());
    await expect.poll(() => panel.evaluate(host => host._unsavedState.scopes.get("capabilities/guest-mode").pending)).toBe(false);
  }
  await replacePanel(panel);
  await expect(panel.locator("#guest-web-search")).toBeAttached();
  if(detached === "pending") await page.evaluate(() => guestSave.release());
  await expect.poll(() => panel.evaluate(host => host._guestDraft.guest_web_search)).toBe(false);
  await expect(panel.locator("#save-page")).toBeEnabled();
  expect(await page.evaluate(() => guestSave.writes.length)).toBe(1);
  await panel.locator("#save-page").click();
  await expect.poll(() => page.evaluate(() => browserHarness.getState().guest.config.guest_web_search)).toBe(false);
  await expect(panel.locator("#save-page")).toHaveCount(0);
  expect(await page.evaluate(() => guestSave.writes.length)).toBe(2);
  await expectHarnessClean(page,errors);
});

for(const bundled of [false,true]) for(const action of ["update","disable"]) for(const reply of ["malformed","lost"]) test(`retired Guest ${action} ${reply} error is suppressed after A-B-A; bundle=${bundled}`,async ({page}) => {
  const {panel,errors}=await openGuest(page,bundled);
  await holdReply(panel,action,reply);
  await panel.locator("#guest-indefinite").check();
  if(action === "update") await panel.locator("#guest-now").click();
  else await panel.evaluate(host => {host._confirm=async () => true;void host._disableGuestMode();});
  await expect.poll(() => page.evaluate(() => guestSave.committed)).toBe(true);
  await panel.evaluate(host => {
    const user=host.hass.user;
    host.hass={...host.hass,user:{id:"guest-other-admin",is_admin:true}};
    host.hass={...host.hass,user};
  });
  await page.evaluate(() => guestSave.release());
  await expect.poll(() => panel.evaluate(host => Boolean(host._guestOperation))).toBe(false);
  expect(await page.evaluate(() => guestSave.notices)).toEqual([]);
  expect(await page.evaluate(() => guestSave.writes.length)).toBe(1);
  await expectHarnessClean(page,errors);
});

for(const bundled of [false,true]) test(`newer inactive Guest end survives successful acknowledgement and panel replacement; bundle=${bundled}`,async ({page}) => {
  const {panel,errors}=await openGuest(page,bundled);
  await panel.locator("#guest-indefinite").uncheck();
  await panel.locator("#guest-end").fill("2027-06-04T13:00");
  await panel.locator("#guest-indefinite").check();
  await holdReply(panel,"update","success");
  await panel.locator("#guest-now").click();
  await expect.poll(() => page.evaluate(() => guestSave.committed)).toBe(true);
  await panel.locator("#guest-indefinite").uncheck();
  await panel.locator("#guest-end").fill("2027-06-04T14:00");
  await panel.locator("#guest-indefinite").check();
  await replacePanel(panel);
  await expect(panel.locator("#guest-end")).toBeAttached();
  await page.evaluate(() => guestSave.release());
  await expect(panel.locator("#guest-end")).toHaveValue("2027-06-04T14:00");
  await panel.locator("#guest-indefinite").uncheck();
  await expect(panel.locator("#guest-end")).toBeEnabled();
  expect(await page.evaluate(() => guestSave.writes.length)).toBe(1);
  await expectHarnessClean(page,errors);
});
