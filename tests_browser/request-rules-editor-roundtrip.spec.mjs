import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

const panelFor = (page) => page.locator("extended-openai-management-panel");

test("Unicode rule limits keep the suffix and reject overflow without saving", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("capabilities/request-rules", "&bundle=1"));
  const panel = panelFor(page);
  await panel.locator("#rule-add").click();
  await panel.locator("#rule-phrases").fill("explain the forecast");
  await panel.locator("#rule-action-type").selectOption("model_routing");
  await panel.locator("#rule-ai-input-mode").selectOption("custom");
  const name = panel.locator("#rule-name"), text = panel.locator("#rule-ai-input-custom");
  const title = "\u{1F34E}" + "n".repeat(116) + "END";
  const request = "\u{1F34E}" + "x".repeat(2044) + "END";
  await name.fill(title + "!");
  await text.fill(request + "!");
  const save = panel.locator("#rule-save");
  await save.click();
  await expect(panel.locator("#rule-error")).toContainText("120 characters");
  await expect(name).toHaveValue(title + "!");
  await name.fill(title);
  await save.click();
  await expect(panel.locator("#rule-error")).toContainText("2048 characters");
  await expect(text).toHaveValue(request + "!");
  await text.fill(request);
  await save.click();
  await expect(panel.locator("#rule-dialog")).toBeHidden();
  const saved = await page.evaluate(() => browserHarness.getState().requestRules.rules);
  expect(saved.filter(rule => rule.name === title)).toMatchObject([{ai_input_custom:request}]);
  await expectHarnessClean(page, errors);
});

for (const bundled of [false, true]) test(`AI-only custom input is editable and preview shows the resolved text (${bundled})`, async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("capabilities/request-rules", bundled ? "&bundle=1" : ""));
  const panel = panelFor(page);
  await panel.locator("#rule-add").click();
  await panel.locator("#rule-name").fill("Simple explanation");
  await panel.locator("#rule-phrases").fill("explain simply {topic}");
  await panel.locator("#rule-match").selectOption("sentence_pattern");
  const behaviour = panel.locator("#rule-action-type");
  await behaviour.selectOption("model_routing");
  await expect(panel.locator("#rule-action-sequence-host")).toBeHidden();
  await expect(panel.locator("#rule-response-section")).toBeHidden();
  await expect(panel.locator("#rule-scope")).toBeHidden();
  const input = panel.locator("#rule-ai-input-mode");
  const custom = panel.locator("#rule-ai-input-custom");
  await input.selectOption("custom");
  await expect(panel.locator("#rule-ai-custom-help")).toContainText("{topic}");
  await panel.locator("#rule-save").click();
  await expect(panel.locator("#rule-error")).toHaveText("Enter a custom request.");
  await custom.fill("Explain {topic}\nUse simple examples.");
  await behaviour.selectOption("conversation_settings");
  await expect(custom).toBeHidden();
  await behaviour.selectOption("model_routing");
  await expect(custom).toHaveValue("Explain {topic}\nUse simple examples.");
  await panel.locator("#rule-save").click();
  await openRule(panel, "Simple explanation");
  await expect(custom).toHaveValue("Explain {topic}\nUse simple examples.");
  await panel.locator(".rule-close").first().click();
  const saved = await page.evaluate(() => browserHarness.getState().requestRules.rules.find(rule => rule.name === "Simple explanation"));
  expect(saved).toMatchObject({action_type:"model_routing",ai_input_mode:"custom",ai_input_custom:"Explain {topic}\nUse simple examples.",action:{model:"",continue_to_ai:true,reset:false}});
  expect(saved.action).not.toHaveProperty("actions");
  await panel.evaluate(host => {
    const send = host._hass.callWS.bind(host._hass);
    host._hass.callWS = message => message.section === "request_rules" && message.action === "test_match"
      ? Promise.resolve({
        matched:true,rule:{name:"Simple explanation",action_type:"model_routing",match_type:"sentence_pattern"},
        matched_phrase:"explain simply {topic}",captured_values:{topic:"the sky"},
        would_do:{type:"model_routing",routing_changes:false},
        matched_rules:[{ai_input:{mode:"custom",provider_input:"Explain the sky\nUse simple examples."}}],
        execution:{status:"unchecked",diagnostics:[]},
      }) : send(message);
  });
  await panel.locator("#rule-match-test-text").fill("explain simply the sky");
  await panel.locator("#rule-match-test").click();
  const preview = panel.locator("#rule-match-test-result");
  await expect(preview).toContainText("Custom request → Explain the sky Use simple examples.");
  await expect(preview).toContainText("using current settings");
  await expectHarnessClean(page, errors);
});

