import {expect, test} from "@playwright/test";
import {acceptConfirmation, expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

for (const bundled of [false, true]) test('History settings help after load and refresh, bundled=' + bundled, async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("data-memory/conversations", bundled ? "&bundle=1" : ""));
  const panel = page.locator("extended-openai-management-panel");
  const dialog = panel.locator("#config-help-popover");
  const topics = {
    archive_session_timeout:"Archive session timeout",
    archive_model_search:"Model archive search",
    shared_archive:"Shared-household archive",
  };
  await expect(panel.locator("[data-help=archive_session_timeout]")).toBeVisible();
  for (const action of ["click", "Enter"]) {
    if (action === "Enter") expect(await panel.evaluate(host => host._patchHistorySettings())).toBe(true);
    for (const [key, title] of Object.entries(topics)) {
      const button = panel.locator("[data-help=" + key + "]");
      if (action === "click") await button.click();
      else await button.press("Enter");
      await expect(dialog).toBeVisible();
      await expect(dialog.locator("#config-help-title")).toHaveText(title);
      await expect(dialog.locator("#config-help-content")).not.toBeEmpty();
      await page.keyboard.press("Escape");
      await expect(dialog).toBeHidden();
      await expect(button).toBeFocused();
    }
  }
  await expectHarnessClean(page, errors);
});

for (const size of [51, 1]) test(`Shipped Archive deletion shows the remaining browse page (${size} records)`, async ({page}) => {
  const errors = trackPageErrors(page);
  const url = fixtureUrl("data-memory/conversations", "&seed_conversations=1&bundle=1");
  await page.goto(url);
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByRole("heading", {name:"Kitchen project"})).toBeVisible();
  await page.evaluate(size => {
    const state = browserHarness.getState();
    const original = state.conversations.sessions[0];
    state.conversations.sessions = Array.from({length:size}, (_, i) => ({
      ...structuredClone(original), session_id:`session-${i+1}`, title:`Archive ${i+1}`,
    }));
    localStorage.setItem("extended-openai-browser-harness-state-v3", JSON.stringify(state));
  }, size);
  // Finish lazy imports before replacing the document. WebKit reports an
  // interrupted module request as a network failure during navigation.
  await page.waitForLoadState("networkidle");
  await page.goto(url);
  const pager = panel.locator(".eoc-history-pager");
  await expect(pager).toContainText(size === 51 ? "1–50 of 51 conversations" : "1–1 of 1 conversations");
  if (size === 51) {
    await pager.getByRole("button", {name:"Next", exact:true}).click();
    await expect(pager).toContainText("51–51 of 51 conversations");
  }
  await panel.locator(".delete-session").click();
  await acceptConfirmation(panel);
  const empty = panel.getByText("No retained conversations in this scope.", {exact:true});
  if (size === 51) {
    await expect(pager).toContainText("1–50 of 50 conversations");
    await expect(empty).toHaveCount(0);
    await expect(panel.locator(".delete-session")).toHaveCount(50);
  } else {
    await expect(empty).toBeVisible();
    await expect(pager).toContainText("0 of 0 conversations");
  }
  await expectHarnessClean(page, errors);
});

for (const bundled of [false, true]) test(`Archive browse limit keeps backward navigation available (${bundled})`, async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("data-memory/conversations", `&seed_conversations=1${bundled ? "&bundle=1" : ""}`));
  const panel = page.locator("extended-openai-management-panel");
  const pager = panel.locator(".eoc-history-pager");
  await expect(pager).toContainText("conversations");
  await panel.evaluate(host => {
    const archive = (host._contentData || host._result).sessions;
    const pageAt = offset => ({
      ...archive, offset, returned:50, limit:50, total:10051,
      has_more:offset < 10000, next_offset:offset < 10000 ? offset + 50 : null,
      browse_limit_reached:offset === 10000,
    });
    Object.assign(archive, pageAt(9950));
    const original = host._hass.callWS;
    let failPrevious = true;
    window.archivePageOffsets = [];
    host._hass.callWS = async message => {
      if (message.section !== "conversations" || message.action !== "list") return original(message);
      window.archivePageOffsets.push(message.offset);
      if (message.offset === 9950 && failPrevious) {
        failPrevious = false;
        throw new Error("Temporary archive failure");
      }
      return pageAt(message.offset);
    };
    host._render();
  });
  const next = pager.getByRole("button", {name:"Next", exact:true});
  const previous = pager.getByRole("button", {name:"Previous", exact:true});
  await next.click();
  await expect(pager).toContainText("Browse limit reached");
  await expect(next).toBeDisabled();
  await previous.click();
  await expect(pager).toContainText("Unable to load results");
  await expect(previous).toBeEnabled();
  await previous.click();
  await expect(next).toBeEnabled();
  expect(await page.evaluate(() => window.archivePageOffsets)).toEqual([10000, 9950, 9950]);
  await expectHarnessClean(page, errors);
});

