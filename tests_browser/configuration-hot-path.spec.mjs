import {expect, test} from "@playwright/test";
import {fixtureUrl as routeFixture, trackPageErrors, expectHarnessClean} from "./browser-helpers.mjs";

for (const bundle of [false, true]) test.describe(bundle ? "production configuration inputs" : "source configuration inputs", () => {
const fixtureUrl = (route) => routeFixture(route, bundle ? "&bundle=1" : "");

for (const reverse of [false, true]) test(`model lookup updates mounted controls before blur: reverse=${reverse}`, async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("assistant/basics"));
  const panel = page.locator("extended-openai-management-panel");
  await expect.poll(() => panel.evaluate(host => Boolean(host._modelCatalogData))).toBe(true);
  await panel.evaluate(async (host, reverse) => {
    const from = reverse ? "gpt-5-mini" : "gpt-4o";
    const capabilities = reasoning => ({
      supports_temperature:!reasoning, supports_top_p:!reasoning, supports_reasoning_effort:reasoning,
      temperature:{support:reasoning ? "never" : "always"}, top_p:{support:reasoning ? "never" : "always"},
      reasoning:{supported:reasoning, efforts:reasoning ? ["low", "high"] : []},
      recommended_profile:{reasoning_effort:reasoning ? "low" : null},
    });
    Object.assign(host._draft, {chat_model:from, temperature:0.4, top_p:null});
    if (reverse) host._draft.reasoning_effort = "high";
    else delete host._draft.reasoning_effort;
    host._configData.config = structuredClone(host._draft);
    host._configData.model_capabilities = capabilities(reverse);
    host._modelCatalogData = {requested_model:from, model_capabilities:capabilities(reverse)};
    const model = host.shadowRoot.querySelector('[data-config="chat_model"]');
    model.value = from;
    await host._navigate("assistant", "model-responses");
    // Mount the real model input alongside the parameters to exercise both
    // directions through delegated change/Tab without a navigation redraw.
    const tier = host.shadowRoot.querySelector('[data-config="service_tier"]');
    tier.before(model);
    const call = host._hass.callWS.bind(host._hass);
    host._hass.callWS = async message => {
      const result = await call(message);
      if (message.type.endsWith("/model_catalog") && message.action === "lookup") {
        await new Promise(resolve => {window.releaseLookup = resolve;});
        return {...result, model_capabilities:capabilities(!reverse), model_metadata:capabilities(!reverse)};
      }
      if (message.section === "configuration" && message.action === "validate") {
        window.modelValidated = true;
        return {...result, valid:!reverse, model_capabilities:capabilities(!reverse)};
      }
      return result;
    };
  }, reverse);
  const control = key => panel.locator(`[data-config="${key}"]`);
  const model = control("chat_model");
  const tier = control("service_tier");
  await expect(control("reasoning_effort")).toBeEnabled({enabled:reverse});
  await model.fill(reverse ? "gpt-4o" : "gpt-5-mini");
  await model.press("Tab");
  await expect(tier).toBeFocused();
  await expect.poll(() => page.evaluate(() => typeof window.releaseLookup)).toBe("function");
  await page.evaluate(() => window.releaseLookup());
  await expect.poll(() => page.evaluate(() => window.modelValidated)).toBe(true);
  for (const key of ["temperature", "top_p", "reasoning_effort"]) {
    const disabled = key === "reasoning_effort" ? reverse : !reverse;
    await expect(control(key)).toBeEnabled({enabled:!disabled, timeout:2000});
    const field = panel.locator(`[data-field="${key}"]`);
    await expect(field.locator(".capability-note, [data-eoc-guidance-generated]")).toHaveCount(disabled ? 1 : 0);
    expect(await field.evaluate(node => node.classList.contains("is-disabled"))).toBe(disabled);
  }
  await expect(control("temperature")).toHaveValue("0.4");
  if (!reverse) await expect(control("reasoning_effort")).toHaveValue("low");
  await expect(tier).toBeFocused();
  await expectHarnessClean(page, errors);
});

test("unrelated collection invalidation releases mounted model-data controls without adopting stale data", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("assistant/model-responses"));
  const panel = page.locator("extended-openai-management-panel");
  await expect.poll(() => panel.evaluate(host => Boolean(host._modelCatalogData))).toBe(true);
  await panel.evaluate(host => {
    host.hass = {...host.hass, user:{id:"admin", is_admin:true}};
    const call = host.hass.callWS.bind(host.hass);
    window.invalidatedModelButton = host.shadowRoot.querySelector('[data-model-data="check"]');
    window.invalidatedModelDraft = JSON.stringify(host._draft);
    let checks = 0;
    host.hass.callWS = async message => {
      const result = await call(message);
      if (message.type.endsWith("/model_catalog") && message.action === "check") {
        if (++checks === 1) {
          window.invalidatedModelWaiting = true;
          await new Promise(resolve => {window.releaseInvalidatedModel = resolve;});
          window.invalidatedModelReturned = true;
        }
        return {...result, update_available:true, available_catalog_version:2};
      }
      return result;
    };
  });
  const check = panel.locator('[data-model-data="check"]');
  await check.click();
  await expect.poll(() => page.evaluate(() => Boolean(window.invalidatedModelWaiting))).toBe(true);
  await panel.evaluate(host => host._invalidateAfterMutation(host._agentId, "knowledge", "update"));
  await page.evaluate(() => window.releaseInvalidatedModel());
  await expect.poll(() => page.evaluate(() => Boolean(window.invalidatedModelReturned))).toBe(true);
  await expect(check).toBeEnabled();
  await expect(panel.locator('[data-model-data="reset"]')).toBeEnabled();
  expect(await check.evaluate(button => button === window.invalidatedModelButton)).toBe(true);
  expect(await panel.evaluate(host => host._modelCatalogData.update_available)).toBe(false);
  expect(await panel.evaluate(host => JSON.stringify(host._draft) === window.invalidatedModelDraft)).toBe(true);
  await check.click();
  await expect(panel.locator('[data-model-data="apply"]')).toBeEnabled();
  expect(await panel.evaluate(host => host._modelCatalogData.update_available)).toBe(true);
  await expectHarnessClean(page, errors);
});

