import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";
import {frontendAsset, frontendDependency, shipped} from "./fixture-assets.mjs";

const guidance = frontendAsset("management-configuration-feature.js");
const guest = frontendAsset("management-guest-feature.js");
const guidanceLoaded = page => page.evaluate(path => performance.getEntriesByType("resource")
  .some(entry => new URL(entry.name).pathname === path), guidance);

test("Home Assistant route paints its intro while configuration assets are still pending", async ({page}) => {
  const errors = trackPageErrors(page);
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  let requested = false;
  await page.route(frontendAsset("agent-config-editor.js"), async route => {
    requested = true;
    await gate;
    await route.continue();
  });

  // Firefox can hold the load event until we release the deliberately stalled asset.
  await page.goto(fixtureUrl("capabilities/home-assistant"), {waitUntil:"commit"});
  const panel = page.locator("extended-openai-management-panel");
  await expect.poll(() => requested).toBe(true);
  await expect(panel.getByRole("heading", {name:"Home Assistant & local handling", exact:true})).toBeVisible();
  await expect(panel.locator("main .loading")).toBeVisible();
  await expect(panel.getByRole("button", {name:"Configure exposed entity context"})).toHaveCount(0);

  release();
  await page.waitForLoadState("load");
  await expect(panel.getByRole("button", {name:"Configure exposed entity context"})).toBeVisible();
  await expect(panel.locator("main .loading")).toHaveCount(0);
  await expect.poll(() => page.evaluate(() => {
    const names = new Set(performance.getEntriesByType("mark").map(entry => entry.name));
    return names.has("extended-openai:cold:route-title-present")
      && names.has("extended-openai:cold:route-title-next-frame");
  })).toBe(true);
  await expectHarnessClean(page, errors);
});

test("Assistant becomes usable while supplemental configuration guidance is pending", async ({page}) => {
  const errors = trackPageErrors(page);
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  let requested = false;
  await page.route(guidance, async route => {
    requested = true;
    await gate;
    await route.continue();
  });

  await page.goto(fixtureUrl("assistant/basics"), {waitUntil:"commit"});
  const panel = page.locator("extended-openai-management-panel");
  await expect.poll(() => requested).toBe(true);
  await expect(panel.locator('[data-config="__title"]')).toBeVisible();
  await expect(panel.locator("main .loading")).toHaveCount(0);

  release();
  await page.waitForLoadState("load");
  await expect.poll(() => guidanceLoaded(page)).toBe(true);
  await expectHarnessClean(page, errors);
});

test("ordinary config routes do not load the Functions editor chunk", async ({page}) => {
  const errors = trackPageErrors(page);
  const assets = [];
  page.on("request", request => assets.push(new URL(request.url()).pathname.split("/").pop()));
  await page.goto(fixtureUrl("assistant/basics"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator('[data-config="__title"]')).toBeVisible();

  await panel.evaluate(host => host._navigate("usage-maintenance", "retention"));
  await expect(panel.locator('[data-config="usage_request_retention_days"]')).toBeVisible();
  await panel.evaluate(host => host._navigate("usage-maintenance", "backup-restore"));
  await expect(panel.getByRole("heading", {name:"Export type", exact:true})).toBeVisible();

  const beforeFunctions = assets.filter(file => file === "agent-config-tools.js" || file.startsWith("agent-config-tools-"));
  expect(beforeFunctions).toEqual([]);

  await panel.evaluate(host => host._navigate("capabilities", "functions"));
  await expect(panel.locator(".tools-surface")).toBeVisible();
  const afterFunctions = assets.filter(file => file === "agent-config-tools.js" || file.startsWith("agent-config-tools-"));
  expect(afterFunctions.length).toBeGreaterThan(0);
  await expectHarnessClean(page, errors);
});

test("Memory Settings becomes usable while configuration guidance is pending", async ({page}) => {
  const errors = trackPageErrors(page);
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  let requested = false;
  await page.route(guidance, async route => {
    requested = true;
    await gate;
    await route.continue();
  });

  await page.goto(fixtureUrl("data-memory/memory-settings"), {waitUntil:"commit"});
  const panel = page.locator("extended-openai-management-panel");
  await expect.poll(() => requested).toBe(true);
  await expect(panel.locator('[data-memory-config="memory_mode"]')).toBeVisible();
  await expect(panel.locator("main .loading")).toHaveCount(0);

  release();
  await page.waitForLoadState("load");
  await expect.poll(() => guidanceLoaded(page)).toBe(true);
  await expectHarnessClean(page, errors);
});

test("cold Overview exposes stable shell, agent, asset, summary, and paint milestones", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("overview"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator(".dashboard-grid")).toBeVisible();
  const required = [
    "extended-openai:cold:module-evaluated",
    "extended-openai:cold:constructed",
    "extended-openai:cold:connected",
    "extended-openai:cold:first-render-start",
    "extended-openai:cold:first-render-complete",
    "extended-openai:cold:shell-start",
    "extended-openai:cold:shell-complete",
    "extended-openai:cold:shell-title-present",
    "extended-openai:cold:shell-next-frame",
    "extended-openai:cold:agents-start",
    "extended-openai:cold:agents-complete",
    "extended-openai:cold:overview-asset-start",
    "extended-openai:cold:overview-asset-complete",
    "extended-openai:cold:overview-summary-start",
    "extended-openai:cold:overview-summary-complete",
    "extended-openai:cold:overview-content-present",
    "extended-openai:cold:overview-content-next-frame",
  ];
  await expect.poll(() => page.evaluate((expected) => {
    const names = new Set(performance.getEntriesByType("mark").map(entry => entry.name));
    return expected.every(name => names.has(name));
  }, required)).toBe(true);
  await expectHarnessClean(page, errors);
});

const lazyJourneys = [
  ["assistant", "basics", "management-configuration-feature", '[data-config="__title"]'],
  ["capabilities", "guest-mode", "management-guest-feature", "#guest-now"],
  ["data-memory", "knowledge", "management-knowledge-feature", "#add-source"],
  ["data-memory", "memories", "management-memory-feature", "#add-memory"],
  ["capabilities", "request-rules", "request-rules-ui", "#rule-search"],
  ["usage-maintenance", "usage", "usage-chart", "#usage-window"],
  ["capabilities", "functions", "agent-config-tools", ".tools-surface"],
];

