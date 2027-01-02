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
  await expect(panel.locator(".dashboard-card")).toHaveCount(6);
  const assistantCard = panel.locator(".dashboard-card").first();
  await expect(assistantCard.locator("h3")).not.toBeEmpty();
  await expect(assistantCard.locator("strong")).toHaveText("Jarvis");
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
        const revision = String([updated, enabled]);
        if (request.revision === revision) return {unchanged:true, revision, retry_token:"renewed"};
        return {
          enabled, can_manage:true, builtin_voice_command:!updated, revision, retry_token:"initial",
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
  const shortcut = panel.locator(".broadcast-shortcut");
  await expect(shortcut).toHaveText("Send a broadcast");
  const target = panel.locator('[data-broadcast-entity="assist_satellite.kitchen"]');
  await target.check();
  await message.fill("Keep this draft");
  await message.evaluate(input => input.setSelectionRange(2, 6));
  await expect.poll(() => panel.evaluate(host => host._eocBroadcastSnapshot?.retry_token)).toBe("renewed");
  await expect(message).toHaveValue("Keep this draft");
  await expect(target).toBeChecked();
  await panel.evaluate(host => {
    host._broadcastFixture.updated = true;
    host._releaseOverviewMemory();
  });
  await expect.poll(() => panel.evaluate(host => host._result.loading.memory)).toBe(false);
  await expect(shortcut).toHaveText("Send a broadcast");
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

  await page.goto(fixtureUrl("overview"), {waitUntil:"domcontentloaded"});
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

  await page.goto(fixtureUrl("overview"), {waitUntil:"domcontentloaded"});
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
  await expect(panel.locator(".broadcast-history")).toBeVisible();
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    const row = (id, message, status) => ({id, message, created_at:"2026-11-30T12:00:00Z",
      deliveries:{"assist_satellite.kitchen":{status}}});
    const pending = Array.from({length:50}, (_, i) => row(`active-${i}`, `Waiting message ${i}`, "queued_busy"));
    window.overviewRefreshState = {
      title: "Refreshed assistant", terminal: row("completed", "Earlier announcement", "delivered"),
      sends: 0,
    };
    host.hass.callWS = async request => {
      if (request.section === "overview" && request.action === "primary") {
        const result = await call(request);
        return {...result, agent: {...result.agent, title: overviewRefreshState.title}};
      }
      if (request.type.endsWith("/broadcast") && request.action === "send") overviewRefreshState.sends++;
      if (!request.type.endsWith("/broadcast") || request.action !== "snapshot") return call(request);
      return {...await call(request), enabled:true,
        catalog:{satellites:[{id:"assist_satellite.kitchen", name:"Kitchen"}], areas:[]},
        pending, history:pending, terminal_history:[overviewRefreshState.terminal]};
    };
  });
  const refresh = panel.getByRole("button", {name:"Refresh Overview", exact:true});
  await expect(panel.locator("#broadcast-card").getByRole("button", {name:/refresh/i})).toHaveCount(0);
  await refresh.click();
  await expect(panel.locator("#agent option:checked")).toHaveText("Refreshed assistant");
  await expect(panel.locator('section[aria-label="Pending broadcasts"] article')).toHaveCount(50);
  const recent = panel.locator('section[aria-label="Recent broadcasts"]');
  await expect(recent).toContainText("Earlier announcement");
  await expect(recent).toContainText("Service completed");
  const message = panel.locator("#broadcast-message");
  const target = panel.locator('[data-broadcast-entity="assist_satellite.kitchen"]');
  await message.fill("Keep this draft");
  await target.check();
  await page.evaluate(() => {
    overviewRefreshState.title = "Updated assistant";
    overviewRefreshState.terminal = {...overviewRefreshState.terminal, message:"Next completed announcement"};
  });
  await refresh.click();
  await expect(panel.locator("#agent option:checked")).toHaveText("Updated assistant");
  await expect(recent).toContainText("Next completed announcement");
  await expect(message).toHaveValue("Keep this draft");
  await expect(target).toBeChecked();
  expect(await page.evaluate(() => overviewRefreshState.sends)).toBe(0);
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
      if (request.type.endsWith("/broadcast") && request.action === "snapshot"
          && [1, 3].includes(++window.broadcastRecoveryReads)) {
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
  const refresh = panel.getByRole("button", {name:"Refresh Overview", exact:true});
  await refresh.click();
  await expect(card).toContainText("Broadcast information may be out of date");
  await expect(panel.locator("#broadcast-enabled")).toBeVisible();
  await refresh.click();
  await expect(card).not.toContainText("Broadcast information may be out of date");
  expect(await page.evaluate(() => window.broadcastRecoveryReads)).toBe(4);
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

test("Overview preserves focus, Getting Started progress and dismissal without storage", async ({page}) => {
  await page.addInitScript(() => {
    for (const method of ["getItem", "setItem"]) {
      const original = Storage.prototype[method];
      Storage.prototype[method] = function (key, ...args) {
        if (key.startsWith("extended-openai-getting-started")) throw new DOMException("Storage denied", "SecurityError");
        return original.call(this, key, ...args);
      };
    }
  });
  await page.goto(fixtureUrl("guide", "&bundle=1"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator(".guide-search")).toBeVisible();
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    window.reviewOverview = {hold:true};
    host.hass.callWS = async request => {
      const result = await call(request);
      if (request.section !== "overview") return result;
      if (request.kind === "memory" && reviewOverview.hold) {
        await new Promise(resolve => { reviewOverview.release = resolve; });
      }
      if (request.kind === "usage") result.usage.lifetime = {total_tokens:0, api_request_count:0, conversation_count:0};
      if (request.kind === "setup_health") {
        result.setup_health.exposed_entity_count = 7;
        result.setup_health.function_tools.effective_count = 0;
      }
      if (request.action === "primary") {
        result.setup_health.prompt_state = "starter";
        result.setup_health.exposed_entities_enabled = false;
      }
      return result;
    };
    return host._navigate("overview");
  });
  const diagnostics = panel.getByRole("button", {name:"Open Diagnostics"});
  await expect(diagnostics).toBeVisible();
  const checklist = panel.locator("#eoc-getting-started");
  await expect(checklist).toContainText("Device list and Function Tools are off");
  await expect(checklist).toContainText("Starter instructions are currently in use");
  await expect(checklist).toContainText("1 of 4 setup steps reviewed");
  // Simulate the available width with an expanded HA sidebar on a tablet.
  await panel.locator("#eoc-getting-started").evaluate(card => { card.style.width = "640px"; });
  const action = await diagnostics.boundingBox();
  const copy = await diagnostics.locator("..").locator(".setup-copy").boundingBox();
  expect(action.y).toBeGreaterThanOrEqual(copy.y + copy.height - 1);
  await diagnostics.focus();
  await page.evaluate(() => { reviewOverview.hold = false; reviewOverview.release(); });
  await expect(panel.locator('[data-overview-section="memories"]')).toContainText("1 memory");
  await expect(diagnostics).toBeFocused();
  // A cancelled visit must not mark the step reviewed.
  await panel.evaluate(host => {
    const navigate = host._navigate.bind(host);
    host._navigate = async (...args) => {
      if (reviewOverview.cancel && args[1] === "diagnostics") return false;
      return navigate(...args);
    };
    reviewOverview.cancel = true;
  });
  await diagnostics.click();
  await expect(diagnostics).toBeVisible();
  await page.evaluate(() => { reviewOverview.cancel = false; });
  await diagnostics.click();
  await expect(panel.locator("#test-agent")).toBeVisible();
  await panel.locator('.top-nav button[data-page="overview"]').click();
  await expect(panel.locator("#eoc-getting-started")).toContainText("Diagnostics reviewed");
  await panel.getByRole("button", {name:"Dismiss", exact:true}).click();
  await expect(panel.locator("#eoc-getting-started")).toHaveCount(0);
  await panel.getByRole("button", {name:"Refresh Overview", exact:true}).click();
  await expect(panel.locator('[data-overview-section="usage"]')).toContainText("1,234 tokens today");
  await expect(panel.locator("#eoc-getting-started")).toHaveCount(0);
});

