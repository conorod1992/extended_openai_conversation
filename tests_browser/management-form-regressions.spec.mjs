import {expect, test} from "@playwright/test";
import {acceptConfirmation, fixtureUrl} from "./browser-helpers.mjs";

test("an empty tool-call limit is rejected and explicit zero is saved", async ({page}) => {
  await page.goto(fixtureUrl("assistant/basics"));
  const panel = page.locator("extended-openai-management-panel");
  await panel.locator(".general-advanced > summary").click();
  const limit = panel.locator('[data-config="max_function_calls_per_conversation"]');
  await expect(limit).toHaveValue("8");
  await limit.fill("");
  await panel.locator("#save-config").click();
  await expect(panel.locator('[data-error="max_function_calls_per_conversation"]')).toHaveText("Enter a whole number without commas or spaces.");
  await expect(limit).toBeFocused();
  expect(await page.evaluate(() => browserHarness.calls.some(call => call.section === "configuration" && call.action === "save"))).toBe(false);

  await limit.fill("0");
  await panel.locator("#save-config").click();
  await expect.poll(() => page.evaluate(() => browserHarness.getState().configuration.config.max_function_calls_per_conversation)).toBe(0);
});

test("Guest Mode distinguishes an incomplete start from an intentionally empty one", async ({page, browserName}) => {
  await page.goto(fixtureUrl("capabilities/guest-mode"));
  const panel = page.locator("extended-openai-management-panel");
  const start = panel.locator("#guest-start");
  await panel.locator("#guest-indefinite").check();
  await start.fill("2030-11-20T18:30");
  await start.focus();
  await start.press("Delete");
  if (browserName === "webkit" && await start.inputValue() === "2030-11-20T18:30") {
    // This native picker keeps the whole date when Delete is pressed.
    expect(await start.evaluate(input => input.checkValidity())).toBe(true);
  } else {
    expect(await start.evaluate(input => input.validity.badInput)).toBe(true);
    await panel.locator("#guest-update").click();
    await expect(panel.locator("#toast")).toContainText("Complete the start time");
  }
  expect(await page.evaluate(() => browserHarness.calls.some(call => call.section === "guest_mode" && call.action === "update"))).toBe(false);

  await start.fill("");
  await panel.locator("#guest-update").click();
  await expect.poll(() => page.evaluate(() => browserHarness.calls.find(call => call.section === "guest_mode" && call.action === "update")?.indefinite)).toBe(true);
  const update = await page.evaluate(() => browserHarness.calls.find(call => call.section === "guest_mode" && call.action === "update"));
  expect(update).not.toHaveProperty("active_from");
});

test("an unfinished Voice assignment is still a draft after saving another policy", async ({page}) => {
  await page.goto(fixtureUrl("assistant/voice"));
  const panel = page.locator("extended-openai-management-panel");
  await page.evaluate(() => {
    const state = browserHarness.getState();
    state.configuration.config.voice_device_mappings = {office:"shared:household"};
    localStorage.setItem("extended-openai-browser-harness-state-v3", JSON.stringify(state));
  });
  await page.goto(fixtureUrl("assistant/voice"));
  const policy = panel.locator("#config-voice_scope_policy");
  await policy.selectOption("device_mapping");
  await expect(panel.locator("[data-voice-mapping-row]")).toHaveCount(1);
  await panel.locator("#add-voice-mapping").click();
  await policy.selectOption("shared");
  await expect(panel.locator("#add-voice-mapping")).toBeHidden();
  await panel.locator("#save-config").click();
  await expect.poll(() => page.evaluate(() => browserHarness.getState().configuration.config.voice_scope_policy)).toBe("shared");
  const saved = await page.evaluate(() => browserHarness.calls.find(call => call.section === "configuration" && call.action === "save")?.config);
  expect(saved).not.toHaveProperty("voice_device_mappings");

  await policy.selectOption("device_mapping");
  await expect(panel.locator("[data-voice-mapping-row]")).toHaveCount(2);
  await panel.locator("#save-config").click();
  await expect(panel.locator("#configuration-errors")).toContainText("remove the empty assignment before saving");
});

