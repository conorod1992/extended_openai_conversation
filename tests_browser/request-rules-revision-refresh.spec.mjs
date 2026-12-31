import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

async function createRule(panel, name) {
  await panel.getByRole("button", {name:"Create rule", exact:true}).first().click();
  await panel.locator("#rule-name").fill(name);
  await panel.locator("#rule-phrases").fill(name.toLowerCase());
  await panel.locator("#rule-action-type").selectOption("model_routing");
  await panel.locator("#rule-model").fill("gpt-5-mini");
  await panel.locator("#rule-save").click();
  await expect(panel.locator(".request-rule-card").filter({hasText:name})).toBeVisible();
}

async function enforceBackendRevision(page) {
  await page.evaluate(() => {
    const original = browserHarness.hass.callWS.bind(browserHarness.hass);
    window.revisionBackendCall = original;
    browserHarness.hass.callWS = async message => {
      if (message.section === "request_rules" && ["create", "update", "duplicate"].includes(message.action)
          && message.revision !== browserHarness.getState().requestRules.revision) {
        throw new Error("Request Rules changed in another tab. Reload the latest rules before saving.");
      }
      return original(message);
    };
  });
}

test("switching agents and saving configuration refreshes the rules list before the next create", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("capabilities/request-rules", "&agents=2"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator("#agent")).toBeVisible();
  await enforceBackendRevision(page);
  await panel.locator("#agent").selectOption("scale-agent-1");
  await panel.evaluate(async host => {
    await host._call("request_rules", "duplicate", {rule_id:host._result.rules[0].id});
  });
  await panel.locator("#agent").selectOption("agent-1");
  await panel.locator("#agent").selectOption("scale-agent-1");

  const readsBefore = await page.evaluate(() => browserHarness.calls.filter(
    call => call.section === "request_rules" && call.action === "list",
  ).length);
  await panel.evaluate(async host => {
    await host._navigate("assistant", "prompt-context");
    host._draft.prompt = `${host._draft.prompt || ""} Unrelated prompt edit`;
    host._syncConfigDirty();
    const {saveConfiguration} = await import("/custom_components/extended_openai_conversation_responses/frontend/management-actions.js");
    await saveConfiguration(host, host.shadowRoot.querySelector("#save-config"));
    await host._navigate("capabilities", "request-rules");
  });
  expect(await page.evaluate(() => browserHarness.calls.filter(
    call => call.section === "request_rules" && call.action === "list",
  ).length)).toBeGreaterThan(readsBefore);
  await createRule(panel, "After unrelated prompt edit");
  await expectHarnessClean(page, errors);
});

test("an authoritative reload replaces a stale tracked revision while preserving concurrent-edit rejection", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("capabilities/request-rules"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator(".request-rule-card")).toBeVisible();
  await enforceBackendRevision(page);
  await panel.evaluate(async host => {
    await host._call("request_rules", "duplicate", {rule_id:host._result.rules[0].id});
    // An independent writer uses the transport directly, bypassing this tab's
    // mutation acknowledgement and cached list.
    await window.revisionBackendCall({
      type:"extended_openai_conversation_responses/management", section:"request_rules", action:"duplicate",
      entry_id:"entry-1", subentry_id:"agent-1", rule_id:host._result.rules[0].id,
      revision:browserHarness.getState().requestRules.revision,
    });
    let rejected = false;
    try {
      await host._call("request_rules", "create", {rule:{name:"Stale create"}});
    } catch (err) {
      rejected = err.message.includes("another tab");
    }
    if (!rejected) throw new Error("A concurrent edit was not rejected");
    await host._loadSection();
  });
  // Row controls resolve implicit revisions from the tracked acknowledgement;
  // the rule editor separately guards its authoritative list snapshot.
  const toggle = panel.locator(".request-rule-card").first().locator(".rule-enabled");
  await toggle.uncheck();
  await expect(toggle).not.toBeChecked();
  await createRule(panel, "After authoritative reload");
  await expectHarnessClean(page, errors);
});


test("authoritative refresh drops only missing group filters and restores priority controls", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("overview"));
  const panel = page.locator("extended-openai-management-panel");
  await expect.poll(() => panel.evaluate(host => Boolean(host._selectedAgent?.()))).toBe(true);
  await panel.evaluate(async host => {
    const original = browserHarness.hass.callWS.bind(browserHarness.hass);
    window.ruleGroupPresent = true;
    browserHarness.hass.callWS = async message => {
      const result = await original(message);
      if (message.section !== "request_rules" || message.action !== "list") return result;
      return {
        ...result,
        groups:window.ruleGroupPresent ? [{id:"all",name:"Restored group"}] : [],
        rules:[{...result.rules[0],group_id:window.ruleGroupPresent ? "all" : null},
          {...result.rules[0],id:"second-rule",name:"Other rule",group_id:null}],
      };
    };
    await host._navigate("capabilities", "request-rules");
  });
  const filter = panel.getByRole("combobox", {name:"Group filter"});
  const cards = panel.locator(".request-rule-card:visible");
  await filter.selectOption("group:all");
  await expect(cards).toHaveCount(1);
  await expect(panel.locator(".rule-toolbar .count")).toHaveText("Showing 1 of 2 rules");
  await panel.evaluate(host => {
    host._sectionCache.delete(host._sectionCacheKey());
    return host._loadSection(true);
  });
  await expect(filter).toHaveValue("group:all");
  await panel.evaluate(host => {
    window.ruleGroupPresent = false;
    host._sectionCache.delete(host._sectionCacheKey());
    return host._loadSection(true);
  });
  await expect(filter).toHaveValue("all");
  await expect(cards).toHaveCount(2);
  await expect(panel.locator(".rule-toolbar .count")).toBeHidden();
  await expect(cards.first()).toHaveAttribute("draggable", "true");
  await expectHarnessClean(page, errors);
});