test("Overview Model Data retains one Azure operation across remounts and recovers before retry", async ({page}) => {
  await page.goto(fixtureUrl("guide", "&bundle=1"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator(".guide-search")).toBeVisible();
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    const agent = host._selectedAgent();
    agent.provider = "azure";
    agent.model = "current-azure-deployment";
    agent.azure_model = "gpt-5-mini";
    host._draftAgentId = "unrelated-assistant";
    host._configData = {api_provider:"openai", config:{azure_model:"unrelated"}};
    window.modelOperations = {requests:[], applied:false};
    host.hass.callWS = async request => {
      if (request.type.endsWith("/model_catalog")) {
        modelOperations.requests.push(request);
        if (request.action === "apply") {
          if (!modelOperations.release) await new Promise((resolve, reject) => {
            modelOperations.release = () => reject(new Error("Reply lost"));
          });
          modelOperations.applied = true;
        }
        return {catalog_version:modelOperations.applied ? 12 : 11, catalog_generation:modelOperations.applied ? 2 : 1,
          update_available:!modelOperations.applied, available_catalog_version:12, source:"downloaded"};
      }
      const result = await call(request);
      if (request.section === "overview" && request.action === "primary") {
        Object.assign(result.agent, {provider:"azure", model:"current-azure-deployment"});
        if (!modelOperations.clearedBinding) result.agent.azure_model = "gpt-5-mini";
      }
      return result;
    };
    return host._navigate("overview");
  });
  await expect.poll(() => panel.evaluate(host => host._result?.agent?.model)).toBe("current-azure-deployment");
  const card = panel.locator("[data-eoc-model-data-card]");
  const apply = card.getByRole("button", {name:"Apply v12"});
  await expect(apply).toBeVisible();
  await apply.click();
  await expect(card).toContainText("Model Data update in progress");
  await panel.evaluate(async host => {
    await host._navigate("guide");
    await host._navigate("overview");
  });
  await expect(card).toContainText("Model Data update in progress");
  expect(await page.evaluate(() => modelOperations.requests.filter(request => request.action === "apply").length)).toBe(1);
  await page.evaluate(() => modelOperations.release());
  await expect(card).toContainText("Update outcome unknown");
  await card.getByRole("button", {name:"Refresh Model Data status"}).click();
  await expect(apply).toBeVisible();
  expect(await page.evaluate(() => modelOperations.requests.filter(request => request.action === "apply").length)).toBe(1);
  await apply.click();
  await expect.poll(() => panel.evaluate(host => host._modelCatalogData?.catalog_version)).toBe(12);
  await expect(card).toHaveCount(0);
  const requests = await page.evaluate(() => modelOperations.requests.filter(request => request.action === "apply"));
  expect(requests.map(({provider, model}) => [provider, model])).toEqual([
    ["azure", "gpt-5-mini"], ["azure", "gpt-5-mini"],
  ]);
  await page.evaluate(() => { modelOperations.clearedBinding = true; });
  await panel.getByRole("button", {name:"Refresh Overview"}).click();
  await expect.poll(() => page.evaluate(() => modelOperations.requests.some(request =>
    request.action === "lookup" && request.provider === "azure" && request.model === "current-azure-deployment"))).toBe(true);
});

