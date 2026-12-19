import {expect, test} from "@playwright/test";
import {fixtureUrl} from "./browser-helpers.mjs";

async function setup(page, bundle, hold = false) {
  await page.goto(fixtureUrl("usage-maintenance/diagnostics", bundle ? "&bundle=1" : ""));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator("#bench-load")).toBeVisible();
  await panel.evaluate((host, hold) => {
    const call = host.hass.callWS.bind(host.hass);
    window.trials = [];
    host.hass.callWS = async request => {
      if (request.action === "bench_models") return {models:["luna","sol"]};
      if (request.action !== "bench_trial") return call(request);
      window.trials.push(request.name);
      if (hold) await new Promise(resolve => { window.releaseTrial = resolve; });
      const n = window.trials.length;
      return {passed:n !== 3, ms:n*100, effort:"low"};
    };
  }, hold);
  await panel.locator("#bench-load").click();
  await expect(panel.locator("#bench-first")).toBeFocused();
  return panel;
}

for (const bundle of [false,true]) test("Model Test Bench alternates trials and reports correct-call median, bundle="+bundle, async ({page}) => {
  await page.setViewportSize({width:bundle ? 390 : 1280,height:844});
  const panel = await setup(page, bundle);
  const run = panel.locator("#bench-run");
  await panel.locator("#bench-second").selectOption("luna");
  await expect(run).toBeDisabled();
  await panel.locator("#bench-second").selectOption("sol");
  await panel.locator("#bench-count").selectOption("4");
  await run.press("Enter");
  await expect(panel.locator("#bench-status")).toContainText("complete");
  expect(await page.evaluate(() => window.trials)).toEqual(["luna","sol","luna","sol","luna","sol","luna","sol"]);
  const results = panel.locator("#bench-results");
  await expect(results).toContainText("3 of 4 passed");
  await expect(results).toContainText("4 of 4 passed");
  await expect(results.locator("li")).toHaveCount(8);
  await expect(results.locator("p").first()).toContainText("500 ms");
  expect(await panel.locator("#model-bench").evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
});

for (const leave of [true,false]) test("Model Test Bench stops subsequent requests, leave="+leave, async ({page}) => {
  const panel = await setup(page, false, true);
  await panel.locator("#bench-run").click();
  await expect.poll(() => page.evaluate(() => window.trials.length)).toBe(1);
  if (leave) await panel.evaluate(host => host._navigate("overview"));
  else await panel.locator("#bench-stop").click();
  await page.evaluate(() => window.releaseTrial());
  if (!leave) await expect(panel.locator("#bench-status")).toHaveText("Stopped.");
  expect(await page.evaluate(() => window.trials)).toEqual(["luna"]);
});