for (const boundary of ["check", "retry", "baseline", "replacement", "rejected-replacement", "reattach"]) for (const explicitChoice of [false, true]) test(`pending model preparation survives ${boundary}, explicit effort=${explicitChoice}`, async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("assistant/model-responses"));
  const panel = page.locator("extended-openai-management-panel");
  await expect.poll(() => panel.evaluate(host => Boolean(host._modelCatalogData))).toBe(true);
  await panel.evaluate(host => {
    host.hass = {...host.hass, user:{id:"admin", is_admin:true}};
    host._draft.chat_model = "gpt-5.2";
    host._draft.reasoning_effort = "xhigh";
    host._configData.config = structuredClone(host._draft);
    const baseline = structuredClone(host._draft);
    const previous = {supports_reasoning_effort:true, reasoning:{supported:true, efforts:["none","low","medium","high","xhigh"]}};
    host._configData.model_capabilities = previous;
    host._result = host._configData;
    host._modelCatalogData = {requested_model:"gpt-5.2", model_capabilities:previous};
    host._render();
    const call = host.hass.callWS.bind(host.hass);
    window.pendingModelSources = [host];
    window.pendingModelLookups = 0;
    window.recoveryModelGates = [];
    host.hass.callWS = async message => {
      const result = await call(message);
      if (message.section === "configuration" && message.action === "get") return {...result, config:structuredClone(baseline), model_capabilities:previous};
      if (message.type.endsWith("/model_catalog")) {
        if (message.action === "lookup" && message.model === "gpt-5") {
          if (++window.pendingModelLookups === 1) {
            window.pendingModelWaiting = true;
            await new Promise(resolve => {window.releasePendingModel = resolve;});
            window.originalModelReturned = true;
            if (window.rejectPendingModel) throw new Error("Temporary model catalogue failure");
          } else if (window.blockRecoveryModel) {
            await new Promise(resolve => {window.recoveryModelGates.push(resolve);});
          }
        }
        const metadata = message.model === "gpt-5.2" ? previous : {supports_reasoning_effort:true, reasoning:{supported:true, efforts:["minimal","low","medium","high"]}, recommended_profile:{reasoning_effort:"minimal"}};
        return {...result, model_capabilities:metadata, model_metadata:metadata};
      }
      return result;
    };
  });
  await panel.locator('[data-config="chat_model"]').fill("gpt-5");
  await panel.locator('[data-config="api_mode"]').focus();
  await expect.poll(() => page.evaluate(() => Boolean(window.pendingModelWaiting))).toBe(true);
  await panel.evaluate(host => host._navigate("assistant", "model-responses"));
  const effort = panel.locator('[data-config="reasoning_effort"]');
  await expect(effort).toBeEnabled();
  if (explicitChoice) await effort.selectOption("high");
  if (boundary === "rejected-replacement" || boundary === "retry") {
    await page.evaluate(() => {window.rejectPendingModel = true; window.releasePendingModel();});
    await expect.poll(() => panel.evaluate(host => Boolean(host._eocPendingModelPreparation?.failed && !host._eocPendingModelPreparation?.running))).toBe(true);
    const lookups = await page.evaluate(() => window.pendingModelLookups);
    await panel.evaluate(host => {host._render(); host._render();});
    expect(await page.evaluate(() => window.pendingModelLookups)).toBe(lookups);
  }
  if (boundary === "check" || boundary === "retry") {
    await panel.locator('[data-model-data="check"]').click();
    await expect.poll(() => page.evaluate(() => browserHarness.calls.filter(message => message.type.endsWith("/model_catalog") && message.action === "check").length)).toBe(1);
  } else if (boundary === "baseline") {
    await panel.evaluate(async host => {
      host._configDataStale = true;
      host._cleanConfigSnapshots.clear();
      await host._loadConfigDraft();
      host._render();
    });
  } else if (boundary.endsWith("replacement")) {
    await page.evaluate(() => {window.blockRecoveryModel = true;});
    for (let replacement = 0; replacement < 2; replacement++) {
      await panel.evaluate(host => {
        const parent = host.parentElement, hass = host.hass;
        if (!window.pendingModelSources.includes(host)) window.pendingModelSources.push(host);
        host.remove();
        const next = document.createElement("extended-openai-management-panel");
        parent.append(next);
        next.hass = hass;
      });
      await expect.poll(() => panel.evaluate(host => host._draft?.chat_model)).toBe("gpt-5");
      await expect.poll(() => panel.evaluate(host => Boolean(host._eocPendingModelPreparation?.running))).toBe(true);
    }
    await page.evaluate(() => {
      window.blockRecoveryModel = false;
      for (const release of window.recoveryModelGates) release();
    });
  } else {
    await panel.evaluate(host => {window.pendingModelParent = host.parentElement; host.remove();});
    await page.evaluate(() => window.releasePendingModel());
    await expect.poll(() => page.evaluate(() => Boolean(window.pendingModelSources[0]._eocPendingModelPreparation?.running))).toBe(false);
    expect(await page.evaluate(() => window.pendingModelSources[0]._draft.reasoning_effort)).toBe(explicitChoice ? "high" : "xhigh");
    await page.evaluate(() => window.pendingModelParent.append(window.pendingModelSources[0]));
  }
  if (boundary !== "reattach") await page.evaluate(() => window.releasePendingModel());
  await expect.poll(() => page.evaluate(() => Boolean(window.originalModelReturned))).toBe(true);
  await expect.poll(() => panel.evaluate(host => Boolean(host._eocPendingModelPreparation))).toBe(false);
  const expected = explicitChoice ? "high" : "minimal";
  expect(await panel.evaluate(host => host._draft.chat_model)).toBe("gpt-5");
  expect(await panel.evaluate(host => host._draft.reasoning_effort)).toBe(expected);
  await panel.getByRole("heading", {name:"Model parameters", exact:true}).click();
  await expect(effort).toHaveValue(expected);
  if (boundary.endsWith("replacement")) expect(await page.evaluate(() => window.pendingModelSources.every(source => !source._configDirty && !source._eocPendingModelPreparation))).toBe(true);
  expect(await page.evaluate(() => browserHarness.calls.filter(message => message.section === "configuration" && message.action === "save").length)).toBe(0);
  await expectHarnessClean(page, errors);
});

