import {expect, test} from "@playwright/test";
import {expectHarnessClean, trackPageErrors} from "./browser-helpers.mjs";

const backendUrl = process.env.REAL_HA_BACKEND_URL;
const expectedTitle = process.env.UPGRADE_BROWSER_EXPECTED_TITLE || "Upgrade Acceptance Agent";
const expectedModel = process.env.UPGRADE_BROWSER_EXPECTED_MODEL || "gpt-5.6";
const savedTitle = process.env.UPGRADE_BROWSER_SAVED_TITLE || "Upgrade Acceptance Agent - Browser Saved";

test.skip(!backendUrl, "requires the browser-visible release-upgrade backend bridge");

const realFixtureUrl = (route) =>
  `/tests_browser/real-ha-fixture.html?route=${encodeURIComponent(route)}&backend=${encodeURIComponent(backendUrl)}`;

test("migrated release settings render, save, and reload through the candidate UI", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  await page.goto(realFixtureUrl("assistant/basics"));

  let panel = page.locator("extended-openai-management-panel");
  const title = panel.locator('[data-config="__title"]');
  const model = panel.locator('[data-config="chat_model"]');

  await expect(title).toBeVisible();
  await expect(title).toHaveValue(expectedTitle);
  await panel.locator('.subsection-nav button[data-subsection="model-responses"]').click();
  await expect(model).toHaveValue(expectedModel);
  await panel.locator('.subsection-nav button[data-subsection="basics"]').click();

  await title.fill(savedTitle);
  const advanced = panel.getByText("Advanced request settings", {exact: true});
  const limit = panel.getByRole("spinbutton", {name: "Model reply limit (seconds)"});
  const satellite = panel.getByRole("spinbutton", {name: "Satellite reply limit (seconds)"});
  await advanced.click();
  await limit.fill("214");
  await satellite.fill("49");
  await expect(panel.getByText("Unsaved changes", {exact: true})).toBeVisible();
  await panel.getByRole("button", {name: "Save changes", exact: true}).click();
  // The panel's dirty flag/save bar is the authoritative completion signal;
  // transient banner text may outlive the acknowledged write by one render.
  await expect.poll(() => panel.evaluate((host) => host._configDirty)).toBe(false);
  await expect(panel.locator(".save-bar")).toHaveCount(0);

  // The fixture page owns the browser-side call log. Capture the save before
  // navigating, because the reload below creates a fresh fixture/harness instance.
  const saveActions = await page.evaluate(() =>
    window.browserHarness.calls
      .filter((call) => call.section === "configuration")
      .map((call) => call.action),
  );
  expect(saveActions).toContain("get");
  expect(saveActions).toContain("save");

  await page.goto(realFixtureUrl("assistant/basics"));
  panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator('[data-config="__title"]')).toHaveValue(savedTitle);
  await advanced.click();
  await expect(limit).toHaveValue("214");
  await expect(satellite).toHaveValue("49");
  await panel.locator('.subsection-nav button[data-subsection="model-responses"]').click();
  await expect(model).toHaveValue(expectedModel);
  await expect(panel.locator("#agent option:checked")).toHaveText(savedTitle);

  const reloadActions = await page.evaluate(() =>
    window.browserHarness.calls
      .filter((call) => call.section === "configuration")
      .map((call) => call.action),
  );
  expect(reloadActions).toContain("get");
  await expectHarnessClean(page, pageErrors);
});