for (const {change, bundled} of [
  {change:null, bundled:false},
  {change:null, bundled:true},
  {change:"draft", bundled:false},
  {change:"assistant", bundled:false},
  {change:"authentication", bundled:false},
  {change:"revision", bundled:false},
]) {
  test(`Default-user ownership from a cold Voice editor ${change ? `rejects stale confirmation when ${change} changes` : "saves on first confirmation"} (${bundled ? "bundle" : "source"})`, async ({page}) => {
    const url = fixtureUrl("assistant/voice", bundled ? "&bundle=1" : "");
    await page.goto(url);
    await page.evaluate(() => {
      const state = browserHarness.getState();
      Object.assign(state.configuration.config, {
        voice_scope_policy:"unretained", voice_default_user_id:"test-user",
      });
      localStorage.setItem("extended-openai-browser-harness-state-v3", JSON.stringify(state));
    });
    await page.goto(url);
    const panel = page.locator("extended-openai-management-panel");
    await panel.locator("#config-voice_scope_policy").selectOption("default_user");
    await expect(panel.locator("#voice-mappings")).toHaveCount(0);
    await panel.locator("#save-config").click();
    await expect(panel.locator("#confirm-dialog")).toBeVisible();
    if (change) await panel.evaluate((host, field) => {
      if (field === "draft") host._draft.prompt = "Newer prompt edit";
      if (field === "assistant") host._agentId += "-other";
      if (field === "authentication") host._eocAuthentication = {
        ...host._eocAuthentication, generation:host._eocAuthenticationGeneration + 1,
      };
      if (field === "revision") host._configData.revision += "-newer";
    }, change);
    await acceptConfirmation(panel);
    const saves = () => page.evaluate(() => browserHarness.calls.filter(call => call.section === "configuration" && call.action === "save"));
    if (change) {
      await expect.poll(() => panel.evaluate(host => Boolean(host._configurationSaving))).toBe(false);
      if (["draft", "revision"].includes(change)) {
        await expect(panel.locator("#toast")).toContainText("Settings changed while confirmation was open");
      }
      expect(await saves()).toHaveLength(0);
    } else {
      await expect.poll(async () => (await saves()).map(call => call.config)).toEqual([
        {voice_scope_policy:"default_user"},
      ]);
      await expect(panel.locator("#save-config")).toHaveCount(0);
    }
    await expect(panel.locator("#voice-mappings")).toHaveCount(0);
  });
}

test("Voice Identity confirms removal that exposes a personal fallback", async ({page}) => {
  await page.goto(fixtureUrl("assistant/voice"));
  const panel = page.locator("extended-openai-management-panel");
  await page.evaluate(() => {
    const state = browserHarness.getState();
    Object.assign(state.configuration.config, {
      voice_scope_policy:"device_mapping", voice_unmapped_policy:"default_user",
      voice_default_user_id:"test-user", voice_device_mappings:{"device-kitchen":"unretained"},
    });
    localStorage.setItem("extended-openai-browser-harness-state-v3", JSON.stringify(state));
  });
  await page.goto(fixtureUrl("assistant/voice"));
  const dialog = panel.locator("#confirm-dialog");
  const writes = () => page.evaluate(() => browserHarness.calls.filter(call => call.section === "configuration" && call.action === "save"));
  await panel.getByRole("button", {name:"Remove", exact:true}).click();
  await panel.locator("#save-config").click();
  await expect(dialog).toContainText("Allow voice requests to use personal retained data?");
  await expect(dialog).toContainText("anyone speaking through that device");
  await panel.locator("#confirm-cancel").click();
  await expect(dialog).not.toBeVisible();
  expect(await writes()).toHaveLength(0);
  await panel.locator("#save-config").click();
  await acceptConfirmation(panel);
  await expect.poll(async () => (await writes()).map(call => call.config)).toEqual([
    {voice_device_mappings:{}},
  ]);
  await expect(panel.locator(".save-bar")).toHaveCount(0);

  await panel.locator("#config-voice_scope_policy").selectOption("unretained");
  await panel.locator("#save-config").click();
  await expect.poll(async () => (await writes()).at(-1)?.config).toEqual({voice_scope_policy:"unretained"});
  await expect(dialog).not.toBeVisible();
});