test("late model validation tolerates a destination route's pending result", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("assistant/model-responses"));
  const panel = page.locator("extended-openai-management-panel");
  await expect.poll(() => panel.evaluate(host => Boolean(host._modelCatalogData))).toBe(true);
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    host.hass.callWS = async message => {
      const result = await call(message);
      const metadata = {supports_reasoning_effort:true, reasoning:{supported:true, efforts:["minimal","low","medium","high"]}, recommended_profile:{reasoning_effort:"minimal"}};
      if (message.type.endsWith("/model_catalog")) return {...result, model_capabilities:metadata, model_metadata:metadata};
      if (message.section === "configuration" && message.action === "validate") {
        window.navigationValidationWaiting = true;
        await new Promise(resolve => {window.releaseNavigationValidation = resolve;});
        return {...result, valid:true, model_capabilities:metadata};
      }
      if (message.section === "knowledge" && message.action === "list") {
        window.navigationKnowledgeWaiting = true;
        await new Promise(resolve => {window.releaseNavigationKnowledge = resolve;});
      }
      return result;
    };
  });
  await panel.locator('[data-config="chat_model"]').fill("gpt-5");
  await panel.locator('[data-config="api_mode"]').focus();
  await expect.poll(() => page.evaluate(() => Boolean(window.navigationValidationWaiting))).toBe(true);
  await panel.evaluate(host => {void host._navigate("data-memory", "knowledge");});
  await expect.poll(() => page.evaluate(() => Boolean(window.navigationKnowledgeWaiting))).toBe(true);
  expect(await panel.evaluate(host => host._result)).toBeNull();
  await page.evaluate(() => window.releaseNavigationValidation());
  await expect.poll(() => panel.evaluate(host => Boolean(host._eocPendingModelPreparation))).toBe(false);
  await expect(panel.locator("#toast")).not.toContainText("Unable to inspect model options");
  expect(await panel.evaluate(host => host._draft.reasoning_effort)).toBe("minimal");
  await page.evaluate(() => window.releaseNavigationKnowledge());
  await expect(panel.getByRole("heading", {name:"Knowledge Library", exact:true})).toBeVisible();
  await panel.evaluate(host => host._navigate("assistant", "model-responses"));
  await expect(panel.locator('[data-config="reasoning_effort"]')).toHaveValue("minimal");
  await expectHarnessClean(page, errors);
});

for (const activation of ["save", "check", "tab"]) test(`deferred model presentation preserves native activation and current defaults: ${activation}`, async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("assistant/model-responses"));
  const panel = page.locator("extended-openai-management-panel");
  await expect.poll(() => panel.evaluate(host => Boolean(host._modelCatalogData))).toBe(true);
  await panel.evaluate(host => {
    host._draft.chat_model = "gpt-5.2";
    host._draft.reasoning_effort = "high";
    host._configData.config = structuredClone(host._draft);
    const previous = {supports_reasoning_effort:true, reasoning:{supported:true, efforts:["low","high"]}};
    host._configData.model_capabilities = previous;
    host._result = host._configData;
    host._modelCatalogData = {requested_model:"gpt-5.2", model_capabilities:previous};
    host._render();
    const call = host._hass.callWS.bind(host._hass);
    window.activationModelLookups = 0;
    window.activationModelValidations = 0;
    host._hass.callWS = async message => {
      const result = await call(message);
      if (message.type.endsWith("/model_catalog")) {
        if (message.action === "lookup" && ++window.activationModelLookups === 1) {
          window.activationModelWaiting = true;
          await new Promise(resolve => {window.releaseActivationModel = resolve;});
        }
        const metadata = {supports_reasoning_effort:true, reasoning:{supported:true, efforts:["low"]}, recommended_profile:{reasoning_effort:"low"}};
        return {...result, model_capabilities:metadata, model_metadata:metadata};
      }
      if (message.section === "configuration" && message.action === "validate") window.activationModelValidations++;
      return result;
    };
  });
  await panel.locator('[data-config="chat_model"]').fill("gpt-5-mini");
  await panel.locator('[data-config="api_mode"]').focus();
  await expect.poll(() => page.evaluate(() => Boolean(window.activationModelWaiting))).toBe(true);
  await panel.evaluate(host => host._navigate("assistant", "model-responses"));
  await expect.poll(() => page.evaluate(() => window.activationModelLookups)).toBe(2);
  await panel.getByText("Advanced provider options", {exact:true}).evaluate(node => { node.parentElement.open = true; });
  const tier = panel.locator('[data-config="service_tier"]');
  await tier.focus();
  await tier.evaluate(node => {window.activationTier = node;});
  await page.evaluate(() => window.releaseActivationModel());
  await expect.poll(() => page.evaluate(() => window.activationModelValidations)).toBe(1);
  expect(await panel.evaluate(host => host._draft.reasoning_effort)).toBe("low");
  await expect(tier).toBeFocused();
  expect(await tier.evaluate(node => node === window.activationTier)).toBe(true);
  await expect(panel.locator('[data-config="reasoning_effort"]')).toHaveValue("low");
  if (activation === "save") {
    await panel.locator("#save-config").click();
    await expect.poll(() => page.evaluate(() => browserHarness.calls.filter(message => message.section === "configuration" && message.action === "save").length)).toBe(1);
    expect(await page.evaluate(() => browserHarness.calls.find(message => message.section === "configuration" && message.action === "save").config.reasoning_effort)).toBe("low");
  } else if (activation === "check") {
    await panel.locator('[data-model-data="check"]').click();
    await expect.poll(() => page.evaluate(() => browserHarness.calls.filter(message => message.type.endsWith("/model_catalog") && message.action === "check").length)).toBe(1);
    await expect(panel.locator('[data-config="reasoning_effort"]')).toHaveValue("low");
  } else {
    await panel.getByText("Advanced provider options", {exact:true}).evaluate(node => { node.parentElement.open = true; });
    const next = panel.locator('[data-config="shorten_tool_call_id"]');
    await next.evaluate(node => {window.activationNext = node;});
    await tier.press("Tab");
    await expect(next).toBeFocused();
    expect(await next.evaluate(node => node === window.activationNext)).toBe(true);
    await panel.getByRole("heading", {name:"Model parameters", exact:true}).click();
    await expect(panel.locator('[data-config="reasoning_effort"]')).toHaveValue("low");
  }
  expect(await panel.evaluate(host => host._draft.reasoning_effort)).toBe("low");
  await expectHarnessClean(page, errors);
});

