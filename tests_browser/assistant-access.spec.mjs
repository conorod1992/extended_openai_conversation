import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

const panel = page => page.locator("extended-openai-management-panel");
const saved = page => page.evaluate(() => browserHarness.getState().configuration.config);
const writes = page => page.evaluate(() => browserHarness.calls.filter(c =>
  c.section === "configuration" && c.action === "save").map(c => c.config));

for (const theme of ["light", "dark"]) {
  test("Read-only assistant keeps drafts and explains access before each save in " + theme, async ({page}) => {
    const errors = trackPageErrors(page);
    const portrait = {width:320, height:568};
    await page.setViewportSize(portrait);
    const shared = theme === "light";
    const options = `&theme=${theme}&agents=2&shared_entry=${shared ? 1 : 0}`;
    await page.goto(fixtureUrl("assistant/basics", options));
    const host = panel(page);
    const toggle = host.getByRole("switch", {name:"Read-only assistant", exact:true});
    const save = host.locator("#save-config");
    const dialog = host.locator("#confirm-dialog");
    await expect(toggle).not.toBeChecked();
    await expect(toggle).toHaveAccessibleDescription(/Home Assistant can act before/);
    const bounds = await toggle.boundingBox();
    expect(Math.min(bounds.width, bounds.height)).toBeGreaterThanOrEqual(44);
    const baseline = await saved(page);
    await toggle.press("Space");
    await expect(toggle).toBeFocused();
    await expect(toggle).toHaveAccessibleDescription(/Exposed entity context is off/);
    await host.getByRole("button", {name:"Review device context"}).click();
    const context = host.getByRole("switch", {name:"Include exposed entity context"});
    await expect(context).toBeFocused();
    await expect(context).not.toBeChecked();
    await host.locator(".mobile-destinations summary").filter({hasText:"Navigate"}).click();
    await host.getByRole("link", {name:"General, has unsaved changes", exact:true}).click();
    await expect(toggle).toBeChecked();
    // Sample the opening task itself. A later ResizeObserver delivery can
    // hide an inaccessible first frame from auto-retrying assertions.
    await dialog.evaluate(element => {
      const onOpen = new MutationObserver(() => {
        if (!element.open) return;
        const body = element.querySelector(".dialog-body");
        window.firstDetails = {overflow:body.scrollHeight > body.clientHeight, tab:body.tabIndex};
        onOpen.disconnect();
      });
      onOpen.observe(element, {attributes:true, attributeFilter:["open"]});
    });
    await save.click();
    await expect(dialog).toContainText("Turn on read-only?");
    expect(await page.evaluate(() => window.firstDetails)).toEqual({overflow:true, tab:0});
    await expect(dialog).toContainText("Home Assistant can act first");
    await expect(dialog).toContainText("may reach your provider");
    await expect(dialog).toContainText("sentence triggers");
    await expect(dialog).toContainText("Pending Scheduled Actions");
    const details = dialog.getByRole("region", {name:"Confirmation details"});
    const cancel = dialog.getByRole("button", {name:"Cancel", exact:true});
    const confirm = dialog.getByRole("button", {name:"Save and turn on read-only"});
    await expect(confirm).not.toHaveClass(/danger/);
    await expect(cancel).toBeFocused();
    await expect(dialog).toHaveAccessibleDescription(/Jarvis.*Home Assistant can act first/);
    await expect(dialog.locator("#confirm-scope")).toBeInViewport({ratio:1});
    if (shared) {
      await expect(dialog).toContainText("choose this assistant’s conversation entity");
      await expect(dialog).toContainText("shared connection ID can reach a different assistant after reload");
    } else await expect(dialog).not.toContainText("shared connection ID");
    for (const viewport of [portrait, {width:568, height:320}, {width:320, height:256}]) {
      await page.setViewportSize(viewport);
      await expect(details).toHaveAttribute("tabindex", "0");
      await expect(cancel).toBeInViewport({ratio:1});
      await expect(confirm).toBeInViewport({ratio:1});
      expect(await dialog.evaluate(el => Math.max(el.scrollWidth - el.clientWidth, el.scrollHeight - el.clientHeight))).toBeLessThan(2);
      // Some engines report full visibility even when the dialog clips the bottom.
      for (const button of [cancel, confirm]) {
        expect(await button.evaluate(el => {
          const box = el.getBoundingClientRect();
          return box.height >= 44 && [box.top + 3, box.bottom - 3].every(y =>
            el.getRootNode().elementFromPoint(box.left + box.width / 2, y) === el);
        })).toBe(true);
      }
      await page.keyboard.press("Shift+Tab");
      await expect(details).toBeFocused();
      await page.keyboard.press("End");
      await expect.poll(() => details.evaluate(el => el.scrollHeight - el.clientHeight - el.scrollTop)).toBeLessThan(2);
      await page.keyboard.press("Tab");
      await expect(cancel).toBeFocused();
    }
    await page.setViewportSize({width:1280, height:780});
    await expect(details).not.toHaveAttribute("tabindex");
    await expect(dialog).toContainText("Jarvis");
    await cancel.press("Enter");
    expect(await writes(page)).toEqual([]);
    await expect(toggle).toBeChecked();
    await page.setViewportSize(portrait);
    await save.click();
    await expect(details).toHaveJSProperty("scrollTop", 0);
    await confirm.click();
    await expect.poll(() => writes(page)).toEqual([{read_only:true}]);
    expect(await saved(page)).toEqual({...baseline, read_only:true});
    await page.goto(fixtureUrl("capabilities/functions", options));
    await expect(host.locator("main .notice").filter({hasText:"Read-only assistant."})).toBeVisible();
    await expect(host.locator(".tools-surface")).toBeVisible();
    await page.goto(fixtureUrl("assistant/basics", options));
    await expect(toggle).toBeChecked();
    await toggle.press("Space");
    await save.click();
    await expect(dialog).toContainText("Turn off read-only?");
    await expect(dialog).not.toContainText("shared connection ID");
    await expect(dialog).toContainText("Saved permissions will apply again");
    await expect(host.locator("#confirm-accept")).toHaveClass(/danger/);
    await dialog.getByRole("button", {name:"Save and turn off read-only"}).click();
    await expect.poll(() => writes(page)).toEqual([{read_only:false}]);
    expect(await saved(page)).toEqual(baseline);
    await expectHarnessClean(page, errors);
  });
}