for (const route of ["overview", "guide"]) {
  for (const bundled of [false, true]) {
    test(`cold ${route} keeps features unloaded and first visits cache them (${bundled ? "bundle" : "source"})`, async ({page, browserName}) => {
      const errors = trackPageErrors(page);
      const assets = [];
      page.on("request", request => assets.push(new URL(request.url()).pathname.split("/").pop()));
      // All engines expose requests. Only Chromium can also report script evaluation.
      if (browserName === "chromium") await page.coverage.startJSCoverage();
      await page.goto(fixtureUrl(route, bundled ? "&bundle=1" : ""));
      const panel = page.locator("extended-openai-management-panel");
      await expect(panel.locator(route === "guide" ? ".guide-search" : ".dashboard-grid")).toBeVisible();
      const coldCoverage = browserName === "chromium" ? await page.coverage.stopJSCoverage() : null;
      const absent = [
        "agent-config-editor", "agent-config-tools", "agent-config-model-presentation", "management-configuration-feature",
        "management-configuration-guidance", "management-configuration-clarity", "management-guest-feature",
        "guest-mode-ui", "management-knowledge-feature", "management-memory-feature", "keyed-collection", "management-temporary-memory", "request-rules-ui",
        "usage-chart", "usage-data", "management-navigation-search", "management-setting-metadata", "management-feature-status", "backup-transfer-ui",
      ];
      for (const name of absent) {
        const matches = file => file === `${name}.js` || file.startsWith(`${name}-`);
        expect(assets.filter(matches), `${name} requested on ${route}`).toEqual([]);
        if (coldCoverage) expect(coldCoverage.filter(entry => matches(entry.url.split("/").pop())), `${name} evaluated on ${route}`).toEqual([]);
      }
      for (const [destination, section, asset, control] of lazyJourneys) {
        await panel.evaluate((host, [p, s]) => host._navigate(p, s), [destination, section]);
        await expect(panel.locator(control)).toBeVisible();
        const loaded = assets.filter(file => file === `${asset}.js` || file.startsWith(`${asset}-`));
        expect(loaded.length, asset).toBeGreaterThan(0);
        await panel.evaluate(host => host._navigate("guide"));
        await panel.evaluate((host, [p, s]) => host._navigate(p, s), [destination, section]);
        await expect(panel.locator(control)).toBeVisible();
        expect(assets.filter(file => loaded.includes(file)), `${asset} requested again`).toEqual(loaded);
      }
      await expectHarnessClean(page, errors);
    });
  }
}

for (const [destination, section, asset, control, backend] of [
  ["data-memory", "knowledge", "management-knowledge-feature", "#add-source", "knowledge"],
  ["capabilities", "guest-mode", "management-guest-feature", "#guest-now", "guest_mode"],
  ["capabilities", "request-rules", "request-rules-ui", "#rule-search", "request_rules"],
  ["data-memory", "memories", "management-memory-feature", "#add-memory", "memories"],
  ["assistant", "basics", "agent-config-editor", '[data-config="__title"]', "configuration"],
]) {
  test(`${asset}: data starts during import and a stale completion cannot replace Guide`, async ({page}) => {
    const errors = trackPageErrors(page);
    let release;
    const gate = new Promise(resolve => { release = resolve; });
    let requested = false;
    await page.route(frontendAsset(asset + ".js"), async route => { requested = true; await gate; await route.continue(); });
    await page.goto(fixtureUrl("guide"));
    const panel = page.locator("extended-openai-management-panel");
    await expect(panel.locator(".guide-search")).toBeVisible();
    await panel.evaluate((host, [p, s]) => { window.pendingLazyNavigation = host._navigate(p, s); }, [destination, section]);
    await expect.poll(() => requested).toBe(true);
    await expect.poll(() => page.evaluate(section => browserHarness.calls.some(call => call.section === section), backend)).toBe(true);
    await panel.evaluate(host => host._navigate("guide"));
    release();
    await page.evaluate(() => window.pendingLazyNavigation);
    await expect(panel.locator(".guide-search")).toBeVisible();
    await expect(panel.locator(control)).toHaveCount(0);
    await panel.evaluate((host, [p, s]) => host._navigate(p, s), [destination, section]);
    await expect(panel.locator(control)).toBeVisible();
    await expectHarnessClean(page, errors);
  });
}

for (const bundled of [false, true]) {
  test(`Memory can load without Diagnostics assets (${bundled ? "bundle" : "source"})`, async ({page}) => {
    const errors = trackPageErrors(page);
    const diagnostics = [];
    const isDiagnosticsAsset = url => /\/management-feature-status(?:-[\w-]+)?\.js$/.test(url.pathname)
      && !url.pathname.includes("/management-feature-status-core");
    await page.route(isDiagnosticsAsset, async route => {
      diagnostics.push(route.request().url());
      await route.abort();
    });
    await page.goto(fixtureUrl("data-memory/memories", bundled ? "&bundle=1" : ""));
    const panel = page.locator("extended-openai-management-panel");
    await expect(panel.locator("#add-memory")).toBeVisible();
    expect(diagnostics).toEqual([]);
    await expectHarnessClean(page, errors);
  });
}

async function prepareReload(page, routeName) {
  const section = "/extended-openai/" + routeName;
  await page.route("**" + section, route => route.fulfill({
    path:"tests_browser/fixture.html", contentType:"text/html",
  }));
  // HA routes omit the fixture's query parameters. Reload the SAME build,
  // even when moving directly to the panel URL after a failed download.
  if (shipped) await page.addInitScript(path => {
    if (location.pathname === path) history.replaceState(null, "", path + "?bundle=1");
  }, section);
}