test("late catalogue disables the active input without losing its edit or the keyboard position", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("assistant/basics"));
  const panel = page.locator("extended-openai-management-panel");
  await expect.poll(() => panel.evaluate(host => Boolean(host._modelCatalogData))).toBe(true);
  await panel.evaluate(async host => {
    const call = host._hass.callWS.bind(host._hass);
    const wait = new Promise(resolve => {window.releaseParameters = resolve;});
    host._hass.callWS = async message => {
      const result = await call(message);
      if (!message.type.endsWith("/model_catalog") || message.action !== "lookup") return result;
      await wait;
      return {...result, model_capabilities:{
        supports_temperature:false, temperature:{support:"never"}, supports_reasoning_effort:true,
        reasoning:{supported:true, efforts:["low", "high"]}, recommended_profile:{reasoning_effort:"low"},
      }};
    };
    delete host._draft.reasoning_effort;
    host._configData.model_capabilities = {
      supports_temperature:true, temperature:{support:"always"}, supports_reasoning_effort:false,
      reasoning:{supported:false},
    };
    host._modelCatalogData = null;
    await host._navigate("assistant", "model-responses");
  });
  const temperature = panel.locator('[data-config="temperature"]');
  const effort = panel.locator('[data-config="reasoning_effort"]');
  await expect(effort).toBeDisabled();
  await temperature.fill("0.6");
  await page.evaluate(() => window.releaseParameters());
  await expect(temperature).toBeDisabled();
  await expect(panel.locator('[data-field="temperature"]')).toBeFocused();
  await expect(temperature).toHaveAccessibleDescription(/not supported/);
  await expect(effort).toBeEnabled();
  await expect(effort.locator("option")).toHaveText(["Low", "High"]);
  await expect(effort).toHaveValue("low");
  await page.keyboard.press("Tab");
  await expect(panel.locator('[data-help="reasoning_effort"]')).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(effort).toBeFocused();
  expect(await panel.evaluate(host => host._draft.temperature)).toBe(0.6);
  await expectHarnessClean(page, errors);
});

test("cold model catalogue preserves an active selector until blur then publishes derived controls", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("assistant/model-responses"));
  const panel = page.locator("extended-openai-management-panel");
  await expect.poll(() => panel.evaluate(host => Boolean(host._modelCatalogData))).toBe(true);
  await panel.evaluate(async host => {
    const call = host._hass.callWS.bind(host._hass);
    host._hass.callWS = async message => {
      const result = await call(message);
      if (message.type.endsWith("/model_catalog") && message.action === "lookup") {
        window.coldModelLookupWaiting = true;
        await new Promise(resolve => {window.releaseColdModelLookup = resolve;});
        return {...result, model_capabilities:{supports_reasoning_effort:true, reasoning:{supported:true, efforts:["low","high"]}, service_tier_options:["default","flex"]}};
      }
      return result;
    };
    host._modelCatalogData = null;
    await host._navigate("assistant", "model-responses");
    window.coldModelDraft = JSON.stringify(host._draft);
  });
  await expect.poll(() => page.evaluate(() => Boolean(window.coldModelLookupWaiting))).toBe(true);
  await panel.getByText("Advanced provider options", {exact:true}).evaluate(node => { node.parentElement.open = true; });
  const tier = panel.locator('[data-config="service_tier"]');
  await tier.focus();
  await tier.evaluate(node => {window.coldModelTier = node;});
  await page.evaluate(() => window.releaseColdModelLookup());
  await expect.poll(() => panel.evaluate(host => host._modelCatalogData?.model_capabilities?.supports_reasoning_effort)).toBe(true);
  await expect(tier).toBeFocused();
  expect(await tier.evaluate(node => node === window.coldModelTier)).toBe(true);
  await expect(panel.locator('[data-config="reasoning_effort"]')).toHaveCount(0);
  await panel.getByRole("heading", {name:"Model parameters", exact:true}).click();
  await expect(panel.locator('[data-config="reasoning_effort"]')).toBeEnabled();
  await expect(tier.locator('option[value="flex"]')).toHaveCount(1);
  expect(await panel.evaluate(host => JSON.stringify(host._draft) === window.coldModelDraft)).toBe(true);
  await expectHarnessClean(page, errors);
});

