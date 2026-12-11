import {clickRuleAction} from "./browser-helpers.mjs";
// Register dependent cross-feature journeys in the established real-HA browser CI lane.
import {registerDependentJourneys} from "./real-ha-dependent-journeys.mjs";
import {expect, test} from "@playwright/test";
import {acceptConfirmation, browserToolYaml, expectHarnessClean, trackPageErrors} from "./browser-helpers.mjs";
import {expectContractCalls} from "./real-ha-contract.mjs";

const backendUrl = process.env.REAL_HA_BACKEND_URL;
test.skip(!backendUrl, "requires the dedicated genuine Home Assistant backend bridge");
const realFixtureUrl = (route) => `/tests_browser/real-ha-fixture.html?route=${encodeURIComponent(route)}&backend=${encodeURIComponent(backendUrl)}`;

test("Scheduled Actions cancellation survives a fresh page against genuine HA", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  const url = realFixtureUrl("capabilities/scheduled-actions") + "&bundle=1";
  await page.goto(url);
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByRole("heading", {name: "Function Tool: browser_scheduled_probe"})).toBeVisible();
  await expect(panel.getByText("must stay in storage")).toHaveCount(0);
  await expect(panel.getByText("expired private arguments")).toHaveCount(0);
  await expect(panel.getByRole("status").filter({hasText: "1 expired"})).toBeVisible();
  await panel.getByRole("button", {name: "Clean up non-executable actions"}).click();
  await expect(panel.getByText("Non-executable actions cleaned up", {exact: true})).toBeVisible();
  await expect(panel.getByRole("button", {name: "Clean up non-executable actions"})).toHaveCount(0);
  await expect(panel.getByRole("heading", {name: "Function Tool: browser_scheduled_probe"})).toBeVisible();
  await panel.getByRole("button", {name: /Cancel Function Tool: browser_scheduled_probe/}).click();
  await expect(panel.getByText("Scheduled action cancelled", {exact: true})).toBeVisible();
  await expectContractCalls(page, "scheduled_actions");
  await page.goto(url);
  await expect(panel.getByText("No pending actions for this assistant.")).toBeVisible();
  await expectHarnessClean(page, pageErrors);
});

test("shipped frontend keeps hostile stored text literal across mutation and fresh panels", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  const probeRequests = [];
  page.on("request", (request) => {
    if (request.url().includes("__eoai_xss_probe__")) probeRequests.push(request.url());
  });
  const memoryText = 'Stored memory <img src="/__eoai_xss_probe__" onerror="window.__eoaiXssFired=true">';
  const updatedText = 'Updated memory <svg onload="window.__eoaiXssFired=true"></svg>';
  const ruleName = 'Stored rule <img src="/__eoai_xss_probe__" onerror="window.__eoaiXssFired=true">';
  const url = (route) => `${realFixtureUrl(route)}&bundle=1`;
  const assertSafe = async (route) => {
    expect(await page.evaluate(() => window.__eoaiXssFired || false)).toBe(false);
    expect(await panel.evaluate((element) => [...element.shadowRoot.querySelectorAll("*")]
      .flatMap((node) => [...node.attributes].filter((attribute) => /^on/i.test(attribute.name))
        .map((attribute) => `${node.tagName}:${attribute.name}`)))).toEqual([]);
    expect(probeRequests).toEqual([]);
    await expect(page).toHaveURL(new RegExp(`/extended-openai/${route}$`));
  };

  await page.goto(url("data-memory/memories"));
  let panel = page.locator("extended-openai-management-panel");
  await panel.locator("#add-memory").click();
  await panel.locator("#memory-content").fill(memoryText);
  await panel.locator("#memory-category").fill("browser-security");
  await panel.locator("#memory-save").click();
  let card = panel.locator(".list-card").filter({hasText: memoryText});
  await expect(card).toContainText(memoryText);
  await assertSafe("data-memory/memories");

  await card.locator(".memory-edit-button").click();
  await expect(panel.locator("#memory-content")).toHaveValue(memoryText);
  await panel.locator("#memory-content").fill(updatedText);
  await panel.locator("#memory-save").click();
  card = panel.locator(".list-card").filter({hasText: updatedText});
  await expect(card).toContainText(updatedText);
  await assertSafe("data-memory/memories");
  await page.goto(url("data-memory/memories"));
  panel = page.locator("extended-openai-management-panel");
  card = panel.locator(".list-card").filter({hasText: updatedText});
  await expect(card).toContainText(updatedText);
  await assertSafe("data-memory/memories");
  await card.locator(".delete-memory").click();
  await acceptConfirmation(panel);

  await page.goto(url("capabilities/request-rules"));
  panel = page.locator("extended-openai-management-panel");
  await panel.getByRole("button", {name: "Create rule", exact: true}).first().click();
  await panel.locator("#rule-name").fill(ruleName);
  await panel.locator("#rule-phrases").fill("browser security probe");
  await panel.locator("#rule-match").selectOption("contains");
  await panel.locator("#rule-action-type").selectOption("model_routing");
  await panel.locator("#rule-model").fill("gpt-5-mini");
  await panel.locator("#rule-save").click();
  let rule = panel.locator(".request-rule-card").filter({hasText: ruleName});
  await expect(rule).toContainText(ruleName);
  await assertSafe("capabilities/request-rules");
  await page.goto(url("capabilities/request-rules"));
  panel = page.locator("extended-openai-management-panel");
  rule = panel.locator(".request-rule-card").filter({hasText: ruleName});
  await expect(rule).toContainText(ruleName);
  await assertSafe("capabilities/request-rules");
  await clickRuleAction(rule.locator(".rule-delete"));
  await acceptConfirmation(panel);

  await page.goto(url("data-memory/conversations"));
  panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByRole("heading", {name: "Describe the report", exact: true})).toBeVisible();
  await panel.locator("#archive-query").fill("café magnetometer");
  await panel.locator("#archive-search").click();
  const match = panel.locator(".list-card").filter({hasText:"Café magnetometer"});
  await expect(match.locator(".search-excerpt")).toContainText("Café magnetometer");
  const body = panel.locator("#session-body");
  const pager = body.locator(".eoc-turn-pager");
  const fragment = body.locator(".message.assistant p");
  const originalMatch = "Cafe\u0301 \t magnetometer <report>";
  const getOffsets = () => page.evaluate(() => browserHarness.calls
    .filter(call => call.section === "conversations" && call.action === "get")
    .map(call => call.text_offset));
  const originalOffset = "Describe the report".length + 6 * 4100 - Math.floor(500 / 3);
  await match.getByRole("button", {name:"View", exact:true}).click();
  await expect(fragment).toContainText("magnetometer <report>");
  expect((await fragment.textContent()).endsWith(originalMatch)).toBe(true);
  expect(await getOffsets()).toEqual([originalOffset]);
  await expect(pager.locator("small")).toHaveText("1–1 of 1 turns · Starts mid-turn");
  await pager.getByRole("button", {name:"Previous turns", exact:true}).click();
  await expect(pager.locator("small")).toContainText("Turn continues");
  await expect(fragment).not.toContainText("magnetometer");
  await pager.getByRole("button", {name:"Next turns", exact:true}).click();
  await expect(fragment).toContainText("magnetometer");
  await page.keyboard.press("Escape");
  await expect(panel.locator("#session-dialog")).toHaveJSProperty("open", false);
  await match.locator(".open-session").press("Enter");
  await expect(fragment).toContainText("magnetometer");
  expect(await getOffsets()).toEqual([originalOffset, originalOffset, originalOffset]);
  await pager.getByRole("button", {name:"Start of conversation", exact:true}).click();
  await expect(body.locator(".message.user")).toContainText("Describe the report");
  await expect(fragment).not.toContainText("magnetometer");
  await expect(pager.locator("small")).toHaveText("1–1 of 1 turns · Turn continues");
  expect(await getOffsets()).toEqual([originalOffset, originalOffset, originalOffset, 0]);
  await assertSafe("data-memory/conversations");
  await expectHarnessClean(page, pageErrors);
});