test("failed styles and optional Overview and Search assets offer reload while core controls work", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.route(/\/(?:management[-\w]*\.css|overview-onboarding[-\w]*\.js|management-overview-health-clarity[-\w]*\.js|management-navigation-search[-\w]*\.js)$/, route => route.abort());
  await page.goto(fixtureUrl("overview", "&bundle=1"));
  const panel = page.locator("extended-openai-management-panel");
  for (const type of ["styles", "onboarding", "model-data"]) {
    await expect(panel.locator(`[data-frontend-asset-error="${type}"]`).getByRole("button", {name:"Reload panel"})).toBeVisible();
  }
  await panel.locator("#settings-search").fill("temperature");
  await expect(panel.locator('[data-frontend-asset-error="search"]').getByRole("button", {name:"Reload panel"})).toBeVisible();
  await panel.getByRole("button", {name:"Refresh Overview", exact:true}).click();
  await expect(panel.locator('[data-overview-section="usage"]')).toContainText("1,234 tokens today");
  await panel.evaluate(host => host._navigate("assistant", "basics"));
  const title = panel.locator('[data-config="__title"]');
  await title.fill("Keep during failed asset reload");
  const dismissed = new Promise(resolve => page.once("dialog", async dialog => {
    expect(dialog.type()).toBe("beforeunload");
    await dialog.dismiss();
    resolve();
  }));
  await panel.locator('[data-frontend-asset-error="styles"]').getByRole("button", {name:"Reload panel"}).click();
  await dismissed;
  await expect(title).toHaveValue("Keep during failed asset reload");
  const injected = /\/(?:management[-\w]*\.css|overview-onboarding[-\w]*\.js|management-overview-health-clarity[-\w]*\.js|management-navigation-search[-\w]*\.js)(?=:|$)/;
  expect(errors.requestFailures.filter(item => injected.test(item)).length).toBeGreaterThanOrEqual(4);
  errors.consoleErrors = errors.consoleErrors.filter(item => !injected.test(item));
  errors.requestFailures = errors.requestFailures.filter(item => !injected.test(item));
  await expectHarnessClean(page, errors);
});

