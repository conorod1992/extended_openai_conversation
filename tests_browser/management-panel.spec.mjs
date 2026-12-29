import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

test("renders the shipped Guide and responds to real browser interactions", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  await page.goto(fixtureUrl("guide"));

  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByRole("heading", {name: "Guide", exact: true})).toBeVisible();
  await expect(panel.locator("#agent")).toHaveValue("agent-1");
  await expect(panel.locator('.guide-quick-card[data-guide-topic="continuity"]')).toBeVisible();

  await panel.locator('.guide-quick-card[data-guide-topic="continuity"]').click();
  await expect(panel.locator("#guide-continuity")).toHaveJSProperty("open", true);

  const search = panel.locator("#guide-search");
  await search.fill("Broadcast");
  await expect(panel.getByText("Broadcast spoken messages around the home", {exact: false}).first()).toBeVisible();
  await expect(panel.getByText("No Guide topics match your search.", {exact: true})).toBeHidden();

  await search.fill("Backup & Restore");
  await expect(panel.locator("#guide-backup-restore")).toBeVisible();
  await search.fill("Shareable Setup");
  await expect(panel.locator("#guide-backup-restore")).toBeVisible();
  await search.fill("captures");
  await expect(panel.locator("#guide-request-debugging")).toBeVisible();

  await search.fill("memory");
  await expect(panel.locator("#guide-broadcast")).toBeHidden();
  await panel.locator('.guide-quick-card[data-guide-topic="broadcast"]').click();
  await expect(search).toHaveValue("");
  await expect(panel.locator("#guide-broadcast")).toBeVisible();
  await expect(panel.locator("#guide-broadcast")).toHaveJSProperty("open", true);
  await expect(panel.locator("#guide-continuity")).toHaveJSProperty("open", false);
  await expect(panel.locator(".guide-topic[open]")).toHaveCount(1);

  await panel.locator('.guide-quick-card[data-guide-topic="quiet-hours"]').click();
  await expect(panel.locator("#guide-quiet-hours")).toHaveJSProperty("open", true);
  await expect(panel.locator(".guide-topic[open]")).toHaveCount(1);
  const recoveryLink = panel.locator("#guide-quiet-hours").getByRole("link", {
    name: "Legacy ownership recovery", exact: true,
  });
  await expect(recoveryLink).toBeVisible();
  await expect(recoveryLink).toHaveAttribute("href", "https://conorod1992.github.io/extended_openai_conversation/features/quiet-hours/#legacy-ownership-recovery");
  await expect(recoveryLink).toHaveAttribute("target", "_blank");
  await expect(recoveryLink).toHaveAttribute("rel", "noopener noreferrer");

  await panel.locator('.guide-quick-card[data-guide-topic="scheduled-actions"]').click();
  const scheduledTopic = panel.locator('[data-guide-group="capabilities"] #guide-scheduled-actions');
  await expect(scheduledTopic).toHaveJSProperty("open", true);
  await scheduledTopic.getByRole("button", {name: "Open Scheduled Actions"}).click();
  await expect(panel.getByRole("heading", {name: "Scheduled Actions", exact: true})).toBeVisible();

  await expectHarnessClean(page, pageErrors);
});

test("keeps page search in the header and assistant context above navigation", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  await page.goto(fixtureUrl("overview"));

  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator("header #settings-search")).toBeVisible();
  await expect(panel.locator(".eoc-agent-context-row #agent")).toHaveValue("agent-1");
  await expect(panel.locator(".eoc-management-toolbar")).toHaveCount(0);

  const layout = await panel.evaluate((host) => {
    const root = host.shadowRoot;
    const header = root.querySelector("header");
    const search = root.querySelector("#settings-search");
    const context = root.querySelector(".eoc-agent-context-row");
    const nav = root.querySelector(".top-nav");
    return {
      searchInHeader: search?.closest("header") === header,
      hasAgentContext: Boolean(context?.querySelector("#agent")),
      contextBeforeNav: Boolean(
        context && nav && (context.compareDocumentPosition(nav) & Node.DOCUMENT_POSITION_FOLLOWING),
      ),
    };
  });
  expect(layout).toEqual({
    searchInHeader: true,
    hasAgentContext: true,
    contextBeforeNav: true,
  });

  await expectHarnessClean(page, pageErrors);
});