test("real browser saves General Settings through the genuine HA backend", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  await page.goto(realFixtureUrl("assistant/basics"));

  let panel = page.locator("extended-openai-management-panel");
  const title = panel.locator('[data-config="__title"]');
  await expect(title).toBeVisible();
  await expect(panel.locator("#config-max_tokens")).toBeVisible();

  await title.fill("Browser Real HA Saved");
  await expect(panel.getByText("Unsaved changes", {exact: true})).toBeVisible();
  await panel.getByRole("button", {name: "Save changes", exact: true}).click();
  await expect(panel.getByText("Unsaved changes", {exact: true})).toHaveCount(0);

  await page.goto(realFixtureUrl("assistant/basics"));
  panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator('[data-config="__title"]')).toHaveValue("Browser Real HA Saved");
  await expect(panel.locator("#agent option:checked")).toHaveText("Browser Real HA Saved");

  const actions = await page.evaluate(() => window.browserHarness.calls
    .filter((call) => call.section === "configuration")
    .map((call) => call.action));
  expect(actions).toContain("get");
  await expectContractCalls(page, "configuration");
  await expectHarnessClean(page, pageErrors);
});

test("real browser creates, edits, reloads, and deletes a Memory through HA", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  await page.goto(realFixtureUrl("data-memory/memories"));

  let panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByRole("heading", {name: "Memories", exact: true})).toBeVisible();
  await panel.locator("#add-memory").click();
  await expect(panel.locator("#memory-dialog")).toHaveJSProperty("open", true);
  await panel.locator("#memory-content").fill("Real HA browser memory");
  await panel.locator("#memory-category").fill("browser-acceptance");
  await panel.locator("#memory-save").click();
  await expect(panel.getByText("Real HA browser memory", {exact: true})).toBeVisible();

  await page.goto(realFixtureUrl("data-memory/memories"));
  panel = page.locator("extended-openai-management-panel");
  let card = panel.locator(".list-card").filter({hasText: "Real HA browser memory"});
  await expect(card).toBeVisible();
  await card.locator(".memory-edit-button").click();
  await panel.locator("#memory-content").fill("Real HA browser memory edited");
  await panel.locator("#memory-category").fill("browser-acceptance-edited");
  await panel.locator("#memory-save").click();
  await expect(panel.locator("#memory-dialog")).toHaveJSProperty("open", false);

  await page.goto(realFixtureUrl("data-memory/memories"));
  panel = page.locator("extended-openai-management-panel");
  card = panel.locator(".list-card").filter({hasText: "Real HA browser memory edited"});
  await expect(card).toContainText("browser-acceptance-edited");
  await card.locator(".delete-memory").click();
  await acceptConfirmation(panel);
  await expect(panel.getByText("Real HA browser memory edited", {exact: true})).toHaveCount(0);

  await page.goto(realFixtureUrl("data-memory/memories"));
  panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByText("Real HA browser memory edited", {exact: true})).toHaveCount(0);
  await panel.locator('.memory-kind[data-kind="temporary"]').click();
  await panel.locator("#add-memory").click();
  await expect(panel.locator("#memory-type")).toHaveValue("temporary");
  await panel.locator("#memory-content").fill("Manual real HA short-term fact");
  const expiry = await panel.evaluate(async host => {
    const {memoryLocalDateTime} = await import("/custom_components/extended_openai_conversation_responses/frontend/memory-datetime.js");
    return memoryLocalDateTime(host, new Date(Date.now() + 86400000).toISOString()).slice(0, 16);
  });
  await panel.locator("#memory-expiry").fill(expiry);
  await panel.locator("#memory-save").click();
  await expect(panel.locator(".memory-list")).toContainText("Manual real HA short-term fact");
  const submittedExpiry = await page.evaluate(() => browserHarness.calls.find(call => call.section === "memories" && call.action === "temporary_add" && call.content === "Manual real HA short-term fact"));
  expect(submittedExpiry.expires_at).toBe(expiry);
  expect(submittedExpiry.local_times).toEqual({expires_at:expiry});
  await page.goto(realFixtureUrl("data-memory/memories"));
  panel = page.locator("extended-openai-management-panel");
  await panel.locator('.memory-kind[data-kind="temporary"]').click();
  const temporary = panel.locator(".list-card").filter({hasText: "Manual real HA short-term fact"});
  await expect(temporary).toBeVisible();
  const source = await panel.evaluate(host => host._result.memories.find(memory => memory.content === "Manual real HA short-term fact").source);
  expect(source).toBe("manual");
  await temporary.locator(".delete-temporary").click();
  await acceptConfirmation(panel);
  await expect(temporary).toHaveCount(0);
  await expectContractCalls(page, "memory");
  await expectHarnessClean(page, pageErrors);
});

