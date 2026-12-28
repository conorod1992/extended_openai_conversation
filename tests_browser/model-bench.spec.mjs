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
        presets:["simple","large"],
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
  await expect(panel.locator("#bench-options")).toContainText("one billable request");
  await expect(panel.locator("#bench-options")).toContainText("usable ID");
  expect(await page.evaluate(() => window.trials)).toEqual([]);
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
  await expect(results.locator(".metric").first()).toContainText("450 ms");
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
  await expect(panel.locator("#bench-results")).toContainText("1 of 5 runs complete");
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
  await expect(results.locator(".metric").last()).toContainText("3 of 3 passed · 1 used for timing");
  await expect(results.locator(".metric").last()).toContainText("600 ms");
  await expect(results.getByText(/different or unverified tier/)).toBeVisible();
  await expect(results).not.toContainText(/ms quicker|ms slower|No change|Average difference/);
  await results.locator("summary").first().click();
  await expect(results).toContainText("Served on Standard · Excluded");
  await expect(results).toContainText("Tier unverified · Excluded");
});

// Replay the Sol trial timings with the first choice deliberately running last in round one.
for (const width of [390,1280]) test("Sol tier report on "+width+"px", async ({page}) => {
  await page.setViewportSize({width,height:844});
  const panel = await setup(page, true);
  const el = id => panel.locator("#bench-"+id);
  await el("toggle").click();
  for (const [id,tier] of [["first","default"],["second","fast"],["third","ultrafast"]]) {
    await el(id).selectOption("sol");
    await el(id+"-tier").selectOption(tier);
  }
  await panel.evaluate(host => {
    Math.random = () => 0.4;
    const call = host.hass.callWS;
    const samples = {default:[1817,977,744],fast:[1114,954,866],ultrafast:[1381,877,466]};
    host.hass.callWS = async request => {
      const row = await call(request);
      if (request.action !== "bench_trial") return row;
      return {...row,passed:true,ms:samples[row.actual_tier].shift()};
    };
  });
  await el("run").press("Enter");
  await expect(el("status")).toHaveText("Comparison complete.");
  const output = el("results");
  const cards = output.locator(".metric");
  await expect(cards.first()).toContainText("Baseline");
  await expect(cards.locator("strong")).toHaveText(["977 ms","954 ms","877 ms"]);
  await expect(cards.locator("span")).toHaveText(Array(3).fill("3 of 3 passed"));
  await expect(output.locator(".metric-grid")).not.toContainText(/average|median|used for timing|Cache hits/i);
  await expect(output.getByText(/Times shown are the median/)).toHaveCount(1);
  await expect(cards.nth(1)).toContainText("23 ms quicker (2.4%)");
  await expect(cards.last()).toContainText("100 ms quicker (10.2%)");
  const details = output.locator("details").first();
  await expect(details.locator("summary")).toHaveText("Individual results and statistics");
  await expect(details.getByText("1179.3 ms average")).toBeHidden();
  await expect(output.locator(".bench-warning")).toContainText("Run the comparison again to check.");
  await expect(output.locator(".bench-warning")).toBeVisible();
  await expect(output.locator("ol").first()).toBeHidden();
  await output.locator("summary").first().press("Enter");
  await expect(details.getByText("1179.3 ms average")).toBeVisible();
  await expect(details.getByText("Average difference vs baseline · 201.3 ms quicker")).toBeVisible();
  await expect(details.getByText("Average difference vs baseline · 271.3 ms quicker")).toBeVisible();
  await expect(output.locator("li")).toHaveCount(9);
  await expect(output.locator("ol").last()).toContainText("466 ms");
  await output.locator("summary").last().press("Space");
  await expect(output.getByText(/As a rough guide/)).toBeVisible();
  expect(await output.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
});

for (const [scenario,baseline,other,delta] of [
  ["slower", [500,500,500], [600,600,600], "100 ms slower (20.0%)"],
  ["small change", [5000,5000,5000], [4999,4999,4999], "1 ms quicker (<0.1%)"],
  ["tie", [500,500,500], [500,500,500], "No change"],
  ["zero baseline", [0,0,0], [100,100,100], "100 ms slower"],
  ["failed baseline", [null,500,500], [100,100,100], null],
  ["no passes", [null,null,null], [null,null,null], null],
]) test("Timing comparison handles "+scenario, async ({page}) => {
  const panel = await setup(page, false);
  await panel.evaluate((host, samples) => {
    const call = host.hass.callWS;
    host.hass.callWS = async request => {
      const row = await call(request);
      if (request.action !== "bench_trial") return row;
      const ms = samples[request.name].shift();
      return {...row,ms:ms ?? 9000,passed:ms !== null};
    };
  }, {luna:baseline,sol:other});
  await panel.locator("#bench-run").click();
  await expect(panel.locator("#bench-status")).toHaveText("Comparison complete.");
  const output = panel.locator("#bench-results");
  await expect(output).not.toContainText(/NaN|Infinity|9000 ms average/);
  const card = output.locator(".metric").last();
  if (delta) await expect(card).toContainText(delta);
  else await expect(card).not.toContainText(/ms quicker|ms slower|No change|Average difference/);
  if (scenario === "no passes") await expect(card).toContainText("No eligible times");
  if (scenario === "zero baseline") await expect(card).not.toContainText("%");
  await expect(output.locator(".bench-warning")).toBeHidden();
});

test("An interrupted comparison keeps the open details and omits provisional differences", async ({page}) => {
  const panel = await setup(page, true, true);
  await panel.locator("#bench-count").selectOption("5");
  await panel.locator("#bench-run").click();
  const output = panel.locator("#bench-results");
  const summary = output.locator("summary").first();
  for (let n=1; n<=8; n++) {
    await expect.poll(() => page.evaluate(() => window.trials.length)).toBe(n);
    if (n===8) await panel.locator("#bench-stop").click();
    await page.evaluate(() => window.releaseTrial());
    await expect(output.locator("li")).toHaveCount(n);
    if (n===1) await summary.press("Space");
    if (n<8) await expect(summary).toBeFocused();
    await expect(output.locator("li").first()).toBeVisible();
  }
  await expect(panel.locator("#bench-status")).toHaveText("Stopped.");
  await expect(output).not.toContainText(/ms quicker|ms slower|No change|Average difference/);
});

test("Auto reports mixed and unverified tiers before expanding details", async ({page}) => {
  const panel = await setup(page, true);
  await panel.locator("#bench-first-tier").selectOption("auto");
  await panel.evaluate(host => {
    const call = host.hass.callWS;
    const tiers = ["default", "fast", null];
    host.hass.callWS = async request => {
      const row = await call(request);
      if (request.action !== "bench_trial") return row;
      return {...row,passed:true,actual_tier:request.name === "luna" ? tiers.shift() : "default"};
    };
  });
  await panel.locator("#bench-run").click();
  await expect(panel.locator("#bench-status")).toHaveText("Comparison complete.");
  const output = panel.locator("#bench-results");
  await expect(output.locator(".metric").first()).toContainText("3 of 3 passed");
  await expect(output.getByText("Includes times with unverified tiers.")).toBeVisible();
  await expect(output.getByText("Includes multiple processing tiers.")).toBeVisible();
  await expect(output).not.toContainText(/ms quicker|ms slower|No change|Average difference/);
});

for (const width of [360,1280]) test("Large home estimates and reported cache use on "+width+"px", async ({page}) => {
  await page.setViewportSize({width,height:844});
  const panel = await setup(page,true);
  const el = id => panel.locator("#bench-"+id);
  await expect(el("preset")).toHaveValue("simple");
  await panel.evaluate(host => {
    const call = host.hass.callWS;
    host.hass.callWS = async request => {
      const row = await call(request);
      if (request.action !== "bench_trial") return row;
      const n = window.trials.length;
      return {...row,preset:request.settings.preset,input_tokens:10120,output_tokens:40,
        cached_tokens:n<=2 ? 0 : n===4 ? null : 9984};
    };
  });
  await el("preset").focus();
  await el("preset").press("ArrowDown");
  await expect(el("task")).toContainText("60,000 total");
  await el("toggle").click();
  await el("count").selectOption("5");
  await expect(el("task")).toContainText("150,000 total");
  await el("toggle").click();
  await el("count").selectOption("3");
  await el("run").press("Enter");
  await expect(el("status")).toHaveText("Comparison complete.");
  const output = el("results");
  await expect(output.locator(".metric-grid")).not.toContainText("Cache hits");
  await expect(output.getByText(/Cache hits · 1 of 2/)).toBeHidden();
  await expect(output).toContainText("Cache hits · 1 of 2 reported · Partial data");
  await expect(output).toContainText("Cache hits · 2 of 3 reported");
  await output.locator("summary").first().press("Space");
  await expect(output.getByText(/Cache hits · 1 of 2/)).toBeVisible();
  await expect(output.getByText(/10120 input · 0 cached · 40 output/).first()).toBeVisible();
  await expect(output.getByText(/unknown cached/)).toBeVisible();
  expect(await panel.locator("#model-bench").evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
  await el("preset").selectOption("simple");
  await expect(output).toBeEmpty();
  await expect(el("task")).toContainText("test switch");
  expect(await page.evaluate(() => window.trials.length)).toBe(6);
});

test("An older backend cannot silently substitute the small test",async ({page}) => {
  const panel = await setup(page,false);
  await panel.locator("#bench-preset").selectOption("large");
  await panel.locator("#bench-run").click();
  await expect(panel.locator("#bench-status")).toContainText("Scenario changed");
  await expect(panel.locator("#bench-results")).toBeEmpty();
  expect(await page.evaluate(() => window.trials)).toEqual(["luna"]);
});

test("A failed run on the wrong tier keeps its warning visible and leaves timing statistics intact", async ({page}) => {
  const panel = await setup(page, true);
  await panel.locator("#bench-count").selectOption("4");
  await panel.evaluate(host => {
    const call = host.hass.callWS;
    host.hass.callWS = async request => {
      const row = await call(request);
      if (request.action === "bench_trial" && !row.passed) return {...row,actual_tier:"fast",ms:9000};
      return row;
    };
  });
  await panel.locator("#bench-run").click();
  await expect(panel.locator("#bench-status")).toHaveText("Comparison complete.");
  const output = panel.locator("#bench-results");
  const card = output.locator(".metric").last();
  await expect(card.getByText(/different or unverified tier/)).toBeVisible();
  await expect(card.locator("span")).toHaveText("3 of 4 passed");
  await expect(card.locator("strong")).toHaveText("600 ms");
  await expect(card).toContainText("150 ms slower (33.3%)");
  await expect(output.locator("ol").last()).toBeHidden();
  await output.locator("summary").first().press("Enter");
  await expect(output.getByText("500 ms average")).toBeVisible();
  await expect(output.getByText("Average difference vs baseline · 50 ms slower")).toBeVisible();
  await expect(output.getByText(/9000 ms · Served on Fast/)).toBeVisible();
});


for (const lost of [false,true]) test("Usage after potentially billed trials, lost acknowledgement="+lost, async ({page}) => {
  await page.setViewportSize({width:lost ? 390 : 1280, height:844});
  await page.goto(fixtureUrl("usage-maintenance/usage",lost ? "&bundle=1" : ""));
  const panel = page.locator("extended-openai-management-panel");
  await expect.poll(() => panel.evaluate(h => h._result?.summary?.today?.total_tokens)).toBe(1234);
  await panel.evaluate(async (host, lost) => {
    const call = host.hass.callWS.bind(host.hass);
    window.trials = [];
    window.dailyReads = 0;
    host.hass.callWS = async m => {
      if (m.action === "bench_models") return {models:["luna","sol"], tiers:{luna:["default"],sol:["default"]}, presets:["simple","large"]};
      if (m.action === "bench_trial") {
        window.trials.push(m.name);
        if (lost) throw new Error("Connection lost");
        return {passed:true,preset:m.settings.preset,ms:700,actual_tier:"default"};
      }
      const result = await call(m);
      if (m.section === "usage" && m.action === "daily") window.dailyReads++;
      if (m.section === "usage" && m.action === "summary") result.today.total_tokens = 1234 + window.trials.length * 10000;
      return result;
    };
    await host._navigate("usage-maintenance","diagnostics");
  }, lost);
  await panel.locator("#bench-load").click();
  await panel.locator("#bench-preset").selectOption("large");
  await panel.locator("#bench-run").press("Enter");
  await expect(panel.locator("#bench-status")).toContainText(lost ? "may be billed" : "Comparison complete.");
  await panel.evaluate(host => host._navigate("usage-maintenance","usage"));
  await expect.poll(() => panel.evaluate(h => h._result?.summary?.today?.total_tokens)).toBe(lost ? 11234 : 61234);
  expect(await page.evaluate(() => [window.trials.length,window.dailyReads])).toEqual([lost ? 1 : 6,1]);
});