async function openPicker(page, theme = "light") {
  await page.setViewportSize({width:320, height:640});
  await page.goto(fixtureUrl("capabilities/functions", "&theme=" + theme));
  const host = panel(page);
  await expect(host.locator("#function-add")).toBeVisible();
  await host.evaluate(element => {
    const call = element.hass.callWS.bind(element.hass);
    const devices = ["kitchen","bedroom"].map(device_id => ({device_id, name:device_id + " satellite"}));
    window.discovery = {tools:[], unavailable_sources:[], preview_devices:devices, discovery:{registered_apis:0,disabled_mcp:1}};
    window.selections = [];
    window.available = (name, source = "Station") => ({
      name, source, description:"Test description", reference:{type:"ha_llm", source_type:"api", source_id:source, api_id:source, tool_name:name},
    });
    element.hass.callWS = async message => {
      if (message.section === "tools" && message.action === "ha_catalog") {
        if (window.failure) throw new Error("Offline fixture");
        const response = structuredClone(window.discovery);
        if (message.preview_device_id === "kitchen") await new Promise(resolve => {window.releaseKitchen = resolve;});
        return response;
      }
      if (message.section === "tools" && message.action === "ha_add") {
        window.selections.push(structuredClone(message));
        await new Promise(resolve => {window.releaseAdd = resolve;});
        throw Object.assign(new Error("Tool changed. Refresh tools."), {code:"invalid_request"});
      }
      return call(message);
    };
  });
  await host.locator("#function-add").press("Enter");
  await host.getByRole("menuitem", {name:/^Use a Home Assistant tool/}).press("Enter");
  return host.getByRole("dialog", {name:"Add Home Assistant tools"});
}