test("a cold lazy import failure reaches the section error and a fresh load recovers", async ({page}) => {
  await page.route(guest, route => route.abort());
  await page.goto(fixtureUrl("capabilities/guest-mode"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator("main [role=alert]")).toContainText("Unable to load this frontend section");
  expect(await page.evaluate(() => browserHarness.rejections)).toEqual([]);
  await page.unroute(guest);
  await prepareReload(page,"capabilities/guest-mode");
  await panel.locator("#reload-frontend").click();
  await expect(panel.locator("#guest-now")).toBeVisible();
  expect(await page.evaluate(path => performance.getEntriesByType("resource")
    .some(entry => new URL(entry.name).pathname === path), guest)).toBe(true);
});

test("canceling a panel reload after an asset failure preserves the assistant draft", async ({page}) => {
  await page.setViewportSize({width:320,height:568});
  await page.route(guest, route => route.abort());
  await page.goto(fixtureUrl("assistant/basics"));
  const panel = page.locator("extended-openai-management-panel");
  const title = panel.locator('[data-config="__title"]');
  await title.fill("Kept after failure");
  await panel.evaluate(host => host._navigate("capabilities", "guest-mode"));
  const reload = panel.getByRole("button",{name:"Reload panel"});
  await expect(reload).toBeVisible();
  await expect(panel.locator("main [role=alert]")).toContainText("unsaved changes");
  await reload.press("Enter");
  await expect(panel.locator("#confirm-dialog")).toContainText("Discard unsaved changes?");
  await panel.locator("#confirm-cancel").press("Enter");
  await expect(reload).toBeVisible();
  await panel.evaluate(host => host._navigate("assistant", "basics"));
  await expect(title).toHaveValue("Kept after failure");
  expect(await page.evaluate(() => browserHarness.calls.filter(c=>c.action==="save"))).toEqual([]);
});

for (const [routeName, asset, control, dependency] of [
  ["assistant/basics", "agent-config-editor", '[data-config="__title"]', "agent-config-editor-base"],
  ["capabilities/functions", "agent-config-tools", ".tools-surface", "agent-config-tools-base"],
  ["capabilities/request-rules", "request-rules-ui", "#rule-search", "request-rules-ui-core"],
]) {
  for (const child of [false, true]) {
    const resource = child ? frontendDependency(asset + ".js", dependency) : frontendAsset(asset + ".js");
    test((child ? dependency : asset) + ": failed feature load remains unavailable and a fresh page recovers", async ({page}) => {
      await page.route(resource, route => child ? route.fulfill({status:503,body:"Unavailable"}) : route.abort());
      await page.goto(fixtureUrl(routeName));
      const panel = page.locator("extended-openai-management-panel");
      await expect(panel.locator("main [role=alert]")).toContainText("Unable to load this frontend section");
      await expect(panel.locator("main [role=alert]")).not.toContainText(resource);
      await expect(panel.locator("main [role=alert]")).not.toContainText("Home Assistant selection controls");
      await expect(panel.locator(control)).toHaveCount(0);
      expect(await page.evaluate(() => browserHarness.rejections)).toEqual([]);
      await page.unroute(resource);
      await prepareReload(page,routeName);
      await panel.getByRole("button",{name:"Reload panel"}).press("Enter");
      await expect(panel.locator(control)).toBeVisible();
      expect(await page.evaluate(path => performance.getEntriesByType("resource")
        .some(entry => new URL(entry.name).pathname === path),resource)).toBe(true);
      await expect(panel.locator("main [role=alert]")).toHaveCount(0);
      expect(await page.evaluate(() => browserHarness.rejections)).toEqual([]);
    });
  }
}

test("agent changes and reconnects during a shared lazy import keep the newest data", async ({page}) => {
  const errors = trackPageErrors(page);
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  let requests = 0;
  await page.route(guest, async route => { requests++; await gate; await route.continue(); });
  await page.goto(fixtureUrl("guide"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator(".guide-search")).toBeVisible();
  await panel.evaluate(host => {
    host._data.agents.push({...host._selectedAgent(), subentry_id:"second", title:"Second assistant"});
    const original = host._hass.callWS.bind(host._hass);
    host._hass.callWS = async message => {
      const result = await original(message);
      if (message.section === "guest_mode" && message.action === "get") {
        return {...result, config:{...result.config, guest_mode_enabled:message.subentry_id === "second"}};
      }
      return result;
    };
    window.firstGuestNavigation = host._navigate("capabilities", "guest-mode");
  });
  await expect.poll(() => requests).toBe(1);
  await panel.locator("#agent").selectOption("second");
  await expect.poll(() => page.evaluate(() => browserHarness.calls.some(call => call.section === "guest_mode" && call.subentry_id === "second"))).toBe(true);
  await panel.evaluate(host => { host.remove(); document.body.append(host); });
  release();
  await page.evaluate(() => window.firstGuestNavigation);
  await expect(panel.locator("#guest-controls-enabled")).toBeChecked();
  await expect(panel.locator("#agent")).toHaveValue("second");
  expect(requests).toBe(1);
  await expectHarnessClean(page, errors);
});

test("route hover warming waits for intent while focus and pointerdown stay immediate", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("overview"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator(".dashboard-grid")).toBeVisible();

  const result = await panel.evaluate(async (host) => {
    const target = host.shadowRoot.querySelector('.top-nav button[data-page="capabilities"]');
    const outside = host.shadowRoot.querySelector(".page-heading");
    const warmed = [];
    host._warmNavigationTarget = (node) => warmed.push(node.dataset.page || node.dataset.subsection);

    target.dispatchEvent(new PointerEvent("pointerover", {bubbles:true, composed:true}));
    target.dispatchEvent(new PointerEvent("pointerout", {bubbles:true, composed:true, relatedTarget:outside}));
    await new Promise((resolve) => setTimeout(resolve, 130));
    const cancelled = warmed.length;

    target.dispatchEvent(new PointerEvent("pointerover", {bubbles:true, composed:true}));
    await new Promise((resolve) => setTimeout(resolve, 130));
    const afterIntent = [...warmed];

    target.dispatchEvent(new PointerEvent("pointerdown", {bubbles:true, composed:true}));
    const afterPointerDown = [...warmed];

    target.dispatchEvent(new FocusEvent("focusin", {bubbles:true, composed:true}));
    const afterFocus = [...warmed];

    return {cancelled, afterIntent, afterPointerDown, afterFocus};
  });

  expect(result.cancelled).toBe(0);
  expect(result.afterIntent).toEqual(["capabilities"]);
  expect(result.afterPointerDown).toEqual(["capabilities", "capabilities"]);
  expect(result.afterFocus).toEqual(["capabilities", "capabilities", "capabilities"]);
  await expectHarnessClean(page, errors);
});

test("hover does not compete with a cold route but pointerdown still warms the destination", async ({page}) => {
  await page.goto(fixtureUrl("overview"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator(".dashboard-grid")).toBeVisible();
  // The snapshot paints before lazy Overview hydration. Let that replacement
  // finish before simulating a busy route, otherwise hydration clears aria-busy
  // while the hover timer is pending and the test no longer exercises its premise.
  await expect(panel.locator(".eoc-overview-snapshot")).toHaveCount(0);
  await expect(panel.locator(".setup-health")).toBeVisible();
  await expect(panel.locator("#broadcast-card")).not.toContainText("Loading Broadcast");
  await expect.poll(() => panel.evaluate(host => host._busy)).toBe(false);
  const warmed = await panel.evaluate(async host => {
    const target = host.shadowRoot.querySelector('.top-nav button[data-page="capabilities"]');
    const calls = [];
    host._warmNavigationTarget = () => calls.push("warm");
    host.shadowRoot.querySelector("[data-eoc-main]").setAttribute("aria-busy", "true");
    target.dispatchEvent(new PointerEvent("pointerover", {bubbles:true, composed:true}));
    await new Promise(resolve => setTimeout(resolve, 130));
    const hover = calls.length;
    target.dispatchEvent(new PointerEvent("pointerdown", {bubbles:true, composed:true}));
    return {hover, intent:calls.length};
  });
  expect(warmed).toEqual({hover:0, intent:1});
});

test("Overview navigation reuses a strong-intent read without reading on hover", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("guide"));
  const panel = page.locator("extended-openai-management-panel");
  const overview = panel.locator('.top-nav button[data-page="overview"]');
  await overview.hover();
  await page.waitForTimeout(150);
  const reads = () => page.evaluate(() => window.browserHarness.calls.filter(
    (call) => call.section === "overview" && call.action === "primary",
  ).length);
  expect(await reads()).toBe(0);
  await overview.click();
  await expect(panel.locator(".dashboard-grid")).toBeVisible();
  expect(await reads()).toBe(1);
  await expectHarnessClean(page, errors);
});

