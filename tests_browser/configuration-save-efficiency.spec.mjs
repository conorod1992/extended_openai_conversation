import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

test("Backup paints before transfer code or configuration data loads", async ({page}) => {
  const errors = trackPageErrors(page);
  const assets = [];
  page.on("request", request => assets.push(new URL(request.url()).pathname.split("/").pop()));
  await page.goto(fixtureUrl("usage-maintenance/backup-restore"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator("#create-backup-transfer")).toBeVisible();
  expect(assets.some(name => name.startsWith("backup-transfer-ui") || name.startsWith("agent-config-editor"))).toBe(false);
  expect(await page.evaluate(() => browserHarness.calls.some(call => call.section === "configuration" && call.action === "get"))).toBe(false);
  await panel.locator("#transfer-export-mode").selectOption("full");
  const download = page.waitForEvent("download");
  await panel.locator("#create-backup-transfer").click();
  await download;
  expect(assets.some(name => name.startsWith("backup-transfer-ui"))).toBe(true);
  await expectHarnessClean(page, errors);
});

test("Backup keeps an existing unsaved configuration draft while exporting saved data", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("assistant/basics"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator('[data-config="__title"]')).toBeVisible();
  await panel.locator('[data-config="__title"]').fill("Draft agent name");
  await panel.evaluate(host => host._navigate("usage-maintenance", "backup-restore"));
  await expect(panel.locator("#create-backup-transfer")).toBeEnabled();
  await expect(panel.getByText("Exports use saved configuration.", {exact: false})).toBeVisible();
  await expect(panel.locator("#confirm-dialog")).toHaveJSProperty("open", false);
  await panel.evaluate(host => host._navigate("assistant", "basics"));
  await expect(panel.locator('[data-config="__title"]')).toHaveValue("Draft agent name");
  await expectHarnessClean(page, errors);
});

test("Retention reads a narrow projection and saves only its changed field", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("usage-maintenance/retention"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator('[data-config="usage_request_retention_days"]')).toBeVisible();
  expect(await page.evaluate(() => browserHarness.calls.filter(call => call.section === "configuration").map(call => call.action))).toEqual(["retention_get"]);
  await panel.locator('[data-config="usage_request_retention_days"]').selectOption("7");
  await panel.locator("#save-config").click();
  const save = await page.evaluate(() => browserHarness.calls.find(call => call.section === "configuration" && call.action === "save"));
  expect(save).toMatchObject({config:{usage_request_retention_days:7}, revision:"fixture-7"});
  expect(Object.keys(save.config)).toEqual(["usage_request_retention_days"]);
  expect(save).not.toHaveProperty("title");
  await expect(panel.locator('[data-config="usage_request_retention_days"]')).toHaveValue("7");
  await expectHarnessClean(page, errors);
});

test("Leaving the Retention projection loads the full configuration editor", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("usage-maintenance/retention"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator('[data-config="usage_run_retention_days"]')).toBeVisible();
  await panel.evaluate(host => host._navigate("assistant", "model-responses"));
  await expect(panel.locator('[data-config="chat_model"]')).toHaveValue("gpt-5-mini");
  expect(await page.evaluate(() => browserHarness.calls.filter(call => call.section === "configuration").map(call => call.action))).toEqual(["retention_get", "get"]);
  await expectHarnessClean(page, errors);
});