test("real browser creates, groups, edits, reloads, and deletes a Request Rule through HA", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  await page.goto(realFixtureUrl("capabilities/request-rules"));

  let panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByRole("heading", {name: "Request Rules", exact: true})).toBeVisible();

  const groups = panel.locator(".rule-groups");
  await panel.locator("#rule-groups-manage").click();
  await groups.locator("#rule-new-group-name").fill("Real HA browser rule group");
  await groups.locator("#rule-group-add").click();
  let groupRow = groups.locator(".rule-group-row").last();
  await expect(groupRow.locator(".rule-group-name")).toHaveValue("Real HA browser rule group");
  await groups.locator("#rule-groups-done").click();

  await panel.getByRole("button", {name: "Create rule", exact: true}).first().click();
  await expect(panel.locator("#rule-dialog")).toHaveJSProperty("open", true);
  await panel.locator("#rule-name").fill("Real HA browser rule");
  await panel.locator("#rule-phrases").fill("real browser route");
  await panel.locator("#rule-match").selectOption("contains");
  await panel.locator("#rule-action-type").selectOption("model_routing");
  await panel.locator("#rule-model").fill("gpt-5-mini");
  await panel.locator("#rule-reasoning").selectOption("medium");
  await panel.locator("#rule-scope").selectOption("conversation");
  await panel.locator("#rule-group").selectOption({label: "Real HA browser rule group"});
  const onlyWhen = [{condition:"template",value_template:"{{ true }}"}];
  await expect(panel.locator("#rule-conditions-body")).toBeHidden();
  await panel.locator("#rule-add-conditions").click();
  await expect(panel.locator("#rule-conditions-body")).toBeVisible();
  await panel.locator("#rule-condition-host ha-selector").evaluate((selector, value) => {
    selector.value=value;
    selector.dispatchEvent(new CustomEvent("value-changed",{detail:{value},bubbles:true,composed:true}));
  }, onlyWhen);
  await panel.locator("#rule-save").click();
  await expect(panel.getByRole("heading", {name: "Real HA browser rule", exact: true})).toBeVisible();

  await page.goto(realFixtureUrl("capabilities/request-rules"));
  panel = page.locator("extended-openai-management-panel");
  await panel.locator("#rule-groups-manage").click();
  groupRow = panel.locator(".rule-group-row").last();
  await expect(groupRow.locator(".rule-group-name")).toHaveValue("Real HA browser rule group");
  await panel.locator("#rule-groups-done").click();
  let card = panel.locator(".request-rule-card").filter({hasText: "Real HA browser rule"});
  await expect(card).toBeVisible();
  await expect(card).toContainText("Real HA browser rule group");
  await card.locator(".rule-edit").click();
  expect(await panel.locator("#rule-condition-host ha-selector").evaluate((selector) => selector.value)).toEqual(onlyWhen);
  await panel.locator("#rule-condition-host ha-selector").evaluate((selector) => {
    selector.value=[];
    selector.dispatchEvent(new CustomEvent("value-changed", {detail: {value: []}, bubbles: true, composed: true}));
  });
  await panel.locator("#rule-name").fill("Real HA browser rule edited");
  await panel.locator("#rule-model").fill("gpt-5-nano");
  await panel.locator("#rule-save").click();
  await expect(panel.locator("#rule-dialog")).toHaveJSProperty("open", false);
  await expect(panel.locator(".request-rule-card").filter({hasText: "Real HA browser rule edited"})).toContainText("gpt-5-nano");

  await page.goto(realFixtureUrl("capabilities/request-rules"));
  panel = page.locator("extended-openai-management-panel");
  card = panel.locator(".request-rule-card").filter({hasText: "Real HA browser rule edited"});
  await expect(card).toContainText("gpt-5-nano");
  await panel.locator("#rule-match-test-text").fill("real browser route");
  await panel.locator("#rule-match-test").click();
  await expect(panel.locator("#rule-match-test-result")).toContainText("Real HA browser rule edited");
  await clickRuleAction(card.locator(".rule-duplicate"));
  await expect(panel.locator(".request-rule-card")).toHaveCount(2);
  await panel.locator(".request-rule-card").last().locator(".rule-move-menu > summary").click();
  await panel.locator(".request-rule-card").last().locator('[data-direction="up"]').click();
  await expect(panel.locator(".request-rule-card")).toHaveCount(2);
  await panel.locator(".wording-editor summary").click();
  await panel.locator("#wording-add").click();
  await panel.locator(".wording-group").last().locator(".wording-canonical").fill("browser phrase");
  await panel.locator(".wording-group").last().locator(".wording-alternatives").fill("browser alternative");
  await panel.locator("#save-page").click();
  await expect(panel.locator(".save-bar")).toHaveCount(0);
  await page.goto(realFixtureUrl("capabilities/request-rules"));
  panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator(".wording-canonical").last()).toHaveValue("browser phrase");
  await clickRuleAction(panel.locator(".request-rule-card").last().locator(".rule-delete"));
  await acceptConfirmation(panel);
  await expect(panel.locator(".request-rule-card")).toHaveCount(1);
  card = panel.locator(".request-rule-card");
  await clickRuleAction(card.locator(".rule-delete"));
  await acceptConfirmation(panel);
  await expect(panel.getByRole("heading", {name: "Real HA browser rule edited", exact: true})).toHaveCount(0);

  const groupManager = panel.locator(".rule-groups");
  await panel.locator("#rule-groups-manage").click();
  groupRow = groupManager.locator(".rule-group-row").last();
  await expect(groupRow.locator(".rule-group-name")).toHaveValue("Real HA browser rule group");
  await groupRow.locator(".rule-group-name").fill("Real HA browser rule group edited");
  await groupRow.locator(".rule-group-rename").click();
  groupRow = groupManager.locator(".rule-group-row").last();
  await expect(groupRow.locator(".rule-group-name")).toHaveValue("Real HA browser rule group edited");
  // The edited input is optimistic; wait for the saved rename before Delete.
  await expect.poll(() => panel.evaluate(async host => (await host._call("request_rules", "list")).groups.map(group => group.name))).toContain("Real HA browser rule group edited");
  await expect(groupManager).not.toHaveAttribute("data-eoc-mutation-pending", "true");
  await groupRow.locator(".rule-group-delete").click();
  await acceptConfirmation(panel);
  await expect(groupManager.locator(".rule-group-row")).toHaveCount(0);
  await groupManager.locator("#rule-groups-done").click();

  await page.goto(realFixtureUrl("capabilities/request-rules"));
  panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByRole("heading", {name: "Real HA browser rule edited", exact: true})).toHaveCount(0);
  await panel.locator("#rule-groups-manage").click();
  await expect(panel.locator(".rule-group-row")).toHaveCount(0);
  await panel.locator("#rule-groups-done").click();
  await expectContractCalls(page, "request_rules");
  await expectHarnessClean(page, pageErrors);
});