for (const intent of ["default", "select", "reset"]) test(`late original model lookup preserves a later reasoning choice across navigation: intent=${intent}`, async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("assistant/model-responses"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator('[data-config="chat_model"]')).toBeVisible();
  await expect.poll(() => panel.evaluate(host => Boolean(host._modelCatalogData))).toBe(true);
  await panel.evaluate(host => {
    host._draft.chat_model = "gpt-4o";
    delete host._draft.reasoning_effort;
    host._configData.config = structuredClone(host._draft);
    host._configData.model_capabilities = {supports_reasoning_effort:false};
    host._result = host._configData;
    host._result.defaults = {temperature:0.5, top_p:1, reasoning_effort:"high", service_tier:"default", shorten_tool_call_id:false};
    host._modelCatalogData = {requested_model:"gpt-4o", model_capabilities:{supports_reasoning_effort:false, reasoning:{supported:false}}};
    host._render();
    const call = host._hass.callWS.bind(host._hass);
    window.deferredModelLookups = 0;
    window.deferredModelValidations = 0;
    window.modelFunctionBaseline = JSON.stringify({functions:host._draft.functions, groups:host._draft.function_groups});
    host._hass.callWS = async message => {
      const result = await call(message);
      if (message.type.endsWith("/model_catalog") && message.action === "lookup") {
        const original = ++window.deferredModelLookups === 1;
        if (original) {
          window.originalModelLookupWaiting = true;
          await new Promise(resolve => {window.releaseOriginalModelLookup = resolve;});
        }
        if (original) window.originalModelLookupReturned = true;
        const metadata = {supports_reasoning_effort:true, reasoning:{supported:true, efforts:["low","high"]}, recommended_profile:{reasoning_effort:"low"}, api:{responses:true}, function_calling:{responses:true}};
        return {...result, model_capabilities:metadata, model_metadata:metadata};
      }
      if (message.section === "configuration" && message.action === "validate") window.deferredModelValidations++;
      return result;
    };
  });
  await panel.locator('[data-config="chat_model"]').fill("gpt-5-mini");
  await panel.locator('[data-config="api_mode"]').focus();
  await expect.poll(() => page.evaluate(() => Boolean(window.originalModelLookupWaiting))).toBe(true);
  await panel.evaluate(host => host._navigate("assistant", "model-responses"));
  const effort = panel.locator('[data-config="reasoning_effort"]');
  await expect(effort).toBeVisible();
  await expect(effort).toBeEnabled();
  await expect.poll(() => panel.evaluate(host => host._modelCatalogData?.requested_model)).toBe("gpt-5-mini");
  expect(await page.evaluate(() => window.deferredModelLookups)).toBe(2);
  if (intent !== "default") {
    if (intent === "reset") {
      await panel.evaluate(host => { host._result.defaults = {...host._result.defaults, reasoning_effort:"high"}; });
      await panel.locator("#reset-model-parameters").click();
    } else await effort.selectOption("high");
    expect(await panel.evaluate(host => host._draft.reasoning_effort)).toBe("high");
  }
  await page.evaluate(() => window.releaseOriginalModelLookup());
  await expect.poll(() => page.evaluate(() => Boolean(window.originalModelLookupReturned))).toBe(true);
  if (intent !== "reset") await expect.poll(() => page.evaluate(() => window.deferredModelValidations)).toBe(1);
  const expected = intent === "default" ? "low" : "high";
  await expect(effort).toHaveValue(expected);
  expect(await panel.evaluate(host => host._draft.reasoning_effort)).toBe(expected);
  expect(await panel.evaluate(host => host._draft.chat_model)).toBe("gpt-5-mini");
  expect(await panel.evaluate(host => JSON.stringify({functions:host._draft.functions, groups:host._draft.function_groups}) === window.modelFunctionBaseline)).toBe(true);
  expect(await page.evaluate(() => browserHarness.calls.filter(call => call.section === "configuration" && call.action === "save").length)).toBe(0);
  await expectHarnessClean(page, errors);
});

for (const coldCatalog of [false, true]) test(`saved baseline refresh keeps reasoning availability tied to the retained draft: cold=${coldCatalog}`, async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("assistant/model-responses"));
  const host = page.locator("extended-openai-management-panel");
  await expect(host.locator('[data-config="chat_model"]')).toBeVisible();
  await expect.poll(() => page.evaluate(() => Boolean(window.browserHarness.panel._modelCatalogData))).toBe(true);
  await host.evaluate(panel => panel._navigate("assistant", "model-responses"));
  await host.evaluate(panel => {
    const baseline = structuredClone(panel._configData);
    baseline.config.chat_model = "gpt-4o";
    delete baseline.config.reasoning_effort;
    baseline.model_capabilities = {supports_reasoning_effort:false};
    panel._configData = baseline;
    panel._draft = {...structuredClone(baseline.config), chat_model:"gpt-5-mini", reasoning_effort:"minimal", api_mode:"responses", max_tokens:425};
    const capabilities = {supports_reasoning_effort:true, reasoning:{supported:true, efforts:["minimal","low","medium","high"]}};
    panel._result = {...baseline, model_capabilities:capabilities};
    panel._modelCatalogData = {requested_model:"gpt-5-mini", model_capabilities:capabilities};
    const ws = panel._hass.callWS.bind(panel._hass);
    window.reasoningCatalogLookups = 0;
    panel._hass.callWS = async message => {
      const response = await ws(message);
      if (message.type.endsWith("/model_catalog")) {
        window.reasoningCatalogLookups++;
        return {...response, model_capabilities:capabilities};
      }
      return response;
    };
    panel._syncConfigDirty();
    const call = panel._call.bind(panel);
    panel._call = (section, action, data) => section === "configuration" && action === "get" ? Promise.resolve(structuredClone(baseline)) : call(section, action, data);
    panel._render();
    window.reasoningDraftBefore = JSON.stringify(panel._draft);
  });
  const effort = host.locator('[data-config="reasoning_effort"]');
  await expect(effort).toBeEnabled();
  await expect(effort).toHaveValue("minimal");
  await host.evaluate(async (panel, coldCatalog) => {
    panel._configDataStale = true;
    panel._cleanConfigSnapshots.clear();
    await panel._loadConfigDraft();
    if (coldCatalog) panel._modelCatalogData = null;
    panel._render();
  }, coldCatalog);
  expect(await host.evaluate(panel => JSON.stringify(panel._draft) === window.reasoningDraftBefore)).toBe(true);
  await expect(effort).toBeEnabled();
  await expect(effort).toHaveValue("minimal");
  expect(await page.evaluate(() => window.reasoningCatalogLookups > 0)).toBe(coldCatalog);
  await effort.selectOption("low");
  expect(await host.evaluate(panel => panel._draft.max_tokens)).toBe(425);
  await expectHarnessClean(page, errors);
});

