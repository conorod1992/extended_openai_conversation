import {test, expect} from "@playwright/test";
import {acceptConfirmation, expectHarnessClean, trackPageErrors} from "./browser-helpers.mjs";
import {openDataCollection, beginDataMeasure, finishDataMeasure} from "./data-collection-helpers.mjs";
let errors;
test.beforeEach(async ({page}) => { errors = trackPageErrors(page); });
test.afterEach(async ({page}) => { await expectHarnessClean(page, errors); });

test("disjoint Memory searches release old cards while retaining the browse page", async ({page}) => {
  const panel = await openDataCollection(page, "persistent", 400);
  await page.evaluate(() => {
    const root = browserHarness.panel.shadowRoot;
    window.initialMemoryCard = root.querySelector('[data-memory-id="memory-0"]');
    for (const [index, memory] of dataCollectionBackend.state.memories.entries()) {
      memory.content = index < 100 ? memory.content : "Search group " + Math.floor(index / 100);
    }
  });
  for (const group of [1, 2, 3]) {
    const query = "Search group " + group;
    await panel.locator("#list-search").fill(query);
    await page.waitForFunction(query => browserHarness.panel._managementBrowserState.memoryQuery === query, query);
    await expect(panel.locator(".memory-list .list-card")).toHaveCount(200);
    await expect(panel.locator(".memory-list .list-card:visible")).toHaveCount(100);
  }
  await panel.locator("#list-search").clear();
  await expect(panel.locator(".memory-list .list-card")).toHaveCount(100);
  expect(await page.evaluate(() => window.initialMemoryCard ===
    browserHarness.panel.shadowRoot.querySelector('[data-memory-id="memory-0"]'))).toBe(true);
});

for (const bundled of [false, true]) {
  test(`rich Memory editing preserves metadata, keyed identity and search (${bundled})`, async ({page}) => {
    const panel = await openDataCollection(page, "persistent", 80, bundled);
    await page.evaluate(async () => {
      Object.assign(dataCollectionBackend.state.memories[3], {subject: "Bins", key: "bins.day", valid_from: "2026-09-01T00:00:00Z"});
      await browserHarness.panel._loadSection(true);
      browserHarness.panel._bindActions(); browserHarness.panel._bindActions();
    });
    await panel.locator("#list-search").fill("Memory");
    await page.waitForFunction(() => browserHarness.panel._managementBrowserState.memoryQuery === "Memory");
    await panel.locator('[data-memory-id="memory-3"] .memory-edit-button').click();
    await expect(panel.locator("#memory-subject")).toHaveValue("Bins");
    await expect(panel.locator("#memory-key")).toHaveValue("bins.day");
    await expect(panel.locator("#memory-valid-from")).toHaveValue("2026-09-01T00:00:00Z");
    await panel.locator("#memory-content").fill("Memory updated");
    await panel.locator("#memory-category").fill("chores");
    await expect(panel.locator("#memory-advanced")).not.toHaveAttribute("open");
    await panel.locator("#memory-advanced > summary").click();
    await panel.locator("#memory-subject").fill("");
    await beginDataMeasure(page);
    await panel.locator("#memory-save").click();
    await expect(panel.locator('[data-memory-id="memory-3"]')).toContainText("Memory updated");
    expect(await finishDataMeasure(page)).toMatchObject({retainedCards: 79, initialCards: 80, mainChildReplacements: 0, inputRetained: true});
    await expect(panel.locator("#list-search")).toHaveValue("Memory");
    const calls = await page.evaluate(() => dataCollectionBackend.calls.filter(call => call.action === "update"));
    expect(calls).toHaveLength(1);
    expect(calls[0]).not.toHaveProperty("importance");
    expect(calls[0]).not.toHaveProperty("refresh_confirmation");
    await expect(panel.locator("#memory-importance,#memory-refresh-confirmation")).toHaveCount(0);
    expect(calls[0]).toMatchObject({key: "bins.day", valid_from: "2026-09-01T00:00:00Z", clear_fields: ["subject"], expected_revision: 1});
    await panel.locator('[data-memory-id="memory-3"] .memory-edit-button').click();
    await expect(panel.locator("#memory-subject")).toHaveValue("");
    await panel.locator("#memory-save").click();
    await expect(panel.locator("#memory-dialog")).not.toHaveJSProperty("open", true);
  });
}