test("real browser manages a Function Tool and dependent Group through genuine HA", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  await page.goto(realFixtureUrl("capabilities/functions"));

  let panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByRole("heading", {name: "Function Tools & Groups", exact: true})).toBeVisible();

  const stock = panel.locator('[data-tool-key="execute_services"]');
  const upgrade = stock.getByRole("button", {name: "Upgrade to timing-aware Execute services"});
  await expect(upgrade).toBeVisible();
  await upgrade.click();
  await expect(panel.locator("#toast")).toContainText("Execute services upgraded");
  await expect(upgrade).toHaveCount(0);

  await panel.locator("#function-add").click();
  await panel.locator("#add-tool").click();
  await expect(panel.locator("#tool-dialog")).toHaveJSProperty("open", true);
  await panel.locator("#tool-yaml").fill(browserToolYaml("Real HA browser tool"));
  await panel.locator("#tool-save").click();
  let tool = panel.locator(".tool-card").filter({hasText: "browser_tool"});
  await expect(tool).toContainText("Real HA browser tool");

  await panel.locator("#function-add").click();
  await panel.locator("#add-group").click();
  await expect(panel.locator("#group-dialog")).toHaveJSProperty("open", true);
  await panel.locator("#group-name").fill("Real HA browser group");
  await panel.locator("#group-id").fill("real-ha-browser-group");
  await panel.locator("#group-description").fill("Real HA browser group description");
  await panel.locator('#group-functions input[value="browser_tool"]').check();
  await panel.locator("#group-save").click();
  let group = panel.locator('.function-group-card[data-group-id="real-ha-browser-group"]');
  await expect(group).toContainText("Real HA browser group");

  await page.goto(realFixtureUrl("capabilities/functions"));
  panel = page.locator("extended-openai-management-panel");
  tool = panel.locator(".tool-card").filter({hasText: "browser_tool"});
  group = panel.locator('.function-group-card[data-group-id="real-ha-browser-group"]');
  await expect(tool).toContainText("Real HA browser tool");
  await expect(group).toContainText("Real HA browser group description");
  await group.locator("summary").click();
  await expect(group.locator(".tool-card").filter({hasText: "browser_tool"})).toBeVisible();

  await tool.locator(".edit-tool").click();
  await panel.locator("#tool-yaml").fill(browserToolYaml("Real HA browser tool edited"));
  await panel.locator("#tool-save").click();
  await expect(panel.locator("#tool-dialog")).toHaveJSProperty("open", false);
  await expect(tool).toContainText("Real HA browser tool edited");
  await group.locator(".edit-group").click();
  await panel.locator("#group-name").fill("Real HA browser group edited");
  await panel.locator("#group-description").fill("Real HA browser group description edited");
  await panel.locator("#group-save").click();

  await page.goto(realFixtureUrl("capabilities/functions"));
  panel = page.locator("extended-openai-management-panel");
  tool = panel.locator(".tool-card").filter({hasText: "browser_tool"});
  group = panel.locator('.function-group-card[data-group-id="real-ha-browser-group"]');
  await expect(tool).toContainText("Real HA browser tool edited");
  await expect(group).toContainText("Real HA browser group edited");
  await expect(group).toContainText("Real HA browser group description edited");

  const showGroupMembers = async () => {
    const details = group.locator("details").first();
    if (!await details.evaluate((element) => element.open)) await details.locator("summary").click();
  };
  await showGroupMembers();
  await tool.locator(".tool-enabled-control").click();
  await expect(tool.locator(".tool-enabled")).not.toBeChecked();
  await expect(panel.locator("#toast")).toContainText("Function disabled");
  await expect(tool.locator(".tool-enabled")).toBeEnabled();
  await showGroupMembers();
  await tool.locator(".tool-enabled-control").click();
  await expect(tool.locator(".tool-enabled")).toBeChecked();
  await expect(panel.locator("#toast")).toContainText("Function enabled");
  await expect(group.locator(".group-enabled")).toBeEnabled();
  await group.locator(".group-enabled-control").click();
  await expect(group.locator(".group-enabled")).not.toBeChecked();
  await expect(panel.locator("#toast")).toContainText("Function group disabled");
  await expect(group.locator(".group-enabled")).toBeEnabled();
  await group.locator(".group-enabled-control").click();
  await expect(group.locator(".group-enabled")).toBeChecked();
  await expect(panel.locator("#toast")).toContainText("Function group enabled");

  await page.goto(realFixtureUrl("capabilities/functions"));
  panel = page.locator("extended-openai-management-panel");
  tool = panel.locator(".tool-card").filter({hasText: "browser_tool"});
  group = panel.locator('.function-group-card[data-group-id="real-ha-browser-group"]');
  await expect(tool.locator(".tool-enabled")).toBeChecked();
  await expect(group.locator(".group-enabled")).toBeChecked();

  await group.locator(".delete-group").click();
  await acceptConfirmation(panel);
  await expect(panel.locator('.function-group-card[data-group-id="real-ha-browser-group"]')).toHaveCount(0);
  await tool.locator(".delete-tool").click();
  await acceptConfirmation(panel);
  await expect(panel.locator(".tool-card").filter({hasText: "browser_tool"})).toHaveCount(0);

  await page.goto(realFixtureUrl("capabilities/functions"));
  panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator('.function-group-card[data-group-id="real-ha-browser-group"]')).toHaveCount(0);
  await expect(panel.locator(".tool-card").filter({hasText: "browser_tool"})).toHaveCount(0);
  const savedStock = await panel.evaluate(async (host) => {
    const saved = await host._call("configuration", "get");
    return saved.config.functions.find((item) => item.spec.name === "execute_services");
  });
  expect(savedStock.action_timing).toBe(true);
  await expectContractCalls(page, "functions");
  await expectHarnessClean(page, pageErrors);
});