for (const supported of [true, false]) test(`late model change refreshes API choices while tokens stay focused: supported=${supported}`, async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("assistant/model-responses"));
  const host = page.locator("extended-openai-management-panel");
  const model = host.locator('[data-config="chat_model"]');
  const tokens = host.locator('[data-config="max_tokens"]');
  await expect(model).toBeVisible();
  await expect.poll(() => page.evaluate(() => Boolean(window.browserHarness.panel._modelCatalogData))).toBe(true);
  await host.evaluate((panel, supported) => {
    const before = supported ? "gpt-5.4-pro" : "gpt-4o";
    panel._draft.chat_model = before;
    panel._draft.api_mode = supported ? "responses" : "chat_completions";
    panel._draft.max_function_calls_per_conversation = 0;
    panel._modelCatalogData = {requested_model:before, model_capabilities:{api:{responses:true, chat_completions:!supported}, limits:{max_output_tokens:500}}};
    panel._render();
    window.apiDraftBefore = JSON.stringify({functions:panel._draft.functions, groups:panel._draft.function_groups});
    const call = panel._hass.callWS.bind(panel._hass);
    panel._hass.callWS = async message => {
      const response = await call(message);
      const metadata = {api:{responses:true, chat_completions:supported}, limits:{max_output_tokens:2000}};
      if (message.type.endsWith("/model_catalog")) return {...response, model_metadata:{reasoning:{supported:false}}, model_capabilities:metadata};
      if (message.section === "configuration" && message.action === "validate") {
        window.apiValidationWaiting = true;
        await new Promise(resolve => {window.releaseApiValidation = resolve;});
        return {valid:supported, model_capabilities:metadata, errors:supported ? {} : {api_mode:"Unsupported"}};
      }
      return response;
    };
  }, supported);
  const choice = host.locator('[data-config="api_mode"] option[value="chat_completions"]');
  await expect(choice).toHaveJSProperty("disabled", supported);
  await model.fill(supported ? "gpt-4o" : "gpt-5.4-pro");
  await model.press("Tab");
  await expect.poll(() => page.evaluate(() => Boolean(window.apiValidationWaiting))).toBe(true);
  await host.evaluate(panel => panel._navigate("assistant", "basics"));
  await tokens.fill("1234");
  const editingMaximum = await tokens.getAttribute("max");
  await tokens.evaluate(node => {window.editingTokenControl = node;});
  await page.evaluate(() => window.releaseApiValidation());
  await expect.poll(() => host.evaluate(panel => Boolean(panel._eocPendingModelPreparation))).toBe(false);
  await expect(tokens).toBeFocused();
  await expect(tokens).toHaveValue("1234");
  expect(await tokens.evaluate(node => node === window.editingTokenControl)).toBe(true);
  await expect(tokens).toHaveAttribute("max", editingMaximum);
  await host.getByRole("heading", {name:"General", exact:true}).click();
  await expect(tokens).toHaveAttribute("max", "2000");
  await host.evaluate(panel => panel._navigate("assistant", "model-responses"));
  await expect(choice).toHaveJSProperty("disabled", !supported);
  if (!supported) await expect(host.locator('[data-field="api_mode"] .capability-note')).toContainText("not supported");
  expect(await host.evaluate(panel => JSON.stringify({functions:panel._draft.functions, groups:panel._draft.function_groups}) === window.apiDraftBefore)).toBe(true);
  if (supported) {
    const api = host.locator('[data-config="api_mode"]');
    await api.locator('xpath=ancestor::details').evaluateAll(nodes => nodes.forEach(node => {node.open = true;}));
    await api.selectOption("chat_completions");
  }
  expect(await page.evaluate(() => browserHarness.calls.filter(call => call.section === "configuration" && call.action === "save").length)).toBe(0);
  await expectHarnessClean(page, errors);
});

test("first and subsequent edits retain the draft, read no other controls and propagate normally", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("assistant/basics"));
  const host = page.locator("extended-openai-management-panel");
  await expect(host.locator('[data-config="__title"]')).toBeVisible();
  const result = await page.evaluate(() => {
    const {panel} = window.browserHarness;
    const root = panel.shadowRoot, draft = panel._draft;
    const control = root.querySelector('[data-config="__title"]');
    const original = root.querySelectorAll;
    let broadReads = 0, propagated = 0;
    root.querySelectorAll = function(selector) {
      if (selector.includes("[data-config]") || selector.includes("[data-memory-config]")) broadReads++;
      return original.call(this, selector);
    };
    root.addEventListener("input", () => propagated++);
    try {
      control.value = "First edit";
      control.dispatchEvent(new Event("input", {bubbles:true, composed:true}));
      control.value = "Second edit";
      control.dispatchEvent(new Event("input", {bubbles:true, composed:true}));
      return {broadReads, propagated, sameDraft:panel._draft === draft, title:panel._draftTitle};
    } finally { root.querySelectorAll = original; }
  });
  console.log("Configuration hot path", result);
  expect(result).toEqual({broadReads:0, propagated:2, sameDraft:true, title:"Second edit"});
  await expect(host.locator(".save-bar")).toBeVisible();
  await expectHarnessClean(page, errors);
});

test("returning to baseline restores saved-state actions without rebuilding the form", async ({page}) => {
  await page.goto(fixtureUrl("assistant/basics"));
  const host = page.locator("extended-openai-management-panel");
  const title = host.locator('[data-config="__title"]');
  await expect(title).toBeVisible();
  const baseline = await title.inputValue();
  await title.fill("Changed title");
  await expect(host.locator("#duplicate-agent")).toBeDisabled();
  await page.evaluate(async () => {
    const {panel} = window.browserHarness;
    await panel._navigate("assistant", "conversation");
    await panel._navigate("assistant", "basics");
    window.cleanInput = panel.shadowRoot.querySelector('[data-config="__title"]');
  });
  await title.fill(baseline);
  await expect(host.locator("#duplicate-agent")).toBeEnabled();
  await expect(host.locator("#export-agent")).toHaveCount(0);
  await expect(host.locator("#import-agent")).toBeAttached();
  await expect(host.locator(".save-bar")).toHaveCount(0);
  expect(await page.evaluate(() => window.cleanInput === window.browserHarness.panel.shadowRoot.querySelector('[data-config="__title"]'))).toBe(true);
});

test("Skills uses newline parsing on every edit, preserving commas in names", async ({page}) => {
  await page.goto(fixtureUrl("capabilities/web-skills"));
  const skills = page.locator('extended-openai-management-panel [data-config="skills"]');
  await skills.fill("weather, indoor\ncalendar");
  await skills.fill("weather, indoor\ncalendar\nlocal notes");
  expect(await page.evaluate(() => window.browserHarness.panel._draft.skills)).toEqual(["weather, indoor", "calendar", "local notes"]);
});