test("Memory revision conflict protects open editor and refresh/reopen uses fresh revision", async ({page}) => {
  const panel = await openDataCollection(page, "persistent");
  await panel.locator('[data-memory-id="memory-1"] .memory-edit-button').click();
  await panel.locator("#memory-content").fill("Stale draft");
  await page.evaluate(async () => {
    Object.assign(dataCollectionBackend.state.memories[1], {content: "Newer content", revision: 2});
    await browserHarness.panel._loadSection(true);
  });
  await expect(panel.locator("#memory-content")).toHaveValue("Stale draft");
  expect(await panel.evaluate(host => host._editingMemory.revision)).toBe(1);
  await panel.locator("#memory-save").click();
  await expect(panel.locator("#memory-error")).toContainText("changed since it was loaded");
  await expect(panel.locator("#memory-dialog")).toHaveJSProperty("open", true);
  expect(await page.evaluate(() => dataCollectionBackend.state.memories[1].content)).toBe("Newer content");
  await panel.locator("#memory-dialog .dialog-actions .close-editor").click();
  await panel.evaluate(host => host._loadSection(true));
  await panel.locator('[data-memory-id="memory-1"] .memory-edit-button').click();
  await expect(panel.locator("#memory-content")).toHaveValue("Newer content");
  await panel.locator("#memory-content").fill("Reopened edit");
  await panel.locator("#memory-save").click();
  await expect(panel.locator('[data-memory-id="memory-1"]')).toContainText("Reopened edit");
});

test("Shipped Memory editor can create for Shared household from either view while sharing is off", async ({page}) => {
  const panel = await openDataCollection(page, "persistent", 20, true);
  const shared = "shared:household";
  await panel.evaluate((host, scopeId) => {
    const scopes = [...host._data.scopes, {scope_id:scopeId, scope_type:"shared", display_name:"Shared household", memory_count:0}];
    const send = browserHarness.hass.callWS.bind(browserHarness.hass);
    browserHarness.hass.callWS = message => message.section === "scopes" ? Promise.resolve({scopes}) : send(message);
    host._selectedAgent().shared_memory_mode = "disabled";
    host._data.scopes = scopes;
    host._baseScopes = scopes;
    host._scopeCatalogCache.clear();
    host._eocScopeCatalogTimes.clear();
    host._render();
  }, shared);
  const owner = panel.locator("#memory-owner");
  await panel.locator("#add-memory").click();
  await owner.selectOption(shared);
  await panel.locator("#memory-content").fill("Household fact added from Personal");
  await panel.locator("#memory-save").click();
  await expect(panel.locator("#memory-dialog")).toHaveJSProperty("open", false);
  await panel.locator("#scope").selectOption(shared);
  await expect(panel.locator(".memory-list")).toContainText("Household fact added from Personal");
  await panel.locator("#add-memory").click();
  await expect(owner).toHaveValue(shared);
  await panel.locator("#memory-content").fill("Household fact added from Shared household");
  await panel.locator("#memory-save").click();
  await expect(panel.locator(".memory-list")).toContainText("Household fact added from Shared household");
  const calls = await page.evaluate(() => dataCollectionBackend.calls.filter(call => call.action === "add"));
  expect(calls.map(call => [call.scope_id, call.target_scope_id])).toEqual([["user:test-user", shared], [shared, shared]]);
});

