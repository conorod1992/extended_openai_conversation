import {expect, test} from "@playwright/test";
import {fixtureUrl} from "./browser-helpers.mjs";

async function open(page, destination) {
  await page.goto(fixtureUrl("guide", "&bundle=1"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator(".page-heading")).toBeVisible();
  await panel.evaluate(async (host, route) => {
    const call = host._hass.callWS;
    let fail = true;
    host._hass.callWS = async msg => {
      if (msg.section === "conversations" && msg.action === "list") {
        if (fail) {
          fail = false;
          throw new Error("History offline");
        }
        return {sessions:[], total:0, returned:0};
      }
      const result = await call(msg);
      if (msg.section === "configuration" && msg.action === "get") {
        Object.assign(result.config, {api_mode:"responses", chat_model:"gpt-5.6"});
      }
      if (msg.section === "configuration" || msg.type.endsWith("/model_catalog")) {
        result.model_capabilities = {...result.model_capabilities, limits:{max_output_tokens:128000}};
      }
      return result;
    };
    await host._navigate(...route.split("/"));
  }, destination);
  return panel;
}

test("unavailable history does not report an empty page", async ({page}) => {
  const panel = await open(page, "data-memory/conversations");
  await expect(panel.getByText("Retained conversations unavailable")).toBeVisible();
  await expect(panel.locator(".eoc-history-pager")).toHaveCount(0);
  await expect(panel.getByText("No retained conversations in this scope.")).toHaveCount(0);
  await panel.locator('[data-history-retry="sessions"]').click();
  await expect(panel.getByText("No retained conversations in this scope.")).toBeVisible();
});

for (const [route, field, invalid, valid] of [
  ["assistant/basics","max_tokens",[15,128001],128000],
  ["assistant/basics","max_function_calls_per_conversation",[-1,1.5],0],
  ["data-memory/memory-settings","memory_auto_retrieve_limit",[-1,11],10],
  ["assistant/conversation","context_threshold",[-1,0],1],
]) test("draft bounds for " + field, async ({page}) => {
  const panel = await open(page, route);
  if (field === "max_function_calls_per_conversation") await panel.locator(".general-advanced summary").click();
  const control = panel.locator("#config-" + field);
  const saves = () => page.evaluate(() => browserHarness.calls.filter(m => m.section === "configuration" && m.action === "save"));
  for (const value of invalid) {
    await control.fill(String(value));
    await panel.locator("#save-config").click();
    expect(await saves()).toHaveLength(0);
    await expect(control).toHaveValue(String(value));
    await expect(control).toHaveAttribute("aria-invalid","true");
  }
  await control.fill(String(valid));
  await panel.locator("#save-config").click();
  await expect.poll(saves).toHaveLength(1);
});

test("failed search keeps the last successful page and identifies stale results", async ({page}) => {
  await page.goto(fixtureUrl("data-memory/conversations", "&bundle=1&seed_conversations=1"));
  const panel = page.locator("extended-openai-management-panel");
  const previous = panel.getByRole("heading", {name:"Kitchen project"});
  await expect(previous).toBeVisible();
  await expect(panel.locator(".open-session .meta")).toContainText("1 turn · Signed-in user");
  await panel.evaluate(host => {
    const call = host._hass.callWS;
    host._hass.callWS = async msg => {
      if (msg.section === "conversations" && msg.action === "search") throw new Error("Offline");
      return call(msg);
    };
  });
  await panel.locator("#archive-query").fill("unrelated");
  await panel.locator("#archive-search").click();
  await expect(panel.locator(".eoc-history-pager")).toContainText("showing previous results");
  await expect(previous).toBeVisible();
  await expect(panel.getByText("No conversations match this search.")).toHaveCount(0);
});

for (const [section, field, value, message] of [
  ["conversation", "context_threshold", "-1", "at least 1"],
  ["basics", "max_tokens", "128001", "128000"],
]) test("shared save checks " + field + " away from its editor", async ({page}) => {
  const panel = await open(page, "assistant/" + section);
  const control = panel.locator("#config-" + field);
  await control.fill(value);
  await panel.evaluate(host => host._navigate("data-memory", "memories"));
  await panel.locator("#eoc-shared-configuration-bar #save-config").click();
  await expect(panel.locator("#configuration-errors")).toContainText(message);
  expect(await page.evaluate(() => browserHarness.calls.filter(m => m.section === "configuration" && m.action === "save"))).toHaveLength(0);
  await panel.evaluate((host, name) => host._navigate("assistant", name), section);
  await expect(control).toHaveValue(value);
});

test("an empty page is retired while a new search loads and retries", async ({page}) => {
  const panel = await open(page, "data-memory/conversations");
  await panel.locator('[data-history-retry="sessions"]').click();
  const empty = panel.getByText("No retained conversations in this scope.");
  await expect(empty).toBeVisible();
  await panel.evaluate(host => {
    const call = host._hass.callWS;
    host._hass.callWS = msg => msg.section === "conversations" && msg.action === "search"
      ? new Promise((resolve, reject) => { window.searchResponse = {resolve, reject}; })
      : call(msg);
  });
  await panel.locator("#archive-query").fill("solar");
  await panel.locator("#archive-search").click();
  const pager = panel.locator(".eoc-history-pager");
  await expect(pager).toContainText("Loading results");
  await expect(empty).toHaveCount(0, {timeout:1000});
  await page.evaluate(() => window.searchResponse.reject(new Error("Offline")));
  await expect(pager).toContainText("Unable to load results");
  const noMatches = panel.getByText("No conversations match this search.");
  await expect(noMatches).toHaveCount(0);
  await pager.getByText("Retry").click();
  await expect(pager).toContainText("Loading results");
  await page.evaluate(() => window.searchResponse.resolve({results:[], returned:0, total:0}));
  await expect(noMatches).toBeVisible();
});