test("real browser creates, edits, and deletes Knowledge through genuine HA", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  const url = realFixtureUrl("data-memory/knowledge") + "&bundle=1";
  await page.goto(url);
  let panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByRole("heading", {name: "Sources", exact: true})).toBeVisible();
  await panel.locator("#add-source").click();
  await panel.locator("#knowledge-title").fill("Browser contract source");
  await panel.locator("#knowledge-content").fill("Knowledge payload crossed HA WebSocket validation");
  await panel.locator("#knowledge-save").click();
  await expect(panel.locator(".list-card").filter({hasText: "Browser contract source"})).toBeVisible();
  await panel.locator(".knowledge-availability-setting .switch-control").click();
  await expect(panel.locator("#knowledge-enabled-toggle")).toBeChecked();
  await expect(panel.locator("#toast")).toContainText("Knowledge enabled");

  await page.goto(url);
  panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator("#knowledge-enabled-toggle")).toBeChecked();
  let source = panel.locator(".list-card").filter({hasText: "Browser contract source"});
  await source.locator(".source-edit-button").click();
  await panel.locator("#knowledge-content").fill("Knowledge changed after authoritative reload");
  await panel.locator("#knowledge-save").click();
  await expect(panel.locator("#knowledge-dialog")).not.toBeVisible();

  await page.goto(url);
  panel = page.locator("extended-openai-management-panel");
  source = panel.locator(".list-card").filter({hasText: "Browser contract source"});
  await source.locator(".source-edit-button").click();
  await expect(panel.locator("#knowledge-content")).toHaveValue("Knowledge changed after authoritative reload");
  await panel.locator("#knowledge-dialog").getByRole("button", {name: "Close"}).click();
  await source.locator(".delete-source").click();
  await acceptConfirmation(panel);
  await expect(panel.locator(".list-card").filter({hasText: "Browser contract source"})).toHaveCount(0);
  await panel.locator(".knowledge-availability-setting .switch-control").click();
  await expect(panel.locator("#knowledge-enabled-toggle")).not.toBeChecked();
  await expect(panel.locator("#toast")).toContainText("Knowledge disabled");

  await page.goto(url);
  panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator(".list-card").filter({hasText: "Browser contract source"})).toHaveCount(0);
  await expectContractCalls(page, "knowledge");
  await panel.evaluate((host) => {
    const call = host._call.bind(host);
    const submissions = window.knowledgeCreateSubmissions = [];
    host._call = async (section, action, values) => {
      if (section !== "knowledge" || action !== "create") return call(section, action, values);
      submissions.push(values);
      const result = await call(section, action, values);
      // Both writes reach the genuine WS handler. Only the original acknowledgement is lost.
      if (submissions.length === 1) {
        await call("knowledge", "delete", {source_id:result.source.source_id, confirm:true});
        throw Object.assign(new Error("Lost create response"), {mutationOutcome:"uncertain"});
      }
      return result;
    };
  });
  await panel.locator("#add-source").click();
  await panel.locator("#knowledge-title").fill("Historically acknowledged source");
  await panel.locator("#knowledge-content").fill("Original reference");
  await panel.locator("#knowledge-save").click();
  await expect(panel.locator("#knowledge-error")).toContainText("recover the original submission");
  await panel.locator("#knowledge-title").fill("Newer reference draft");
  await panel.locator("#knowledge-content").fill("Keep what I typed after the lost reply");
  await panel.locator("#knowledge-save").click();
  await expect(panel.locator("#toast")).toContainText("original source was saved and later deleted");
  await expect(panel.locator("#knowledge-dialog-title")).toHaveText("Add Knowledge source");
  await expect(panel.locator("#knowledge-content")).toHaveValue("Keep what I typed after the lost reply");
  await expect(panel.locator("#knowledge-delete")).toBeHidden();
  const submissions = () => page.evaluate(() => window.knowledgeCreateSubmissions);
  expect(await submissions()).toHaveLength(2);
  let current = await panel.evaluate(host => host._call("knowledge", "list"));
  expect(current.sources).toEqual([]);
  await panel.locator("#knowledge-save").click();
  await expect(panel.getByRole("heading", {name:"Newer reference draft"})).toBeVisible();
  expect((await submissions())[0].create_token).toBe((await submissions())[1].create_token);
  expect((await submissions())[2].create_token).not.toBe((await submissions())[1].create_token);
  current = await panel.evaluate(host => host._call("knowledge", "list"));
  expect(current.sources.map(item => item.title)).toEqual(["Newer reference draft"]);

  await panel.locator("#agent").selectOption({label:"Dependent Journey Conversation"});
  await expect(panel.getByText("Read-only library.")).toBeVisible();
  await expect(panel.locator("#add-source")).toHaveCount(0);
  await expect(panel.locator(".delete-source")).toHaveCount(0);
  await panel.getByRole("button", {name:"View", exact:true}).click();
  await expect(panel.locator("#knowledge-dialog-title")).toHaveText("View Knowledge source");
  const content = panel.locator("#knowledge-content");
  await expect(content).toHaveValue("The stored text remains readable.");
  expect(await content.evaluate(field => {
    field.select();
    return [field.readOnly, field.value.slice(field.selectionStart, field.selectionEnd)];
  })).toEqual([true, "The stored text remains readable."]);
  await expect(panel.locator("#knowledge-save")).toBeHidden();
  await expect(panel.locator("#knowledge-delete")).toBeHidden();
  await panel.locator("#knowledge-dialog").getByRole("button", {name:"Close", exact:true}).click();
  await expect(panel.locator("#knowledge-enabled-toggle")).toBeChecked();
  await panel.locator(".knowledge-availability-setting .switch-control").click();
  await expect(panel.locator("#toast")).toContainText("Knowledge disabled");
  await expect(panel.locator("#knowledge-enabled-toggle")).toBeDisabled();
  await expect(panel.getByRole("button", {name:"View", exact:true})).toBeVisible();
  await expectHarnessClean(page, pageErrors);
});

