import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

test("Request Rule creation is disabled by default and discloses shared satellite access on mobile", async ({page}) => {
  const diagnostics = trackPageErrors(page);
  await page.setViewportSize({width: 390, height: 844});
  await page.goto(fixtureUrl("capabilities/home-assistant"));
  const panel = page.locator("extended-openai-management-panel");
  const policy = panel.getByLabel("Who can create Request Rules?", {exact: true});
  const mode = panel.getByLabel("Creation mode", {exact: true});
  const guest = panel.locator("#config-shortcut_creation_in_guest_mode");
  const disclosure = panel.getByText("Anyone speaking to a shared satellite using this assistant can create Request Rules.");
  await expect(mode).toHaveValue("disabled");
  await expect(panel.getByRole("heading", {name:"Request Rule creation"})).toBeVisible();
  await expect(policy).toBeHidden();
  await expect(guest).toBeHidden();
  await expect(guest).toBeDisabled();
  await expect(guest).not.toBeChecked();
  await expect(disclosure).toBeHidden();
  await mode.press("End");
  await expect(mode).toHaveValue("proactive");
  await expect(mode).toHaveAccessibleDescription(/occasionally suggest/);
  await expect(policy).toHaveValue("admins");
  await policy.focus();
  await policy.press("End");
  await expect(policy).toHaveValue("anyone");
  await expect(disclosure).toBeVisible();
  await expect(guest).toBeEnabled();
  await guest.focus();
  await guest.press("Space");
  await expect(guest).toBeChecked();
  const section = panel.locator("[data-shortcut-settings]");
  expect(await section.evaluate((node) => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1);
  await panel.getByRole("button", {name: "Save changes", exact: true}).click();
  const confirm = panel.locator("#confirm-dialog");
  await expect(confirm).toContainText("shared satellites");
  await expect(confirm).toContainText("Creation is also allowed during Guest Mode");
  await expect(confirm).toContainText("Guest Mode tool and device limits");
  await confirm.getByRole("button", {name: "Save permissions"}).press("Enter");
  await expect.poll(() => page.evaluate(() => browserHarness.calls
    .findLast((call) => call.section === "configuration" && call.action === "save")?.config))
    .toMatchObject({shortcut_creation_mode: "proactive", shortcut_creation: "anyone", shortcut_creation_in_guest_mode: true});
  await expectHarnessClean(page, diagnostics);
});

test("selected shortcut creators use Home Assistant IDs and the existing Save", async ({page}) => {
  await page.addInitScript(() => {
    if (!customElements.get("ha-user-picker")) {
      customElements.define("ha-user-picker", class extends HTMLElement {});
    }
  });
  await page.goto(fixtureUrl("capabilities/home-assistant"));
  const panel = page.locator("extended-openai-management-panel");
  const policy = panel.getByLabel("Who can create Request Rules?", {exact: true});
  await panel.locator("#config-shortcut_creation_mode").selectOption("on_request");
  await expect(policy).toHaveValue("admins");
  await page.evaluate(() => {
    const hass = browserHarness.hass;
    const call = hass.callWS.bind(hass);
    hass.callWS = (message) => message.type === "config/auth/list"
      ? Promise.resolve([{id: "shortcut-user-a", name: "Alex"}, {id: "shortcut-user-b", name: "Blake"}])
      : call(message);
  });
  await policy.selectOption("selected");
  const picker = panel.locator("#shortcut-user-picker");
  await expect(picker).toHaveJSProperty("disabled", false);
  for (const id of ["shortcut-user-a", "shortcut-user-b"]) {
    await picker.evaluate((element, value) => {
      element.dispatchEvent(new CustomEvent("value-changed", {detail: {value}, bubbles: true}));
    }, id);
  }
  await expect(panel.getByRole("list", {name: "Selected Request Rule creators"}).getByRole("listitem")).toHaveCount(2);
  await panel.getByRole("button", {name: "Remove Alex"}).click();
  await panel.getByRole("button", {name: "Save changes", exact: true}).click();
  await expect(panel.locator("#confirm-dialog")).toContainText("Selected signed-in users (1)");
  await expect(panel.locator("#confirm-dialog")).toContainText("1 account added");
  await panel.getByRole("button", {name: "Save permissions"}).click();
  await expect.poll(() => page.evaluate(() => browserHarness.getState().configuration.config))
    .toMatchObject({shortcut_creation_mode: "on_request", shortcut_creation: "selected", shortcut_creators: ["shortcut-user-b"]});
});

for (const persisted of [false, true]) {
  test("Permission recovery reads without replaying an unconfirmed save, committed=" + persisted, async ({page}) => {
    const errors = trackPageErrors(page);
    await page.setViewportSize({width:390, height:844});
    await page.goto(fixtureUrl("assistant/basics", "&bundle=1&agents=2"));
    const panel = page.locator("extended-openai-management-panel");
    const camera = panel.locator("#config-camera_inspection");
    await camera.press("Space");
    await panel.evaluate((host, persisted) => {
      const call = host.hass.callWS.bind(host.hass);
      window.permissionSaves = 0;
      host.hass.callWS = async request => {
        if (request.section === "configuration" && request.action === "save") {
          window.permissionSaves++;
          if (persisted) await call(request);
          throw new Error("Lost response");
        }
        return call(request);
      };
    }, persisted);
    const save = panel.locator("#save-config");
    await save.press("Enter");
    await panel.locator("#confirm-accept").press("Enter");
    await expect(panel.locator("#toast")).toContainText(/unconfirmed.*Jarvis.*Refresh settings.*without resending/i);
    await expect(camera).toBeChecked();
    await panel.getByRole("button", {name:"Refresh settings", exact:true}).press("Enter");
    await expect(panel.locator("#toast")).toContainText("Configuration refreshed");
    await expect(camera).toBeChecked();
    expect(await page.evaluate(() => window.permissionSaves)).toBe(1);
    expect(await panel.evaluate(host => !!host._configData.config.camera_inspection)).toBe(persisted);
    expect(await panel.evaluate(host => !!host._configDirty)).toBe(!persisted);
    await expectHarnessClean(page, errors);
  });
}

for (const width of [320, 1280]) {
  test("Camera route and permission review follow the shared draft at " + width, async ({page}) => {
    const errors = trackPageErrors(page);
    await page.setViewportSize({width, height: 760});
    await page.goto(fixtureUrl("assistant/basics", "&bundle=1&agents=2"));
    const panel = page.locator("extended-openai-management-panel");
    const camera = panel.locator("#config-camera_inspection");
    await expect(camera).toBeVisible();
    await panel.evaluate(el => {
      el._configurationGuidanceAgentId = el._agentId;
      el._configurationGuidance = {camera_models:["gpt-6.1-terra"], effective_api_mode:"responses"};
    });
    await expect(camera).toHaveAccessibleDescription(/send one still/);
    await camera.press("Space");
    await expect(camera).toBeChecked();
    await expect(camera).toHaveAccessibleDescription(/send one still.*Inactive for this model/);
    const guidance = panel.locator("#camera-guidance");
    await expect(guidance).toContainText("Guest Mode");
    await guidance.getByRole("button", {name:"Review model"}).press("Enter");
    await expect(panel.locator("#config-chat_model")).toBeFocused();
    await panel.evaluate(el => el._navigate("capabilities", "home-assistant"));
    await panel.locator("#config-shortcut_creation_mode").selectOption("on_request");
    await panel.locator("#config-shortcut_creation").press("End");
    await panel.locator("#config-shortcut_creation_in_guest_mode").press("Space");
    await panel.evaluate(el => el._navigate("assistant", "prompt-context"));
    await expect(panel.locator("[data-config=prompt]")).toBeVisible();
    const writes = () => page.evaluate(() => browserHarness.calls
      .filter(call => call.section === "configuration" && call.action === "save"));
    const save = panel.locator("#save-config");
    await save.press("Enter");
    const dialog = panel.locator("#confirm-dialog");
    await expect(dialog).toHaveAccessibleDescription(
      /^Assistant: Jarvis.*Assist camera.*OpenAI.*off during Guest Mode.*shared satellites.*create Request Rules.*allowed during Guest Mode/
    );
    await expect(dialog.locator("#confirm-scope")).toBeInViewport({ratio:1});
    expect(await dialog.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1);
    await panel.locator("#confirm-cancel").press("Enter");
    await expect(save).toBeFocused();
    expect(await writes()).toHaveLength(0);
    await save.press("Enter");
    await expect(dialog).toBeVisible();
    await panel.evaluate(el => { el._configData.revision = "changed"; });
    await panel.locator("#confirm-accept").press("Enter");
    await expect(dialog).not.toBeVisible();
    expect(await writes()).toHaveLength(0);
    expect(await panel.evaluate(el => el._draft.camera_inspection)).toBe(true);
    await expectHarnessClean(page, errors);
  });
}


for (const bundled of [false, true]) {
  test("Keyboard search finds the controlling shortcut policy without granting access, bundled=" + bundled, async ({page}) => {
    const errors = trackPageErrors(page);
    // The HA host itself does not delegate focus to its keyboard control.
    await page.addInitScript(() => customElements.define("ha-user-picker", class extends HTMLElement {
      constructor() {
        super();
        this.attachShadow({mode:"open"}).innerHTML = "<button>Choose</button>";
      }
    }));
    await page.setViewportSize({width:bundled ? 375 : 1280, height:800});
    await page.goto(fixtureUrl("overview", bundled ? "&bundle=1" : ""));
    const panel = page.locator("extended-openai-management-panel");
    const search = panel.locator("#settings-search");
    const revealSearch = async () => {
      if (bundled && !await search.isVisible()) await panel.locator(".mobile-search-toggle").press("Enter");
    };
    await revealSearch();
    await expect(search).toBeVisible();
    await page.evaluate(() => {
      const hass = browserHarness.hass, call = hass.callWS.bind(hass);
      hass.callWS = message => {
        if (message.type === "config/auth/list") return Promise.resolve([{id:"a", name:"Alex"}]);
        if (message.action === "live_metadata" && message.metadata_keys.includes("local_handling")) {
          return new Promise((resolve, reject) => {
            window.finishCommands = fail => {
              window.finishCommands = null;
              if (fail) reject(new Error("Unavailable"));
              else resolve({local_handling:{supported:true, intents:[{intent:"HassTurnOn", label:"Turn on"}], pipeline_conflicts:[]}});
            };
          });
        }
        return call(message);
      };
    });
    const findCreators = async () => {
      await revealSearch();
      await search.fill("Selected Request Rule creators");
      await panel.locator(".settings-result").filter({hasText:"Selected Request Rule creators"}).first().press("Enter");
      await page.waitForFunction(() => !!window.finishCommands);
    };
    const finish = async fail => {
      await page.evaluate(value => window.finishCommands(value), fail);
      await expect(panel.locator(fail ? "#retry-local-handling" : '[data-local-intent-exclusion][value="HassTurnOn"]')).toHaveCount(1);
    };
    await findCreators();
    const policy = panel.getByLabel("Who can create Request Rules?", {exact:true});
    const mode = panel.locator("#config-shortcut_creation_mode");
    await expect(mode).toBeFocused();
    await finish(bundled);
    await expect(mode).toBeFocused();
    await expect(mode).toBeInViewport();
    await expect(mode).toHaveValue("disabled");
    await expect(panel.locator("#shortcut-user-picker")).toBeHidden();
    expect(await panel.evaluate(host => !!host._configDirty)).toBe(false);

    await mode.selectOption("on_request");
    await policy.selectOption("selected");
    await findCreators();
    const label = panel.locator("#shortcut-picker-label");
    await expect(label).toBeFocused();
    await finish(!bundled);
    await expect(label).toBeFocused();
    await expect(panel.locator("#shortcut-user-picker")).toHaveJSProperty("disabled", false);
    await page.keyboard.press("Tab");
    await expect(panel.getByRole("button", {name:"Choose", exact:true})).toBeFocused();
    // A user may already be inside HA's picker before the list arrives.
    // Return to its label if that native control has to be replaced.
    await findCreators();
    await expect(label).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(panel.getByRole("button", {name:"Choose", exact:true})).toBeFocused();
    await finish(bundled);
    await expect(label).toBeFocused();
    await findCreators();
    await expect(label).toBeFocused();
    await revealSearch();
    await search.focus();
    await finish(!bundled);
    await expect(search).toBeFocused();
    await expectHarnessClean(page, errors);
  });
}

for (const bundled of [false, true]) {
  test("Disabling rule creation preserves the audience and saves repeat independently, bundle=" + bundled, async ({page}) => {
    const errors = trackPageErrors(page);
    await page.goto(fixtureUrl("capabilities/home-assistant", bundled ? "&bundle=1" : ""));
    const panel = page.locator("extended-openai-management-panel");
    const mode = panel.getByLabel("Creation mode", {exact:true});
    const policy = panel.getByLabel("Who can create Request Rules?", {exact:true});
    const guest = panel.locator("#config-shortcut_creation_in_guest_mode");
    const repeat = panel.locator("#config-repeat_last_response");
    const save = panel.getByRole("button", {name:"Save changes", exact:true});
    const config = () => page.evaluate(() => browserHarness.getState().configuration.config);
    await expect(repeat).toBeChecked();
    await mode.selectOption("on_request");
    await policy.selectOption("anyone");
    await guest.press("Space");
    await save.click();
    await panel.getByRole("button", {name:"Save permissions"}).click();
    await expect.poll(config).toMatchObject({shortcut_creation_mode:"on_request", shortcut_creation:"anyone", shortcut_creation_in_guest_mode:true});
    await mode.selectOption("disabled");
    await expect(policy).toBeHidden();
    await expect(guest).toBeHidden();
    await repeat.press("Space");
    await save.click();
    await expect.poll(config).toMatchObject({
      shortcut_creation_mode:"disabled", shortcut_creation:"anyone", shortcut_creation_in_guest_mode:true, repeat_last_response:false,
    });
    await expect(repeat).not.toBeChecked();
    await expect(policy).toBeHidden();
    await mode.selectOption("proactive");
    await expect(policy).toHaveValue("anyone");
    await expect(guest).toBeChecked();
    await save.click();
    await expect(panel.locator("#confirm-dialog")).toContainText("shared satellites");
    await panel.getByRole("button", {name:"Save permissions"}).click();
    await expect.poll(config).toMatchObject({shortcut_creation_mode:"proactive", repeat_last_response:false});
    await expectHarnessClean(page, errors);
  });
}


test("Unverified Request Rule permissions prompt a restart check without replaying the save", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.setViewportSize({width:390, height:844});
  await page.goto(fixtureUrl("capabilities/home-assistant", "&agents=2"));
  const panel = page.locator("extended-openai-management-panel");
  await panel.getByLabel("Creation mode", {exact:true}).press("End");
  const audience = panel.getByLabel("Who can create Request Rules?", {exact:true});
  await audience.press("End");
  await expect(audience).toHaveValue("anyone");
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    window.permissionSaves = 0;
    host.hass.callWS = async request => {
      if (request.section === "configuration" && request.action === "save") {
        window.permissionSaves++;
        throw {code:"eoai_mutation_uncertain", message:"Could not verify the saved configuration or its rollback."};
      }
      return call(request);
    };
  });

  const save = panel.locator("#save-config");
  await save.press("Enter");
  await panel.locator("#confirm-accept").press("Enter");
  const toast = panel.locator("#toast");
  await expect(toast).toContainText(/unconfirmed.*Jarvis.*Refresh settings.*current.*without resending.*after Home Assistant restarts/i);
  await expect(toast).toBeInViewport({ratio:1});
  expect(await toast.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1);
  await panel.getByRole("button", {name:"Refresh settings", exact:true}).press("Enter");
  await expect(toast).toContainText("Configuration refreshed");
  await expect(audience).toHaveValue("anyone");
  expect(await panel.evaluate(host => !!host._configDirty)).toBe(true);
  await expect(panel.locator("#dirty-state")).toHaveText("Unsaved changes");
  await expect(save).toHaveAccessibleName("Save changes");
  await panel.getByRole("button", {name:"Discard changes", exact:true}).press("Enter");
  await expect(panel.getByLabel("Creation mode", {exact:true})).toHaveValue("disabled");
  await expect(audience).toBeHidden();
  await expect(save).toBeHidden();
  expect(await page.evaluate(() => window.permissionSaves)).toBe(1);
  await expectHarnessClean(page, errors);
});