for (const bundled of [false, true]) test(`Behaviour controls handoff and preserves draft settings across match types (${bundled})`, async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("capabilities/request-rules", bundled ? "&bundle=1" : ""));
  const panel = panelFor(page);
  await panel.locator("#rule-add").click();
  await panel.locator("#rule-name").fill("Exact local route");
  await panel.locator("#rule-phrases").fill("change model");
  await panel.locator("#rule-action-type").selectOption("model_routing");
  await expect(panel.locator("#rule-model")).toHaveAccessibleName("Model");
  await expect(panel.locator("#rule-model")).toHaveAttribute("placeholder", "Keep current model");
  await panel.locator("#rule-model").fill("gpt-5-mini");
  const behaviour = panel.locator("#rule-action-type");
  const help = panel.locator("#rule-routing-scope-help");
  const scope = panel.locator("#rule-scope");
  await expect(scope).toBeVisible();
  await expect(scope).toHaveValue("request");
  await panel.locator("#rule-match").selectOption("starts_with");
  await expect(behaviour).toHaveValue("model_routing");
  await expect(scope).toHaveValue("request");
  await behaviour.selectOption("conversation_settings");
  await expect(scope).toBeHidden();
  await expect(help).toContainText("acknowledges the change locally");
  await expect(panel.locator("#rule-ai-input-settings")).toBeHidden();
  await behaviour.selectOption("model_routing");
  await expect(scope).toHaveValue("request");
  await expect(panel.locator("#rule-model")).toHaveValue("gpt-5-mini");
  await panel.locator("#rule-match").selectOption("equals");
  await behaviour.selectOption("conversation_settings");
  await panel.locator("#rule-save").click();
  await expect(panel.locator("#rule-dialog")).not.toHaveJSProperty("open", true);
  const saved = await page.evaluate(() => browserHarness.calls.findLast(
    call => call.section === "request_rules" && call.action === "create"
  ).rule);
  expect(saved.match_type).toBe("equals");
  expect(saved.action.continue_to_ai).toBe(false);
  expect(saved.action.scope).toBe("conversation");
  await panel.locator("#rule-add").click();
  await behaviour.selectOption("model_routing");
  await expect(scope).toBeHidden();
  await expect(scope).toHaveValue("request");
  await expectHarnessClean(page, errors);
});

for (const bundled of [false, true]) test(`Legacy fuzzy rule editor saves only deterministic settings (${bundled})`, async ({page}) => {
  await page.goto(fixtureUrl("capabilities/request-rules", bundled ? "&bundle=1" : ""));
  const panel = panelFor(page);
  await expect(panel.locator(".rule-edit").first()).toBeVisible();
  await panel.evaluate(host => {
    const rule = host._result.rules[0];
    rule.matching_behavior = "custom";
    rule.matching = {word_forms:false, wording_alternatives:true, fuzzy:true, fuzzy_threshold:83};
  });
  await panel.locator(".rule-edit").first().click();
  await expect(panel.locator("#rule-fuzzy")).toHaveCount(0);
  await panel.locator("#rule-save").click();
  await expect(panel.locator("#rule-dialog")).not.toHaveJSProperty("open", true);
  expect(await panel.evaluate(host => host._result.rules[0].matching)).toEqual({word_forms:false, wording_alternatives:true});
  await page.goto(fixtureUrl("capabilities/request-rules", bundled ? "&bundle=1" : ""));
  await panel.locator(".rule-edit").first().click();
  await expect(panel.locator("#rule-fuzzy")).toHaveCount(0);
  await expect(panel.locator("#rule-word-forms")).not.toBeChecked();
});