test("damaged General Settings selectors require an explicit repair", async ({page}) => {
  const url = fixtureUrl("assistant/conversation");
  await page.goto(url);
  await page.evaluate(() => {
    const state = browserHarness.getState();
    Object.assign(state.configuration.config, {
      conversation_continuity:null, context_truncate_strategy:"old_strategy", context_threshold:1000,
    });
    Object.assign(state.configuration.options, {
      conversation_continuity:[{value:"ha_default", label:"Home Assistant"}, {value:"device", label:"Device"}],
      context_truncate_strategy:[{value:"keep_recent", label:"Keep recent"}, {value:"clear", label:"Clear"}],
    });
    state.configuration.configuration_repair = {
      conversation_continuity:"must be a str", context_truncate_strategy:"unsupported value",
    };
    localStorage.setItem("extended-openai-browser-harness-state-v3", JSON.stringify(state));
  });
  await page.goto(url);
  const panel = page.locator("extended-openai-management-panel");
  const continuity = panel.locator("#config-conversation_continuity");
  const trimming = panel.locator("#config-context_truncate_strategy");
  for (const control of [continuity, trimming]) {
    await expect(control.locator("option:checked")).toHaveText("Invalid saved value");
    await expect(control.locator("option:checked")).toBeDisabled();
  }
  const preview = await panel.evaluate(async host => {
    const {readConfigurationPreview} = await import("/custom_components/extended_openai_conversation_responses/frontend/configuration-controls.js");
    return readConfigurationPreview(host);
  });
  expect(preview).not.toHaveProperty("conversation_continuity");
  expect(preview).not.toHaveProperty("context_truncate_strategy");

  const writes = () => page.evaluate(() => browserHarness.calls.filter(call => call.section === "configuration" && call.action === "save").map(call => call.config));
  await panel.locator("#config-context_threshold").fill("1100");
  await panel.locator("#save-config").click();
  await expect.poll(writes).toEqual([{context_threshold:1100}]);
  await expect(panel.locator("#save-config")).toHaveCount(0);
  await expect(continuity.locator("option:checked")).toHaveText("Invalid saved value");
  await expect(trimming.locator("option:checked")).toHaveText("Invalid saved value");
  await continuity.selectOption("ha_default");
  await trimming.selectOption("keep_recent");
  await panel.locator("#save-config").click();
  await expect.poll(writes).toEqual([
    {context_threshold:1100},
    {conversation_continuity:"ha_default", context_truncate_strategy:"keep_recent"},
  ]);
});