test("storage repair status distinguishes blocked writes from unavailable matching", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("capabilities/request-rules"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator(".request-rule-card")).toBeVisible();
  await panel.evaluate(async host => {
    const original = browserHarness.hass.callWS.bind(browserHarness.hass);
    window.ruleRepair = "writes";
    browserHarness.hass.callWS = async message => {
      const result = await original(message);
      if (message.section !== "request_rules" || message.action !== "list") return result;
      return {
        ...result,
        storage_repair_required: Boolean(window.ruleRepair),
        routing_unavailable: window.ruleRepair === "matching",
      };
    };
    host._sectionCache.delete(host._sectionCacheKey());
    await host._loadSection(true);
  });
  const repair = panel.getByRole("status").filter({hasText:"Request Rules storage needs repair"});
  await expect(repair).toContainText("Changes cannot be saved");
  await expect(repair).toContainText("Backup & Restore");
  await expect(repair).toContainText("Matching is still available");
  await expect(panel.getByRole("heading", {name:"Matching defaults"})).toBeHidden();
  await expect(panel.getByRole("heading", {name:"Equivalent phrases"})).toBeHidden();
  await panel.evaluate(host => {
    window.ruleRepair = "matching";
    host._sectionCache.delete(host._sectionCacheKey());
    return host._loadSection(true);
  });
  await expect(repair).toContainText("Request Rule matching is unavailable");
  await panel.evaluate(host => {
    window.ruleRepair = null;
    host._sectionCache.delete(host._sectionCacheKey());
    return host._loadSection(true);
  });
  await expect(repair).toHaveCount(0);
  await expect(panel.getByRole("heading", {name:"Matching defaults"})).toBeVisible();
  await expectHarnessClean(page, errors);
});

test("deep and oversized patterns keep the draft and recover capture guidance", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("capabilities/request-rules"));
  const panel = page.locator("extended-openai-management-panel");
  await panel.locator("#rule-add").click();
  await panel.locator("#rule-name").fill("Bounded draft");
  await panel.locator("#rule-match").selectOption("sentence_pattern");
  const phrases = panel.locator("#rule-phrases");
  for (const [invalid, detail] of [
    ["(".repeat(9) + "ask {topic}" + ")".repeat(9), "8 nesting levels"],
    ["(".repeat(15000) + "ask {topic}" + ")".repeat(15000), "200 characters per trigger"],
    ["please ".repeat(30) + "ask {topic}", "200 characters per trigger"],
    [Array.from({length:26}, (_, index) => "Ask {topic} " + index).join("\n"), "25 triggers"],
  ]) {
    await phrases.fill(invalid);
    await expect(phrases).toHaveValue(invalid);
    await expect(phrases).toHaveAttribute("aria-invalid", "true");
    await expect(panel.locator("#rule-slot-help")).toContainText(detail);
  }
  for (const valid of [
    "(".repeat(8) + "Ask {topic}" + ")".repeat(8),
    "x".repeat(192) + " {topic}",
  ]) {
    await phrases.fill(valid);
    await expect(phrases).not.toHaveAttribute("aria-invalid", "true");
    await expect(panel.locator("#rule-slot-help")).toContainText("Captured values: topic");
  }
  await expect(panel.locator("#rule-name")).toHaveValue("Bounded draft");
  await expectHarnessClean(page, errors);
});

test("AI handoff preserves the inactive acknowledgement while editing its trigger", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("capabilities/request-rules"));
  const panel = page.locator("extended-openai-management-panel");
  await panel.locator("#rule-add").click();
  await panel.locator("#rule-name").fill("Switch behaviour");
  await panel.locator("#rule-match").selectOption("sentence_pattern");
  const phrases = panel.locator("#rule-phrases");
  const behaviour = panel.locator("#rule-action-type");
  const acknowledgement = panel.locator("#rule-routing-success");
  await phrases.fill("Use {topic}");
  await behaviour.selectOption("conversation_settings");
  await panel.locator("#rule-reset").check();
  await acknowledgement.fill("Updated {topic}");
  await behaviour.selectOption("model_routing");
  await phrases.fill("Use defaults");
  await expect(acknowledgement).toBeHidden();
  await behaviour.selectOption("conversation_settings");
  await expect(acknowledgement).toHaveValue("Updated {topic}");
  await behaviour.selectOption("model_routing");
  await panel.locator("#rule-save").click();
  await expect(panel.locator(".request-rule-card").filter({hasText:"Switch behaviour"})).toBeVisible();
  const saved = await page.evaluate(() => browserHarness.calls.findLast(
    call => call.section === "request_rules" && call.action === "create",
  ).rule);
  expect(saved.action).toMatchObject({continue_to_ai:true,reset:true,success_response:"Updated {topic}"});
  expect(saved.phrases).toEqual(["Use defaults"]);
  await expectHarnessClean(page, errors);
});
