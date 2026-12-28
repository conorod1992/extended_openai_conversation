import {expect, test} from "@playwright/test";
import {browserToolYaml, expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

test.beforeEach(async ({page}) => {
  // The browser fixture deliberately persists state in localStorage so other
  // suites can exercise reloads. These tests need an isolated baseline because
  // they intentionally validate/cancel/reopen the same Function Tool YAML.
  await page.addInitScript(() => localStorage.clear());
});

async function installFakeHaYamlEditor(page, {defineImmediately = true} = {}) {
  await page.addInitScript(({defineImmediately}) => {
    class FakeHaYamlEditor extends HTMLElement {
      constructor() {
        super();
        this._yaml = "";
        this.isValid = true;
        this.setValueCalls = 0;
      }

      setValue(value) {
        this.setValueCalls += 1;
        this.lastSetValue = structuredClone(value);
        this._yaml = JSON.stringify(value);
        const yaml = this._yaml;
        const code = {updateComplete:Promise.resolve(true), codemirror:{state:{doc:{toString:() => yaml}}}};
        // These suites drive native value-changed directly; the dedicated
        // readiness suite supplies real shadow DOM and delayed Lit updates.
        this.updateComplete = Promise.resolve(true);
        if (!this.shadowRoot) this.attachShadow({mode:"open"});
        let child = this.shadowRoot.querySelector("ha-code-editor");
        if (!child) { child = document.createElement("ha-code-editor"); this.shadowRoot.append(child); }
        child.updateComplete = code.updateComplete;
        child.codemirror = code.codemirror;
      }

      get yaml() {
        return this._yaml;
      }

      focus() {
        this.dataset.focused = "true";
      }

      setYamlForTest(value, isValid = true, errorMsg = "") {
        this._yaml = value;
        this.isValid = isValid;
        this.dispatchEvent(new CustomEvent("value-changed", {
          bubbles: true,
          composed: true,
          detail: {value: {}, isValid, errorMsg},
        }));
      }

      saveForTest() {
        this.dispatchEvent(new CustomEvent("editor-save", {bubbles: true, composed: true}));
      }
    }

    window.defineFakeHaYamlEditor = () => {
      if (!customElements.get("ha-yaml-editor")) customElements.define("ha-yaml-editor", FakeHaYamlEditor);
    };
    if (defineImmediately) window.defineFakeHaYamlEditor();
  }, {defineImmediately});
}

const toolSaveCalls = (page) => page.evaluate(() => window.browserHarness.calls.filter((call) => call.section === "tools" && call.action === "save"));
const waitForNativeStarter = async (nativeEditor) => {
  await expect(nativeEditor).toBeVisible();
  await expect.poll(() => nativeEditor.evaluate((element) => element.lastSetValue?.spec?.name)).toBe("browser_tool");
};
const nativeDescription = async nativeEditor => {
  await expect(nativeEditor).toBeVisible();
  return nativeEditor.evaluate(element => element.lastSetValue?.spec?.description);
};

test("Function Tool YAML uses the Home Assistant editor when it is registered", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  await installFakeHaYamlEditor(page);

  await page.goto(fixtureUrl("capabilities/functions"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByRole("heading", {name: "Function Tools & Groups", exact: true})).toBeVisible();
  await panel.locator("#function-add").click();
  await panel.locator("#add-tool").click();

  const dialog = panel.locator("#tool-dialog");
  const nativeEditor = panel.locator("#tool-yaml-native");
  const fallback = panel.locator("#tool-yaml");
  await expect(dialog).toHaveJSProperty("open", true);
  await expect(nativeEditor).toBeVisible();
  await expect(fallback).toBeHidden();
  await expect(nativeEditor).toHaveAttribute("in-dialog", "");
  await waitForNativeStarter(nativeEditor);

  const yaml = browserToolYaml("Native Home Assistant YAML editor");
  await nativeEditor.evaluate((element, value) => element.setYamlForTest(value), yaml);
  await expect(panel.locator("#tool-error")).toContainText("YAML changed");

  await nativeEditor.evaluate((element) => element.saveForTest());
  const card = panel.locator(".tool-card").filter({hasText: "browser_tool"});
  await expect(card).toContainText("Native Home Assistant YAML editor");

  await card.locator(".edit-tool").click();
  await expect(nativeEditor).toBeVisible();
  await expect(fallback).toBeHidden();
  await expect.poll(() => nativeEditor.evaluate((element) => element.lastSetValue?.spec?.name)).toBe("browser_tool");
  await expect(nativeEditor).toHaveJSProperty("inDialog", true);

  await panel.locator("#tool-cancel").click();
  for (const scalar of ["2026-10-17", "!!binary SGVsbG8="]) {
    const typedYaml = `spec:\n  name: browser_tool\n  description: Typed YAML preservation\n  parameters:\n    type: object\n    properties: {}\nfunction:\n  type: script\n  variables:\n    marker: ${scalar}\n  sequence: []\n`;
    await panel.evaluate((element, source) => {
      const originalCall = element._call.bind(element);
      element._call = async (section, action, payload) => {
        if (section === "tools" && action === "serialize") return {yaml: source};
        if (section === "tools" && action === "validate_yaml") return {valid: true, config: {
          spec: {name: "browser_tool"}, function: {type: "script", variables: {
            marker: {__eoai_management_yaml_v1__: "typed scalar"},
          }, sequence: []},
        }};
        if (section === "tools" && action === "save") window.typedSavedYaml = payload.yaml;
        return originalCall(section, action, payload);
      };
    }, typedYaml);
    await card.locator(".edit-tool").click();
    await expect(fallback).toBeVisible();
    await expect(nativeEditor).toBeHidden();
    await expect(fallback).toHaveValue(typedYaml);
    const edited = `${typedYaml}# harmless edit\n`;
    await fallback.fill(edited);
    await panel.locator("#tool-save").click();
    await expect(dialog).toBeHidden();
    expect(await page.evaluate(() => window.typedSavedYaml)).toBe(edited);
    expect(edited).not.toContain("__eoai_management_yaml_v1__");
  }

  await expectHarnessClean(page, pageErrors);
});

test("Function Tool YAML activates after Home Assistant defines the editor late", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  await installFakeHaYamlEditor(page, {defineImmediately: false});

  await page.goto(fixtureUrl("capabilities/functions"));
  const panel = page.locator("extended-openai-management-panel");
  await panel.locator("#function-add").click();
  await panel.locator("#add-tool").click();
  const nativeEditor = panel.locator("#tool-yaml-native");
  const fallback = panel.locator("#tool-yaml");

  await expect(fallback).toBeVisible();
  await expect(nativeEditor).toBeHidden();
  await page.evaluate(() => window.defineFakeHaYamlEditor());
  await expect(nativeEditor).toBeVisible();
  await expect(fallback).toBeHidden();
  await waitForNativeStarter(nativeEditor);

  await nativeEditor.evaluate((element, value) => element.setYamlForTest(value), browserToolYaml("Late native registration"));
  await panel.locator("#tool-save").click();
  await expect(panel.locator(".tool-card").filter({hasText: "browser_tool"})).toContainText("Late native registration");
  await expectHarnessClean(page, pageErrors);
});