for (const bundled of [false, true]) {
  test(`Assistant loads only the selected section family (${bundled ? "bundle" : "source"})`, async ({page}) => {
    const errors = trackPageErrors(page);
    const assets = [];
    page.on("request", request => assets.push(new URL(request.url()).pathname.split("/").pop()));
    const fetched = name => assets.some(file => file === `${name}.js` || file.startsWith(`${name}-`));
    await page.goto(fixtureUrl("assistant/basics", bundled ? "&bundle=1" : ""));
    const panel = page.locator("extended-openai-management-panel");
    await expect(panel.locator('[data-config="__title"]')).toBeVisible();
    expect(fetched("agent-config-sections-primary")).toBe(true);
    expect(fetched("management-settings-index")).toBe(false);
    for (const family of ["media", "capabilities", "maintenance"]) {
      expect(fetched(`agent-config-sections-${family}`)).toBe(false);
    }
    await panel.evaluate(host => host._navigate("assistant", "speech"));
    await expect(panel.locator('[data-config="speech_processing_enabled"]')).toBeVisible();
    expect(fetched("agent-config-sections-media")).toBe(true);
    expect(assets.filter(file => file === "agent-config-sections-primary.js" || file.startsWith("agent-config-sections-primary-"))).toHaveLength(1);
    await expectHarnessClean(page, errors);
  });
}