async function createGroup(panel, name) {
  await panel.locator("#rule-groups-manage").click();
  await expect(panel.locator("#rule-groups-dialog")).toHaveJSProperty("open", true);
  await panel.locator("#rule-new-group-name").fill(name);
  await panel.locator("#rule-group-add").click();
  const id = await panel.evaluate((host, label) => host._result.groups.find((group) => group.name === label)?.id || null, name);
  expect(id).toBeTruthy();
  await panel.locator("#rule-groups-done").click();
  return id;
}

async function setHaSelector(locator, value) {
  await locator.evaluate((selector, next) => {
    selector.value = next;
    selector.dispatchEvent(new CustomEvent("value-changed", {
      detail: {value: next},
      bubbles: true,
      composed: true,
    }));
  }, value);
}

for (const width of [390, 1280]) test(`Request-only skips stay with AI handoffs at ${width}px`, async ({page}) => {
  const errors = trackPageErrors(page);
  await page.setViewportSize({width, height:844});
  await page.goto(fixtureUrl("capabilities/request-rules", width === 390 ? "&bundle=1" : ""));
  const panel = panelFor(page);
  await panel.locator("#rule-add").click();
  await panel.locator("#rule-name").fill("Quick question");
  await panel.locator("#rule-phrases").fill("quick question {topic}");
  await panel.locator("#rule-match").selectOption("sentence_pattern");
  const behaviour = panel.locator("#rule-action-type");
  const selectors = ["Exposed device states", "Function Tools", "Saved memories", "Knowledge sources"]
    .map(name => panel.getByRole("combobox", {name, exact:true}));
  await expect(selectors[0]).toBeHidden();
  await behaviour.selectOption("model_routing");
  await expect(panel.getByText("These settings do not change assistant permissions or remove information already shared in this conversation.", {exact:true})).toBeVisible();
  await expect(selectors[1]).toHaveAccessibleDescription("EOAI will omit Function Tool definitions and reject requests from the model to run them during this request. Local rule actions are unaffected.");
  for (const selector of selectors) {
    await expect(selector).toHaveValue("default");
    await selector.focus();
    await selector.press("End");
    await expect(selector).toHaveValue("skip");
    await expect(selector).toBeInViewport();
  }
  expect(await panel.locator("#rule-ai-input-settings").evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
  await behaviour.selectOption("conversation_settings");
  await expect(selectors[0]).toBeHidden();
  await behaviour.selectOption("model_routing");
  await panel.locator("#rule-save").click();
  const card = panel.locator(".request-rule-card").filter({hasText:"Quick question"});
  const names = "Exposed device states, Function Tools, Saved memories, Knowledge sources";
  await expect(card).toContainText(names);
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    host.hass.callWS = async m => m.action !== "test_match" ? call(m) : {
      matched:true, rule:{name:"Quick question", action_type:"model_routing", match_type:"sentence_pattern"},
      matched_phrase:"quick question {topic}", execution:{status:"unchecked", diagnostics:[]},
      would_do:{routing_changes:false, request_skips:["exposed_states","function_tools","knowledge","saved_memories"]},
      matched_rules:[{ai_input:{mode:"original", provider_input:"quick question weather"}}],
    };
  });
  await panel.locator("#rule-match-test-text").fill("quick question weather");
  await panel.locator("#rule-match-test").press("Enter");
  const result = panel.locator("#rule-match-test-result");
  await expect(result).toContainText("Skipped for this request");
  for (const name of names.split(", ")) await expect(result).toContainText(name);
  expect(await result.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
  await openRule(panel, "Quick question");
  for (const selector of selectors) await expect(selector).toHaveValue("skip");
  await selectors[1].selectOption("default");
  await panel.locator("#rule-save").click();
  await expect(card).toContainText("Exposed device states, Saved memories, Knowledge sources");
  await expect(card).not.toContainText("Function Tools");
  await openRule(panel, "Quick question");
  await expect(selectors[1]).toHaveValue("default");
  await expect(selectors[0]).toHaveValue("skip");
  await behaviour.selectOption("local_action");
  await panel.locator("#rule-local-continue-to-ai").check();
  await expect(selectors[0]).toHaveValue("skip");
  await panel.locator("#rule-local-continue-to-ai").uncheck();
  await expect(selectors[0]).toBeHidden();
  await expectHarnessClean(page, errors);
});

