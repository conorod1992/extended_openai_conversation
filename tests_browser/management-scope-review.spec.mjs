import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

const panelFor = (page) => page.locator("extended-openai-management-panel");

for (const width of [390, 1280]) {
  test(`Quiet Hours and destructive assistant saves keep their owners at ${width}px`, async ({page}) => {
    const errors = trackPageErrors(page);
    await page.setViewportSize({width, height:844});
    await page.goto(fixtureUrl("usage-maintenance/retention", "&agents=2&bundle=1"));
    const panel = panelFor(page);
    await panel.locator("#config-usage_request_retention_days").selectOption("0");
    if (width === 390) {
      await panel.locator(".mobile-destinations summary").press("Enter");
      await panel.getByRole("link", {name:"Quiet Hours", exact:true}).press("Enter");
    } else await panel.evaluate(host => host._navigate("capabilities", "quiet-hours"));
    await panel.locator("#qh-enabled").press("Space");
    await expect(panel.locator("#assistant-dirty-state")).toContainText("Jarvis");
    await expect(panel.locator("#save-page")).toHaveText("Save Quiet Hours");
    await expect(panel.locator("#revert-config")).toHaveText("Discard Assistant settings");
    const save = panel.locator("#save-config");
    await expect(save).toHaveText("Save Assistant settings");
    await save.press("Enter");
    const dialog = panel.locator("#confirm-dialog");
    await expect(dialog).toContainText("Delete stored usage details?");
    await expect(dialog.locator(".eoc-confirm-scope")).toContainText("Jarvis");
    await expect(dialog).toHaveAccessibleDescription(/Jarvis.*deletes all request details/);
    await expect(panel.locator("#confirm-accept")).toHaveClass(/danger/);
    await panel.locator("#confirm-cancel").press("Enter");
    await expect(save).toBeEnabled();
    await expect(save).toBeFocused();
    await expect(panel.locator("#save-page")).toBeEnabled();
    const writes = () => page.evaluate(() => browserHarness.calls.filter(call => call.action === "save"));
    expect(await writes()).toEqual([]);
    await page.keyboard.press("Enter");
    await panel.locator("#confirm-accept").press("Enter");
    await expect(save).toHaveCount(0);
    expect(await writes()).toMatchObject([{subentry_id:"agent-1", config:{usage_request_retention_days:0}}]);
    await expect(panel.locator("#save-page")).toBeEnabled();
    await expectHarnessClean(page, errors);
  });
}

test("Guest pipeline changes, incomplete checks and poll failures repaint without dropping edits", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.setViewportSize({width:390, height:844});
  await page.clock.install();
  await page.goto(fixtureUrl("guide", "&agents=2&bundle=1"));
  const panel = panelFor(page);
  await expect(panel.locator("#guide-voice-followups")).toBeAttached();
  await panel.evaluate(async host => {
    const call = host.hass.callWS.bind(host.hass);
    let read = 0;
    host.hass.callWS = async msg => {
      const result = await call(msg);
      if (msg.section !== "guest_mode" || msg.action !== "get") return result;
      read++;
      if (read === 3 || read === 6) throw Error("offline");
      return {...result, status:{state:"inactive", currently_active:false, active_from:null, active_until:null, indefinite:false},
        pipeline_conflict_check:read !== 4,
        pipeline_conflicts:read === 2 || read === 5 ? [{id:"hall", name:"Hallway Assist"}] : []};
    };
    await host._navigate("capabilities", "guest-mode");
  });
  const conflicts = panel.locator("[data-guest-pipelines]");
  await expect(conflicts).toContainText("No Assist pipeline conflicts");
  const checkbox = panel.locator("#guest-separate-control");
  await panel.locator("details:has(#guest-separate-control) > summary").press("Enter");
  await page.keyboard.press("Tab");
  await expect(checkbox).toBeFocused();
  await page.keyboard.press("Space");
  await expect(checkbox).toBeFocused();
  await expect(checkbox).toBeChecked();
  for (const text of ["Hallway Assist", "could not be checked", "could not be checked", "Hallway Assist", "could not be checked", "No Assist pipeline conflicts"]) {
    await page.clock.fastForward(61000);
    await expect(conflicts).toContainText(text);
    await expect(checkbox).toBeChecked();
    await expect(checkbox).toBeFocused();
    await expect(panel.locator("#save-page")).toBeEnabled();
  }
  await expectHarnessClean(page, errors);
});