test("real browser saves Guest and Quiet Hours policy payloads through HA", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  await page.goto(realFixtureUrl("capabilities/guest-mode"));
  let panel = page.locator("extended-openai-management-panel");
  const reviewLegacy = panel.locator("#guest-review-converted");
  await reviewLegacy.click();
  const knowledgePolicy = panel.locator('[data-guest-mode="guest_knowledge_policy"]');
  await expect(knowledgePolicy).toBeVisible();
  const guestValue = await knowledgePolicy.inputValue() === "on" ? "off" : "on";
  await knowledgePolicy.selectOption(guestValue);
  await panel.locator("#save-page").click();
  await expect(panel.locator(".save-bar")).toHaveCount(0);
  await page.goto(realFixtureUrl("capabilities/guest-mode"));
  panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator('[data-guest-mode="guest_knowledge_policy"]')).toHaveValue(guestValue);

  await page.goto(realFixtureUrl("capabilities/quiet-hours"));
  panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByRole("heading", {name: "Quiet Hours", exact: true})).toBeVisible();
  const wakeValue = await panel.locator("#qh-wake").inputValue() === "unchanged" ? "off" : "unchanged";
  await panel.locator("#qh-wake").selectOption(wakeValue);
  await panel.locator("#save-page").click();
  await expect(panel.locator(".save-bar")).toHaveCount(0);
  await page.goto(realFixtureUrl("capabilities/quiet-hours"));
  panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator("#qh-wake")).toHaveValue(wakeValue);
  await expectContractCalls(page, "guest_quiet");
  await expectHarnessClean(page, pageErrors);
});

