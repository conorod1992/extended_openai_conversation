import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

test("model validation preserves the next configuration field and its focus", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("assistant/model-responses"));
  const panel = page.locator("extended-openai-management-panel");
  const model = panel.locator('[data-config="chat_model"]');
  const api = panel.locator('[data-config="api_mode"]');
  await expect(model).toBeVisible();
  await expect(api).toHaveValue("responses");
  await panel.evaluate(host => {
    const supported = {responses:true, chat_completions:true};
    const metadata = {api:supported, function_calling:supported};
    const original = host._hass.callWS.bind(host._hass);
    host._hass.callWS = async message => {
      const result = await original(message);
      if (message.type.endsWith("/model_catalog")) {
        return {...result, model_metadata:metadata, model_capabilities:metadata};
      }
      if (message.section === "configuration" && message.action === "validate") {
        // The API change also validates guidance. Let that newer check finish
        // before releasing the response for the original model and API.
        if (message.config.api_mode === "responses") {
          await new Promise(resolve => { host._releaseModelValidation = resolve; });
        } else {
          host._newerValidation = message.config.api_mode;
        }
        return {...result, model_capabilities:metadata};
      }
      return result;
    };
  });
  await model.fill("gpt-5-mini nightly");
  await model.press("Tab");
  const help = panel.getByRole("button", {name:"More information about Provider API format"});
  await expect(help).toBeFocused();
  await help.press("Tab");
  await expect(api).toBeFocused();
  await expect.poll(() => panel.evaluate(host => Boolean(host._releaseModelValidation))).toBe(true);
  await expect(api.locator('option[value="chat_completions"]')).toBeEnabled();
  await api.selectOption("chat_completions");
  await expect.poll(() => panel.evaluate(host => host._newerValidation)).toBe("chat_completions");
  await expect(api).toBeFocused();
  await panel.evaluate(host => {
    host._nextFieldBeforeValidation = host.shadowRoot.activeElement;
    host._releaseModelValidation();
  });
  await expect.poll(() => panel.evaluate(host => Boolean(host._eocPendingModelPreparation))).toBe(false);
  await expect(api).toBeFocused();
  await expect(api).toHaveValue("chat_completions");
  await expect(model).toHaveValue("gpt-5-mini nightly");
  expect(await panel.evaluate(host => host.shadowRoot.activeElement === host._nextFieldBeforeValidation)).toBe(true);
  await panel.locator("#save-config").click();
  await expect(panel.locator("#save-config")).toHaveCount(0);
  await page.goto(fixtureUrl("assistant/model-responses"));
  await expect(model).toHaveValue("gpt-5-mini nightly");
  await expect(api).toHaveValue("chat_completions");
  await expectHarnessClean(page, errors);
});