test("a live Guest Mode refresh leaves other Overview facts on their original freshness window", async ({page}) => {
  await page.clock.install();
  await page.goto(fixtureUrl("overview"));
  const panel = page.locator("extended-openai-management-panel");
  const guest = panel.locator('[data-overview-section="guest-mode"]');
  await expect(guest).toContainText("Inactive");
  await expect.poll(() => panel.evaluate(host => Boolean(host._eocSectionCacheTimes.get(host._sectionCacheKey("overview"))))).toBe(true);
  const loadedAt = await panel.evaluate(host => {
    const time = host._eocSectionCacheTimes.get(host._sectionCacheKey("overview"));
    const call = host.hass.callWS.bind(host.hass);
    host.hass.callWS = async request => request.action === "detail" && request.kind === "guest_mode"
      ? {kind:"guest_mode", agent:{guest_mode:{state:"active", currently_active:true}}} : call(request);
    return time;
  });
  await page.clock.fastForward(61_000);
  await expect(guest).toContainText("Active");
  expect(await panel.evaluate(host => host._eocSectionCacheTimes.get(host._sectionCacheKey("overview")))).toBe(loadedAt);
  const primaryReads = () => page.evaluate(() => browserHarness.calls.filter(call => call.section === "overview" && call.action === "primary").length);
  const before = await primaryReads();
  await panel.evaluate(async host => {
    await host._navigate("guide");
    await host._navigate("overview");
  });
  expect(await primaryReads()).toBe(before + 1);
});