test("Settings Search metadata loads only on first search interaction", async ({page}) => {
  const errors = trackPageErrors(page);
  const assets = [];
  page.on("request", request => assets.push(new URL(request.url()).pathname.split("/").pop()));
  await page.goto(fixtureUrl("overview"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator(".dashboard-grid")).toBeVisible();
  await expect(panel.locator("#settings-search")).toBeVisible();

  // Vite includes the index in the navigation search module. The standalone
  // index must remain deferred in source, and its content must work in both.
  const chunks = ["management-navigation-search", "management-setting-metadata"];
  if (!shipped) chunks.push("management-settings-index");
  const requests = () => assets.filter(file => chunks.some(name => file === name + ".js" || file.startsWith(name + "-")));
  expect(requests()).toEqual([]);
  await panel.locator("#settings-search").focus();
  for (const name of chunks) {
    await expect.poll(() => requests().filter(file => file === name + ".js" || file.startsWith(name + "-")).length).toBe(1);
  }
  const firstSearchAssets = requests();
  await panel.locator("#settings-search").fill("assistant name");
  await expect(panel.locator(".settings-result").first()).toContainText("Assistant name");
  const indexed = await page.evaluate(async path => {
    const {SETTINGS_SEARCH_PROJECTION} = await import(path);
    return SETTINGS_SEARCH_PROJECTION.map(row => row.item.configKey);
  }, frontendAsset("management-navigation-search.js"));
  expect(indexed).toContain("__title");
  await panel.evaluate(host => host._navigate("guide"));
  await panel.locator("#settings-search").focus();
  expect(requests()).toEqual(firstSearchAssets);
  await expectHarnessClean(page, errors);
});

test("Usage data loader remains behind the Usage route", async ({page}) => {
  const errors = trackPageErrors(page);
  const assets = [];
  page.on("request", request => assets.push(new URL(request.url()).pathname.split("/").pop()));
  await page.goto(fixtureUrl("overview"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator(".dashboard-grid")).toBeVisible();

  const usageData = () => assets.filter(file => file === "usage-data.js" || file.startsWith("usage-data-"));
  expect(usageData()).toEqual([]);

  await panel.evaluate(host => host._navigate("usage-maintenance", "usage"));
  await expect(panel.locator("#usage-window")).toBeVisible();
  expect(usageData().length).toBeGreaterThan(0);
  const first = [...usageData()];

  await panel.evaluate(host => host._navigate("guide"));
  await panel.evaluate(host => host._navigate("usage-maintenance", "usage"));
  await expect(panel.locator("#usage-window")).toBeVisible();
  expect(usageData()).toEqual(first);
  await expectHarnessClean(page, errors);
});

test("search into a cold configuration route retains focus until its assets arrive", async ({page}) => {
  const errors = trackPageErrors(page);
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  let requested = false;
  await page.route(guidance, async route => { requested = true; await gate; await route.continue(); });
  await page.goto(fixtureUrl("guide"));
  const panel = page.locator("extended-openai-management-panel");
  await panel.locator("#settings-search").pressSequentially("assistant name");
  await expect.poll(() => panel.locator(".search-results").getAttribute("data-search-query")).toBe("assistant name");
  await panel.locator(".settings-result").filter({hasText: "Assistant name"}).first().click();
  await expect.poll(() => requested).toBe(true);
  release();
  await expect(panel.locator('[data-config="__title"]')).toBeFocused();
  await page.goBack();
  await expect(panel.locator(".guide-search")).toBeVisible();
  await page.goForward();
  await expect(panel.locator('[data-config="__title"]')).toBeVisible();
  await expectHarnessClean(page, errors);
});

test("visiting lazy routes keeps the panel prototype fixed and feature imports lazy", async ({page}) => {
  const errors = trackPageErrors(page);
  const assets = [];
  page.on("request", (request) => assets.push(request.url()));
  await page.goto(fixtureUrl("guide"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator(".guide-search")).toBeVisible();
  for (const name of ["quiet-hours-ui.js", "management-function-repair.js", "agent-config-tools.js", "usage-chart.js", "debug-panel.js", "management-provider-credentials.js"]) {
    expect(assets.some((url) => new URL(url).pathname === frontendAsset(name)), name).toBe(false);
  }
  const unchanged = await page.evaluate(async () => {
    const {panel} = window.browserHarness;
    const prototype = Object.getPrototypeOf(panel);
    const before = Object.getOwnPropertyDescriptors(prototype);
    Object.freeze(prototype);
    for (const [page, section] of [
      ["capabilities", "quiet-hours"], ["capabilities", "functions"],
      ["usage-maintenance", "usage"], ["usage-maintenance", "diagnostics"],
      ["usage-maintenance", "request-debug"], ["usage-maintenance", "usage"],
    ]) {
      await panel._navigate(page, section);
      panel._render(); panel._render();
    }
    return Object.keys(before).every((key) => {
      const after = Object.getOwnPropertyDescriptor(prototype, key);
      return after.value === before[key].value && after.get === before[key].get && after.set === before[key].set;
    });
  });
  expect(unchanged).toBe(true);
  await expect(panel.getByRole("heading", {name:"Usage period",exact:true})).toBeVisible();
  await expectHarnessClean(page, errors);
});

test("embedded Debug pins its assistant and binds paged view/copy once", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("guide"));
  await expect(page.locator("extended-openai-management-panel .guide-search")).toBeVisible();
  await page.evaluate(async () => {
    const {panel,hass} = window.browserHarness;
    const original = hass.callWS.bind(hass);
    const agent = panel._selectedAgent();
    localStorage.setItem("extended-openai-debug-agent", "other-agent");
    window.lazyDebugCalls = [];
    hass.callWS = async (message) => {
      if (message.type !== "extended_openai_conversation_responses/request_debug") return original(message);
      window.lazyDebugCalls.push(message);
      if (message.action === "agents") return {agents:[agent,{...agent,subentry_id:"other-agent",title:"Other"}]};
      if (message.action === "runs") return {enabled:true,limit:10,count:1,runs:[{debug_id:"debug-one",successful:true,continuity_mode:"device",resolved_conversation_id:"conversation-one"}]};
      if (message.action === "get") return {trace:{debug_id:"debug-one",page:message.provider_offset,provider_requests:[{number:message.provider_offset}],management_projection:{provider_requests:{offset:message.provider_offset,limit:5,returned:5,total:10,has_more:message.provider_offset === 0,next_offset:5}}}};
      return {};
    };
    await panel._navigate("usage-maintenance","request-debug");
  });
  const debug = page.locator("extended-openai-debug-panel");
  await expect(debug.locator('[data-view="debug-one"]:visible')).toBeVisible();
  await expect(debug.locator("#agent")).not.toBeVisible();
  const runs = await page.evaluate(() => window.lazyDebugCalls.filter((call)=>call.action === "runs"));
  expect(runs).toHaveLength(1);
  expect(runs[0].subentry_id).not.toBe("other-agent");
  await page.evaluate(() => {
    const panel = window.browserHarness.panel;
    panel._render(); panel._render();
    const debug = panel.shadowRoot.querySelector("extended-openai-debug-panel");
    window.lazyDebugCopies = [];
    debug._copyText = async (text) => { window.lazyDebugCopies.push(text); };
  });
  await debug.locator('[data-view="debug-one"]:visible').click();
  await expect(debug.locator("#debug-provider-status")).toHaveText("Provider requests 1\u20135 of 10");
  await debug.locator("#debug-provider-next").click();
  await expect(debug.locator("#debug-provider-status")).toHaveText("Provider requests 6\u201310 of 10");
  await debug.locator("#copy-debug-log").click();
  await expect.poll(() => page.evaluate(() => window.lazyDebugCopies.length)).toBe(1);
  expect(await page.evaluate(() => JSON.parse(window.lazyDebugCopies[0]).page)).toBe(5);
  expect(await page.evaluate(() => window.lazyDebugCalls.filter((call)=>call.action === "get").map((call)=>call.provider_offset))).toEqual([0,5]);
  await expectHarnessClean(page, errors);
});

test("Usage request details bind once after repeated explicit binding", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("usage-maintenance/usage"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator("#usage-window")).toBeVisible();
  await page.evaluate(async (usagePath) => {
    const {panel,hass} = window.browserHarness;
    const original = hass.callWS.bind(hass);
    window.lazyUsageCalls = [];
    hass.callWS = async (message) => { window.lazyUsageCalls.push(message); return original(message); };
    panel._result = {...panel._result,runs:{runs:[
      {run_id:"run-one",successful:false,error_type:"Example",request_count:1},
      {run_id:"run-two",successful:true,request_count:1},
    ]}};
    panel._render(); panel._render();
    const usage = usagePath
      ? await import(usagePath)
      : (await import("/custom_components/extended_openai_conversation_responses/frontend/management-route.js"))
        .getRouteFeature("usage-maintenance/usage");
    usage.bindUsageDiagnostics(panel); usage.bindUsageDiagnostics(panel);
  }, shipped ? frontendAsset("usage-chart.js") : null);
  await expect(panel.locator('[data-usage-run-id="run-one"]')).toHaveCount(1);
  await expect(panel.locator('[data-usage-recent-run-id="run-one"]')).toHaveCount(1);
  await panel.locator(".usage-run-details").click();
  await expect(panel.locator("#usage-request-dialog")).toHaveJSProperty("open",true);
  expect(await page.evaluate(() => window.lazyUsageCalls.filter((call)=>call.section === "usage" && call.action === "requests").length)).toBe(1);
  await page.keyboard.press("Escape");
  await expect(panel.locator("#usage-request-dialog")).toHaveJSProperty("open",false);
  await panel.locator('[data-usage-recent-run-id="run-two"]').click();
  await expect(panel.locator("#usage-request-dialog")).toHaveJSProperty("open",true);
  await page.keyboard.press("Escape");
  await expect(panel.locator("#usage-request-dialog")).toHaveJSProperty("open",false);
  await panel.getByRole("button", {name:"Browse retained requests"}).click();
  await expect(panel.locator("#usage-request-dialog")).toHaveJSProperty("open",true);
  expect(await page.evaluate(() => window.lazyUsageCalls
    .filter(call => call.section === "usage" && call.action === "requests")
    .map(call => call.all_requests ? "all" : call.run_id))).toEqual(["run-one","run-two","all"]);
  await expectHarnessClean(page, errors);
});