async function openRule(panel, name) {
  const card = panel.locator(".request-rule-card").filter({hasText:name});
  await expect(card).toBeVisible();
  await card.locator(".rule-edit").click();
  await expect(panel.locator("#rule-dialog")).toHaveJSProperty("open", true);
  return card;
}

async function assertLocalRuleEditor(panel, {groupId, conditions, actions}) {
  await expect(panel.locator("#rule-name")).toHaveValue("Round-trip local");
  await expect(panel.locator("#rule-phrases")).toHaveValue("local round trip\nlocal alternate");
  await expect(panel.locator("#rule-match")).toHaveValue("contains");
  await expect(panel.locator("#rule-action-type")).toHaveValue("local_action");
  await expect(panel.locator("#rule-group")).toHaveValue(groupId);
  await expect(panel.locator("#rule-local-continue-to-ai")).toBeChecked();
  await expect(panel.locator("#rule-success")).toHaveValue("Local success");
  await expect(panel.locator("#rule-failure")).toHaveValue("Local failure");
  await expect(panel.locator("#rule-ai-input-mode")).toHaveValue("original");
  await expect(panel.locator("#rule-matching-behavior")).toHaveValue("custom");
  await expect(panel.locator("#rule-word-forms")).not.toBeChecked();
  await expect(panel.locator("#rule-wording")).not.toBeChecked();
  await expect(panel.locator("#rule-fuzzy")).toHaveCount(0);
  await expect(panel.locator("#rule-threshold")).toHaveCount(0);
  await expect(panel.locator("#rule-conditions-body")).toBeVisible();
  expect(await panel.locator("#rule-condition-host ha-selector").evaluate((selector) => selector.value)).toEqual(conditions);
  expect(await panel.locator("#rule-action-sequence-host ha-selector").evaluate((selector) => selector.value)).toEqual(actions);
}

async function assertRoutingRuleEditor(panel, {groupId}) {
  await expect(panel.locator("#rule-name")).toHaveValue("Round-trip routing");
  await expect(panel.locator("#rule-phrases")).toHaveValue("route round trip");
  await expect(panel.locator("#rule-match")).toHaveValue("starts_with");
  await expect(panel.locator("#rule-action-type")).toHaveValue("model_routing");
  await expect(panel.locator("#rule-group")).toHaveValue(groupId);
  await expect(panel.locator("#rule-model")).toHaveValue("gpt-5-mini");
  await expect(panel.locator("#rule-reasoning")).toHaveValue("medium");
  await expect(panel.locator("#rule-scope")).toHaveValue("request");
  await expect(panel.locator("#rule-reset")).not.toBeChecked();
  await expect(panel.locator("#rule-ai-input-settings")).toBeVisible();
  await expect(panel.locator("#rule-ai-input-mode")).toHaveValue("original");
  await expect(panel.locator("#rule-matching-behavior")).toHaveValue("defaults");
}