for (const replacement of [0, 7]) test(`Suspended Usage retention requires explicit replacement and deletion review (${replacement})`, async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("usage-maintenance/usage", "&bundle=1"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator("#usage-window")).toBeVisible();
  await panel.evaluate(async host => {
    const call = browserHarness.hass.callWS.bind(browserHarness.hass);
    browserHarness.hass.callWS = async message => {
      const result = await call(message);
      if (message.section === "configuration" && message.action === "retention_get") {
        return {...result, config:{...result.config,
          usage_request_retention_days:[0], usage_run_retention_days:{toString:null},
        }};
      }
      return result;
    };
    await host._navigate("usage-maintenance", "retention");
  });
  const request = panel.locator("#config-usage_request_retention_days");
  const run = panel.locator("#config-usage_run_retention_days");
  await expect(request.locator("option:checked")).toHaveText(/Suspended/);
  await expect(run.locator("option:checked")).toHaveText(/Suspended/);
  await request.dispatchEvent("change");
  await expect(panel.locator("#save-config")).toHaveCount(0);
  const writes = () => page.evaluate(() => browserHarness.calls.filter(
    call => call.section === "configuration" && call.action === "save",
  ));
  expect(await writes()).toEqual([]);
  await request.selectOption(String(replacement));
  await panel.locator("#save-config").click();
  const confirmation = panel.locator("#confirm-dialog");
  await expect(confirmation).toContainText(replacement ? "request details older than 7 days" : "all request details");
  await panel.locator("#confirm-cancel").click();
  expect(await writes()).toEqual([]);
  await expect(request).toHaveValue(String(replacement));
  await expect(run.locator("option:checked")).toHaveText(/Suspended/);
  await panel.locator("#save-config").click();
  await panel.locator("#confirm-accept").click();
  await expect(panel.locator("#toast")).toContainText("Changes saved");
  expect((await writes()).map(write => write.config)).toEqual([{usage_request_retention_days:replacement}]);
  await expectHarnessClean(page, errors);
});

test("Configuration save sends dirty fields and consumes the normalized response", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("assistant/basics"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator('[data-config="max_tokens"]')).toBeVisible();
  await page.evaluate(() => {
    const original = browserHarness.hass.callWS.bind(browserHarness.hass);
    browserHarness.hass.callWS = async message => {
      const result = await original(message);
      if (message.section === "configuration" && message.action === "save") return {...result, config:{...result.config, max_tokens:777}};
      return result;
    };
  });
  await panel.locator('[data-config="max_tokens"]').fill("760");
  await panel.locator("#save-config").click();
  await expect(panel.locator('[data-config="max_tokens"]')).toHaveValue("777");
  const save = await page.evaluate(() => browserHarness.calls.find(call => call.section === "configuration" && call.action === "save"));
  expect(save).toMatchObject({config:{max_tokens:760}, revision:"fixture-7"});
  expect(Object.keys(save.config)).toEqual(["max_tokens"]);
  expect(save).not.toHaveProperty("title");
  const reads = await page.evaluate(() => browserHarness.calls.filter(
    call => call.section === "configuration" && call.action === "get",
  ).length);
  await panel.locator('.top-nav button[data-page="usage-maintenance"]').click();
  await expect(panel.locator("#usage-window")).toBeVisible();
  await panel.locator('.top-nav button[data-page="assistant"]').click();
  await expect(panel.locator('[data-config="max_tokens"]')).toHaveValue("777");
  expect(await page.evaluate(() => browserHarness.calls.filter(
    call => call.section === "configuration" && call.action === "get",
  ).length)).toBe(reads);
  await expectHarnessClean(page, errors);
});

