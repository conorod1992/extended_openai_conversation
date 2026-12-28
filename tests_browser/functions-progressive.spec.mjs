import {expect, test} from "@playwright/test";
import {fixtureUrl} from "./browser-helpers.mjs";
import {frontendAsset} from "./fixture-assets.mjs";

test("Functions list paints before optional YAML and HA catalogue modules load", async ({page}) => {
  await page.goto(fixtureUrl("capabilities/functions"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByRole("heading", {name: "Function Tools & Groups", exact: true})).toBeVisible();
  const loaded = () => page.evaluate(() => performance.getEntriesByType("resource").map(entry => new URL(entry.name).pathname));
  const yaml = frontendAsset("agent-config-native-yaml.js");
  const initial = await loaded();
  expect(initial).not.toContain(yaml);
  expect(initial).not.toContain(frontendAsset("ha-llm-tools.js"));

  await panel.locator("#function-add").click();
  await panel.locator("#add-tool").click();
  await expect(panel.locator("#tool-yaml")).toBeEditable();
  await expect.poll(loaded).toContain(yaml);
});