test("Request Rule editor round-trips local and routing forms through reopen and fresh load", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("capabilities/request-rules"));
  let panel = panelFor(page);
  const groupId = await createGroup(panel, "Round-trip group");

  const actions = [{
    action: "light.turn_on",
    target: {entity_id: "light.round_trip"},
    data: {brightness_pct: 42},
  }];
  const conditions = [{
    condition: "and",
    conditions: [
      {condition: "state", entity_id: "input_boolean.round_trip_ready", state: "on"},
      {condition: "numeric_state", entity_id: "sensor.round_trip_level", above: 10},
    ],
  }];

  await panel.getByRole("button", {name:"Create rule", exact:true}).first().click();
  await panel.locator("#rule-name").fill("Round-trip local");
  await panel.locator("#rule-phrases").fill("local round trip\nlocal alternate");
  await panel.locator("#rule-match").selectOption("contains");
  await panel.locator("#rule-group").selectOption(groupId);
  await setHaSelector(panel.locator("#rule-action-sequence-host ha-selector"), actions);
  await panel.locator("#rule-success").fill("Local success");
  await panel.locator("#rule-failure").fill("Local failure");
  await panel.locator("#rule-add-conditions").click();
  await setHaSelector(panel.locator("#rule-condition-host ha-selector"), conditions);
  await panel.locator("#rule-advanced summary").click();
  await panel.locator("#rule-local-continue-to-ai").check();
  await expect(panel.locator("#rule-skip-function_tools")).toHaveValue("skip");
  await panel.locator("#rule-matching-behavior").selectOption("custom");
  await panel.locator("#rule-word-forms").uncheck();
  await panel.locator("#rule-wording").uncheck();
  await panel.locator("#rule-save").click();

  await openRule(panel, "Round-trip local");
  await assertLocalRuleEditor(panel, {groupId, conditions, actions});
  await panel.locator(".rule-close").first().click();

  await panel.getByRole("button", {name:"Create rule", exact:true}).first().click();
  await panel.locator("#rule-name").fill("Round-trip routing");
  await panel.locator("#rule-phrases").fill("route round trip");
  await panel.locator("#rule-match").selectOption("starts_with");
  await panel.locator("#rule-action-type").selectOption("model_routing");
  await panel.locator("#rule-group").selectOption(groupId);
  await panel.locator("#rule-model").fill("gpt-5-mini");
  await expect.poll(() => panel.locator("#rule-reasoning option").allTextContents()).toContain("Medium");
  await panel.locator("#rule-reasoning").selectOption("medium");
  await panel.locator("#rule-scope").selectOption("request");
  await panel.locator("#rule-save").click();

  await openRule(panel, "Round-trip routing");
  await assertRoutingRuleEditor(panel, {groupId});

  // Reset is a distinct routing mode. This browser fixture verifies the editor
  // fields that the UI owns; backend normalization is covered by Python tests.
  await panel.locator("#rule-reset").check();
  await panel.locator("#rule-action-type").selectOption("conversation_settings");
  await expect(panel.locator("#rule-scope")).toBeHidden();
  await panel.locator("#rule-routing-success").fill("Defaults restored");
  await panel.locator("#rule-save").click();

  await openRule(panel, "Round-trip routing");
  await expect(panel.locator("#rule-reset")).toBeChecked();
  await expect(panel.locator("#rule-action-type")).toHaveValue("conversation_settings");
  await expect(panel.locator("#rule-scope")).toHaveValue("conversation");
  await expect(panel.locator("#rule-routing-success")).toHaveValue("Defaults restored");
  await panel.locator(".rule-close").first().click();

  await page.goto(fixtureUrl("capabilities/request-rules"));
  panel = panelFor(page);
  await openRule(panel, "Round-trip local");
  await assertLocalRuleEditor(panel, {groupId, conditions, actions});
  await panel.locator(".rule-close").first().click();

  await openRule(panel, "Round-trip routing");
  await expect(panel.locator("#rule-reset")).toBeChecked();
  await expect(panel.locator("#rule-action-type")).toHaveValue("conversation_settings");
  await expect(panel.locator("#rule-scope")).toHaveValue("conversation");
  await expect(panel.locator("#rule-routing-success")).toHaveValue("Defaults restored");
  await panel.locator(".rule-close").first().click();

  await expectHarnessClean(page, errors);
});