test("late native registration cannot replace a user-selected fallback draft", async ({page}) => {
  const errors = trackPageErrors(page);
  await installFakeHaYamlEditor(page, {defineImmediately:false});
  await page.goto(fixtureUrl("capabilities/functions"));
  const panel = page.locator("extended-openai-management-panel");
  await panel.locator("#function-add").click();
  await panel.locator("#add-tool").click();
  const fallback = panel.locator("#tool-yaml");
  await expect(panel.locator("#tool-save")).toBeEnabled();
  await fallback.click();
  await fallback.press("ControlOrMeta+A");
  await page.evaluate(() => window.defineFakeHaYamlEditor());
  const yaml = browserToolYaml("Selected fallback survives late registration");
  await page.keyboard.insertText(yaml);
  await expect(fallback).toBeVisible();
  await expect(fallback).toHaveValue(yaml);
  await panel.locator("#tool-save").click();
  await expect(panel.locator("#tool-dialog")).not.toHaveJSProperty("open", true);
  expect(await page.evaluate(() => window.browserHarness.getState().toolYamls.browser_tool)).toBe(yaml);
  await expectHarnessClean(page, errors);
});

test("built-in Function Tool presets replace the raw YAML bridge and refresh the native editor", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  await installFakeHaYamlEditor(page);

  await page.goto(fixtureUrl("capabilities/functions"));
  const panel = page.locator("extended-openai-management-panel");
  const presetYaml = browserToolYaml("Native built-in preset");
  await panel.evaluate((element, yaml) => {
    const originalCall = element._call.bind(element);
    element._call = async (section, action, payload) => {
      if (section === "tools" && action === "built_in_catalog") {
        return {functions: [{implementation: "native_test_preset", label: "Native test preset", yaml, already_configured: false}]};
      }
      return originalCall(section, action, payload);
    };
  }, presetYaml);

  await panel.locator("#function-add").click();
  await panel.locator("#add-tool").click();
  const nativeEditor = panel.locator("#tool-yaml-native");
  await waitForNativeStarter(nativeEditor);
  await panel.locator("#built-in-function").selectOption("native_test_preset");
  await expect.poll(() => nativeDescription(nativeEditor)).toBe("Native built-in preset");
  await expect(panel.locator("#tool-error")).toHaveClass(/valid/);

  await panel.locator("#tool-save").click();
  await expect(panel.locator(".tool-card").filter({hasText: "browser_tool"})).toContainText("Native built-in preset");
  await expectHarnessClean(page, pageErrors);
});

