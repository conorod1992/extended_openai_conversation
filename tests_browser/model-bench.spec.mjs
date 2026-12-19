import {expect, test} from "@playwright/test";
import {fixtureUrl} from "./browser-helpers.mjs";

async function setup(page, bundle, hold = false) {
  await page.goto(fixtureUrl("usage-maintenance/diagnostics", bundle ? "&bundle=1" : ""));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator("#bench-load")).toBeVisible();
  await panel.evaluate((host, hold) => {
    const call = host.hass.callWS.bind(host.hass);
    window.trials = [];
    window.tiers = [];
    Math.random = () => 0;
    host.hass.callWS = async request => {
      if (request.action === "bench_models") return {
        models:["luna","sol","terra"],
        tiers:{luna:["default","auto","fast"], sol:["default","auto","fast","ultrafast"], terra:["default","auto"]},
      };
      if (request.action !== "bench_trial") return call(request);
      window.trials.push(request.name);
      window.tiers.push(request.settings.service_tier);
      if (hold) await new Promise(resolve => { window.releaseTrial = resolve; });
      const n = window.trials.length;
      return {passed:n !== 3, ms:n*100, effort:"low", actual_tier:request.settings.service_tier};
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
  expect(await page.evaluate(() => window.trials)).toEqual(["luna","sol","sol","luna","luna","sol","sol","luna"]);
  const results = panel.locator("#bench-results");
  await expect(results).toContainText("3 of 4 passed");
  await expect(results).toContainText("4 of 4 passed");
  await expect(results.locator("li")).toHaveCount(8);
  await expect(results.locator("p").first()).toContainText("450 ms");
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

test("A provider error stops spending and preserves completed trials", async ({page}) => {
  const panel = await setup(page, true);
  await panel.evaluate(host => {
    const call = host.hass.callWS;
    host.hass.callWS = request => {
      if (request.action === "bench_trial" && window.trials.length === 1) {
        window.trials.push(request.name);
        throw new Error("Quota exceeded");
      }
      return call(request);
    };
  });
  await panel.locator("#bench-count").selectOption("5");
  const run = panel.locator("#bench-run");
  await expect(run).toContainText("10 requests");
  await run.click();
  await expect(panel.locator("#bench-status")).toContainText("Quota exceeded");
  await expect(panel.locator("#bench-results")).toContainText("1 of 1 passed");
  await expect(run).toBeEnabled();
  expect(await page.evaluate(() => window.trials)).toEqual(["luna","sol"]);
});

test("Reattaching the panel retires a pending trial and allows a new comparison", async ({page}) => {
  const panel = await setup(page, false, true);
  await panel.locator("#bench-run").click();
  await expect.poll(() => page.evaluate(() => window.trials.length)).toBe(1);
  await panel.evaluate(host => {
    const parent = host.parentElement;
    host.remove();
    parent.append(host);
    window.releaseTrial();
  });
  await expect(panel.locator("#bench-load:visible, #bench-run:visible")).toBeEnabled();
  expect(await page.evaluate(() => window.trials)).toEqual(["luna"]);
});

for (const bundle of [false,true]) test("Three choices balance positions and reset unsupported tiers, bundle="+bundle, async ({page}) => {
  await page.setViewportSize({width:bundle ? 360 : 1280, height:800});
  const panel = await setup(page, bundle);
  const el = id => panel.locator("#bench-"+id);
  await el("second-tier").selectOption("ultrafast");
  await el("toggle").press("Enter");
  await expect(el("third")).toBeFocused();
  await expect(el("run")).toContainText("9 requests");
  await el("third").selectOption("sol");
  await el("third-tier").selectOption("ultrafast");
  await expect(el("run")).toBeDisabled();
  await el("third").selectOption("terra");
  await expect(el("third-tier")).toHaveValue("default");
  await expect(el("third-tier").locator("option")).toHaveCount(2);
  await panel.evaluate(() => { Math.random = () => 0.6; });
  await el("run").click();
  await expect(el("status")).toHaveText("Comparison complete.");
  expect(await page.evaluate(() => window.trials)).toEqual([
    "sol","terra","luna", "terra","luna","sol", "luna","sol","terra",
  ]);
  expect(await page.evaluate(() => window.tiers)).toEqual([
    "ultrafast","default","default", "default","default","ultrafast", "default","ultrafast","default",
  ]);
  await expect(el("results").locator("h3")).toHaveCount(3);
  expect(await panel.locator("#model-bench").evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
  await el("toggle").click();
  await expect(el("third")).toBeHidden();
  await expect(el("run")).toContainText("6 requests");
  await expect(el("results")).toBeEmpty();
});

test("Same model across tiers separates action passes from verified timings", async ({page}) => {
  const panel = await setup(page, true);
  await panel.locator("#bench-second").selectOption("luna");
  await panel.locator("#bench-second-tier").selectOption("fast");
  await panel.evaluate(host => {
    const call = host.hass.callWS;
    host.hass.callWS = async request => {
      const row = await call(request);
      if (request.action !== "bench_trial") return row;
      const n = window.trials.length;
      return {...row,passed:true,actual_tier:n===2 ? "default" : n===3 ? null : row.actual_tier};
    };
  });
  await panel.locator("#bench-run").click();
  await expect(panel.locator("#bench-status")).toHaveText("Comparison complete.");
  const results = panel.locator("#bench-results");
  await expect(results.locator("h3")).toHaveText(["luna · Standard","luna · Fast"]);
  await expect(results.locator("p").last()).toContainText("3 of 3 passed");
  await expect(results.locator("p").last()).toContainText("600 ms");
  await expect(results).toContainText("Served on Standard · Excluded");
  await expect(results).toContainText("Tier unverified · Excluded");
});