for (const theme of ["light", "dark"]) {
  test("Tool discovery explains incomplete results and preserves exact filtered choices in " + theme, async ({page}) => {
    const errors = trackPageErrors(page);
    const dialog = await openPicker(page, theme);
    const status = dialog.locator("[data-status]");
    const retry = dialog.getByRole("button", {name:"Refresh tools"});
    const search = dialog.getByRole("searchbox", {name:"Search Home Assistant tools"});
    const summary = dialog.locator("[data-summary]");
    const add = dialog.locator("[data-add]");
    await expect(status).toContainText("No tool sources are registered");
    await expect(status).toContainText("MCP integration is disabled");
    await expect(add).toBeDisabled();
    await page.evaluate(() => {
      const row = available("Kitchen", "MCP server");
      window.discovery.tools = [available("Alpha"), available("Saved"), row, available("Other")];
      window.discovery.tools[1].already_added = true;
      window.discovery.unavailable_sources = ["secret_id", "private_endpoint"];
      window.discovery.discovery = {registered_apis:4, denied_sources:1, invalid_tools:2, ambiguous_tools:2, withheld_commands:1, read_only:true};
    });
    await retry.press("Enter");
    for (const phrase of ["denied access", "server", "tool definition", "duplicate names", "Send delayed actions to Function Tools", "scheduling tool", "read-only"]) {
      await expect(status).toContainText(phrase);
    }
    await expect(dialog).not.toContainText(/secret_id|private_endpoint/);
    await expect(dialog.getByRole("checkbox", {name:/Saved/})).toBeDisabled();
    await dialog.getByRole("listbox", {name:"Filter by sources"}).selectOption("MCP server");
    await dialog.getByRole("button", {name:"Select all shown"}).press("Enter");
    await expect(add).toHaveText("Add 1 tool");
    await search.fill("missing");
    await expect(summary).toContainText("1 hidden by filters");
    await expect(dialog.locator("[data-tools]")).toContainText("Clear filters");
    await dialog.getByRole("button", {name:"Clear filters"}).press("Enter");
    await expect(search).toBeFocused();
    await dialog.getByRole("checkbox", {name:/Alpha/}).press("Space");
    await expect(summary).toContainText("2 selected");
    await page.evaluate(() => {
      const extra = available("A".repeat(220), "S".repeat(220));
      window.discovery.tools = [extra, ...window.discovery.tools.slice(1).reverse()];
    });
    await retry.click();
    await expect(dialog.getByRole("checkbox", {name:/Kitchen/})).toBeChecked();
    await expect(dialog.getByRole("checkbox", {name:/AAAA/})).not.toBeChecked();
    await expect(add).toBeDisabled();
    await expect(summary).toContainText("unavailable");
    await dialog.getByRole("button", {name:"Remove unavailable selections"}).click();
    await expect(add).toBeEnabled();
    await expect(add).toHaveText("Add 1 tool");
    expect(await dialog.evaluate(node => [node,node.querySelector(".dialog-body")].every(item => item.scrollWidth <= item.clientWidth + 1))).toBe(true);
    await add.press("Enter");
    await expect(add).toHaveText("Adding…");
    await expect(add).toBeDisabled();
    await expect(dialog.locator("[data-cancel]")).toBeDisabled();
    await page.keyboard.press("Escape");
    await expect(dialog).toBeVisible();
    await expect(panel(page).locator("#confirm-dialog")).not.toBeVisible();
    await page.evaluate(() => releaseAdd());
    await expect(status).toContainText("Tool changed");
    await expect(status).toBeFocused();
    await expect(add).toBeEnabled();
    await expect(dialog.getByRole("checkbox", {name:/Kitchen/})).toBeChecked();
    expect(await page.evaluate(() => selections.map(item => item.tools))).toEqual([[{
      type:"ha_llm", source_type:"api", source_id:"MCP server", api_id:"MCP server", tool_name:"Kitchen",
    }]]);
    await page.keyboard.press("Escape");
    const discard = panel(page).locator("#confirm-dialog");
    await expect(discard).toContainText("Discard unsaved changes?");
    await discard.locator("#confirm-accept").click();
    await expect(dialog).toHaveCount(0);
    await expect(panel(page).locator("#function-add")).toBeFocused();
    await expectHarnessClean(page, errors);
  });
}