for (const bundled of [false, true]) {
  test(`inherited reasoning effort survives editing with a nonreasoning default (${bundled})`, async ({page}) => {
    const errors = trackPageErrors(page);
    await page.goto(fixtureUrl("capabilities/request-rules", bundled ? "&bundle=1" : ""));
    const panel = panelFor(page);
    await panel.evaluate(node => {
      node._result.effective_model = "gpt-4.1-mini";
      const original = browserHarness.hass.callWS.bind(browserHarness.hass);
      browserHarness.hass.callWS = async message => {
        const result = await original(message);
        return message.type.endsWith("/model_catalog")
          ? {...result, reasoning_effort_options: message.model ? [] : ["low", "high"]}
          : result;
      };
    });
    await panel.getByRole("button", {name: "Create rule", exact: true}).first().click();
    await panel.locator("#rule-name").fill("Think hard");
    await panel.locator("#rule-phrases").fill("think hard");
    await panel.locator("#rule-action-type").selectOption("model_routing");
    await panel.locator("#rule-advanced summary").click();
    await panel.locator("#rule-reasoning").selectOption("high");
    await panel.locator("#rule-save").click();
    await panel.locator(".request-rule-card").filter({hasText:"Think hard"}).locator(".rule-edit").click();
    await expect(panel.locator("#rule-reasoning")).toHaveValue("high");
    await panel.locator("#rule-name").fill("Think harder");
    await panel.locator("#rule-save").click();
    await expect.poll(() => page.evaluate(() =>
      browserHarness.getState().requestRules.rules.find(rule => rule.name === "Think harder")?.action.reasoning_effort
    )).toBe("high");
    await expectHarnessClean(page, errors);
  });

  test(`mounted Rule editor shares routing scope and reasoning controls (${bundled})`, async ({page}) => {
    const errors = trackPageErrors(page);
    await page.goto(fixtureUrl("capabilities/request-rules", bundled ? "&bundle=1" : ""));
    const panel = panelFor(page);
    await page.evaluate(() => {
      const original = browserHarness.hass.callWS.bind(browserHarness.hass);
      browserHarness.hass.callWS = async message => {
        const result = await original(message);
        if (message.type.endsWith("/model_catalog")) return {...result, reasoning_effort_options: message.model === "gpt-4o" ? [] : ["low", "high"]};
        return result;
      };
    });
    await panel.getByRole("button", {name: "Create rule", exact: true}).first().click();
    await panel.locator("#rule-name").fill("Shared routing controls");
    await panel.locator("#rule-phrases").fill("route command");
    await panel.locator("#rule-action-type").selectOption("model_routing");
    await panel.locator("#rule-model").fill("gpt-5.6");
    await panel.locator("#rule-advanced summary").click();
    for (const match of ["equals", "starts_with", "ends_with", "contains", "sentence_pattern"]) {
      await panel.locator("#rule-match").selectOption(match);
      for (const ai of [false, true]) {
        await panel.locator("#rule-action-type").selectOption(ai ? "model_routing" : "conversation_settings");
        if (ai) {
          await expect(panel.locator("#rule-scope")).toBeVisible();
          await panel.locator("#rule-scope").selectOption("request");
        } else {
          await expect(panel.locator("#rule-scope")).toBeHidden();
          await expect(panel.locator("#rule-routing-response")).toBeVisible();
        }
      }
    }
    await panel.locator("#rule-model").fill("gpt-5.6");
    await expect(panel.locator('#rule-reasoning option[value="high"]')).toHaveCount(1);
    await panel.locator("#rule-reasoning").selectOption("high");
    await panel.locator("#rule-reset").check();
    await expect(panel.locator("#rule-model")).toBeDisabled();
    await expect(panel.locator("#rule-reasoning")).toHaveValue("high");
    await panel.locator("#rule-reset").uncheck();
    await expect(panel.locator("#rule-model")).toHaveValue("gpt-5.6");
    await expect(panel.locator("#rule-reasoning")).toHaveValue("high");
    await panel.locator("#rule-model").fill("gpt-4o");
    await expect(panel.locator("#rule-reasoning")).toHaveValue("");
    await expect(panel.locator("#rule-reasoning option")).toHaveCount(1);
    await panel.locator("#rule-match").selectOption("contains");
    await panel.locator("#rule-action-type").selectOption("conversation_settings");
    await panel.locator("#rule-save").click();
    await expect(panel.locator("#rule-dialog")).not.toHaveJSProperty("open", true);
    const saved = await page.evaluate(() => browserHarness.getState().requestRules.rules.find(rule => rule.name === "Shared routing controls"));
    expect(saved.action.scope).toBe("conversation");
    expect(saved.action.reasoning_effort || "").toBe("");
    await expectHarnessClean(page, errors);
  });
}