for (const {route, key, parent, settings, options, disable, disabledValue} of [
  {
    route:"data-memory/conversations", key:"archive_session_timeout_minutes", parent:"archive_enabled",
    settings:{archive_enabled:true, archive_session_timeout_minutes:30}, options:{},
    disable: control => control.uncheck(), disabledValue:false,
  },
  {
    route:"assistant/conversation", key:"conversation_timeout_minutes", parent:"conversation_continuity",
    settings:{conversation_continuity:"device", conversation_timeout_minutes:30},
    options:{conversation_continuity:[{value:"ha_default", label:"Home Assistant"}, {value:"device", label:"Device"}], conversation_timeout_minutes:[{value:30, label:"30 minutes"}]},
    disable: control => control.selectOption("ha_default"), disabledValue:"ha_default",
  },
]) {
  async function openTimeout(page) {
    await page.goto(fixtureUrl(route));
    const panel = page.locator("extended-openai-management-panel");
    const toggle = panel.locator(`[data-config="${parent}"]`);
    await expect(toggle).toBeAttached();
    await panel.evaluate((host, settings) => host._call("configuration", "save", {
      config:settings, revision:host._configData.revision,
    }), settings);
    await page.goto(fixtureUrl(route));
    await expect(toggle).toBeAttached();
    if (parent === "conversation_continuity") await panel.evaluate((host, options) => {
      Object.assign(host._configData.options, options);
      host._render();
    }, options);
    if (parent === "conversation_continuity") await panel.locator("#conversation-timeout-preset").selectOption("custom");
    const timeout = panel.locator(`[data-config="${key}"]`);
    return {panel, toggle, timeout};
  }

  test(`Saving ${key} rejects rounded values and preserves exact legacy decimals`, async ({page}) => {
    const {panel, timeout} = await openTimeout(page);
    const writes = () => page.evaluate(() => browserHarness.calls.filter(call => call.section === "configuration" && call.action === "save").map(call => call.config));
    await timeout.fill("47");
    for (const invalid of ["1e2", "30.0000000000000001"]) {
      await timeout.fill(invalid);
      await panel.locator("#save-config").click();
      await expect(timeout).toBeFocused();
      await expect(panel.locator(`[data-error="${key}"]`)).toHaveText("Use 1 to 1440 minutes.");
      expect(await writes()).toEqual([]);
    }
    await timeout.fill("90.0");
    await panel.locator("#save-config").click();
    await expect.poll(writes).toEqual([{[key]:90}]);
  });

  test(`Saving disabled ${parent} preserves the last valid timeout`, async ({page}) => {
    const errors = trackPageErrors(page);
    const {panel, toggle, timeout} = await openTimeout(page);
    await timeout.fill("47");
    await timeout.fill("");
    await panel.locator("#save-config").click();
    await expect(timeout).toBeFocused();
    const saves = () => page.evaluate(() => browserHarness.calls.filter(call => call.section === "configuration" && call.action === "save"));
    expect(await saves()).toEqual([]);
    await disable(toggle);
    await expect(timeout).toBeDisabled();
    await panel.locator("#save-config").click();
    await expect(panel.locator("#save-config")).toHaveCount(0);
    expect(await saves()).toMatchObject([{config:{[parent]:disabledValue, [key]:47}}]);
    await expectHarnessClean(page, errors);
  });

  test(`A partial ${key} survives navigation until corrected or disabled`, async ({page}) => {
    const errors = trackPageErrors(page);
    const {panel, toggle, timeout} = await openTimeout(page);
    const saves = () => page.evaluate(() => browserHarness.calls.filter(call => call.section === "configuration" && call.action === "save"));
    await timeout.fill("47");
    await timeout.fill("10,1");
    await panel.getByRole("button", {name:"Usage & Maintenance", exact:true}).click();
    await expect(timeout).toHaveCount(0);
    await panel.locator("#save-config").press("Enter");
    const summary = panel.getByRole("region", {name:"Configuration errors"});
    await expect(summary).toBeFocused();
    expect(await saves()).toEqual([]);
    await summary.locator(`[data-config-error="${key}"]`).press("Enter");
    await expect(timeout).toBeFocused();
    await expect(timeout).toHaveValue("10,1");
    await expect(timeout).toHaveAccessibleDescription(/1 to 1440/);
    await disable(toggle);
    await expect(timeout).toBeDisabled();
    await expect(timeout).toHaveValue("47");
    await expect(summary).toHaveCount(0);
    await expect(timeout).not.toHaveAttribute("aria-invalid", "true");
    await panel.locator("#save-config").click();
    await expect.poll(saves).toMatchObject([{config:{[parent]:disabledValue, [key]:47}}]);
    await expectHarnessClean(page, errors);
  });
}
