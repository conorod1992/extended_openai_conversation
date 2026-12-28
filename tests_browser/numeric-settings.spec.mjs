import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

const submitted = page => page.evaluate(() => browserHarness.calls.filter(
  message => message.section === "configuration" && message.action === "save"
).map(message => message.config));

async function openModel(page, theme = "light") {
  await page.goto(fixtureUrl("guide", "&theme=" + theme));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator(".page-heading")).toBeVisible();
  await panel.evaluate(async host => {
    const original = host._hass.callWS;
    const sampling = {temperature:0.4, top_p:0.7};
    host._hass.callWS = async message => {
      const result = await original(message);
      if (message.section === "configuration" && message.action === "save") Object.assign(sampling, message.config);
      if (message.section === "configuration" && ["get", "save"].includes(message.action)) {
        result.config = {...result.config, chat_model:"gpt-4.1", ...sampling};
      }
      if (message.type.endsWith("/model_catalog") || message.section === "configuration") {
        result.model_capabilities = {supports_temperature:true, supports_top_p:true,
          temperature:{support:"always"}, top_p:{support:"always"}};
      }
      return result;
    };
    await host._navigate("assistant", "model-responses");
  });
  await expect(panel.locator("#config-temperature")).toBeEnabled();
  return panel;
}

test.describe("international number entry", () => {
  test.use({locale:"de-DE"});

  test("invalid whole numbers stay editable without changing the saved limit", async ({page}) => {
    const errors = trackPageErrors(page);
    await page.goto(fixtureUrl("assistant/basics"));
    const panel = page.locator("extended-openai-management-panel");
    const limit = panel.locator("#config-max_tokens");
    const save = panel.locator("#save-config");
    await limit.selectText();
    await page.keyboard.type("10,1");
    await save.click();
    await expect(limit).toHaveValue("10,1");
    await expect(limit).toHaveAccessibleDescription(/whole number/);
    await expect(limit).toHaveAttribute("aria-invalid", "true");
    expect(await submitted(page)).toEqual([]);
    await limit.fill("2025");
    await limit.press("ArrowUp");
    await expect(limit).toHaveValue("2026");
    await limit.press("ArrowDown");
    await expect(limit).toHaveValue("2025");
    await save.click();
    await expect.poll(() => submitted(page)).toEqual([{max_tokens:2025}]);
    await expectHarnessClean(page, errors);
  });

  test("decimal separators and digits keep their meaning through a save", async ({page}) => {
    const errors = trackPageErrors(page);
    const panel = await openModel(page);
    await page.locator("html").evaluate(root => { root.dir = "rtl"; });
    await expect(panel.locator(".page-shell")).toHaveCSS("direction", "rtl");
    const help = panel.locator(".page-intro p");
    await expect(help).toHaveCSS("direction", "ltr");
    // The full stop belongs after the English sentence, even in an RTL shell.
    expect(await help.evaluate(element => {
      const text = element.lastChild;
      const range = document.createRange();
      const x = offset => {
        range.setStart(text, offset);
        range.setEnd(text, offset + 1);
        return range.getBoundingClientRect().x;
      };
      return text.textContent.endsWith(".") && x(text.length - 1) > x(text.length - 2);
    })).toBe(true);
    await expect(panel.locator("#detail-temperature small").first()).toHaveCSS("direction", "ltr");
    const temperature = panel.locator("#config-temperature");
    await expect(temperature).toHaveCSS("direction", "ltr");
    const diversity = panel.locator("#config-top_p");
    await temperature.selectText();
    await page.keyboard.type("0,1");
    await diversity.selectText();
    await page.keyboard.insertText("۰٫۲۵");
    await panel.locator("#save-config").click();
    await expect.poll(() => submitted(page)).toEqual([{temperature:0.1, top_p:0.25}]);
    await expect(panel.locator("#save-config")).toHaveCount(0);
    await expect(temperature).toHaveAttribute("inputmode", "decimal");
    await expect(diversity).toHaveAttribute("inputmode", "decimal");
    await expectHarnessClean(page, errors);
  });

  test("pasting several lines cannot join distinct numbers", async ({page}) => {
    const errors = trackPageErrors(page);
    await page.goto(fixtureUrl("assistant/basics"));
    const panel = page.locator("extended-openai-management-panel");
    const limit = panel.locator("#config-max_tokens");
    await limit.fill("125");
    const paste = async (text, start, end) => {
      await page.evaluate(value => {
        const input = document.createElement("textarea");
        input.id = "clipboard-source";
        input.value = value;
        document.body.append(input);
        input.select();
      }, text);
      await page.keyboard.press("ControlOrMeta+C");
      await page.locator("#clipboard-source").evaluate(input => input.remove());
      await limit.focus();
      await limit.evaluate((control, selection) => control.setSelectionRange(...selection), [start, end]);
      await page.keyboard.press("ControlOrMeta+V");
    };
    await paste("3\r\n4", 1, 2);
    await expect(limit).toHaveValue("13 45");
    await page.keyboard.press("ControlOrMeta+Z");
    await expect(limit).toHaveValue("125");
    await paste("3\n4", 1, 2);
    await expect(limit).toHaveValue("13 45");
    await panel.locator("#save-config").click();
    expect(await submitted(page)).toEqual([]);
    await expect(limit).toHaveAttribute("aria-invalid", "true");
    await paste("200\n", 0, 5);
    await panel.locator("#save-config").click();
    await expect.poll(() => submitted(page)).toEqual([{max_tokens:200}]);
    await expectHarnessClean(page, errors);
  });

  for (const [width, theme] of [[320, "dark"], [1280, "light"]]) {
    test("a shared save links to both malformed decimals at " + width, async ({page}) => {
      const errors = trackPageErrors(page);
      await page.setViewportSize({width,height:720});
      await page.emulateMedia({colorScheme:theme});
      const panel = await openModel(page, theme);
      if (width === 320) await page.locator("html").evaluate(node => {node.style.fontSize = "200%";});
      const temperature = panel.locator("#config-temperature");
      const diversity = panel.locator("#config-top_p");
      await temperature.selectText();
      await page.keyboard.type("0,1.2");
      await diversity.fill("1.0000000000000001");
      await panel.evaluate(host => host._navigate("assistant", "basics"));
      const save = panel.locator("#save-config");
      await save.press("Enter");
      const errorsPanel = panel.getByRole("region", {name:"Configuration errors"});
      await expect(errorsPanel).toBeFocused();
      await expect(errorsPanel.getByRole("button")).toHaveCount(2);
      await errorsPanel.locator('[data-config-error="top_p"]').press("Enter");
      await expect(diversity).toBeFocused();
      await expect(diversity).toHaveValue("1.0000000000000001");
      await expect(temperature).toHaveValue("0,1.2");
      await expect(diversity).toHaveAttribute("aria-invalid", "true");
      await diversity.fill("");
      await expect(diversity).not.toHaveAttribute("aria-invalid", "true");
      await save.click();
      await expect(temperature).toBeFocused();
      await expect(temperature).toHaveAccessibleDescription(/Enter 0 to 2/);
      expect(await submitted(page)).toEqual([]);
      expect(await panel.locator("main").evaluate(node => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1);
      await temperature.fill("٠");
      await save.click();
      await expect.poll(() => submitted(page)).toEqual([{temperature:0, top_p:null}]);
      await expect(save).toHaveCount(0);
      await expect(errorsPanel).toHaveCount(0);
      await expectHarnessClean(page, errors);
    });
  }
});