for (const bundled of [false, true]) {
  test(`Azure routing edits preserve explicitly bound reasoning through deployment changes (${bundled})`, async ({page}) => {
    const errors = trackPageErrors(page);
    await page.goto(fixtureUrl("capabilities/request-rules", bundled ? "&bundle=1" : ""));
    const panel = panelFor(page);
    await expect(panel.locator("#rule-add")).toBeVisible();
    await panel.evaluate(host => {
      host._result = {...host._result, api_provider: "azure", configured_model: "home-deployment", azure_model: "gpt-5.6", effective_model: "gpt-5.6"};
      const original = host._hass.callWS.bind(host._hass);
      host._hass.callWS = async message => {
        const result = await original(message);
        if (message.type.endsWith("/model_catalog")) {
          host._azureRuleLookups ||= [];
          host._azureRuleLookups.push(message.model);
          const efforts = !message.model ? ["low", "high", "minimal"]
            : message.model === "gpt-5.6" ? ["low", "high"] : [];
          return {...result, reasoning_effort_options: efforts};
        }
        return result;
      };
    });
    await panel.getByRole("button", {name: "Create rule", exact: true}).first().click();
    await panel.locator("#rule-name").fill("Azure preserved route");
    await panel.locator("#rule-phrases").fill("switch deployment");
    await panel.locator("#rule-action-type").selectOption("model_routing");
    await panel.locator("#rule-model").fill("home-deployment");
    // Explicitly bind this route so later custom deployment names keep the
    // intended capabilities instead of inheriting a different base deployment.
    await panel.locator("#rule-azure-model").fill("gpt-5.6");
    await expect(panel.locator('#rule-reasoning option[value="high"]')).toHaveCount(1);
    await panel.locator("#rule-reasoning").selectOption("high");
    await panel.locator("#rule-save").click();
    await openRule(panel, "Azure preserved route");
    await expect(panel.locator("#rule-reasoning")).toHaveValue("high");
    await expect(panel.locator("#rule-model")).toHaveAccessibleName("Deployment name");
    // An unrelated input refresh used to look up the deployment and clear High.
    await panel.locator("#rule-phrases").fill("switch to another deployment");
    await panel.locator("#rule-model").fill("another-deployment");
    await expect.poll(() => panel.evaluate(host => host._azureRuleLookups.length)).toBeGreaterThan(2);
    await expect(panel.locator("#rule-reasoning")).toHaveValue("high");
    expect(await panel.evaluate(host => host._azureRuleLookups.filter(Boolean).every(model => model === "gpt-5.6"))).toBe(true);
    await panel.locator("#rule-match").selectOption("sentence_pattern");
    await panel.locator("#rule-phrases").fill("switch to {deployment}");
    await panel.locator("#rule-model").fill("{deployment}");
    await panel.locator("#rule-save").click();
    await expect(panel.locator("#rule-error")).toContainText("Replace routing captures");
    await panel.locator("#rule-model").fill("another-deployment");
    await expect.poll(() => panel.evaluate(host => host._azureRuleLookups.at(-1))).toBe("gpt-5.6");
    await expect(panel.locator('#rule-reasoning option[value="minimal"]')).toHaveCount(0);
    await expect(panel.locator("#rule-reasoning")).toHaveValue("high");
    await panel.locator("#rule-save").click();
    const saved = await page.evaluate(() => browserHarness.getState().requestRules.rules.find(rule => rule.name === "Azure preserved route"));
    expect(saved.action.model).toBe("another-deployment");
    expect(saved.action.azure_model).toBe("gpt-5.6");
    expect(saved.action.reasoning_effort).toBe("high");
    await expectHarnessClean(page, errors);
  });


}


for (const bundled of [false, true]) {
  test(`Azure rule editing preserves unbound deployment reasoning (${bundled})`, async ({page}) => {
    const errors = trackPageErrors(page);
    await page.goto(`/tests_browser/fixture.html?route=capabilities/request-rules${bundled ? "&bundle=1" : ""}`);
    const panel = panelFor(page);
    await expect(panel.locator("#rule-add")).toBeVisible();
    await panel.evaluate(host => {
      const call = host._hass.callWS.bind(host._hass);
      host._azureLookups = [];
      host._hass = {...host._hass, callWS:async message => {
        if (message.type?.endsWith("/model_catalog")) {
          host._azureLookups.push(message.model);
          return {reasoning_effort_options:message.model === "gpt-5.6" ? ["low", "medium", "high"] : []};
        }
        if (message.section === "request_rules" && message.action === "update") host._savedAzureRule = message.rule;
        return call(message);
      }};
      host._result = {...host._result, api_provider:"azure", azure_model:null, effective_model:"gpt-4.1",
        rules:[{id:"unbound-azure", name:"Unbound Azure", enabled:true, phrases:["route"], match_type:"equals", action_type:"model_routing",
          action:{model:"gpt-5.6", reasoning_effort:"high", scope:"conversation", continue_to_ai:true}, matching_behavior:"defaults", matching:{}, order:0, conditions:[]}]};
      host._render();
    });
    await openRule(panel, "Unbound Azure");
    await expect.poll(() => panel.evaluate(host => host._azureLookups.at(-1))).toBe("gpt-5.6");
    await expect(panel.locator("#rule-reasoning")).toHaveValue("high");
    await panel.locator("#rule-save").click();
    await expect.poll(() => panel.evaluate(host => host._savedAzureRule?.action?.reasoning_effort)).toBe("high");
    await expectHarnessClean(page, errors);
  });
}