test("Deleting from a middle Archive page keeps Next and Previous on page boundaries", async ({page}) => {
  const errors = trackPageErrors(page);
  const url = fixtureUrl("data-memory/conversations", "&seed_conversations=1");
  await page.goto(url);
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByRole("heading", {name:"Kitchen project"})).toBeVisible();
  await page.evaluate(() => {
    const state = browserHarness.getState();
    const original = state.conversations.sessions[0];
    state.conversations.sessions = Array.from({length:125}, (_, i) => ({
      ...structuredClone(original), session_id:`session-${i+1}`, title:`Archive ${i+1}`,
    }));
    localStorage.setItem("extended-openai-browser-harness-state-v3", JSON.stringify(state));
  });
  // Finish lazy imports before replacing the document. WebKit reports an
  // interrupted module request as a network failure during navigation.
  await page.waitForLoadState("networkidle");
  await page.goto(url);
  const pager = panel.locator(".eoc-history-pager");
  const next = pager.getByRole("button", {name:"Next", exact:true});
  const previous = pager.getByRole("button", {name:"Previous", exact:true});
  await expect(pager).toContainText("1–50 of 125");
  await next.click();
  await expect(pager).toContainText("51–100 of 125");
  await panel.locator('.delete-session[data-id="session-60"]').click();
  await acceptConfirmation(panel);
  await expect(panel.getByRole("heading", {name:"Archive 60", exact:true})).toHaveCount(0);
  await next.click();
  await expect(pager).toContainText("101–124 of 124");
  await expect(panel.getByRole("heading", {name:"Archive 101", exact:true})).toHaveCount(0);
  await expect(panel.getByRole("heading", {name:"Archive 102", exact:true})).toBeVisible();
  await previous.click();
  await expect(pager).toContainText("51–100 of 124");
  await expect(panel.getByRole("heading", {name:"Archive 50", exact:true})).toHaveCount(0);
  await expect(panel.getByRole("heading", {name:"Archive 101", exact:true})).toBeVisible();
  await expectHarnessClean(page, errors);
});

test("Archive search and repeated page navigation settle their controls", async ({page}) => {
  const errors = trackPageErrors(page);
  const url = fixtureUrl("data-memory/conversations", "&seed_conversations=1");
  await page.goto(url);
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByRole("heading", {name:"Kitchen project"})).toBeVisible();
  await page.evaluate(() => {
    const state = browserHarness.getState();
    const original = state.conversations.sessions[0];
    state.conversations.sessions = Array.from({length:125}, (_, i) => ({...structuredClone(original), session_id:`session-${i+1}`, title:`Archive ${i+1}`}));
    localStorage.setItem("extended-openai-browser-harness-state-v3", JSON.stringify(state));
  });
  // Finish lazy imports before replacing the document. WebKit reports an
  // interrupted module request as a network failure during navigation.
  await page.waitForLoadState("networkidle");
  await page.goto(url);
  const pager = panel.locator(".eoc-history-pager");
  const next = pager.getByRole("button", {name:"Next", exact:true});
  const previous = pager.getByRole("button", {name:"Previous", exact:true});
  await expect(pager).toContainText("1–50 of 125 conversations");
  await expect(previous).toBeDisabled();
  await expect(next).toBeEnabled();
  await panel.locator("#archive-query").fill("no-matching-conversation-987");
  await panel.locator("#archive-search").click();
  await expect(panel.getByText("No conversations match this search.", {exact:true})).toBeVisible();
  await pager.getByRole("button", {name:"Clear search"}).click();
  await expect(pager).toContainText("1–50 of 125 conversations");
  for (const [action, range, prevEnabled, nextEnabled] of [[next,"51–100",true,true], [next,"101–125",true,false], [previous,"51–100",true,true], [previous,"1–50",false,true]]) {
    await action.click();
    await expect(pager).toContainText(`${range} of 125 conversations`);
    await expect(previous)[prevEnabled ? "toBeEnabled" : "toBeDisabled"]();
    await expect(next)[nextEnabled ? "toBeEnabled" : "toBeDisabled"]();
  }
  await expectHarnessClean(page, errors);
});

test("Conversation history reads turns and persists end-active and delete mutations", async ({page}) => {
  const errors = trackPageErrors(page);
  const url = fixtureUrl("data-memory/conversations", "&seed_conversations=1");
  await page.goto(url);
  let panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByRole("heading", {name: "Kitchen project"})).toBeVisible();
  await expect(panel.getByRole("heading", {name: "Kitchen speaker"})).toBeVisible();
  await panel.locator("#archive-query").fill("kitchen plan");
  await panel.locator("#archive-search").click();
  await expect(panel.getByRole("heading", {name: "Kitchen project"})).toBeVisible();
  await panel.getByRole("button", {name: "Clear search"}).click();

  await panel.locator('.view-session[data-id="session-1"]').click();
  await expect(panel.locator("#session-dialog")).toHaveJSProperty("open", true);
  await expect(panel.locator("#session-body")).toContainText("Review the kitchen plan.");
  await panel.locator("#session-dialog .close-session").first().click();

  await panel.locator('.end-active[data-key="active-1"]').click();
  await expect(panel.locator("#confirm-dialog")).toHaveJSProperty("open", true);
  await panel.locator("#confirm-cancel").click();
  await expect(panel.getByRole("heading", {name: "Kitchen speaker"})).toBeVisible();
  await panel.locator('.end-active[data-key="active-1"]').click();
  await acceptConfirmation(panel);
  await expect(panel.getByRole("heading", {name: "Kitchen speaker"})).toHaveCount(0);
  const firstActions = await page.evaluate(() => window.browserHarness.calls.filter((call) => call.section === "conversations").map((call) => call.action));
  expect(firstActions).toEqual(expect.arrayContaining(["list", "active", "search", "get", "end_active"]));

  await page.goto(url);
  panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByRole("heading", {name: "Kitchen speaker"})).toHaveCount(0);
  await expect(panel.getByRole("heading", {name: "Kitchen project"})).toBeVisible();
  await panel.locator('.delete-session[data-id="session-1"]').click();
  await acceptConfirmation(panel);
  await expect(panel.getByRole("heading", {name: "Kitchen project"})).toHaveCount(0);
  const actions = await page.evaluate(() => window.browserHarness.calls.filter((call) => call.section === "conversations").map((call) => call.action));
  expect(actions).toEqual(expect.arrayContaining(["list", "active", "delete"]));

  await page.goto(url);
  panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByText("No retained conversations in this scope.", {exact: true})).toBeVisible();
  await expectHarnessClean(page, errors);
});