test("Memory moves use one update, preserve ID, and reconcile both directions", async ({page}) => {
  const panel = await openDataCollection(page, "persistent", 20);
  await page.evaluate(() => {
    const host = browserHarness.panel, original = browserHarness.hass.callWS;
    const scopes = [...host._data.scopes, {scope_id: "shared:household", scope_type: "shared", display_name: "Shared household", memory_count: 1}];
    browserHarness.hass.callWS = message => message.section === "scopes" ? Promise.resolve({scopes}) : original(message);
    host._data.scopes = scopes; host._baseScopes = scopes; host._scopeCatalogCache.clear(); host._eocScopeCatalogTimes.clear(); host._render();
  });
  await panel.locator('[data-memory-id="memory-1"] .memory-edit-button').click();
  await panel.locator("#memory-owner").selectOption("shared:household");
  await beginDataMeasure(page); await panel.locator("#memory-save").click();
  await expect(panel.locator('[data-memory-id="memory-1"]')).toHaveCount(0);
  expect(await finishDataMeasure(page)).toMatchObject({retainedCards: 19, mainChildReplacements: 0});
  await panel.locator("#scope").selectOption("shared:household");
  await panel.locator('[data-memory-id="memory-1"] .memory-edit-button').click();
  await expect(panel.locator("#memory-owner")).toHaveValue("shared:household");
  await panel.locator("#memory-owner").selectOption("user:test-user");
  await panel.locator("#memory-save").click();
  await expect(panel.locator('[data-memory-id="memory-1"]')).toHaveCount(0);
  expect(await page.evaluate(() => dataCollectionBackend.state.memories.filter(m => m.memory_id === "memory-1"))).toHaveLength(1);
  const calls = await page.evaluate(() => dataCollectionBackend.calls.filter(call => ["update", "delete", "add"].includes(call.action)));
  expect(calls.map(c => [c.action, c.scope_id, c.target_scope_id])).toEqual([["update", "user:test-user", "shared:household"], ["update", "shared:household", "user:test-user"]]);
});

test("Temporary clear requires confirmation, ignores search and preserves foreign scope and persistent data", async ({page}) => {
  const panel = await openDataCollection(page, "temporary");
  await page.evaluate(() => dataCollectionBackend.state.temporary.push(
    {...dataCollectionBackend.state.temporary[0], memory_id: "foreign", scope_id: "shared:household"},
    {...dataCollectionBackend.state.temporary[0], memory_id: "other-agent", subentry_id: "agent-2"},
  ));
  await panel.locator("#list-search").fill("Temporary 1");
  await panel.locator("#clear-temporary").click();
  await panel.locator("#confirm-cancel").click();
  expect(await page.evaluate(() => dataCollectionBackend.calls.filter(c => c.action === "temporary_clear"))).toHaveLength(0);
  await panel.evaluate(host => { host._bindActions(); host._bindActions(); });
  await panel.locator("#clear-temporary").click();
  await beginDataMeasure(page); await acceptConfirmation(panel);
  await expect(panel.locator(".memory-list article")).toHaveCount(0);
  expect(await finishDataMeasure(page)).toMatchObject({mainChildReplacements: 0, inputRetained: true});
  await expect(panel.locator("#list-search")).toHaveValue("Temporary 1");
  const result = await page.evaluate(() => ({calls: dataCollectionBackend.calls.filter(c => c.action === "temporary_clear"), temporary: dataCollectionBackend.state.temporary, persistent: dataCollectionBackend.state.memories.length}));
  expect(result.calls).toHaveLength(1);
  expect(result.calls[0]).toMatchObject({scope_id: "user:test-user", subentry_id: "agent-1", confirm: true});
  expect(result.temporary.map(m => m.memory_id)).toEqual(["foreign", "other-agent"]);
  expect(result.persistent).toBe(100);
});



test("Temporary clear cannot follow a scope or agent change while confirmation is pending", async ({page}) => {
  const panel = await openDataCollection(page, "temporary");
  await panel.locator("#clear-temporary").click();
  await panel.evaluate(host => { host._agentId = "agent-2"; });
  await acceptConfirmation(panel);
  expect(await page.evaluate(() => dataCollectionBackend.calls.filter(c => c.action === "temporary_clear"))).toHaveLength(0);
  await expect(panel.locator(".memory-list article")).toHaveCount(12);
});


