import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

const cases = [
  {route: "assistant/model-responses", field: "shorten_tool_call_id", selector: '[data-config="shorten_tool_call_id"]', populated: true, cleared: false},
  {route: "data-memory/memory-settings", field: "memory_auto_retrieve_limit", selector: '[data-memory-config="memory_auto_retrieve_limit"]', populated: 7, cleared: 0},
  {route: "assistant/prompt-context", field: "prompt", selector: '[data-config="prompt"]', populated: "Custom prompt", cleared: ""},
  {route: "capabilities/web-skills", field: "skills", selector: '[data-config="skills"]', populated: ["weather", "calendar"], cleared: []},
];

function inputValue(field, value) {
  return field === "skills" ? value.join("\n") : String(value);
}

async function edit(control, field, value) {
  if (typeof value === "boolean") await control.setChecked(value);
  else await control.fill(inputValue(field, value));
}

for (const {route, field, selector, populated, cleared} of cases) {
  test(`shipped configuration control preserves ${field} clearing semantics`, async ({page}) => {
    const errors = trackPageErrors(page);
    const url = fixtureUrl(route, "&bundle=1");
    await page.goto(url);
    let panel = page.locator("extended-openai-management-panel");
    let control = panel.locator(selector);
    if (field === "shorten_tool_call_id") {
      await panel.getByText("Advanced provider options", {exact:true}).click();
    }
    await expect(control).toBeVisible();
    await edit(control, field, populated);
    if (field === "skills") {
      await panel.evaluate(host => {
        const original = host._hass.callWS.bind(host._hass);
        host._hass.callWS = async message => {
          if (message.section === "configuration" && message.action === "skills_catalogue") {
            return {available: true, installed: ["weather"], loader_available: false};
          }
          if (message.section === "configuration" && message.action === "skills_reload") {
            return {available: true, installed: ["weather", "calendar"], loader_available: true};
          }
          return original(message);
        };
      });
      const catalogue = panel.locator("#skill-catalogue");
      await edit(control, field, []);
      await catalogue.locator("summary").click();
      await expect(catalogue.getByRole("checkbox", {name:"weather"})).not.toBeChecked();
      await expect(catalogue.getByRole("status")).not.toContainText("cannot load");
      await catalogue.getByRole("checkbox", {name:"weather"}).check();
      await expect(catalogue.getByRole("status")).toContainText("Saved settings cannot load Skills");
      await edit(control, field, []);
      await expect(catalogue.getByRole("status")).not.toContainText("cannot load");
      await edit(control, field, populated);
      await expect(catalogue.getByRole("status")).toContainText("Saved names not found: calendar");
      await expect(catalogue.getByRole("status")).toContainText("cannot load");
      await catalogue.getByRole("button", {name: "Reload Skills"}).click();
      await expect(catalogue.getByRole("checkbox", {name:"calendar"})).toBeChecked();
      await expect(catalogue.getByRole("status")).not.toContainText("Saved names not found");
      await expect(control).toHaveValue("weather\ncalendar");
    }
    await panel.getByRole("button", {name: "Save changes", exact: true}).click();
    await expect.poll(() => page.evaluate((key) => window.browserHarness.getState().configuration.config[key], field)).toEqual(populated);

    await edit(control, field, cleared);
    await expect(panel.getByText("Unsaved changes", {exact: true})).toBeVisible();
    await panel.getByRole("button", {name: "Save changes", exact: true}).click();
    await expect.poll(() => page.evaluate((key) => window.browserHarness.getState().configuration.config[key], field)).toEqual(cleared);
    const writes = await page.evaluate(() => window.browserHarness.calls.filter((call) => call.section === "configuration" && call.action === "save"));
    expect(writes).toHaveLength(2);
    expect(writes.at(-1).config).toEqual({[field]: cleared});
    expect(await page.evaluate(() => window.browserHarness.getState().configuration.config.chat_model)).toBe("gpt-5-mini");

    await page.goto(url);
    panel = page.locator("extended-openai-management-panel");
    control = panel.locator(selector);
    if (typeof cleared === "boolean") {
      await panel.getByText("Advanced provider options", {exact:true}).click();
      await expect(control).toBeChecked({checked: cleared});
    }
    else await expect(control).toHaveValue(inputValue(field, cleared));
    await expectHarnessClean(page, errors);
  });
}

test("disabling Web Search retains its saved detail preference", async ({page}) => {
  const errors = trackPageErrors(page);
  const url = fixtureUrl("capabilities/web-skills", "&bundle=1");
  await page.goto(url);
  let panel = page.locator("extended-openai-management-panel");
  const search = panel.locator('[data-config="web_search"]');
  let detail = panel.locator('[data-config="web_search_context"]');
  await expect(detail).toBeDisabled();
  await search.check();
  await expect(detail).toBeEnabled();
  await detail.selectOption("high");
  await panel.getByRole("button", {name: "Save changes", exact: true}).click();
  await expect.poll(() => page.evaluate(() => window.browserHarness.getState().configuration.config.web_search_context)).toBe("high");
  await search.uncheck();
  await expect(detail).toBeDisabled();
  await panel.getByRole("button", {name: "Save changes", exact: true}).click();
  const writes = await page.evaluate(() => window.browserHarness.calls.filter((call) => call.section === "configuration" && call.action === "save"));
  expect(writes.at(-1).config).toEqual({web_search: false});
  expect(await page.evaluate(() => window.browserHarness.getState().configuration.config.web_search_context)).toBe("high");
  await page.goto(url);
  panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator('[data-config="web_search"]')).toBeChecked({checked: false});
  detail = panel.locator('[data-config="web_search_context"]');
  await expect(detail).toBeDisabled();
  await expect(detail).toHaveValue("high");
  await expectHarnessClean(page, errors);
});


test("unfinished numeric input blocks Save without turning into zero", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("data-memory/memory-settings", "&bundle=1"));
  const panel = page.locator("extended-openai-management-panel");
  const limit = panel.locator('[data-memory-config="memory_auto_retrieve_limit"]');
  await expect(limit).toBeVisible();
  const saved = await page.evaluate(() => browserHarness.getState().configuration.config.memory_auto_retrieve_limit);
  await limit.fill("");
  await limit.press("-");
  await expect(limit).toHaveValue("-");
  const save = panel.getByRole("button", {name:"Save changes", exact:true});
  await save.click();
  await expect(limit).toHaveAttribute("aria-invalid", "true");
  await expect(limit).toBeFocused();
  expect(await page.evaluate(() => browserHarness.calls.filter(call => call.section === "configuration" && call.action === "save"))).toHaveLength(0);
  expect(await page.evaluate(() => browserHarness.getState().configuration.config.memory_auto_retrieve_limit)).toBe(saved);
  const updated = saved === 7 ? 6 : 7;
  await limit.fill(String(updated));
  await save.click();
  await expect.poll(() => page.evaluate(() => browserHarness.getState().configuration.config.memory_auto_retrieve_limit)).toBe(updated);
  await expectHarnessClean(page, errors);
});