test("real browser full backup restores cross-feature state through genuine HA", async ({page}) => {
  const pageErrors = trackPageErrors(page);

  await page.goto(realFixtureUrl("assistant/model-responses"));
  let panel = page.locator("extended-openai-management-panel");
  const model = panel.locator('[data-config="chat_model"]');
  const originalModel = await model.inputValue();
  await panel.locator('.subsection-nav button[data-subsection="basics"]').click();
  await panel.locator('[data-config="__title"]').fill("Real HA backup source");
  await expect(panel.locator('[data-config="__title"]')).toHaveValue("Real HA backup source");
  await panel.getByRole("button", {name: "Save changes", exact: true}).click();
  await expect(panel.getByText("Unsaved changes", {exact: true})).toHaveCount(0);

  await page.goto(realFixtureUrl("data-memory/memories"));
  panel = page.locator("extended-openai-management-panel");
  await panel.locator("#add-memory").click();
  await panel.locator("#memory-content").fill("Real HA backup memory");
  await panel.locator("#memory-category").fill("backup-acceptance");
  await panel.locator("#memory-save").click();
  await expect(panel.getByText("Real HA backup memory", {exact: true})).toBeVisible();

  await page.goto(realFixtureUrl("capabilities/request-rules"));
  panel = page.locator("extended-openai-management-panel");
  await panel.getByRole("button", {name: "Create rule", exact: true}).first().click();
  await panel.locator("#rule-name").fill("Real HA backup rule");
  await panel.locator("#rule-phrases").fill("real ha backup route");
  await panel.locator("#rule-match").selectOption("contains");
  await panel.locator("#rule-action-type").selectOption("model_routing");
  await panel.locator("#rule-model").fill("gpt-5-mini");
  await panel.locator("#rule-reasoning").selectOption("medium");
  await panel.locator("#rule-scope").selectOption("conversation");
  await panel.locator("#rule-save").click();
  await expect(panel.getByRole("heading", {name: "Real HA backup rule", exact: true})).toBeVisible();

  await page.goto(realFixtureUrl("usage-maintenance/backup-restore"));
  panel = page.locator("extended-openai-management-panel");
  await panel.locator("#transfer-export-mode").selectOption("full");
  const downloadPromise = page.waitForEvent("download");
  await panel.locator("#create-backup-transfer").click();
  const download = await downloadPromise;
  const backupPath = await download.path();
  expect(backupPath).toBeTruthy();

  await page.goto(realFixtureUrl("assistant/basics"));
  panel = page.locator("extended-openai-management-panel");
  await panel.locator('[data-config="__title"]').fill("Real HA backup mutated");
  await panel.getByRole("button", {name: "Save changes", exact: true}).click();
  await expect(panel.getByText("Unsaved changes", {exact: true})).toHaveCount(0);
  await page.goto(realFixtureUrl("assistant/basics"));
  panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator('[data-config="__title"]')).toHaveValue("Real HA backup mutated");

  await page.goto(realFixtureUrl("data-memory/memories"));
  panel = page.locator("extended-openai-management-panel");
  let card = panel.locator(".list-card").filter({hasText: "Real HA backup memory"});
  await card.locator(".delete-memory").click();
  await acceptConfirmation(panel);

  await page.goto(realFixtureUrl("capabilities/request-rules"));
  panel = page.locator("extended-openai-management-panel");
  card = panel.locator(".request-rule-card").filter({hasText: "Real HA backup rule"});
  await clickRuleAction(card.locator(".rule-delete"));
  await acceptConfirmation(panel);

  await page.goto(realFixtureUrl("usage-maintenance/backup-restore"));
  panel = page.locator("extended-openai-management-panel");
  await panel.locator("#backup-file-transfer").setInputFiles(backupPath);
  await expect(panel.locator("#restore-dialog")).toHaveJSProperty("open", true);
  await expect(panel.locator("#restore-transfer-apply")).toBeEnabled();
  await panel.locator("#restore-transfer-apply").click();
  await acceptConfirmation(panel);
  await expect(panel.locator("#restore-dialog")).toHaveJSProperty("open", false);

  await page.goto(realFixtureUrl("assistant/basics"));
  panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator('[data-config="__title"]')).toHaveValue("Real HA backup source");
  await panel.locator('.subsection-nav button[data-subsection="model-responses"]').click();
  await expect(model).toHaveValue(originalModel);

  await page.goto(realFixtureUrl("data-memory/memories"));
  panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByText("Real HA backup memory", {exact: true})).toBeVisible();

  await page.goto(realFixtureUrl("capabilities/request-rules"));
  panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByRole("heading", {name: "Real HA backup rule", exact: true})).toBeVisible();
  await expectContractCalls(page, "backup");
  await expectHarnessClean(page, pageErrors);
});