test("a legacy satellite assignment changes only after explicit conversion and save", async ({page}) => {
  await page.goto(fixtureUrl("assistant/basics"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator("#config-max_tokens")).toBeVisible();
  await panel.evaluate(async host => {
    const saved = browserHarness.getState().configuration;
    const callWS = host.hass.callWS.bind(host.hass);
    await callWS({
      type:"extended_openai_conversation_responses/management",
      section:"configuration", action:"save", entry_id:"entry-1", subentry_id:"agent-1",
      revision:saved.revision, title:saved.title,
      config:{voice_scope_policy:"device_mapping", voice_device_mappings:{"assist_satellite.kitchen":"shared"}},
    });
    host.hass.callWS = request => request.type === "config/entity_registry/list"
      ? Promise.resolve([{entity_id:"assist_satellite.kitchen", device_id:"device-kitchen"}])
      : callWS(request);
    host._invalidateAfterMutation(host._agentId, "configuration", "save");
    host._clearConfigDraft();
    await host._navigate("assistant", "voice");
  });
  const convert = panel.getByRole("button", {name:"Convert to device assignment"});
  const savedMappings = () => page.evaluate(() => browserHarness.getState().configuration.config.voice_device_mappings);
  await expect(convert).toBeVisible();
  await expect(panel.locator(".voice-assignment-warning")).toContainText("Legacy Assist satellite assignment");
  expect(await savedMappings()).toEqual({"assist_satellite.kitchen":"shared"});
  await expect(panel.locator(".save-bar")).toHaveCount(0);
  await convert.click();
  await expect(convert).toBeHidden();
  expect(await savedMappings()).toEqual({"assist_satellite.kitchen":"shared"});
  await panel.locator("#save-config").click();
  await expect.poll(savedMappings).toEqual({"device-kitchen":"shared"});
});

test("the Voice editor opens a damaged default owner and clears it only on save", async ({page}) => {
  await page.goto(fixtureUrl("assistant/voice"));
  const panel = page.locator("extended-openai-management-panel");
  await page.evaluate(() => {
    const state = browserHarness.getState();
    Object.assign(state.configuration.config, {
      voice_scope_policy:"default_user", voice_default_user_id:null, voice_device_mappings:null,
    });
    state.configuration.configuration_repair = {
      voice_default_user_id:"Must be a user ID or empty",
      voice_device_mappings:"Must map device IDs to scope owners",
    };
    localStorage.setItem("extended-openai-browser-harness-state-v3", JSON.stringify(state));
  });
  await page.goto(fixtureUrl("assistant/voice"));
  await expect(panel.getByText("Saved settings need repair")).toBeVisible();
  await expect(panel.locator("#voice-current-summary")).toContainText("no saved personal data");
  await panel.getByRole("button", {name:"Clear invalid saved default user"}).click();
  await panel.getByRole("button", {name:"Clear invalid saved assignments"}).click();
  expect(await page.evaluate(() => browserHarness.getState().configuration.config.voice_default_user_id)).toBeNull();
  expect(await page.evaluate(() => browserHarness.getState().configuration.config.voice_device_mappings)).toBeNull();
  await panel.locator("#save-config").click();
  await expect.poll(() => page.evaluate(() => browserHarness.calls.findLast(
    call => call.section === "configuration" && call.action === "save"
  )?.config)).toEqual({voice_default_user_id:"", voice_device_mappings:{}});
  await expect(panel.locator("#confirm-dialog")).not.toBeVisible();
});

test("renaming a bound Azure deployment keeps its explicit reasoning effort", async ({page}) => {
  await page.goto(fixtureUrl("assistant/model-responses"));
  const panel = page.locator("extended-openai-management-panel");
  await expect.poll(() => panel.evaluate(host => Boolean(host._modelCatalogData))).toBe(true);
  await panel.evaluate(async host => {
    const config = {chat_model:"production-luna", azure_model:"gpt-6-luna", reasoning_effort:"high"};
    const saved = await host._call("configuration", "save", {config, revision:host._configData.revision});
    const metadata = {reasoning:{supported:true, efforts:["low", "high"]}, recommended_profile:{reasoning_effort:"low"}};
    host._configData = {...saved, api_provider:"azure", model_capabilities:metadata};
    host._draft = structuredClone(saved.config);
    host._result = host._configData;
    host._modelCatalogData = {requested_model:"gpt-6-luna", requested_provider:"azure", model_capabilities:metadata};
    const call = host._hass.callWS.bind(host._hass);
    host._hass.callWS = message => message.type.endsWith("/model_catalog") && message.action === "lookup"
      ? Promise.resolve({model_metadata:metadata, model_capabilities:metadata}) : call(message);
    host._render();
  });
  const deployment = panel.locator('[data-config="chat_model"]');
  await expect(deployment).toHaveValue("production-luna");
  await deployment.fill("secondary-luna");
  await panel.locator('[data-config="api_mode"]').focus();
  await panel.locator("#save-config").click();
  await expect.poll(() => page.evaluate(() => browserHarness.getState().configuration.config.chat_model)).toBe("secondary-luna");
  expect(await page.evaluate(() => browserHarness.getState().configuration.config.reasoning_effort)).toBe("high");
});

test("a stale Azure binding does not determine OpenAI model options", async ({page}) => {
  await page.goto(fixtureUrl("assistant/model-responses"));
  const panel = page.locator("extended-openai-management-panel");
  await expect.poll(() => panel.evaluate(host => Boolean(host._modelCatalogData))).toBe(true);
  await panel.evaluate(async host => {
    const config = {chat_model:"gpt-5.2", azure_model:"gpt-5", reasoning_effort:"high"};
    const saved = await host._call("configuration", "save", {config, revision:host._configData.revision});
    const metadata = {reasoning:{supported:true, efforts:["low", "high"]}, recommended_profile:{reasoning_effort:"low"}};
    host._configData = {...saved, api_provider:"openai", model_capabilities:metadata};
    host._draft = structuredClone(saved.config);
    host._result = host._configData;
    host._modelCatalogData = {requested_model:"gpt-5.2", requested_provider:"openai", model_capabilities:metadata};
    const call = host._hass.callWS.bind(host._hass);
    window.openaiModelLookups = [];
    host._hass.callWS = message => {
      if (message.type.endsWith("/model_catalog") && message.action === "lookup") {
        window.openaiModelLookups.push(message.model);
        return Promise.resolve({model_metadata:metadata, model_capabilities:metadata});
      }
      return call(message);
    };
    host._render();
  });
  const model = panel.locator('[data-config="chat_model"]');
  await expect(model).toHaveValue("gpt-5.2");
  await model.fill("gpt-5.6");
  await panel.locator('[data-config="api_mode"]').focus();
  await expect.poll(() => page.evaluate(() => window.openaiModelLookups)).toEqual(["gpt-5.6"]);
  await expect.poll(() => panel.evaluate(host => host._draft.reasoning_effort)).toBe("low");
});
