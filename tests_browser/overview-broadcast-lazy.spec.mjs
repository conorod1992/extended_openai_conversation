test("Overview snapshot is usable while the full implementation is still loading", async ({page}) => {
  const errors = trackPageErrors(page);
  let release;
  const requested = new Promise((resolve) => {
    page.route("**/overview-page-impl*.js", async (route) => {
      await new Promise((unblock) => {
        release = unblock;
        resolve();
      });
      await route.continue();
    });
  });

  await page.goto(fixtureUrl("overview"), {waitUntil:"domcontentloaded"});
  const panel = page.locator("extended-openai-management-panel");
  await requested;

  await expect(panel.locator(".eoc-overview-snapshot")).toBeVisible();
  await expect(panel.locator(".dashboard-card")).toHaveCount(8);
  const assistantCard = panel.locator(".dashboard-card").first();
  await expect(assistantCard.locator("h3")).not.toBeEmpty();
  await expect(assistantCard.locator("strong")).toContainText("·");
  await expect(assistantCard.locator("button[data-page='assistant'][data-subsection='basics']")).toBeVisible();
  await expect(panel.locator(".setup-health")).toHaveCount(0);
  expect(await page.evaluate(() =>
    performance.getEntriesByType("mark")
      .some((entry) => entry.name === "extended-openai:cold:overview-content-present")
  )).toBe(true);

  release();
  await expect(panel.locator(".eoc-overview-snapshot")).toHaveCount(0);
  await expect(panel.locator(".setup-health")).toBeVisible();
  await expectHarnessClean(page, errors);
});

import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

test("Broadcast mounts during stalled Overview detail and reconciles live controls", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("guide"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator(".guide-search")).toBeVisible();
  await panel.evaluate(host => {
    const original = host._hass.callWS.bind(host._hass);
    host._broadcastFixture = {updated:false, enabled:true};
    host._hass.callWS = async request => {
      if (request.section === "overview" && request.action === "detail" && request.kind === "memory") {
        await new Promise(resolve => { host._releaseOverviewMemory = resolve; });
      }
      if (request.type?.endsWith("/broadcast") && request.action === "snapshot") {
        const {updated, enabled} = host._broadcastFixture;
        return {
          enabled, can_manage:true, builtin_voice_command:!updated,
          catalog:{areas:[], satellites:[{
            id:"assist_satellite.kitchen", name:"Kitchen", state:updated ? "busy" : "idle",
          }]},
          history:[],
          pending:[{id:"pending", status:"queued", message:"Cooking", created_at:new Date().toISOString(), deliveries:{}}],
        };
      }
      return original(request);
    };
  });
  await panel.locator('.top-nav button[data-page="overview"]').click();
  await expect.poll(() => panel.evaluate(host => typeof host._releaseOverviewMemory)).toBe("function");
  const message = panel.locator("#broadcast-message");
  const target = panel.locator('[data-broadcast-entity="assist_satellite.kitchen"]');
  await target.check();
  await message.fill("Keep this draft");
  await message.evaluate(input => input.setSelectionRange(2, 6));
  await panel.evaluate(host => {
    host._broadcastFixture.updated = true;
    host._releaseOverviewMemory();
  });
  await expect(panel.locator("#broadcast-builtin-voice-command")).not.toBeChecked();
  await expect(panel.locator(".broadcast-target")).toContainText("Busy");
  await expect(target).toBeChecked();
  await expect(message).toBeFocused();
  expect(await message.evaluate(input => [input.selectionStart, input.selectionEnd])).toEqual([2, 6]);

  await panel.evaluate(host => { host._broadcastFixture.enabled = false; });
  await expect(panel.locator("#broadcast-enabled")).not.toBeChecked();
  await expect(message).toHaveCount(0);
  await panel.evaluate(host => { host._broadcastFixture.enabled = true; });
  await expect(message).toHaveValue("Keep this draft");
  await expect(target).toBeChecked();
  await expectHarnessClean(page, errors);
});

test("Overview is usable while Broadcast implementation is still loading", async ({page}) => {
  const errors = trackPageErrors(page);
  let release;
  const requested = new Promise((resolve) => {
    page.route("**/overview-broadcast*.js", async (route) => {
      await new Promise((unblock) => {
        release = unblock;
        resolve();
      });
      await route.continue();
    });
  });

  await page.goto(fixtureUrl("overview"));
  const panel = page.locator("extended-openai-management-panel");
  await requested;

  await expect(panel.locator(".dashboard-grid")).toBeVisible();
  await expect(panel.locator(".setup-health")).toBeVisible();
  await expect(panel.locator("#broadcast-card")).toContainText("Loading Broadcast…");
  await expect(panel.locator("#broadcast-enabled")).toHaveCount(0);

  expect(await page.evaluate(() =>
    performance.getEntriesByType("mark")
      .some((entry) => entry.name === "extended-openai:cold:overview-content-present")
  )).toBe(true);

  release();
  await expect(panel.locator("#broadcast-card")).not.toContainText("Loading Broadcast…");
  await expect(panel.locator("#broadcast-card")).toContainText("Broadcast");
  await expectHarnessClean(page, errors);
});

