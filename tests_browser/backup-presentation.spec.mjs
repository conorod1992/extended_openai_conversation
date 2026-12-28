import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

test("Shipped restore preview reports Request Rule group replacement", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("usage-maintenance/backup-restore", "&bundle=1"));
  const panel = page.locator("extended-openai-management-panel");
  const downloading = page.waitForEvent("download");
  await panel.locator("#create-backup-transfer").click();
  const path = await (await downloading).path();
  await page.evaluate(() => {
    const send = browserHarness.hass.callWS.bind(browserHarness.hass);
    browserHarness.hass.callWS = async message => {
      const result = await send(message);
      if (message.action !== "import_inspect") return result;
      const selected = message.data.sections || [];
      const rules = selected.includes("request_rules");
      return {...result, available_sections:["configuration", "request_rules"], preview:{
        ...result.preview,
        selected_sections:selected,
        ...(rules ? {request_rules:0, request_rule_wording_groups:0, request_rule_groups:0, request_rule_defaults_changed:true} : {}),
        replacement_impact:{
          current:rules ? {request_rules:0, request_rule_wording_groups:1, request_rule_groups:1} : {},
          cleared_sections:rules ? ["request_rules"] : [],
        },
      }};
    };
  });
  await panel.locator("#backup-file-transfer").setInputFiles(path);
  const summary = panel.locator("#restore-summary");
  await expect(summary).toContainText("0 rules, 1 wording group, 1 rule group current");
  await expect(summary).toContainText("0 rules, 0 wording groups, 0 rule groups after restore");
  await expect(summary).toContainText("Existing data will be cleared.");
  await expect(summary).toContainText("Request Rule matching defaults will change.");
  await panel.locator('.transfer-restore-section[value="request_rules"]').uncheck();
  await expect(panel.locator("#restore-transfer-apply")).toBeEnabled();
  await expect(summary).not.toContainText("wording groups");
  await expect(summary).not.toContainText("Existing data will be cleared.");
  await expectHarnessClean(page, errors);
});

for (const withDaily of [false, true]) test(`Shipped restore preview shows aggregate-only Usage (daily=${withDaily})`, async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("usage-maintenance/backup-restore", "&bundle=1"));
  const panel = page.locator("extended-openai-management-panel");
  const downloading = page.waitForEvent("download");
  await panel.locator("#create-backup-transfer").click();
  const path = await (await downloading).path();
  await page.evaluate(withDaily => {
    const send = browserHarness.hass.callWS.bind(browserHarness.hass);
    browserHarness.hass.callWS = async message => {
      const result = await send(message);
      if (message.action !== "import_inspect") return result;
      const selected = message.data.sections || [];
      const includeUsage = selected.includes("usage");
      const after = {usage_conversations:0, usage_api_requests:0, usage_tokens:0, usage_days:0, usage_runs:0, usage_requests:0};
      return {...result, available_sections:["configuration", "usage"], preview:{
        ...result.preview,
        selected_sections:selected,
        ...(includeUsage ? after : {}),
        replacement_impact:{
          current:includeUsage ? {...after, ...(withDaily ? {usage_days:2} : {usage_conversations:45, usage_tokens:16500})} : {},
          cleared_sections:includeUsage ? ["usage"] : [],
        },
      }};
    };
  }, withDaily);
  await panel.locator("#backup-file-transfer").setInputFiles(path);
  const summary = panel.locator("#restore-summary");
  await expect(summary).toContainText("Existing Usage will be cleared.");
  await expect(summary).toContainText(withDaily
    ? "Daily Usage history (2 days current → 0 days after restore)"
    : "45 conversations, 0 API requests, 16,500 tokens current → 0 conversations");
  const usage = panel.locator('.transfer-restore-section[value="usage"]');
  await usage.uncheck();
  await expect(panel.locator("#restore-transfer-apply")).toBeEnabled();
  await expect(summary).toContainText("Agent configuration and Function Tools");
  await expect(summary).not.toContainText("Daily Usage history");
  await expect(summary).not.toContainText("Existing Usage will be cleared.");
  await usage.check();
  await panel.locator("#restore-transfer-apply").click();
  await expect(panel.locator("#confirm-dialog")).toContainText("Existing Usage will be cleared.");
  await expectHarnessClean(page, errors);
});

