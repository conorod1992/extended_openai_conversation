import {expect, test} from "@playwright/test";
import {fixtureUrl} from "./browser-helpers.mjs";

const panelTag = "extended-openai-management-panel";

test("Quiet Hours is global and names its draft when leaving", async ({page}) => {
  await page.setViewportSize({width:1280, height:900});
  await page.goto(fixtureUrl("capabilities/quiet-hours", "&agents=2"));
  const panel = page.locator(panelTag);
  const enabled = panel.locator("#qh-enabled");
  await expect(panel.getByText("Applies to all assistants.", {exact:false})).toBeVisible();
  await expect(panel.locator("#agent")).toBeHidden();
  await expect(panel.locator("#eoc-agent-actions-host")).toBeHidden();
  const original = await enabled.isChecked();
  await enabled.click();
  await panel.getByRole("button", {name:"Guide", exact:true}).click();
  const confirm = panel.getByRole("dialog", {name:"Discard Quiet Hours draft?"});
  await expect(confirm).toBeVisible();
  await expect(confirm).not.toContainText("Jarvis");
  await confirm.getByRole("button", {name:"Cancel", exact:true}).click();
  expect(await enabled.isChecked()).toBe(!original);
  await panel.getByRole("button", {name:"Guide", exact:true}).click();
  await confirm.locator("#confirm-accept").click();
  await expect(page).toHaveURL(/\/guide$/);
  await page.goBack();
  await expect(enabled).toBeChecked({checked:original});
  expect(await page.evaluate(() => browserHarness.calls.filter(call => call.section === "quiet_hours" && call.action === "save"))).toEqual([]);
});

test("mobile Scheduled Actions cancels only in the selected assistant queue", async ({page}) => {
  await page.setViewportSize({width:390, height:844});
  await page.goto(fixtureUrl("overview", "&agents=2"));
  const panel = page.locator(panelTag);
  await expect(panel.getByRole("heading", {name:"Overview", level:1})).toBeVisible();
  await panel.evaluate(host => {
    const original = host.hass.callWS.bind(host.hass);
    window.queueCancelled = [];
    host.hass.callWS = async request => {
      if (request.section !== "scheduled_actions") return original(request);
      if (request.action === "cancel") {
        window.queueCancelled.push([request.subentry_id, request.action_id]);
        return {status:"cancelled", action_id:request.action_id};
      }
      const id = request.subentry_id;
      return {status:"ok", actions: window.queueCancelled.some(([owner]) => owner === id) ? [] : [{
        action_id:id + "-job", description:"Pending action " + id, scheduled_at:"2030-01-01T10:00:00Z",
      }]};
    };
  });
  await panel.locator(".mobile-destinations summary").filter({hasText:"Navigate"}).click();
  await panel.getByRole("link", {name:"Scheduled Actions", exact:true}).click();
  await expect(panel.getByRole("heading", {name:"Scheduled Actions", level:1})).toBeVisible();
  const scope = panel.locator(".mobile-scope-picker summary");
  await scope.click();
  await panel.getByRole("button", {name:/Scale agent 1/}).click();
  await expect(scope).toContainText("Scale agent 1");
  await panel.getByRole("button", {name:/Cancel Pending action scale-agent-1/}).click();
  await expect(panel.getByText("No pending actions for this assistant.")).toBeVisible();
  expect(await page.evaluate(() => window.queueCancelled)).toEqual([["scale-agent-1","scale-agent-1-job"]]);
});

test("an empty assistant catalogue distinguishes admin setup from unavailable access", async ({page}) => {
  await page.goto(fixtureUrl("overview", "&agents=0"));
  const panel = page.locator(panelTag);
  await expect(panel.getByRole("link", {name:"Add assistant"}))
    .toHaveAttribute("href", "/config/integrations/integration/extended_openai_conversation_responses");
  await page.goto(fixtureUrl("overview", "&agents=0&admin=0"));
  await expect(panel.getByText("No assistant is available to this account.", {exact:false})).toBeVisible();
  await expect(panel.getByRole("link", {name:"Add assistant"})).toHaveCount(0);
});

test("model search opens Model & provider and retains General's draft through browser history", async ({page}) => {
  await page.goto(fixtureUrl("assistant/basics"));
  const panel = page.locator(panelTag);
  const assistantName = panel.locator("#config-__title");
  await assistantName.fill("Retained assistant name");
  await panel.getByRole("searchbox", {name:"Search all settings"}).fill("chat model");
  await panel.locator(".settings-result").filter({hasText:"Chat model"}).first().click();
  await expect(page).toHaveURL(/\/assistant\/model-responses$/);
  await expect(panel.getByRole("heading", {name:"Model & provider", level:1})).toBeVisible();
  await expect(panel.locator("#config-chat_model")).toBeFocused();
  await expect(panel.locator("#config-azure_model")).toHaveCount(0);
  await page.goBack();
  await expect(assistantName).toHaveValue("Retained assistant name");
  await page.goForward();
  await expect(panel.locator("#config-chat_model")).toBeVisible();
});