test("leaving Overview while Broadcast loads prevents stale hydration", async ({page}) => {
  const errors = trackPageErrors(page);
  let release;
  const requested = new Promise((resolve) => {
    page.route("**/overview-broadcast*.js", async (route) => {
      await new Promise((unblock) => {
        release = unblock;
        resolve();
      });
      await route.continue();
    });
  });

  await page.goto(fixtureUrl("overview"));
  const panel = page.locator("extended-openai-management-panel");
  await requested;
  await panel.evaluate((host) => host._navigate("guide"));
  await expect(panel.locator(".guide-search")).toBeVisible();

  release();
  await page.waitForTimeout(0);
  await expect(panel.locator(".guide-search")).toBeVisible();
  await expect(panel.locator("#broadcast-card")).toHaveCount(0);
  await expectHarnessClean(page, errors);
});

test("reloading Overview restarts Broadcast polling without replacing the composer", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("assistant/basics", "&bundle=1"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator('[data-config="__title"]')).toBeVisible();
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    window.broadcastReloadReads = 0;
    host.hass.callWS = async request => {
      if (!request.type.endsWith("/broadcast") || request.action !== "snapshot") return call(request);
      const delivered = window.broadcastReloading && ++window.broadcastReloadReads > 1;
      const item = {id:"pending-delivery", message:"Waiting announcement", created_at:new Date().toISOString(),
        deliveries:{"assist_satellite.kitchen":{status:delivered ? "delivered" : "waiting_idle"}}};
      return {enabled:true, can_manage:true, catalog:{satellites:[{id:"assist_satellite.kitchen", name:"Kitchen"}]},
        pending:delivered ? [] : [item], history:delivered ? [item] : []};
    };
    return host._navigate("overview");
  });
  const composer = panel.locator("#broadcast-message");
  await composer.fill("An unsent draft");
  const original = await composer.elementHandle();
  const history = panel.locator(".broadcast-history");
  await expect(history).toContainText("Waiting for idle");
  await panel.evaluate(host => {
    host._eocSectionCacheTimes.set(host._sectionCacheKey("overview"), Date.now() - 60000);
    window.broadcastReloading = true;
  });
  await panel.locator('.top-nav button[data-page="overview"]').click();
  await composer.evaluate(node => { node.focus(); node.setSelectionRange(5, 5); });
  await expect(history).toContainText("Service completed");
  expect(await page.evaluate(() => window.broadcastReloadReads)).toBeGreaterThanOrEqual(2);
  expect(await original.evaluate(node => node.isConnected)).toBe(true);
  await expect(composer).toHaveValue("An unsent draft");
  await expect(composer).toBeFocused();
  expect(await composer.evaluate(node => node.selectionStart)).toBe(5);
  await expectHarnessClean(page, errors);
});

test("idle Broadcast watches discover external changes only when visible", async ({page}) => {
  await page.clock.install();
  await page.goto(fixtureUrl("assistant/basics"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator('[data-config="__title"]')).toBeVisible();
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    window.broadcastIdle = {reads:0, updated:false, hidden:false};
    Object.defineProperty(document, "hidden", {configurable:true, get:() => broadcastIdle.hidden});
    host.hass.callWS = async request => {
      if (!request.type.endsWith("/broadcast") || request.action !== "snapshot") return call(request);
      const state = window.broadcastIdle;
      state.reads++;
      return {enabled:state.updated, builtin_voice_command:!state.updated, can_manage:true,
        catalog:{satellites:state.updated ? [{id:"assist_satellite.external", name:"External satellite"}] : []},
        pending:state.updated ? [{id:"external", message:"External announcement",
          created_at:new Date().toISOString(), deliveries:{"assist_satellite.external":{status:"queued_busy"}}}] : [],
        history:[]};
    };
    return host._navigate("overview");
  });
  const enabled = panel.locator("#broadcast-enabled");
  await expect(enabled).not.toBeChecked();
  const reads = await page.evaluate(() => broadcastIdle.reads);
  await page.evaluate(() => { broadcastIdle.hidden = true; broadcastIdle.updated = true; });
  await page.clock.fastForward(21000);
  expect(await page.evaluate(() => broadcastIdle.reads)).toBe(reads);
  await page.evaluate(() => { broadcastIdle.hidden = false; });
  await page.clock.fastForward(21000);
  await expect(enabled).toBeChecked();
  await expect(panel.locator("#broadcast-builtin-voice-command")).not.toBeChecked();
  await expect(panel.locator(".broadcast-target")).toContainText("External satellite");
  await expect(panel.locator(".broadcast-history")).toContainText("External announcement");
});