test("replays hass and route when Home Assistant creates the panel before definition", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  await page.goto(fixtureUrl("guide", "&predefine=1"));

  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByRole("heading", {name: "Guide", exact: true})).toBeVisible();
  await expect(panel.locator("#agent")).toHaveValue("agent-1");

  const lifecycle = await page.evaluate(() => ({
    defined: customElements.get("extended-openai-management-panel") != null,
    ownHass: Object.prototype.hasOwnProperty.call(window.browserHarness.panel, "hass"),
    ownRoute: Object.prototype.hasOwnProperty.call(window.browserHarness.panel, "route"),
    agentLoads: window.browserHarness.calls.filter(
      (call) => call.action === "agents" && !call.section,
    ).length,
  }));
  expect(lifecycle).toEqual({defined: true, ownHass: false, ownRoute: false, agentLoads: 1});
  // No hass update between changes. Each assignment must reach the setter.
  for (const narrow of [true, false]) {
    const visible = await panel.evaluate((host, value) => {
      host.narrow = value;
      return host.hasAttribute("data-ha-sidebar");
    }, narrow);
    expect(visible).toBe(narrow);
    await expect(panel.locator(".ha-sidebar-control")).toBeVisible({visible: narrow});
  }

  await expectHarnessClean(page, pageErrors);
});

test("general configuration survives a fresh panel load and a rejected save can be retried", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  await page.goto(fixtureUrl("assistant/basics", "&fail_config_once=1"));

  let panel = page.locator("extended-openai-management-panel");
  const title = panel.locator('[data-config="__title"]');
  await expect(title).toHaveValue("Jarvis");

  await title.fill("Kitchen Jarvis");
  await expect(panel.getByText("Unsaved changes", {exact: true})).toBeVisible();
  await panel.getByRole("button", {name: "Save changes", exact: true}).click();

  await expect.poll(async () => page.evaluate(() => window.browserHarness.calls.filter(
    (call) => call.section === "configuration" && call.action === "save",
  ).length)).toBe(1);
  await expect(panel.getByText(/Unable to save configuration.*Fixture rejected configuration save once/i)).toBeVisible();
  await expect(panel.getByText("Unsaved changes", {exact: true})).toBeVisible();
  expect(await page.evaluate(() => window.browserHarness.getState().configuration.title)).toBe("Jarvis");

  await panel.getByRole("button", {name: "Save changes", exact: true}).click();
  await expect(panel.getByText("Unsaved changes", {exact: true})).toHaveCount(0);
  expect(await page.evaluate(() => window.browserHarness.getState().configuration.title)).toBe("Kitchen Jarvis");

  await page.goto(fixtureUrl("assistant/basics"));
  panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator('[data-config="__title"]')).toHaveValue("Kitchen Jarvis");
  await expect(panel.locator("#agent option:checked")).toHaveText("Kitchen Jarvis");

  const getRequest = await page.evaluate(() => window.browserHarness.calls.find(
    (call) => call.section === "configuration" && call.action === "get",
  ));
  expect(getRequest).toBeTruthy();
  await expectHarnessClean(page, pageErrors);
});

test("non-admin browser navigation exposes only the permitted Capabilities section", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  await page.goto(fixtureUrl("guide", "&admin=0"));

  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByRole("heading", {name: "Guide", exact: true})).toBeVisible();
  await expect(panel.locator('.top-nav button[data-page="assistant"]')).toHaveCount(0);
  await expect(panel.locator('.top-nav button[data-page="capabilities"]')).toBeVisible();

  await panel.locator('.top-nav button[data-page="capabilities"]').click();
  await expect(page).toHaveURL(/\/extended-openai\/capabilities\/guest-mode$/);
  await expect.poll(async () => page.evaluate(() => window.browserHarness.calls.some(
    (call) => call.section === "guest_mode" && call.action === "get",
  ))).toBe(true);

  await expectHarnessClean(page, pageErrors);
});