test("Earlier device previews and failed refreshes cannot enable a stale selection", async ({page}) => {
  const errors = trackPageErrors(page);
  const dialog = await openPicker(page);
  const device = dialog.getByLabel("Preview device");
  const add = dialog.locator("[data-add]");
  const retry = dialog.getByRole("button", {name:"Refresh tools"});
  await expect(dialog).toContainText("No tool sources are registered");
  await page.evaluate(() => {
    window.discovery.tools = [available("Old")];
    window.discovery.discovery = {registered_apis:1};
  });
  await device.selectOption("kitchen");
  await expect.poll(() => page.evaluate(() => Boolean(window.releaseKitchen))).toBe(true);
  await page.evaluate(() => {window.discovery.tools = [available("Current")];});
  await device.selectOption("bedroom");
  const current = dialog.getByRole("checkbox", {name:/Current/});
  await current.check();
  await page.evaluate(() => releaseKitchen());
  await expect(current).toBeChecked();
  await expect(dialog.locator("[data-tools]")).not.toContainText("Old");
  await page.evaluate(() => {window.failure = true;});
  await retry.click();
  await expect(dialog).toContainText("Could not load tools");
  await expect(dialog).not.toContainText("No matching tools");
  await expect(add).toBeDisabled();
  await page.evaluate(() => {window.failure = false;});
  await retry.click();
  await expect(current).toBeChecked();
  await expect(add).toBeEnabled();
  await dialog.getByRole("button", {name:"Clear selection"}).click();
  await expect(add).toBeDisabled();
  expect(await page.evaluate(() => selections)).toEqual([]);
  await expectHarnessClean(page, errors);
});


async function changeAccess(host, enable) {
  const toggle = host.getByRole("switch", {name:"Read-only assistant", exact:true});
  await expect(toggle).toBeChecked({checked:!enable});
  await toggle.press("Space");
  await expect(toggle).toHaveAccessibleDescription(enable ? /Last confirmed off/ : /Last confirmed on/);
  await host.locator("#save-config").click();
  const confirm = enable ? "Save and turn on read-only" : "Save and turn off read-only";
  await host.getByRole("button", {name:confirm, exact:true}).click();
}

for (const enable of [true, false]) for (const committed of [true, false]) for (const phase of ["save", "refresh"]) {
  test(`Read-only ${enable ? "on" : "off"} · revert during ${phase} when a lost reply ${committed ? "followed" : "preceded"} persistence`, async ({page}) => {
    const errors = trackPageErrors(page);
    await page.setViewportSize({width:320, height:568});
    await page.goto(fixtureUrl("assistant/basics", enable ? "&theme=light" : "&theme=dark"));
    const host = panel(page);
    const toggle = host.getByRole("switch", {name:"Read-only assistant", exact:true});
    const save = host.locator("#save-config");
    if (!enable) {
      await changeAccess(host, true);
      await expect(save).toHaveCount(0);
    }
    await host.evaluate((element, persist) => {
      const call = element.hass.callWS.bind(element.hass);
      window.accessTest = {saves:[], reads:0};
      element.hass.callWS = async request => {
        const state = window.accessTest;
        if (request.section === "configuration" && request.action === "save") {
          state.saves.push(request.config);
          if (state.saves.length === 1) {
            if (persist) await call(request);
            await new Promise(resolve => { state.writeDone = resolve; });
            throw new Error("Disconnected during save");
          }
        }
        if (request.section === "configuration" && request.action === "get" && state.saves.length) {
          state.reads++;
          if (state.reads === 1) await new Promise(resolve => { state.readDone = resolve; });
        }
        return call(request);
      };
    }, committed);
    const revert = async () => {
      await toggle.press("Space");
      await expect(toggle).toBeChecked({checked:!enable});
    };
    await changeAccess(host, enable);
    await expect.poll(() => page.evaluate(() => Boolean(window.accessTest.writeDone))).toBe(true);
    if (phase === "save") await revert();
    await page.evaluate(() => window.accessTest.writeDone());
    await expect(toggle).toHaveAccessibleDescription(/Saved access is unconfirmed/);
    await expect(save).toHaveText("Refresh settings");
    await host.locator("[data-review=config]").click();
    await expect(save).toBeInViewport();
    await save.evaluate(button => { button.click(); button.click(); });
    await expect.poll(() => page.evaluate(() => Boolean(window.accessTest.readDone))).toBe(true);
    await expect(save).toBeDisabled();
    await expect(host.locator("#revert-config")).toBeDisabled();
    if (phase === "refresh") await revert();
    await page.setViewportSize({width:800, height:380});
    await page.setViewportSize({width:320, height:568});
    await page.evaluate(() => window.accessTest.readDone());
    await expect(toggle).not.toHaveAccessibleDescription(/Saved access is unconfirmed/);
    await expect(toggle).toBeChecked({checked:!enable});
    expect((await saved(page)).read_only).toBe(committed ? enable : !enable);
    expect(await page.evaluate(() => window.accessTest.reads)).toBe(1);
    expect(await page.evaluate(() => window.accessTest.saves)).toEqual([{read_only:enable}]);
    if (committed) {
      await expect(host.locator("#dirty-state")).toHaveText("Unsaved changes");
      await expect(toggle).toHaveAccessibleDescription(enable ? /Last confirmed on/ : /Last confirmed off/);
      await expect(save).toHaveText("Save changes");
      await save.click();
      const confirmation = enable ? "Save and turn off read-only" : "Save and turn on read-only";
      await host.getByRole("button", {name:confirmation, exact:true}).click();
      await expect(save).toHaveCount(0);
      expect(await page.evaluate(() => window.accessTest.saves)).toEqual([{read_only:enable}, {read_only:!enable}]);
    } else {
      await expect(save).toHaveCount(0);
      await expect(host.locator("[data-review=config]")).toBeHidden();
    }
    expect((await saved(page)).read_only).toBe(!enable);
    await expectHarnessClean(page, errors);
  });
}