test("Broadcast renders independent terminal history beside a full active history window", async ({page}) => {
  await page.goto(fixtureUrl("overview"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator("#broadcast-refresh")).toBeVisible();
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    const row = (id, message, status) => ({id, message, created_at:"2026-11-30T12:00:00Z",
      deliveries:{"assist_satellite.kitchen":{status}}});
    const pending = Array.from({length:50}, (_, i) => row(`active-${i}`, `Waiting message ${i}`, "queued_busy"));
    window.broadcastTerminal = row("completed", "Earlier announcement", "delivered");
    host.hass.callWS = async request => {
      if (!request.type.endsWith("/broadcast") || request.action !== "snapshot") return call(request);
      return {...await call(request), pending, history:pending, terminal_history:[broadcastTerminal]};
    };
  });
  const refresh = panel.locator("#broadcast-refresh");
  await refresh.click();
  await expect(panel.locator('section[aria-label="Pending broadcasts"] article')).toHaveCount(50);
  const recent = panel.locator('section[aria-label="Recent broadcasts"]');
  await expect(recent).toContainText("Earlier announcement");
  await expect(recent).toContainText("Service completed");
  await page.evaluate(() => { broadcastTerminal = {...broadcastTerminal, message:"Next completed announcement"}; });
  await refresh.click();
  await expect(recent).toContainText("Next completed announcement");
});

test("revisiting cached Overview retries a failed initial Broadcast snapshot", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("assistant/basics", "&bundle=1"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator('[data-config="__title"]')).toBeVisible();
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    window.broadcastRecoveryReads = 0;
    host.hass.callWS = async request => {
      if (request.type.endsWith("/broadcast") && request.action === "snapshot" && ++window.broadcastRecoveryReads === 1) {
        throw new Error("Snapshot temporarily unavailable");
      }
      return call(request);
    };
    return host._navigate("overview");
  });
  const card = panel.locator("#broadcast-card");
  await expect(card).toContainText("Snapshot temporarily unavailable");
  const original = await card.elementHandle();
  await panel.locator('.top-nav button[data-page="overview"]').click();
  await expect(panel.locator("#broadcast-enabled")).toBeVisible();
  expect(await page.evaluate(() => window.broadcastRecoveryReads)).toBe(2);
  expect(await original.evaluate(node => node.isConnected)).toBe(true);
  await expectHarnessClean(page, errors);
});

test("Overview retries malformed details independently and refreshes an expired snapshot", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("guide", "&bundle=1"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator(".guide-search")).toBeVisible();
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    window.overviewRecovery = {calls:[], failing:true};
    host.hass.callWS = async request => {
      if (request.section !== "overview") return call(request);
      overviewRecovery.calls.push(request.kind || request.action);
      if (request.kind === "usage" && overviewRecovery.failing) {
        return new Promise(resolve => { overviewRecovery.release = () => resolve({usage:{today:{}}}); });
      }
      if (request.kind === "guest_mode" && overviewRecovery.failing) throw Error("Status read failed");
      const result = await call(request);
      if (request.action === "primary") {
        result.agent.guest_mode = {state:"active", currently_active:true, has_home_assistant_restrictions:false};
      }
      if (request.kind === "usage") result.usage.today.total_tokens = 0;
      return result;
    };
  });
  await panel.locator('.top-nav button[data-page="overview"]').click();
  const usage = panel.locator('[data-overview-section="usage"]');
  const guest = panel.locator('[data-overview-section="guest-mode"]');
  await expect(usage).toContainText("Loading usage");
  await expect(usage).not.toContainText("0 tokens today");
  await expect(guest).toContainText("Status unavailable");
  await expect(guest).toHaveClass(/dashboard-tone-neutral/);
  await expect(panel.getByText("Guest Mode is active without configured Home Assistant exclusions.")).toHaveCount(0);
  await page.evaluate(() => { overviewRecovery.failing = false; });
  await panel.getByRole("button", {name:"Retry Guest Mode"}).click();
  await expect(guest).toContainText("Inactive");
  await expect(usage).toContainText("Loading usage");
  await page.evaluate(() => overviewRecovery.release());
  await expect(usage).toContainText("Usage unavailable");
  expect(await panel.evaluate(host => host._eocSectionCacheTimes.has(host._sectionCacheKey()))).toBe(false);
  await panel.getByRole("button", {name:"Retry Usage"}).click();
  await expect(usage).toContainText("0 tokens today");
  await expect(panel.getByRole("button", {name:"Retry Usage"})).toHaveCount(0);
  expect(await page.evaluate(() => overviewRecovery.calls.filter(kind => kind === "memory"))).toEqual(["memory"]);
  await panel.getByRole("button", {name:"Refresh Overview", exact:true}).click();
  await expect.poll(() => page.evaluate(() => overviewRecovery.calls.filter(kind => kind === "primary").length)).toBe(2);
  await expect(usage).toContainText("0 tokens today");
  await expectHarnessClean(page, errors);
});
