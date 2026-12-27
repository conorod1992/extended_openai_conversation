import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";
import {frontendAsset} from "./fixture-assets.mjs";

test("repeated Request Rules binding keeps one wording-add and one create-rule activation", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("capabilities/request-rules"));
  const panel = page.locator("extended-openai-management-panel");
  await panel.locator(".wording-editor > summary").click();
  await expect(panel.locator("#wording-add")).toBeVisible();
  const before = await panel.locator(".wording-group").count();
  await panel.evaluate(async (host, entry) => {
    // Rebind the same module the panel actually loaded. A second source copy
    // beside a bundled route would own a different set of event listeners.
    const {bindRequestRules} = await import(entry);
    window.ruleCreateActivations = 0;
    const show = HTMLDialogElement.prototype.showModal;
    HTMLDialogElement.prototype.showModal = function() {
      if (this.id === "rule-dialog") window.ruleCreateActivations++;
      return show.call(this);
    };
    for (let pass = 0; pass < 4; pass++) bindRequestRules(host);
  }, frontendAsset("request-rules-ui.js"));
  await panel.locator("#wording-add").click();
  await expect(panel.locator(".wording-group")).toHaveCount(before + 1);
  await panel.locator("#rule-add").click();
  await expect(panel.locator("#rule-dialog")).toBeVisible();
  expect(await page.evaluate(() => window.ruleCreateActivations)).toBe(1);
  await expectHarnessClean(page, errors);
});