for (const now of [false, true]) {
  test(`Guest Mode ${now ? "activation" : "interval update"} respects the explicit end choice through genuine HA`, async ({page}) => {
    const errors = trackPageErrors(page);
    await page.goto(realFixtureUrl("capabilities/guest-mode"));
    const panel = page.locator("extended-openai-management-panel");
    await expect(panel.locator("#guest-now")).toBeVisible();
    await panel.evaluate(host => host._call("guest_mode", "disable"));
    await page.goto(realFixtureUrl("capabilities/guest-mode"));
    await expect(panel.locator("#guest-now")).toBeVisible();
    const updates = () => page.evaluate(() => window.browserHarness.calls.filter(
      call => call.section === "guest_mode" && call.action === "update",
    ));
    const before = await updates();
    const original = await panel.evaluate(host => host._call("guest_mode", "get"));
    const haConfig = await panel.evaluate(host => host.hass.callWS({type:"get_config"}));
    expect(await panel.evaluate(host => host.hass.config.time_zone)).toBe(haConfig.time_zone);
    const button = panel.locator(now ? "#guest-now" : "#guest-update");
    await panel.locator("#guest-indefinite").uncheck();
    await panel.locator("#guest-end").fill("");
    await button.click();
    await expect(panel.locator("#toast")).toContainText("Choose an end time");
    expect(await updates()).toEqual(before);
    const unchanged = await panel.evaluate(host => host._call("guest_mode", "get"));
    expect(unchanged.status).toEqual(original.status);
    await expect(panel.locator("#guest-indefinite")).not.toBeChecked();

    const future = new Date(Date.now() + 86_400_000);
    future.setUTCSeconds(0, 0);
    const expectedEnd = future.toISOString();
    // The form uses HA's configured timezone, independently of the browser's zone.
    const end = await panel.evaluate((host, instant) => {
      const parts = new Intl.DateTimeFormat("en-GB", {
        timeZone: host._hass.config.time_zone, year: "numeric", month: "2-digit",
        day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
      }).formatToParts(new Date(instant));
      const fields = Object.fromEntries(parts.map(part => [part.type, part.value]));
      return `${fields.year}-${fields.month}-${fields.day}T${fields.hour}:${fields.minute}`;
    }, expectedEnd);
    await panel.locator("#guest-end").fill(end);
    await button.click();
    await expect(panel.locator("#toast")).toHaveText("Guest Mode updated");
    const finite = (await updates()).at(-1);
    expect(finite.indefinite).toBe(false);
    expect(finite.active_until).toBe(end);
    expect(finite.local_times).toMatchObject({active_until:end});
    const finiteStatus = await panel.evaluate(host => host._call("guest_mode", "get"));
    expect(finiteStatus.status.indefinite).toBe(false);
    expect(new Date(finiteStatus.status.active_until).toISOString()).toBe(expectedEnd);

    await panel.locator("#guest-end").fill("");
    await panel.locator("#guest-indefinite").check();
    await button.click();
    await expect.poll(async () => (await updates()).at(-1)?.indefinite).toBe(true);
    const indefiniteStatus = await panel.evaluate(host => host._call("guest_mode", "get"));
    expect(indefiniteStatus.status.indefinite).toBe(true);
    expect(indefiniteStatus.status.active_until).toBeNull();
    await panel.evaluate(host => host._call("guest_mode", "disable"));
    await expectHarnessClean(page, errors);
  });
}

registerDependentJourneys();