test("credential diagnostics result handler is disposed on disconnect and restored on reconnect", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("usage-maintenance/diagnostics"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator("#eoc-credentials-recovery")).toBeVisible();
  const result = await page.evaluate(async () => {
    const {panel} = window.browserHarness;
    const handler = panel._eocProviderCredentialResultHandler;
    let removed = 0;
    const originalRemove = panel.shadowRoot.removeEventListener.bind(panel.shadowRoot);
    panel.shadowRoot.removeEventListener = (type, listener, options) => {
      if (type === "eoc-diagnostics-result" && listener === handler) removed++;
      return originalRemove(type, listener, options);
    };
    panel.remove();
    const cleared = panel._eocProviderCredentialResultHandler === null;
    document.body.append(panel);
    const restarted = panel._eocProviderCredentialResultHandler !== null
      && panel._eocProviderCredentialResultHandler !== handler;
    await panel._navigate("guide");
    return {removed,cleared,restarted,afterNavigation:panel._eocProviderCredentialResultHandler === null};
  });
  expect(result).toEqual({removed:1,cleared:true,restarted:true,afterNavigation:true});
  await expectHarnessClean(page, errors);
});

test("configuration conflicts refresh the baseline and require review before a second write", async ({page}) => {
  await page.goto(fixtureUrl("assistant/basics", "&bundle=1"));
  const panel = page.locator("extended-openai-management-panel");
  const title = panel.locator('[data-config="__title"]');
  await title.fill("My title");
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    window.conflictReads = {writes:[], reads:0};
    host.hass.callWS = async request => {
      if (request.section !== "configuration") return call(request);
      if (request.action === "get") {
        conflictReads.reads++;
        return {...await call(request), title:"Another administrator's title", revision:"conflict-fresh"};
      }
      if (request.action !== "save") return call(request);
      conflictReads.writes.push(request.revision);
      if (conflictReads.writes.length === 1) throw {code:"invalid_request", message:"Configuration changed in another tab. Reload the latest saved settings before saving."};
      return {...browserHarness.getState().configuration, valid:true, title:request.title, revision:"saved-after-review"};
    };
  });
  const save = panel.locator("#save-config");
  await save.click();
  await expect(panel.locator("#toast")).toContainText("Refresh settings to review the latest values");
  await expect(save).toHaveAccessibleName("Refresh settings");
  await expect(title).toHaveValue("My title");
  expect(await page.evaluate(() => conflictReads.writes.length)).toBe(1);
  await save.click();
  await expect(panel.locator("#toast")).toContainText("Configuration refreshed");
  await expect(title).toHaveValue("My title");
  expect(await page.evaluate(() => conflictReads.writes.length)).toBe(1);
  await expect(save).toHaveAccessibleName("Save changes");
  await save.click();
  await expect(panel.getByRole("heading", {name:"Save over newer settings?"})).toBeVisible();
  await panel.getByRole("button", {name:"Save my changes"}).click();
  await expect(panel.locator("#toast")).toContainText("Changes saved");
  expect(await page.evaluate(() => conflictReads.writes)).toEqual(["fixture-7", "conflict-fresh"]);
});