for (const bundled of [false, true]) test(`Routing rules use fixed choices with captured AI input (${bundled})`, async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("capabilities/request-rules", bundled ? "&bundle=1" : ""));
  const panel = panelFor(page);
  await panel.locator("#rule-add").click();
  await panel.locator("#rule-name").fill("Deep think");
  await panel.locator("#rule-match").selectOption("sentence_pattern");
  await panel.locator("#rule-action-type").selectOption("model_routing");
  await panel.locator("#rule-phrases").fill("deep think about {question}");
  await panel.locator("#rule-ai-input-mode").selectOption("capture");
  await expect(panel.locator("#rule-ai-input-capture")).toHaveValue("question");
  await expect(panel.locator('#rule-reasoning option[value="{question}"]')).toHaveCount(0);
  await panel.locator("#rule-model").fill("{question}");
  await panel.locator("#rule-save").click();
  await expect(panel.locator("#rule-error")).toContainText("Replace routing captures");
  const calls = await page.evaluate(() => browserHarness.calls.filter(
    call => call.section === "request_rules" && call.action === "create"
  ));
  expect(calls).toEqual([]);
  await panel.locator("#rule-model").fill("gpt-5.6");
  await panel.locator("#rule-reasoning").selectOption("high");
  await panel.locator("#rule-save").click();
  await expect(panel.locator("#rule-dialog")).not.toHaveJSProperty("open", true);
  const saved = await page.evaluate(() => browserHarness.calls.findLast(
    call => call.section === "request_rules" && call.action === "create"
  ).rule);
  expect(saved.action.model).toBe("gpt-5.6");
  expect(saved.action.reasoning_effort).toBe("high");
  expect(saved.ai_input_capture).toBe("question");
  await expectHarnessClean(page, errors);
});

test("A legacy routing choice stays visible until replaced", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("capabilities/request-rules"));
  const panel = panelFor(page);
  const edit = panel.locator(".rule-edit").first();
  await expect(edit).toBeVisible();
  await panel.evaluate(host => {
    const rule = host._result.rules[0];
    Object.assign(rule, {
      action_type: "model_routing", match_type: "sentence_pattern",
      phrases: ["reason {effort}"],
      action: {model: "{effort}", reasoning_effort: "{effort}", scope: "request", continue_to_ai: true},
    });
    host._result.diagnostics[rule.id] = "Captured routing choices were removed. Replace captures with fixed choices.";
  });
  await edit.click();
  await expect(panel.locator("#rule-action-repair")).toContainText("Captured routing choices were removed.");
  await expect(panel.locator("#rule-model")).toHaveValue("{effort}");
  await expect(panel.locator("#rule-reasoning")).toHaveValue("{effort}");
  await expect(panel.locator('#rule-reasoning option[value="{effort}"]')).toHaveJSProperty("disabled", true);
  await panel.locator("#rule-save").click();
  await expect(panel.locator("#rule-error")).toContainText("Replace routing captures");
  await panel.locator("#rule-model").fill("gpt-5.6");
  await panel.locator("#rule-reasoning").selectOption("low");
  await panel.locator("#rule-save").click();
  await expect(panel.locator("#rule-dialog")).not.toHaveJSProperty("open", true);
  const saved = await page.evaluate(() => browserHarness.calls.findLast(
    call => call.section === "request_rules" && call.action === "update"
  ).rule);
  expect(saved.action).toMatchObject({model: "gpt-5.6", reasoning_effort: "low"});
  expect(saved.phrases).toEqual(["reason {effort}"]);
  await expectHarnessClean(page, errors);
});