test("delegation owns dynamically inserted controls once across input and change", async ({page}) => {
  await page.goto(fixtureUrl("assistant/basics"));
  await expect(page.locator('extended-openai-management-panel [data-config="__title"]')).toBeVisible();
  const result = await page.evaluate(async () => {
    const {bindConfigurationInputs} = await import("/custom_components/extended_openai_conversation_responses/frontend/configuration-inputs.js");
    const {panel} = window.browserHarness;
    bindConfigurationInputs(panel);
    bindConfigurationInputs(panel);
    let mutations = 0;
    panel._draft = new Proxy(panel._draft, {set(target, key, value) { if (key === "skills") mutations++; target[key] = value; return true; }});
    const input = document.createElement("textarea");
    input.dataset.config = "skills";
    input.value = "weather, indoor\ncalendar";
    panel.shadowRoot.querySelector("main").append(input);
    input.dispatchEvent(new Event("input", {bubbles:true}));
    input.dispatchEvent(new Event("change", {bubbles:true}));
    return {mutations, skills:panel._draft.skills, dirty:[...panel._eocDirtyConfigKeys]};
  });
  expect(result).toEqual({mutations:1, skills:["weather, indoor","calendar"], dirty:["skills"]});
});

test("model selection has one lookup/validation path and retains reasoning defaults", async ({page}) => {
  await page.goto(fixtureUrl("assistant/model-responses"));
  const model = page.locator('extended-openai-management-panel [data-config="chat_model"]');
  await expect(model).toBeVisible();
  await expect.poll(() => page.evaluate(() => Boolean(window.browserHarness.panel._modelCatalogData))).toBe(true);
  await page.evaluate(() => {
    const {panel} = window.browserHarness;
    const call = panel._hass.callWS.bind(panel._hass);
    window.modelCalls = [];
    panel._hass.callWS = async (message) => {
      window.modelCalls.push(message);
      const response = await call(message);
      if (message.type.endsWith("/model_catalog")) response.model_metadata = {reasoning:{supported:true, efforts:["low","high"]}, recommended_profile:{reasoning_effort:"high"}};
      return response;
    };
  });
  await model.fill("gpt-4.1");
  await model.press("Tab");
  await expect.poll(() => page.evaluate(() => window.modelCalls.filter((m) => m.section === "configuration" && m.action === "validate").length)).toBe(1);
  const result = await page.evaluate(() => {
    const {panel} = window.browserHarness;
    return {lookups:window.modelCalls.filter((m) => m.type.endsWith("/model_catalog")).length, model:panel._draft.chat_model, requested:panel._modelCatalogData.requested_model, dirty:panel._eocDirtyConfigKeys.has("chat_model"), reasoning:panel._draft.reasoning_effort};
  });
  expect(result).toEqual({lookups:1, model:"gpt-4.1", requested:"gpt-4.1", dirty:true, reasoning:"high"});
});

test("a late model catalog response does not redirect typing from the title into the model", async ({page}) => {
  await page.goto(fixtureUrl("assistant/model-responses"));
  const panel = page.locator("extended-openai-management-panel");
  const title = panel.locator('[data-config="__title"]');
  await expect(panel.locator('[data-config="chat_model"]')).toBeVisible();
  await expect.poll(() => page.evaluate(() => Boolean(window.browserHarness.panel._modelCatalogData))).toBe(true);
  await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  const originalModel = await panel.evaluate(host => host._draft.chat_model);
  await page.evaluate(() => {
    const {panel} = window.browserHarness;
    const call = panel._hass.callWS.bind(panel._hass);
    panel._hass.callWS = (message) => message.type.endsWith("/model_catalog")
      ? new Promise((resolve, reject) => { window.resolveLateCatalog = () => call(message).then(result => {
        window.lateCatalogReturned = true;
        resolve({...result, model_capabilities:{api:{responses:true, chat_completions:false}}});
      }, reject); })
      : call(message);
    panel._modelCatalogData = null;
    panel._render();
  });
  await expect.poll(() => page.evaluate(() => typeof window.resolveLateCatalog)).toBe("function");
  await panel.evaluate(host => host._navigate("assistant", "basics"));
  await title.fill("Late catalog title");
  await expect.poll(() => page.evaluate(() => window.browserHarness.panel.shadowRoot.activeElement?.dataset.config)).toBe("__title");
  await page.evaluate(() => window.resolveLateCatalog());
  await expect.poll(() => page.evaluate(() => window.lateCatalogReturned)).toBe(true);
  await page.keyboard.insertText("!");
  const typedTitle = await title.inputValue();
  expect(typedTitle).toMatch(/^(?:!Late catalog title|Late catalog title!)$/);
  expect(await panel.evaluate(host => host._draft.chat_model)).toBe(originalModel);
  await expect.poll(() => page.evaluate(() => window.browserHarness.panel.shadowRoot.activeElement?.dataset.config)).toBe("__title");
  await title.press("Tab");
  await expect(title).toHaveValue(typedTitle);
  await panel.evaluate(host => host._navigate("assistant", "model-responses"));
  expect(await panel.evaluate(host => host._draftTitle)).toBe(typedTitle);
  await expect(panel.locator('[data-config="chat_model"]')).toHaveValue(originalModel);
});