test("authoritative catalogue retirement hides protected settings and preserves a removed assistant draft", async ({page}) => {
  await page.goto(fixtureUrl("assistant/basics", "&bundle=1"));
  const panel = page.locator("extended-openai-management-panel");
  const title = panel.locator('[data-config="__title"]');
  await title.fill("Unsaved original assistant");
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    const agents = structuredClone(host._data.agents);
    const available = {...agents[0], subentry_id:"other-available-agent", title:"Available assistant"};
    window.membership = {mode:"malformed", dispatches:0};
    host.hass.callWS = async request => {
      if (request.action === "agents") {
        if (membership.mode === "malformed") return {agents:[null], is_admin:true};
        return {agents:membership.mode === "removed" ? [available] : [...agents, available], is_admin:membership.mode !== "denied"};
      }
      if (request.section === "configuration" && request.action === "save") membership.dispatches++;
      return call(request);
    };
  });
  const refresh = () => panel.evaluate(async host => {
    try { return Boolean(await host._loadAgents(host._agentId, null, null, {preserveAuthoringOnFailure:true})); }
    catch (_) { return false; }
  });
  expect(await refresh()).toBe(false);
  await expect(title).toHaveValue("Unsaved original assistant");
  await page.evaluate(() => { membership.mode = "denied"; });
  expect(await refresh()).toBe(true);
  await expect(title).toHaveCount(0);
  await expect(panel.locator("#save-config")).toHaveCount(0);
  await expect(panel.getByText("Administrator permission is required for this section.")).toBeVisible();
  await page.evaluate(() => { membership.mode = "restored"; });
  expect(await refresh()).toBe(true);
  await expect(title).toHaveValue("Unsaved original assistant");
  await page.evaluate(() => { membership.mode = "removed"; });
  expect(await refresh()).toBe(true);
  await expect(panel.getByRole("heading", {name:"Assistant removed"})).toBeVisible();
  await expect(panel.getByRole("textbox", {name:/Unsaved values for/})).toHaveValue(/Unsaved original assistant/);
  await expect(panel.locator("#save-config")).toHaveCount(0);
  await panel.locator("#agent").selectOption("other-available-agent");
  await expect(panel.getByRole("button", {name:"Choose assistant"})).not.toHaveClass(/danger/);
  await panel.getByRole("button", {name:"Choose assistant"}).click();
  await expect(title).not.toHaveValue("Unsaved original assistant");
  expect(await page.evaluate(() => membership.dispatches)).toBe(0);
});

test("Local Handling retries missing metadata and reads it again on the next visit", async ({page}) => {
  await page.goto(fixtureUrl("assistant/basics", "&bundle=1"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator('[data-config="__title"]')).toBeVisible();
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    window.localMetadataReads = 0;
    host.hass.callWS = async request => {
      if (request.section !== "configuration" || request.action !== "live_metadata" || !request.metadata_keys?.includes("local_handling")) {
        return call(request);
      }
      localMetadataReads++;
      if (localMetadataReads === 1) return {};
      return {local_handling:{supported:localMetadataReads === 2, intents:[], pipeline_conflicts:[]}};
    };
    return host._navigate("capabilities", "home-assistant");
  });
  const retry = panel.getByRole("button", {name:"Retry command list"});
  await expect(retry).toBeVisible();
  await expect(panel.getByText("No Home Assistant command types are currently registered.")).toHaveCount(0);
  await retry.click();
  await expect(retry).toHaveCount(0);
  await expect(panel.locator(".local-handling-layout")).toContainText("No Home Assistant command types are currently registered.");
  await panel.evaluate(async host => {
    await host._navigate("overview");
    await host._navigate("capabilities", "home-assistant");
  });
  await expect(panel.getByText("Local handling is not available", {exact:true})).toBeVisible();
  expect(await page.evaluate(() => localMetadataReads)).toBe(3);
});

test("cancelled Settings Search navigation keeps its query and clears no future focus target", async ({page}) => {
  await page.goto(fixtureUrl("overview", "&bundle=1"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator(".dashboard-grid")).toBeVisible();
  await panel.evaluate(host => {
    host._unsavedState.register("search-navigation-test", {
      dirty: () => true,
      owns: () => false,
      discard: () => {},
    });
  });
  const search = panel.locator("#settings-search");
  await search.fill("temperature");
  const result = panel.locator('.settings-result[data-target="config-temperature"]').first();
  await result.click();
  await expect(panel.locator("#confirm-dialog")).toHaveJSProperty("open", true);
  await panel.locator("#confirm-cancel").click();
  await expect(search).toHaveValue("temperature");
  await expect(result).toBeVisible();
  expect(await panel.evaluate(host => host._pendingSettingFocus ?? null)).toBeNull();
  await expect(panel.locator(".dashboard-grid")).toBeVisible();
});

test("a native editor context failure leaves assistant settings and drafts usable", async ({page}) => {
  await page.goto(fixtureUrl("assistant/basics", "&bundle=1"));
  const panel = page.locator("extended-openai-management-panel");
  const title = panel.locator('[data-config="__title"]');
  await title.fill("Keep editing");
  await panel.evaluate(host => {
    const picker = document.createElement("ha-entity-picker");
    Object.defineProperty(picker, "hass", {set() { throw new Error("Injected native setter failure"); }});
    picker.hidden = true;
    host.shadowRoot.querySelector("main").append(picker);
    host.hass = {...host.hass};
  });
  await expect(panel.locator("#toast")).toContainText("A Home Assistant editor could not update");
  await expect(title).toHaveValue("Keep editing");
  await expect(panel.locator("#save-config")).toBeEnabled();
  await title.fill("Still editing");
  await expect(title).toHaveValue("Still editing");
});

test("failed observed permission changes can be retried on a restricted route", async ({page}) => {
  await page.goto(fixtureUrl("assistant/basics"));
  const panel = page.locator("extended-openai-management-panel");
  const title = panel.locator('[data-config="__title"]');
  await expect(title).toBeVisible();
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    window.roleChange = {admin:true, fail:false, reads:0, saves:0};
    host.hass = {...host.hass, user:{id:"role-user", is_admin:true}, callWS:async request => {
      if (request.action === "agents") {
        roleChange.reads++;
        if (roleChange.fail) throw new Error("Catalogue transport failed");
        return {...await call(request), is_admin:roleChange.admin};
      }
      if (request.section === "configuration" && request.action === "save") roleChange.saves++;
      return call(request);
    }};
    window.changeRole = admin => {
      Object.assign(roleChange, {admin, fail:true});
      host.hass = {...host.hass, user:{id:"role-user", is_admin:admin}};
    };
  });
  await title.fill("Original account's unsaved name");
  await page.evaluate(() => changeRole(false));
  const retry = panel.getByRole("button", {name:"Retry assistant access"});
  await expect(retry).toBeVisible();
  await expect(title).toHaveCount(0);
  await expect(panel.locator("#save-config")).toHaveCount(0);
  await page.evaluate(() => { roleChange.fail = false; });
  await retry.click();
  await expect(retry).toHaveCount(0);
  await expect(panel.getByText("Administrator permission is required for this section.")).toBeVisible();
  await page.evaluate(() => changeRole(true));
  await expect(retry).toBeVisible();
  await expect(title).toHaveCount(0);
  await panel.evaluate(host => {
    roleChange.fail = false;
    host.hass = {...host.hass};
    host.hass = {...host.hass};
  });
  await expect(retry).toBeVisible();
  await retry.click();
  await expect(title).toHaveValue("Original account's unsaved name");
  expect(await page.evaluate(() => [roleChange.reads, roleChange.saves])).toEqual([4, 0]);
});