test("Overview refresh updates picker metadata and the Guest Mode state in Settings Search", async ({page}) => {
  await page.goto(fixtureUrl("overview"));
  const panel = page.locator("extended-openai-management-panel");
  const guest = panel.locator('[data-overview-section="guest-mode"]');
  await expect(guest).toContainText("Inactive");
  const search = panel.locator("#settings-search");
  const results = panel.getByRole("listbox", {name:"Settings search results"});
  await search.fill("assistant name");
  await expect(results).toContainText("Jarvis");
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    host.hass.callWS = async request => {
      const result = await call(request);
      if (request.section === "configuration" && request.action === "get") {
        return {...result, title:"Updated fixture title", config:{...result.config, chat_model:"updated-fixture-model"}};
      }
      if (request.section === "overview" && request.action === "primary") {
        Object.assign(result.agent, {title:"Updated fixture title", model:"updated-fixture-model"});
      }
      if (request.action === "detail" && request.kind === "memory") result.agent.memory_count = 300;
      if (request.action === "detail" && request.kind === "guest_mode") {
        result.agent.guest_mode = {state:"active_indefinitely", currently_active:true};
      }
      return result;
    };
  });
  await panel.getByRole("button", {name:"Refresh Overview"}).click();
  await expect(guest).toContainText(/Active indefinitely/i);
  await expect(panel.locator("#agent option:checked")).toHaveText("Updated fixture title");
  await expect(panel.locator(".agent-picker small")).toContainText("updated-fixture-model");
  await expect(results).toContainText("Updated fixture title");
  await search.fill("guest mode");
  await expect(results).toContainText(/Active indefinitely/i);
  await expect(panel.locator('[data-overview-section="memories"]')).toContainText("300");
  expect(await panel.evaluate(host => host._selectedAgent().memory_count)).toBe(1);
});

test("a retired Model Data operation wakes the later Overview visit and abandons obsolete detail reads", async ({page}) => {
  await page.goto(fixtureUrl("overview"));
  const panel = page.locator("extended-openai-management-panel");
  const card = panel.locator("[data-eoc-model-data-card]");
  await expect.poll(() => panel.evaluate(host => host._modelCatalogData?.catalog_version)).toBe(1);
  await expect(card).toHaveCount(0);
  await panel.evaluate(async host => {
    const call = host.hass.callWS.bind(host.hass);
    window.modelSettlement = {applies:0, lookups:0, applied:false, primary:0};
    host.hass.callWS = async request => {
      if (request.type.endsWith("/model_catalog")) {
        if (request.action === "apply") {
          modelSettlement.applies++;
          await new Promise(resolve => { modelSettlement.finish = resolve; });
          modelSettlement.applied = true;
        } else modelSettlement.lookups++;
        return {catalog_version:modelSettlement.applied ? 3 : 2, catalog_generation:modelSettlement.applied ? 3 : 2,
          update_available:!modelSettlement.applied, available_catalog_version:3, source:"downloaded"};
      }
      const result = await call(request);
      if (request.action === "primary" && request.section === "overview") modelSettlement.primary++;
      if (request.action === "detail" && request.kind === "guest_mode" && modelSettlement.applies) {
        if (!modelSettlement.applied) {
          await new Promise(resolve => { modelSettlement.releaseOldGuest = resolve; });
          result.agent.guest_mode = {state:"active_indefinitely", currently_active:true};
        } else result.agent.guest_mode = {state:"scheduled", currently_active:false};
      }
      return result;
    };
    await host._navigate("guide");
    host._sectionCache.clear();
    await host._navigate("overview");
  });
  await card.getByRole("button", {name:"Apply v3"}).click();
  await expect(card).toContainText("Model Data update in progress");
  await panel.evaluate(async host => {
    await host._navigate("guide");
    host._sectionCache.clear();
    await host._navigate("overview");
  });
  await expect.poll(() => page.evaluate(() => Boolean(modelSettlement.releaseOldGuest))).toBe(true);
  const before = await page.evaluate(() => modelSettlement.lookups);
  await page.evaluate(() => modelSettlement.finish());
  await expect.poll(() => panel.evaluate(host => host._modelCatalogData?.catalog_version)).toBe(3);
  await expect(card).toHaveCount(0);
  const guest = panel.locator('[data-overview-section="guest-mode"]');
  await expect(guest).toContainText("Scheduled");
  await page.evaluate(async () => { modelSettlement.releaseOldGuest(); await new Promise(requestAnimationFrame); });
  await expect(guest).toContainText("Scheduled");
  expect(await page.evaluate(() => modelSettlement.lookups)).toBeGreaterThan(before);
  expect(await page.evaluate(() => modelSettlement.applies)).toBe(1);
});