test("native YAML validation errors are surfaced and a valid edit can recover and save", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  await installFakeHaYamlEditor(page);

  await page.goto(fixtureUrl("capabilities/functions"));
  const panel = page.locator("extended-openai-management-panel");
  await panel.locator("#function-add").click();
  await panel.locator("#add-tool").click();
  const nativeEditor = panel.locator("#tool-yaml-native");
  const status = panel.locator("#tool-error");
  await waitForNativeStarter(nativeEditor);

  await nativeEditor.evaluate((element) => element.setYamlForTest("spec:\n  description: broken", false, "Missing required spec.name"));
  await expect(status).toHaveClass(/invalid/);
  await expect(status).toContainText("Missing required spec.name");
  expect(await toolSaveCalls(page)).toHaveLength(0);

  await nativeEditor.evaluate((element, value) => element.setYamlForTest(value), browserToolYaml("Recovered from invalid YAML"));
  await expect(status).toContainText("YAML changed");
  await panel.locator("#tool-save").click();
  await expect(panel.locator(".tool-card").filter({hasText: "browser_tool"})).toContainText("Recovered from invalid YAML");
  expect(await toolSaveCalls(page)).toHaveLength(1);
  await expectHarnessClean(page, pageErrors);
});

test("native editor save shortcut respects dialog lifecycle and cancelled YAML is not persisted", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  await installFakeHaYamlEditor(page);

  await page.goto(fixtureUrl("capabilities/functions"));
  const panel = page.locator("extended-openai-management-panel");
  await panel.locator("#function-add").click();
  await panel.locator("#add-tool").click();
  let nativeEditor = panel.locator("#tool-yaml-native");
  await waitForNativeStarter(nativeEditor);
  await nativeEditor.evaluate((element, value) => element.setYamlForTest(value), browserToolYaml("First shortcut save"));
  await nativeEditor.evaluate((element) => element.saveForTest());
  await expect(panel.locator(".tool-card").filter({hasText: "browser_tool"})).toContainText("First shortcut save");
  expect(await toolSaveCalls(page)).toHaveLength(1);

  await panel.locator(".tool-card").filter({hasText: "browser_tool"}).locator(".edit-tool").click();
  nativeEditor = panel.locator("#tool-yaml-native");
  await expect.poll(() => nativeDescription(nativeEditor)).toBe("First shortcut save");
  await nativeEditor.evaluate((element, value) => element.setYamlForTest(value), browserToolYaml("Cancelled shortcut edit"));
  await panel.locator("#tool-cancel").click();
  await nativeEditor.evaluate((element) => element.saveForTest());
  expect(await toolSaveCalls(page)).toHaveLength(1);

  await panel.locator(".tool-card").filter({hasText: "browser_tool"}).locator(".edit-tool").click();
  nativeEditor = panel.locator("#tool-yaml-native");
  await expect.poll(() => nativeDescription(nativeEditor)).toBe("First shortcut save");
  await nativeEditor.evaluate((element, value) => element.setYamlForTest(value), browserToolYaml("Second shortcut save"));
  await nativeEditor.evaluate((element) => element.saveForTest());
  await expect(panel.locator(".tool-card").filter({hasText: "browser_tool"})).toContainText("Second shortcut save");
  expect(await toolSaveCalls(page)).toHaveLength(2);
  await expectHarnessClean(page, pageErrors);
});