test("recovered editor and removed assistant copies survive panel replacement under their original owner", async ({page}) => {
  await page.goto(fixtureUrl("data-memory/memories", "&agents=2"));
  const panel = page.locator("extended-openai-management-panel");
  const content = panel.locator("#memory-content");
  await expect(panel.locator(".memory-edit-button").first()).toBeVisible();
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    window.copyRecovery = {admin:true, removed:false, dispatches:0};
    host.hass = {...host.hass, user:{id:"copy-owner", is_admin:true}, callWS:async request => {
      if (request.action === "agents") {
        const data = await call(request);
        return {...data, is_admin:copyRecovery.admin, agents:copyRecovery.removed ? data.agents.slice(1) : data.agents};
      }
      if (["save", "update", "upsert"].includes(request.action)) copyRecovery.dispatches++;
      return call(request);
    }};
    window.remountRecoveryPanel = (user = "copy-owner") => {
      const current = browserHarness.panel;
      const fresh = document.createElement(current.localName);
      fresh.hass = {...current.hass, user:{id:user, is_admin:copyRecovery.admin}};
      current.replaceWith(fresh);
      browserHarness.panel = fresh;
    };
  });
  await panel.locator(".memory-edit-button").first().click();
  await content.fill("Authored private editor text");
  await panel.evaluate(async host => {
    copyRecovery.admin = false;
    await host._loadAgents(host._agentId);
    remountRecoveryPanel();
  });
  await expect(panel.getByRole("heading", {name:"Long-term memories"})).toBeVisible();
  await expect(panel.getByText("Recovered editor values")).toHaveCount(0);
  await page.evaluate(() => { copyRecovery.admin = true; remountRecoveryPanel("other-account"); });
  await expect(panel.getByRole("heading", {name:"Long-term memories"})).toBeVisible();
  await expect(panel.getByText("Recovered editor values")).toHaveCount(0);
  await page.evaluate(() => remountRecoveryPanel());
  await panel.getByText("Recovered editor values").click();
  await expect(panel.getByRole("textbox", {name:/before the permission change/})).toHaveValue(/Authored private editor text/);
  await panel.getByRole("button", {name:"Dismiss recovered values"}).click();
  await expect(panel.getByText("Recovered editor values")).toHaveCount(0);

  await panel.evaluate(host => host._navigate("assistant", "basics"));
  await panel.locator('[data-config="__title"]').fill("Unsaved removed identity");
  await panel.evaluate(host => {
    Object.assign(copyRecovery, {admin:false, removed:true});
    host.hass = {...host.hass, user:{id:"copy-owner", is_admin:false}};
  });
  await expect(panel.getByRole("heading", {name:"Assistant removed"})).toBeVisible();
  await expect(panel.getByRole("textbox", {name:/Unsaved values for/})).toHaveCount(0);
  await page.evaluate(() => { copyRecovery.admin = true; remountRecoveryPanel(); });
  const copy = panel.getByText("Recovered values for Jarvis");
  await copy.click();
  await expect(panel.getByRole("textbox", {name:/Unsaved values for Jarvis/})).toHaveValue(/Unsaved removed identity/);
  await expect(panel.locator('[data-config="__title"]')).not.toHaveValue("Unsaved removed identity");
  expect(await page.evaluate(() => !window.dispatchEvent(new Event("beforeunload", {cancelable:true})))).toBe(true);
  await panel.getByRole("button", {name:"Dismiss recovered values"}).click();
  await page.evaluate(() => remountRecoveryPanel());
  await expect(copy).toHaveCount(0);
  expect(await page.evaluate(() => !window.dispatchEvent(new Event("beforeunload", {cancelable:true})))).toBe(false);
  expect(await page.evaluate(() => copyRecovery.dispatches)).toBe(0);
});

test("incomplete full configuration replies retain the draft and require recovery before another write", async ({page}) => {
  await page.goto(fixtureUrl("assistant/basics"));
  const panel = page.locator("extended-openai-management-panel");
  const limit = panel.locator('[data-config="max_tokens"]');
  await limit.fill("1321");
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    window.configCoverage = {complete:false, writes:0, reads:0};
    host.hass.callWS = async request => {
      const result = await call(request);
      if (request.section !== "configuration" || !["save", "get"].includes(request.action)) return result;
      if (request.action === "save") configCoverage.writes++;
      else configCoverage.reads++;
      return configCoverage.complete ? result
        : {valid:true, title:result.title, revision:result.revision, config:{chat_model:result.config.chat_model}};
    };
  });
  const save = panel.locator("#save-config");
  await save.click();
  await expect(panel.locator("#toast")).toContainText("did not confirm");
  await expect(limit).toHaveValue("1321");
  await expect(panel.locator('[data-config="__title"]')).toHaveValue("Jarvis");
  await save.click();
  await expect(panel.locator("#toast")).toContainText("invalid assistant configuration");
  await expect(limit).toHaveValue("1321");
  expect(await page.evaluate(() => [configCoverage.writes, configCoverage.reads])).toEqual([1, 1]);
  await page.evaluate(() => { configCoverage.complete = true; });
  await save.click();
  await expect(panel.locator("#toast")).toContainText("Configuration refreshed");
  await expect(limit).toHaveValue("1321");
  await expect(save).toHaveCount(0);
  expect(await page.evaluate(() => [configCoverage.writes, configCoverage.reads])).toEqual([1, 2]);
});
