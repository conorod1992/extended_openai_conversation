import {expect, test} from "@playwright/test";
import {rm} from "node:fs/promises";
import {openColdHaRoute, replaceNativeYaml} from "./real-ha-shell-helpers.mjs";
import {waitForManagementRouteReady} from "../ci/frontend_latency/routes.mjs";

test.skip(process.env.RUN_REAL_HA_BROWSER_COMPATIBILITY !== "1", "dedicated compact HA version matrix");

test("HA native components and actual Assist path remain compatible", async ({context, page}, testInfo) => {
  test.setTimeout(120000);
  const panel = await openColdHaRoute(context, page, "assistant/voice");
  const primary = await panel.locator("#agent").inputValue();
  const options = await panel.locator("#agent option").evaluateAll(nodes => nodes.map(node => node.value));
  expect(options).toHaveLength(2);
  const activate = element => testInfo.project.use.hasTouch ? element.tap() : element.click();
  const chooseAssistant = async value => {
    const picker = panel.locator(".mobile-scope-picker");
    const mobile = await picker.isVisible();
    if (mobile) {
      await activate(picker.locator("summary"));
      await activate(picker.locator(`[data-mobile-assistant="${value}"]`));
      await expect(picker).not.toHaveAttribute("open");
      await expect(picker.locator('[aria-current="true"]')).toHaveAttribute("data-mobile-assistant", value);
    } else {
      await panel.locator("#agent").selectOption(value);
    }
    await expect(panel.locator("#agent")).toHaveValue(value);
    await waitForManagementRouteReady(page, {name:"voice", path:"assistant/voice"}, 30000);
  };
  await chooseAssistant(options.find(value => value !== primary));
  await chooseAssistant(primary);
  // Exercise the controls used by the native app probes on every HA version.
  const originalViewport = page.viewportSize();
  await page.setViewportSize({width:390, height:844});
  const navigate = async name => {
    await activate(panel.locator(".mobile-destinations summary").filter({hasText:"Navigate"}));
    await activate(panel.getByRole("link", {name, exact:true}));
  };
  await navigate("General");
  const name = panel.getByRole("textbox", {name:"Assistant name", exact:true});
  await expect(name).toBeInViewport();
  // WebKit can report the HA shadow host as a pointer interceptor even
  // when the input owns the hit. Require delivery to this exact control.
  const touch = testInfo.project.use.hasTouch;
  await name.evaluate((input, touch) => input.addEventListener(touch ? "touchstart" : "mousedown", event => {
    input.__trustedNameTap = event.isTrusted && (touch ? event.touches.length === 1 : event.button === 0);
  }, {once:true}), touch);
  const box = await name.boundingBox();
  const centre = [box.x + box.width / 2, box.y + box.height / 2];
  if (touch) await page.touchscreen.tap(...centre);
  else await page.mouse.click(...centre);
  await expect(name).toHaveJSProperty("__trustedNameTap", true);
  await expect(name).toBeFocused();
  await name.fill("A renamed assistant");
  const review = panel.getByRole("button", {name:"Review changes", exact:true});
  await expect(review).toBeInViewport();
  await activate(review);
  const save = panel.getByRole("button", {name:"Save changes", exact:true});
  await expect(save).toBeInViewport();
  await activate(save);
  await expect(review).toHaveCount(0);
  await page.reload();
  await expect(name).toHaveValue("A renamed assistant");
  await expect(panel.locator("#agent")).toHaveValue(primary);
  await navigate("Voice & identity");
  await page.setViewportSize(originalViewport);
  const picker = panel.locator("#config-voice_default_user_picker");
  await panel.locator('[data-config="voice_scope_policy"]').selectOption("device_mapping");
  await panel.locator('[data-config="voice_unmapped_policy"]').selectOption("default_user");
  await expect(picker).toBeVisible();
  await expect(picker).toHaveJSProperty("inert", false);
  await picker.locator("ha-picker-field").click();
  await picker.getByRole("option", {name:/Browser Frontend Shell Admin/})
    .or(picker.locator("ha-combo-box-item").filter({hasText:"Browser Frontend Shell Admin"}).locator("button")).first().click();
  await expect(picker).toHaveJSProperty("value", process.env.REAL_HA_SMOKE_USER_ID);
  await panel.locator("#save-config").click();
  await expect(panel.locator("#confirm-dialog")).toContainText("Allow voice requests to use personal retained data?");
  await panel.locator("#confirm-accept").click();
  await expect.poll(() => panel.evaluate(host => host._configDirty)).toBe(false);
  await page.reload();
  await expect(picker).toHaveJSProperty("value", process.env.REAL_HA_SMOKE_USER_ID);

  await panel.evaluate(host => host._navigate("assistant", "prompt-context"));
  const entity = panel.locator("#exposed-entity-picker");
  await panel.locator('[data-config="exposed_entities_enabled"]').check();
  try {
    await expect(entity).toBeVisible();
  } catch (error) {
    const metadata = await panel.evaluate(host => ({
      view:host._viewKey(), loadToken:host._loadToken,
      epoch:host._eocLiveMetadataEpoch || 0,
      resultIsConfig:host._result === host._configData,
      resultHasCatalog:Boolean(host._result?.exposed_attribute_catalog),
      configHasCatalog:Boolean(host._configData?.exposed_attribute_catalog),
      pending:[...(host._eocLiveMetadataPending || [])].map(([key, record]) => ({key, agentId:record.agentId, activeToken:record.activeToken, epoch:record.epoch})),
      cached:[...(host._eocLiveMetadataCache || [])].map(([key, record]) => ({key, agentId:record.agentId, activeToken:record.activeToken, epoch:record.epoch})),
      requests:host._eocRequestDiagnostics?.map(({section, action, status}) => ({section, action, status})),
    }));
    throw new Error(`${error.message}\nMetadata lifecycle: ${JSON.stringify(metadata)}`);
  }
  await entity.locator("ha-picker-field").click();
  const choice = entity.getByRole("option", {name:/sensor\.cold_attribute_kitchen/})
    .or(entity.locator("ha-combo-box-item").filter({hasText:"sensor.cold_attribute_kitchen"}).locator("button")).first();
  await choice.click();
  await expect(entity).toHaveJSProperty("value", "sensor.cold_attribute_kitchen");
  await expect(panel.locator("[data-exposed-editor]")).toContainText("sensor.cold_attribute_kitchen");
  await panel.locator('[data-exposed-attribute][data-attribute="battery_level"]').check();
  await panel.locator("[data-close-exposed-editor]").click();
  await panel.locator("#save-config").click();
  await expect.poll(() => panel.evaluate(host => host._configDirty)).toBe(false);

  await panel.evaluate(host => host._navigate("capabilities", "functions"));
  await panel.locator("#function-add").click();
  await panel.locator("#add-tool").click();
  const yaml = "spec:\n  name: compatibility_tool\n  description: Compact native editor smoke\n  parameters:\n    type: object\n    properties: {}\nfunction:\n  type: template\n  value_template: compatibility-result\n";
  await replaceNativeYaml(page, panel.locator("#tool-yaml-native"), yaml);
  await panel.locator("#tool-validate").click();
  await expect(panel.locator("#tool-error")).toHaveClass(/valid/);
  await panel.locator("#tool-save").click();
  await expect(panel.locator('[data-tool-key="compatibility_tool"]')).toBeVisible();

  await panel.evaluate(host => host._navigate("capabilities", "request-rules"));
  await panel.locator("#rule-add").click();
  await panel.locator("#rule-name").fill("Compatibility route");
  await panel.locator("#rule-phrases").fill("compatibility smoke");
  await panel.locator("#rule-match").selectOption("equals");
  await panel.locator("#rule-action-type").selectOption("model_routing");
  await panel.locator("#rule-model").fill("gpt-5-mini");
  await panel.locator("#rule-action-type").selectOption("model_routing");
  await panel.locator("#rule-add-conditions").click();
  const selector = panel.locator("#rule-condition-host > ha-selector");
  await expect(selector).toBeVisible();
  expect(await selector.evaluate(element => Boolean(element.hass?.localize))).toBe(true);
  await expect(selector.locator("ha-automation-condition").getByRole("button", {name:"Add condition", exact:true})).toBeVisible();
  const condition = [{condition:"and", conditions:[]}];
  const setConditions = value => selector.evaluate((element, value) => {
    element.dispatchEvent(new CustomEvent("value-changed", {detail:{value}, bubbles:true, composed:true}));
  }, value);
  await setConditions(condition);
  await expect(selector).toHaveJSProperty("value", condition);
  await setConditions([]);
  await expect(selector).toHaveJSProperty("value", []);

  await panel.locator("#rule-save").click();
  await expect(panel.locator("#rule-dialog")).toHaveJSProperty("open", false);
  await expect(panel.locator(".request-rule-card").filter({hasText:"Compatibility route"})).toBeVisible();
  await panel.locator("#eoc-rule-live-test summary").click();
  await expect(panel.locator("#eoc-rule-live-test")).toHaveAttribute("data-eoc-bound", "");
  await panel.locator("#eoc-rule-live-text").fill("compatibility smoke");
  await panel.locator("#eoc-rule-live-run").click();
  await expect(panel.locator("#confirm-dialog")).toHaveJSProperty("open", true);
  await panel.locator("#confirm-accept").click();
  await expect(panel.locator("#eoc-rule-live-result")).toContainText("Compatibility Assist response");
  await expect(panel.locator("#eoc-rule-live-run")).toBeEnabled();
  if (testInfo.project.name === "webkit-mobile") {
    const mobile = await page.evaluate(() => ({
      coarse: matchMedia("(pointer: coarse)").matches,
      width: innerWidth,
      height: innerHeight,
    }));
    expect(mobile.coarse).toBe(true);
    expect(mobile.width).toBeLessThan(mobile.height);
    await panel.evaluate(host => host._navigate("usage-maintenance", "backup-restore"));
    await panel.locator("#transfer-export-mode").selectOption("full");
    // WebKit can report maxTouchPoints=0 even with native touch emulation.
    // Prove the configured device through a trusted, real delivery instead.
    const exportButton = panel.locator("#create-backup-transfer");
    await exportButton.evaluate(button => {
      button.__touchDeliveries = [];
      button.addEventListener("touchstart", event => {
        button.__touchDeliveries.push({trusted:event.isTrusted, touches:event.touches.length});
      });
    });
    const downloaded = page.waitForEvent("download");
    await exportButton.tap();
    expect(await exportButton.evaluate(button => button.__touchDeliveries))
      .toEqual([{trusted:true, touches:1}]);
    const download = await downloaded;
    expect(await download.failure()).toBeNull();
    const path = testInfo.outputPath("downloaded-backup");
    try {
      await download.saveAs(path);
      await panel.locator("#backup-file-transfer").setInputFiles(path);
      // Selecting the file starts an asynchronous chunked upload. WebKit
      // still needs the file after the initial transfer handshake.
      await expect(panel.locator("#restore-dialog")).toHaveJSProperty("open", true);
      await expect(panel.locator("#restore-transfer-apply")).toBeEnabled();
    } finally {
      await rm(path, {force: true});
    }
    // The dialog and its actions must fit the narrow viewport.
    const geometry = await panel.evaluate(host => {
      const dialog = host.shadowRoot.querySelector("#restore-dialog");
      const box = dialog.getBoundingClientRect();
      return {
        dialogWidth:dialog.clientWidth, dialogScroll:dialog.scrollWidth,
        left:box.left, right:box.right, viewport:innerWidth,
      };
    });
    expect(geometry.dialogScroll, JSON.stringify(geometry)).toBeLessThanOrEqual(geometry.dialogWidth + 1);
    expect(geometry.left).toBeGreaterThanOrEqual(0);
    expect(geometry.right).toBeLessThanOrEqual(geometry.viewport + 1);

    // Rotate the same touch context and prove dialog actions remain reachable.
    await page.setViewportSize({width: 844, height: 390});
    const landscape = await panel.evaluate(host => {
      const dialog = host.shadowRoot.querySelector("#restore-dialog");
      const apply = host.shadowRoot.querySelector("#restore-transfer-apply");
      const box = dialog.getBoundingClientRect();
      const action = apply.getBoundingClientRect();
      return {
        left:box.left, right:box.right, viewport:innerWidth,
        actionTop:action.top, actionBottom:action.bottom, viewportHeight:innerHeight,
      };
    });
    expect(landscape.left).toBeGreaterThanOrEqual(0);
    expect(landscape.right).toBeLessThanOrEqual(landscape.viewport + 1);
    expect(landscape.actionTop).toBeGreaterThanOrEqual(0);
    expect(landscape.actionBottom).toBeLessThanOrEqual(landscape.viewportHeight + 1);
    await panel.locator("#restore-transfer-cancel").tap();
    await expect(panel.locator("#restore-dialog")).toHaveJSProperty("open", false);
  }
});