test("Function Tool YAML falls back to the textarea if native editor initialisation fails", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  await installFakeHaYamlEditor(page);

  await page.goto(fixtureUrl("capabilities/functions"));
  const panel = page.locator("extended-openai-management-panel");
  await panel.evaluate((element) => {
    const originalCall = element._call.bind(element);
    let failOnce = true;
    element._call = async (section, action, payload) => {
      if (failOnce && section === "tools" && action === "validate_yaml") {
        failOnce = false;
        throw new Error("Native editor initialisation fixture failure");
      }
      return originalCall(section, action, payload);
    };
  });
  await panel.locator("#function-add").click();
  await panel.locator("#add-tool").click();

  await expect(panel.locator("#tool-yaml-native")).toBeHidden();
  const fallback = panel.locator("#tool-yaml");
  await expect(fallback).toBeVisible();
  await expect(panel.locator("#tool-error")).toContainText("Edit the YAML");
  await fallback.fill(browserToolYaml("Fallback after native init failure"));
  await panel.locator("#tool-save").click();
  await expect(panel.locator(".tool-card").filter({hasText: "browser_tool"})).toContainText("Fallback after native init failure");
  await expectHarnessClean(page, pageErrors);
});

test("Function Tool YAML keeps the textarea fallback when the HA editor is unavailable", async ({page}) => {
  const pageErrors = trackPageErrors(page);
  await page.goto(fixtureUrl("capabilities/functions"));
  const panel = page.locator("extended-openai-management-panel");
  await panel.locator("#function-add").click();
  await panel.locator("#add-tool").click();

  await expect(panel.locator("#tool-yaml-native")).toBeHidden();
  const fallback = panel.locator("#tool-yaml");
  await expect(fallback).toBeVisible();
  await expect(panel.locator("#tool-error")).toContainText("Edit the YAML");
  await fallback.fill(browserToolYaml("Textarea fallback"));
  await panel.locator("#tool-save").click();
  await expect(panel.locator(".tool-card").filter({hasText: "browser_tool"})).toContainText("Textarea fallback");

  await expectHarnessClean(page, pageErrors);
});


test("Automation writes are explained in the preset, saved card and switch even after renaming", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.setViewportSize({width:320,height:800});
  await page.goto(fixtureUrl("capabilities/functions","&theme=dark"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator("#function-add")).toBeVisible();
  await panel.evaluate(host => {
    const call = host._call.bind(host);
    const yaml = "spec:\n  name: plan_lights\n  description: Plan lights\n  parameters:\n    type: object\n    properties: {}\nfunction:\n  type: native\n  name: add_automation\n";
    const implementation = {type:"native", name:"add_automation"};
    host._call = async (section, action, payload) => {
      if (section !== "tools") return call(section, action, payload);
      if (action === "built_in_catalog") return {functions:[
        {implementation:implementation.name, label:"Add automation", yaml, already_configured:false},
      ]};
      const response = await call(section, action, payload);
      if (action === "validate_yaml" && response.config?.spec?.name === "plan_lights") {
        response.config.function = implementation;
      }
      for (const tool of response.functions || []) {
        if (tool.spec?.name === "plan_lights") tool.function = implementation;
      }
      return response;
    };
  });
  const warning = /Admins.*automations\.yaml.*Avoid editing it elsewhere/;
  await panel.locator("#function-add").click();
  await panel.locator("#add-tool").click();
  await panel.locator("#built-in-function").selectOption("add_automation");
  await expect(panel.locator("#tool-error")).toContainText(warning);
  await expect(panel.locator("#tool-error")).toBeInViewport();
  await panel.locator("#tool-save").click();
  const card = panel.locator('[data-tool-key="plan_lights"]');
  await expect(card).toContainText(warning);
  const control = card.getByRole("switch", {name:"Enable plan_lights", exact:true});
  await expect(control).toHaveAccessibleDescription(warning);
  await control.press("Space");
  await expect(control).not.toBeChecked();
  await expect(control).toBeEnabled();
  await expect(control).toHaveAccessibleDescription(warning);
  for (const zoom of ["100%", "200%"]) {
    await page.evaluate(value=>document.documentElement.style.fontSize=value, zoom);
    expect(await page.evaluate(()=>document.documentElement.scrollWidth-window.innerWidth)).toBeLessThan(2);
    expect(await card.evaluate(node=>node.scrollWidth-node.clientWidth)).toBeLessThan(2);
    for (const field of [control,card.getByRole("combobox"),card.getByRole("button",{name:"Delete",exact:true})]) {
      await field.focus();
      await expect(field).toBeFocused();
      await expect(field).toBeInViewport();
    }
  }
  await page.evaluate(()=>document.documentElement.style.fontSize="");
  await card.getByRole("button", {name:"Edit",exact:true}).click();
  await expect(panel.locator("#tool-error")).toContainText(warning);
  await panel.locator("#tool-cancel").click();
  await panel.locator("#function-add").click();
  await panel.locator("#add-tool-yaml").click();
  await expect(panel.locator("#tool-error")).toHaveText("Edit the YAML, then save the function.");
  await expectHarnessClean(page, errors);
});