for (const scenario of [
  {name:"positive budget to zero", key:"max_function_calls_per_conversation", before:1, after:0, disabled:false},
  {name:"zero budget to positive", key:"max_function_calls_per_conversation", before:0, after:1, disabled:true},
  {name:"Conditional to HA default", key:"continue_conversation", before:"conditional", after:"ha_default", disabled:false},
  {name:"HA default to Conditional", key:"continue_conversation", before:"ha_default", after:"conditional", disabled:true},
]) test(`committed tool compatibility edit refreshes API choices: ${scenario.name}`, async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("assistant/model-responses"));
  const host = page.locator("extended-openai-management-panel");
  await expect(host.locator('[data-config="chat_model"]')).toBeVisible();
  await expect.poll(() => page.evaluate(() => Boolean(window.browserHarness.panel._modelCatalogData))).toBe(true);
  await page.evaluate(({key, before}) => {
    const {panel} = window.browserHarness;
    const initial = {max_function_calls_per_conversation:0, continue_conversation:"ha_default", api_mode:"responses", [key]:before};
    Object.assign(panel._draft, initial);
    Object.assign(panel._configData.config, initial);
    panel._result.options.continue_conversation = [{value:"ha_default", label:"HA default"}, {value:"conditional", label:"Conditional"}];
    const metadata = {api:{responses:true, chat_completions:true}, function_calling:{responses:true, chat_completions:false}};
    panel._modelCatalogData = {requested_model:panel._draft.chat_model, model_capabilities:metadata};
    panel._render();
    window.compatibilityDraft = panel._draft;
    window.compatibilityRenders = 0;
    const render = panel._render.bind(panel);
    panel._render = (...args) => { window.compatibilityRenders++; return render(...args); };
  }, scenario);
  const api = host.locator('[data-config="api_mode"]');
  const choice = api.locator('option[value="chat_completions"]');
  await expect(choice).toHaveJSProperty("disabled", !scenario.disabled);
  await host.evaluate((panel, key) => panel._navigate("assistant", key === "continue_conversation" ? "speech" : "basics"), scenario.key);
  await page.evaluate(() => { window.compatibilityRenders = 0; });
  const control = host.locator(`[data-config="${scenario.key}"]`);
  await control.locator('xpath=ancestor::details').evaluateAll((details) => details.forEach((node) => { node.open = true; }));
  if (scenario.key === "max_function_calls_per_conversation") {
    await control.fill(String(scenario.after));
    // Numeric keystrokes update the draft without replacing the form.
    expect(await page.evaluate(() => window.compatibilityRenders)).toBe(0);
    await control.press("Tab");
  } else {
    await control.selectOption(scenario.after);
  }
  expect(await page.evaluate(() => window.compatibilityRenders)).toBeGreaterThan(0);
  await host.evaluate(panel => panel._navigate("assistant", "model-responses"));
  await expect(choice).toHaveJSProperty("disabled", scenario.disabled, {timeout:2000});
  expect(await page.evaluate(() => window.browserHarness.panel._draft === window.compatibilityDraft)).toBe(true);
  expect(await page.evaluate(() => window.compatibilityRenders)).toBeGreaterThan(0);
  if (!scenario.disabled) {
    await api.selectOption("chat_completions");
    await expect(api).toHaveValue("chat_completions");
  }
  expect(await page.evaluate(() => window.browserHarness.calls.filter((call) => call.section === "configuration" && call.action === "save").length)).toBe(0);
  await expectHarnessClean(page, errors);
});

test("a Web Search toggle refreshes capability controls", async ({page}) => {
  await page.goto(fixtureUrl("capabilities/web-skills"));
  const web = page.locator('extended-openai-management-panel [data-config="web_search"]');
  await expect(web).toBeVisible();
  const result = await page.evaluate(async () => {
    const {panel} = window.browserHarness;
    const input = panel.shadowRoot.querySelector('[data-config="web_search"]');
    const next = !input.checked;
    input.checked = next;
    input.dispatchEvent(new Event("input", {bubbles:true}));
    input.dispatchEvent(new Event("change", {bubbles:true}));
    await Promise.resolve();
    return {
      draft: panel._draft.web_search,
      checked: panel.shadowRoot.querySelector('[data-config="web_search"]').checked,
      detailInactive: panel.shadowRoot.querySelector('[data-dependent="web_search"]').classList.contains("is-disabled"),
    };
  });
  expect(result.checked).toBe(result.draft);
  expect(result.detailInactive).toBe(!result.draft);
});

test("Memory controls share delegation, preserve the draft and toggle their dependent field", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("data-memory/memory-settings"));
  const host = page.locator("extended-openai-management-panel");
  const retrieval = host.locator('[data-memory-config="memory_retrieval_mode"]');
  await expect(retrieval).toBeVisible();
  await page.evaluate(() => { window.initialMemoryDraft = window.browserHarness.panel._draft; });
  await retrieval.selectOption("hybrid");
  await expect(host.locator('[data-memory-config="memory_embedding_model"]')).toBeEnabled();
  await host.locator('[data-memory-config="memory_auto_retrieve_limit"]').fill("3");
  expect(await page.evaluate(() => ({same:window.initialMemoryDraft === window.browserHarness.panel._draft, value:window.browserHarness.panel._draft.memory_auto_retrieve_limit}))).toEqual({same:true, value:3});
  await expect(host.locator("#save-config")).toBeVisible();
  await host.locator("#revert-config").click();
  await expect(host.locator(".save-bar")).toHaveCount(0);
  await expectHarnessClean(page, errors);
});

test("conversation presets update only the numeric field and Custom retains its value", async ({page}) => {
  await page.goto(fixtureUrl("assistant/conversation"));
  const host = page.locator("extended-openai-management-panel");
  await expect(host.locator("#conversation-timeout-preset")).toBeVisible();
  await page.evaluate(() => {
    const {panel} = window.browserHarness;
    Object.assign(panel._configData.options, {conversation_continuity:[{value:"ha_default",label:"Home Assistant"},{value:"device",label:"Device"}], conversation_timeout_minutes:[{value:10,label:"10 minutes"},{value:30,label:"30 minutes"}]});
    panel._draft.conversation_continuity = "ha_default";
    panel._draft.conversation_timeout_minutes = 10;
    panel._render();
  });
  await host.locator('[data-config="conversation_continuity"]').selectOption("device");
  const preset = host.locator("#conversation-timeout-preset");
  await preset.selectOption("30");
  expect(await page.evaluate(() => window.browserHarness.panel._draft.conversation_timeout_minutes)).toBe(30);
  await preset.selectOption("custom");
  await expect(host.locator('[data-config="conversation_timeout_minutes"]')).toBeFocused();
  expect(await page.evaluate(() => window.browserHarness.panel._draft.conversation_timeout_minutes)).toBe(30);
});

});