test("shared rename updates mobile scope and the assistant list on Guest Mode", async ({page}) => {
  await page.setViewportSize({width:390, height:844});
  await page.goto(fixtureUrl("assistant/basics", "&agents=2&bundle=1"));
  const panel = panelFor(page);
  await panel.locator("#config-__title").fill("Renamed Assistant");
  await panel.evaluate(host => host._navigate("capabilities", "guest-mode"));
  await panel.locator("#save-config").press("Enter");
  await expect(panel.locator("#save-config")).toHaveCount(0);
  await expect(panel.locator("[data-mobile-scope] summary")).toContainText("Renamed Assistant");
  await expect(panel.locator("[data-mobile-assistant='agent-1']")).toContainText("Renamed Assistant");
  await expect(panel.locator("#agent option:checked")).toHaveText("Renamed Assistant");
});

test("Change API key still opens after canceling an import", async ({page}) => {
  await page.setViewportSize({width:320,height:780});
  await page.goto(fixtureUrl("assistant/model-responses", "&agents=2&bundle=1"));
  const panel = panelFor(page);
  await panel.locator(".agent-actions-menu summary").press("Enter");
  await panel.locator("#import-agent").press("Enter");
  await panel.locator("#import-cancel").press("Enter");
  await panel.locator("#eoc-change-api-key").press("Enter");
  await expect(panel.locator("#eoc-new-api-key")).toBeFocused();
  await panel.locator("#eoc-api-key-cancel").press("Enter");
  await expect(panel.locator("#eoc-api-key-dialog")).toBeHidden();
});

test("uncertain Whole home retry names the destination without assistant scope", async ({page}) => {
  await page.setViewportSize({width:320,height:780});
  await page.goto(fixtureUrl("overview", "&agents=2&bundle=1&broadcast_ready=1#broadcast"));
  const panel = panelFor(page);
  await panel.locator("#broadcast-message").fill("Only send once");
  await panel.getByRole("radio", {name:"Whole home",exact:true}).check();
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    window.sendAttempts = 0;
    host.hass.callWS = async msg => {
      if (msg.action === "send") { window.sendAttempts++; throw Error("acknowledgement lost"); }
      return call(msg);
    };
  });
  await panel.locator("#broadcast-send").click();
  await expect(panel.locator("#broadcast-retry")).toBeVisible();
  await panel.locator("#broadcast-message").fill("Another message");
  await panel.locator("#broadcast-send").click();
  await expect(panel.locator("#confirm-dialog")).toContainText("Whole home");
  await expect(panel.locator("#confirm-dialog")).not.toContainText("Jarvis");
  await panel.locator("#confirm-cancel").press("Enter");
  await expect(panel.locator("#broadcast-send")).toBeFocused();
  expect(await page.evaluate(() => window.sendAttempts)).toBe(1);
});

for (const route of ["guide","overview","capabilities/web-skills"]) {
  test(`${route} sends keyboard focus to the setting's owning subsection`, async ({page}) => {
    await page.setViewportSize({width:390,height:844});
    await page.goto(fixtureUrl("guide", "&bundle=1"));
    const panel = panelFor(page);
    await expect(panel.locator("#guide-voice-followups")).toBeAttached();
    if (route === "guide") {
      await panel.locator("#guide-voice-followups summary").press("Enter");
      await panel.getByRole("button",{name:"Configure voice follow-ups"}).press("Enter");
    } else {
      await panel.evaluate(async (host,route) => {
        const call = host.hass.callWS.bind(host.hass);
        host.hass.callWS = async msg => {
          const result = await call(msg);
          const web = {enabled:true,available:false,reason:"requires_responses",message:"Web search requires Responses API"};
          if (msg.section==="configuration" && msg.action==="get") {
            return {...result,config:{...result.config,web_search:true,api_mode:"chat_completions"},configuration_guidance:{web_search:web}};
          }
          if (result?.setup_health && msg.section==="overview") return {...result,setup_health:{...result.setup_health,can_manage:true,web_search:web}};
          return result;
        };
        await host._navigate(...route.split("/"));
      },route);
      if (route==="overview") await panel.locator(".configuration-health-issues .setup-health-action[data-target='config-api_mode']").press("Enter");
      else await panel.getByRole("button",{name:"Review API format"}).press("Enter");
    }
    const follow = route === "guide";
    await expect(page).toHaveURL(follow ? /assistant\/speech$/ : /assistant\/model-responses$/);
    const field = panel.locator(follow ? "#config-continue_conversation" : "#config-api_mode");
    await expect(field).toBeVisible();
    await expect(field).toBeFocused();
  });
}