test("mobile layout exposes working responsive navigation", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  await page.setViewportSize({width: 390, height: 844});
  await page.goto(fixtureUrl("guide"));

  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByRole("heading", {name: "Guide", exact: true})).toBeVisible();
  await expect(panel.getByRole("button", {name:"Search settings", exact:true})).toBeVisible();
  await expect(panel.locator(".eoc-agent-context-row")).toBeHidden();
  await expect(panel.locator(".top-nav")).toBeHidden();
  await panel.locator(".mobile-destinations summary").click();
  await panel.getByRole("link", {name:"Home Assistant & local handling", exact:true}).click();
  await expect(page).toHaveURL(/\/extended-openai\/capabilities\/home-assistant$/);
  await expect(panel.getByRole("heading", {name: "Home Assistant & local handling", exact: true})).toBeVisible();

  await expectHarnessClean(page, pageErrors);
});

test("direct non-admin URLs cannot load administrator configuration", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  await page.goto(fixtureUrl("assistant/basics", "&admin=0"));

  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByText("Administrator permission is required for this section.", {exact: true})).toBeVisible();
  await expect(panel.locator('.top-nav button[data-page="assistant"]')).toHaveCount(0);

  const configurationRequests = await page.evaluate(() => window.browserHarness.calls.filter(
    (call) => call.section === "configuration",
  ));
  expect(configurationRequests).toEqual([]);

  await expectHarnessClean(page, pageErrors);
});

test("keeps the Overview usable when an independent detail fails", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  await page.goto(fixtureUrl("overview", "&partial=1"));

  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByText(/Knowledge.*could not be loaded/i)).toBeVisible();
  await expect(panel.getByText("1,234 tokens today", {exact: false})).toBeVisible();
  await expect(panel.getByText("5,678 this month", {exact: false})).toBeVisible();

  const overviewRequests = await page.evaluate(() => window.browserHarness.calls.filter(
    (call) => call.section === "overview" && call.action === "primary",
  ));
  expect(overviewRequests).toHaveLength(1);

  await expectHarnessClean(page, pageErrors);
});

for (const bundled of [false, true]) {
  test(`normal Overview navigation remains usable while Knowledge is pending (${bundled ? "bundle" : "source"})`, async ({page}) => {
    const errors = trackPageErrors(page);
    await page.goto(fixtureUrl("guide", bundled ? "&bundle=1" : ""));
    const panel = page.locator("extended-openai-management-panel");
    await expect(panel.locator(".guide-search")).toBeVisible();
    await page.evaluate(() => {
      const original = browserHarness.hass.callWS.bind(browserHarness.hass);
      window.overviewDetailPending = false;
      browserHarness.hass.callWS = async (message) => {
        if (message.section === "overview" && message.action === "detail" && message.kind === "knowledge") {
          window.overviewDetailPending = true;
          await new Promise(resolve => { window.releaseOverviewKnowledge = resolve; });
        }
        return original(message);
      };
    });
    await panel.locator('.top-nav button[data-page="overview"]').click();
    await expect.poll(() => page.evaluate(() => window.overviewDetailPending)).toBe(true);
    await expect(panel.locator(".dashboard-grid")).toBeVisible();
    await expect(panel.getByText("1,234 tokens today", {exact:false})).toBeVisible();
    await expect(panel.locator("#agent")).toBeEnabled();
    await expect.poll(() => panel.evaluate(host => host._busy)).toBe(false);
    expect(await panel.evaluate(host => host._result.loading.knowledge)).toBe(true);
    await page.evaluate(() => window.releaseOverviewKnowledge());
    await expect.poll(() => panel.evaluate(host => host._result.loading.knowledge)).toBe(false);
    const reads = await page.evaluate(() => browserHarness.calls.filter(call => call.section === "overview"));
    expect(reads.filter(call => call.action === "primary")).toHaveLength(1);
    expect(reads.filter(call => call.action === "summary")).toHaveLength(0);
    expect(reads.filter(call => call.action === "detail")).toHaveLength(5);
    await expectHarnessClean(page, errors);
  });
}