for (const enable of [true, false]) {
  test(`Contradictory access receipt and damaged refresh never authorise another save · ${enable}`, async ({page}) => {
    const errors = trackPageErrors(page);
    await page.goto(fixtureUrl("assistant/basics"));
    const host = panel(page);
    const save = host.locator("#save-config");
    if (!enable) {
      await changeAccess(host, true);
      await expect(save).toHaveCount(0);
    }
    const before = (await writes(page)).length;
    await host.evaluate(element => {
      const call = element.hass.callWS.bind(element.hass);
      let reads = 0;
      element.hass.callWS = async request => {
        const receipt = await call(request);
        if (request.section !== "configuration") return receipt;
        const wrong = value => ({...receipt, config:{...receipt.config, read_only:value}});
        if (request.action === "save") return wrong(!request.config.read_only);
        if (request.action === "get" && !reads++) return wrong("false");
        return receipt;
      };
    });
    await changeAccess(host, enable);
    await expect(save).toHaveText("Refresh settings");
    const toast = host.locator("#toast");
    await expect(toast).toHaveClass(/visible/);
    await save.scrollIntoViewIfNeeded();
    const message = await toast.boundingBox();
    for (const control of [save, host.locator("#revert-config")]) {
      const box = await control.boundingBox();
      expect(box.height).toBeGreaterThanOrEqual(44);
      expect(message.y + message.height).toBeLessThanOrEqual(box.y);
    }
    await host.locator("#revert-config").click();
    await expect(host.locator("#revert-config")).toBeHidden();
    await expect(host.locator("#dirty-state")).toHaveText("Check saved settings");
    await expect(host.locator(".save-bar")).toContainText("without resending changes");
    await expect(save).toHaveText("Refresh settings");
    await save.click();
    await expect(host.locator("#toast")).toContainText("invalid assistant configuration");
    await expect(host.locator("#read-only-status")).toContainText("unconfirmed");
    await expect(save).toHaveText("Refresh settings");
    await save.click();
    await expect(save).toHaveCount(0);
    await expect(host.locator("#config-read_only")).toBeChecked({checked:enable});
    expect((await writes(page)).slice(before)).toEqual([{read_only:enable}]);
    await host.evaluate(element => element._navigate("capabilities", "functions"));
    await expect(host.locator(".tools-surface")).toBeVisible();
    await expect(host.locator("main [data-read-only]")).toHaveCount(enable ? 1 : 0);
    if (enable) await expect(host.locator("main [data-read-only]")).toBeVisible();
    await expectHarnessClean(page, errors);
  });
}