for (const bundled of [false, true]) for (const mobile of [false, true]) {
  test(`Backup choices explain the active mode and preserve accessible controls (bundle: ${bundled}, mobile: ${mobile})`, async ({page}) => {
    const errors = trackPageErrors(page);
    await page.setViewportSize({width:mobile ? 390 : 1280, height:900});
    await page.goto(fixtureUrl("usage-maintenance/backup-restore", bundled ? "&bundle=1" : ""));
    if (mobile) await page.addStyleTag({content:":root {--primary-text-color:#eee;--secondary-text-color:#bbb;--primary-background-color:#111;--secondary-background-color:#292929;--card-background-color:#222;--divider-color:#555}"});
    const panel = page.locator("extended-openai-management-panel");
    const mode = panel.getByRole("combobox", {name:"Export type", exact:true});
    const description = panel.locator("#transfer-export-description");
    const privateWarning = panel.locator("#transfer-private-warning");
    await expect(panel.locator("h1")).toHaveCount(1);
    await expect(panel.getByRole("heading", {name:"Export / Backup", exact:true})).toHaveCount(0);
    await expect(panel.getByRole("heading", {name:"Export type", level:2, exact:true})).toBeVisible();
    await expect(mode).toHaveAccessibleDescription(await description.textContent());
    await expect(mode).toHaveValue("full");
    await expect(mode.locator("option")).toHaveText(["Full Backup (private)", "Custom (private)"]);
    await expect(privateWarning).toBeVisible();
    await expect(panel.getByText("Selected sections replace rather than merge destination data.")).toBeVisible();

    // Exercise both the lightweight route and the activated transfer module.
    for (const activated of [false, true]) {
      if (activated) {
        const download = page.waitForEvent("download");
        await panel.locator("#create-backup-transfer").click();
        expect((await download).suggestedFilename()).toMatch(/\.zip$/);
        expect(await page.evaluate(() => browserHarness.calls.filter(call => call.action === "export_start").at(-1).data)).toEqual({mode:"full"});
      }
      for (const value of ["full", "custom"]) {
        await mode.selectOption(value);
        await expect(privateWarning).toBeVisible();
        await expect(privateWarning).toContainText("not encrypted");
        await expect(privateWarning).toContainText("store it securely");
        await expect(panel.locator("#transfer-custom-options")).toBeVisible({visible:value === "custom"});
        await expect(description).toHaveText(value === "full"
          ? "Back up private configuration, credentials and all supported saved assistant data."
          : "Choose which private sections to back up.");
        if (value === "custom") {
          await expect(panel.locator(".transfer-custom-section:checked")).toHaveCount(8);
          await panel.locator('.transfer-custom-section[value="configuration"]').uncheck();
          await expect(privateWarning).toBeVisible();
          await panel.locator('.transfer-custom-section[value="configuration"]').check();
        }
      }
      await mode.selectOption("full");
      await expect(description).toContainText("all supported saved assistant data");
    }

    const layout = await panel.evaluate(host => {
      const root = host.shadowRoot;
      const primary = getComputedStyle(host).getPropertyValue("--primary-text-color").trim();
      const probe = document.createElement("span");
      probe.style.color = primary;
      root.append(probe);
      const normal = getComputedStyle(probe).color;
      probe.remove();
      return {
        taglineNormal:getComputedStyle(root.querySelector(".backup-panel .section-heading p")).color === normal,
        overflow:document.documentElement.scrollWidth > innerWidth,
      };
    });
    await expectHarnessClean(page, errors);
  });
}


for (const bundled of [false, true]) {
  test("Camera sharing follows the reviewed restore sections, bundled=" + bundled, async ({page}) => {
    const errors = trackPageErrors(page);
    await page.setViewportSize({width:bundled ? 375 : 1280, height:800});
    await page.goto(fixtureUrl("usage-maintenance/backup-restore", bundled ? "&bundle=1" : ""));
    const panel = page.locator("extended-openai-management-panel");
    const downloading = page.waitForEvent("download");
    await panel.locator("#create-backup-transfer").click();
    const path = await (await downloading).path();
    await page.evaluate(() => {
      const send = browserHarness.hass.callWS.bind(browserHarness.hass);
      browserHarness.hass.callWS = async message => {
        const result = await send(message);
        if (message.action !== "import_inspect") return result;
        const selected = message.data.sections || [];
        return {...result, available_sections:["configuration", "request_rules"], preview:{
          ...result.preview,
          selected_sections:selected,
          enables_camera_inspection:selected.includes("configuration"),
          read_only:window.reviewReadOnly === true,
          shortcut_creation:{restored:window.reviewReadOnly
            ? {policy:"anyone", mode:"proactive", guest_mode:true} : {policy:"off"}},
        }};
      };
    });
    await panel.locator("#backup-file-transfer").setInputFiles(path);
    const summary = panel.locator("#restore-summary");
    const config = panel.locator('.transfer-restore-section[value="configuration"]');
    const apply = panel.locator("#restore-transfer-apply");
    const warning = /shared voice requests.*one still.*OpenAI.*off during Guest Mode/;
    await expect(summary).toContainText(warning);
    await expect(summary).toContainText("Request Rule creation will be disabled.");
    await config.uncheck();
    await expect(apply).toBeEnabled();
    await expect(summary).not.toContainText(warning);
    await config.check();
    await expect(summary).toContainText(warning);
    await apply.click();
    await expect(panel.locator("#confirm-dialog")).toContainText(warning);
    await panel.locator("#confirm-cancel").click();
    await page.evaluate(() => {window.reviewReadOnly = true;});
    await config.uncheck();
    await expect(apply).toBeEnabled();
    await expect(summary).not.toContainText("Read-only blocks");
    await config.check();
    await expect(summary).toContainText("If you turn off read-only, shared voice requests could send a still");
    await expect(summary).toContainText("This includes anyone using a shared satellite.");
    await expect(summary).toContainText("The assistant could also suggest rules.");
    await expect(summary).toContainText("Guest Mode restrictions still apply.");
    await expect(summary).not.toContainText("Request Rule creation after import");
    await apply.click();
    await expect(panel.locator("#confirm-dialog")).toContainText("If you turn off read-only");
    await expect(panel.locator("#confirm-accept")).toHaveClass(/danger/);
    await panel.locator("#confirm-cancel").click();
    expect(await page.evaluate(() => browserHarness.calls.filter(m => m.action === "import_restore"))).toEqual([]);
    await expectHarnessClean(page, errors);
  });
}