test("the wrapped Save bar stays below the Voice assignment controls", async ({page}) => {
  await page.setViewportSize({width:320, height:750});
  await page.goto(fixtureUrl("assistant/voice"));
  const panel = page.locator(panelTag);
  await panel.locator("#config-voice_scope_policy").selectOption("device_mapping");
  await panel.evaluate(host => { host.style.zoom = "1.5"; });
  const add = panel.getByRole("button", {name:"+ Add assignment"});
  const save = panel.locator("main .save-bar");
  await expect(add).toBeVisible();
  await expect(save).toBeVisible();
  await add.scrollIntoViewIfNeeded();
  await add.focus();
  await expect(add).toBeFocused();
  const buttonBox = await add.boundingBox();
  const saveBox = await save.boundingBox();
  expect(buttonBox.y + buttonBox.height).toBeLessThanOrEqual(saveBox.y);
  await add.press("Enter");
  await expect(panel.locator("[data-voice-mapping-row]")).toHaveCount(1);
});

test("the intermediate header shows every navigation choice and keeps + Add compact", async ({page}) => {
  for (const width of [820, 1280]) {
    await page.setViewportSize({width, height:900});
    await page.goto(fixtureUrl("capabilities/functions", "&agents=2"));
    const panel = page.locator(panelTag);
    const add = panel.getByRole("button", {name:/\+ Add/});
    await expect(add).toBeVisible();
    const [title, search, nav, control] = await Promise.all([
      panel.locator(".product-title").boundingBox(), panel.locator("#settings-search").boundingBox(),
      panel.locator(".subsection-nav").boundingBox(), add.boundingBox(),
    ]);
    expect(search.y).toBeLessThan(title.y + title.height);
    expect(nav.height).toBeLessThan(width === 820 ? 100 : 56);
    for (const tab of await panel.locator(".subsection-nav button").all()) {
      await expect(tab).toBeInViewport({ratio:1});
      const box = await tab.boundingBox();
      expect(box.x).toBeGreaterThanOrEqual(nav.x);
      expect(box.x + box.width).toBeLessThanOrEqual(nav.x + nav.width);
    }
    expect(control.y).toBeLessThan(500);
    expect(control.height).toBeLessThan(52);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
  }
});

test("Guest Mode distinguishes conflict, clear and inconclusive pipeline checks", async ({page}) => {
  await page.setViewportSize({width:390, height:844});
  await page.goto(fixtureUrl("capabilities/guest-mode"));
  const panel = page.locator(panelTag);
  await expect(panel.getByText("Assist pipelines could not be checked.", {exact:false})).toBeVisible();
  await panel.evaluate(host => {
    host._result = {...host._result, pipeline_conflicts:[], pipeline_conflict_check:true};
    host._render();
  });
  await expect(panel.getByText("No Assist pipeline conflicts found.", {exact:false})).toBeVisible();
  await expect(panel.getByLabel("Assist pipeline warning")).toHaveCount(0);
  await panel.evaluate(host => {
    host._result = {...host._result, pipeline_conflicts:[{name:"Kitchen Assist"}], pipeline_conflict_check:true};
    host._render();
  });
  await expect(panel.getByLabel("Assist pipeline warning")).toContainText("Kitchen Assist");
  await expect(panel.getByText("No Assist pipeline conflicts found.", {exact:false})).toHaveCount(0);
});

test("mobile Request Debugging discloses metadata before requesting the payload", async ({page}) => {
  await page.setViewportSize({width:390, height:844});
  await page.goto(fixtureUrl("overview"));
  const panel = page.locator(panelTag);
  await expect(panel.getByRole("heading", {name:"Overview", level:1})).toBeVisible();
  await panel.evaluate(host => {
    const send = host.hass.callWS.bind(host.hass);
    window.debugReads = [];
    host.hass.callWS = async request => {
      if (!request.type.endsWith("/request_debug")) return send(request);
      window.debugReads.push(request.action);
      if (request.action === "runs") return {enabled:true,limit:10,count:1,runs:[{
        debug_id:"test-run", completed_at:"2026-12-10T00:05:00Z", duration_ms:1140,
        input_tokens:766, provider_request_count:2, first_answer_ms:850, successful:true,
      }]};
      return send(request);
    };
  });
  await panel.evaluate(host => host._navigate("usage-maintenance", "request-debug"));
  const debug = panel.locator("extended-openai-debug-panel");
  await expect(debug.getByText("Debug captures can contain private data")).toBeVisible();
  const run = debug.locator(".debug-mobile article");
  await expect(run.getByText("Success", {exact:true})).toBeVisible();
  await expect(run.getByText("Reply ready", {exact:true})).toBeHidden();
  const disclosure = run.getByText("Timing and request details");
  await disclosure.focus();
  await disclosure.press("Enter");
  await expect(run.getByText("Reply ready", {exact:true})).toBeVisible();
  await expect(run.getByRole("button", {name:"View", exact:true})).toBeVisible();
  expect(await page.evaluate(() => debugReads)).toEqual(["agents", "runs"]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(390);
});