for (const bundled of [false, true]) {
  for (const destination of ["user:test-user", "shared:household"]) {
    test(`Short-term creation from Legacy anonymous targets ${destination} (${bundled})`, async ({page}) => {
      const panel = await openDataCollection(page, "persistent", 20, bundled);
      await page.evaluate(() => {
        const host = browserHarness.panel, original = browserHarness.hass.callWS.bind(browserHarness.hass);
        const scopes = [
          {scope_id: "user:test-user", scope_type: "user", display_name: "Test User", is_current_user: true},
          {scope_id: "shared:household", scope_type: "shared", display_name: "Shared household"},
          {scope_id: "__anonymous__", scope_type: "anonymous_legacy", display_name: "Legacy anonymous", memory_count: 1},
        ];
        browserHarness.hass.callWS = message => message.section === "scopes" ? Promise.resolve({scopes}) : original(message);
        host._data.scopes = scopes; host._baseScopes = scopes; host._scopeCatalogCache.clear(); host._eocScopeCatalogTimes.clear(); host._render();
      });
      await panel.locator("#scope").selectOption("__anonymous__");
      await panel.locator("#add-memory").click();
      await panel.locator("#memory-type").selectOption("temporary");
      await panel.locator("#memory-owner").selectOption(destination);
      await panel.locator("#memory-content").fill("Legacy view short-term fact");
      await panel.locator("#memory-expiry").fill(await page.evaluate(() => new Date(Date.now() + 86400000).toISOString().slice(0, 16)));
      await panel.locator("#memory-save").click();
      await expect(panel.locator("#memory-dialog")).not.toHaveJSProperty("open", true);
      const created = await page.evaluate(() => dataCollectionBackend.calls.filter(call => call.action === "temporary_add"));
      expect(created).toHaveLength(1);
      expect(created[0]).toMatchObject({scope_id: "__anonymous__", target_scope_id: destination});
      expect(await page.evaluate(() => dataCollectionBackend.state.temporary.at(-1).owner_scope_id)).toBe(destination);
    });
  }
}

test("Bundled memory search keeps server matches beyond local substring filtering", async ({page}) => {
  const panel = await openDataCollection(page, "persistent", 4, true);
  await page.evaluate(() => {
    const backend = window.dataCollectionBackend;
    const call = backend.call.bind(backend);
    backend.call = message => {
      if (message.section !== "memories" || message.action !== "search") return call(message);
      const content = message.query === "gate lamp" ? "The gate has a broken lamp" : "Clé de la fenêtre";
      return Promise.resolve({memories: [{...backend.state.memories[0], content}], total: 1, has_more: false});
    };
  });
  for (const [query, content] of [["gate lamp","The gate has a broken lamp"], ["fenetre","Clé de la fenêtre"]]) {
    await panel.locator("#list-search").fill(query);
    await expect(panel.locator(".memory-list .list-card:visible")).toHaveCount(1);
    await expect(panel.locator(".memory-list .list-card:visible")).toContainText(content);
  }
});

test("Bundled Memory keeps a partial phrase visible across server updates", async ({page}) => {
  const panel = await openDataCollection(page, "persistent", 4, true);
  await page.evaluate(async () => {
    dataCollectionBackend.state.memories[0].content = "The front door";
    await browserHarness.panel._loadSection(true);
  });
  const result = panel.locator('[data-memory-id="memory-0"]:visible');
  const input = panel.locator("#list-search");
  for (const query of ["front", "front d", "front doo", "front door"]) {
    await input.fill(query);
    await expect(result).toContainText("The front door");
    await page.waitForFunction(value => browserHarness.panel._managementBrowserState.memoryQuery === value, query);
    await expect(result).toContainText("The front door");
  }
});
