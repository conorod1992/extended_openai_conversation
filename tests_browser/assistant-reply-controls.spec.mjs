import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

for (const width of [360, 1280]) {
  test("Reply limits validate independently and retain the draft at " + width, async ({page}) => {
    const errors = trackPageErrors(page);
    await page.setViewportSize({width, height: 800});
    await page.goto(fixtureUrl("assistant/basics"));
    const panel = page.locator("extended-openai-management-panel");
    const advanced = panel.getByText("Advanced request settings", {exact: true});
    await advanced.press("Enter");
    await expect(panel.getByText(/Permission or execution failures can end the turn/)).toBeVisible();
    const model = panel.getByRole("textbox", {name: "Model reply limit (seconds)"});
    const satellite = panel.getByRole("textbox", {name: "Satellite reply limit (seconds)"});
    await expect(model).toHaveValue("180");
    await expect(satellite).toHaveValue("90");
    await expect(model).toHaveAccessibleDescription(/Commands already running can finish/);
    await expect(satellite).toHaveAccessibleDescription(/may stop listening sooner/);
    await model.fill("210");
    const save = panel.getByRole("button", {name: "Save changes", exact: true});
    for (const invalid of ["4", "3601", "99.5"]) {
      await satellite.fill(invalid);
      await save.click();
      await expect(satellite).toBeFocused();
      await expect(satellite).toHaveAccessibleDescription(/whole number from 5 to 3600/);
      await expect(model).toHaveValue("210");
      expect(await page.evaluate(() => window.browserHarness.getState().configuration.config.provider_timeout)).toBe(180);
    }
    await satellite.fill("30");
    await save.click();
    await expect(panel.getByText("Unsaved changes", {exact: true})).toHaveCount(0);
    await page.goto(fixtureUrl("assistant/basics"));
    await advanced.click();
    await expect(model).toHaveValue("210");
    await expect(satellite).toHaveValue("30");
    const overflow = await panel.evaluate(host => {
      const area = host.shadowRoot.querySelector("[data-eoc-main]");
      return area.scrollWidth - area.clientWidth;
    });
    expect(overflow).toBeLessThanOrEqual(1);
    await expectHarnessClean(page, errors);
  });
}

test("Speech corrections retain a disabled choice and explain its dependency", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("assistant/speech"));
  const panel = page.locator("extended-openai-management-panel");
  const speech = panel.locator("#config-speech_processing_enabled");
  const markdown = panel.locator("#config-speech_strip_markdown");
  const skip = panel.getByRole("switch", {name: "Skip crossed-out words"});
  await expect(skip).toBeChecked();
  await expect(skip).toBeDisabled();
  await expect(skip).toHaveAccessibleDescription(/With Remove Markdown formatting on/);
  await speech.check();
  await expect(skip).toBeEnabled();
  await skip.press("Space");
  await expect(skip).not.toBeChecked();
  await markdown.uncheck();
  await expect(skip).toBeDisabled();
  await speech.uncheck();
  await speech.check();
  await expect(skip).toBeDisabled();
  await markdown.check();
  await expect(skip).toBeEnabled();
  await expect(skip).not.toBeChecked();
  await panel.getByRole("button", {name: "Save changes", exact: true}).click();
  await expect(panel.getByText("Unsaved changes", {exact: true})).toHaveCount(0);
  await page.goto(fixtureUrl("assistant/speech"));
  await expect(skip).toBeEnabled();
  await expect(skip).not.toBeChecked();
  await expectHarnessClean(page, errors);
});
