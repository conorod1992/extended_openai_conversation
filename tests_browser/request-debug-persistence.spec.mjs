import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

test("Request debugging capture policy persists across a fresh panel", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("usage-maintenance/request-debug"));
  let debug = page.locator("extended-openai-debug-panel");
  await expect(debug.locator("#enabled")).toBeEnabled();
  await expect(debug.locator("#enabled")).not.toBeChecked();
  await expect(debug.locator("#capture-camera-frames")).toBeDisabled();
  await debug.locator("#enabled").check();
  await expect(debug.locator("#enabled")).toBeChecked();
  await debug.locator("#capture-camera-frames").check();
  await debug.locator("#limit").selectOption("25");
  await expect.poll(() => page.evaluate(() => window.browserHarness.getState().requestDebug)).toMatchObject({enabled: true, limit: 25, capture_camera_frames: true});
  await page.goto(fixtureUrl("usage-maintenance/request-debug"));
  debug = page.locator("extended-openai-debug-panel");
  await expect(debug.locator("#enabled")).toBeChecked();
  await expect(debug.locator("#capture-camera-frames")).toBeChecked();
  await expect(debug.locator("#limit")).toHaveValue("25");
  await debug.locator("#enabled").press("Space");
  await expect.poll(() => page.evaluate(() => browserHarness.getState().requestDebug.enabled)).toBe(false);
  await expect(debug.locator("#enabled")).toBeFocused();
  const frames = debug.getByRole("checkbox", {name:"Capture camera frames"});
  await expect(frames).toBeChecked();
  await expect(frames).toBeEnabled();
  await frames.focus();
  await frames.press("Space");
  await expect(debug.locator("#toast")).toContainText("Camera frame capture disabled");
  await expect(frames).not.toBeChecked();
  await expect(frames).toBeDisabled();
  await expect(debug.locator("#enabled")).toBeFocused();
  expect(await page.evaluate(() => browserHarness.getState().requestDebug))
    .toMatchObject({enabled:false, capture_camera_frames:false});
  await expectHarnessClean(page, errors);
});

test("Request debugging browses retained fields and downloads the full capture", async ({page}) => {
  await page.setViewportSize({width:360, height:640});
  const errors = trackPageErrors(page);
  const downloadPath = "/api/extended_openai_conversation_responses/request_debug/entry/agent/capture";
  await page.context().route("**" + downloadPath, route => route.fulfill({
    contentType: "application/json",
    headers: {"Content-Disposition": 'attachment; filename="request-debug-capture.json"'},
    body: '{"run":{}}',
  }));
  await page.context().route("**" + downloadPath + "/with_camera_frame", route => route.fulfill({
    contentType: "application/json",
    headers: {"Content-Disposition": 'attachment; filename="request-debug-camera.json"'},
    body: '{"camera_frame":{}}',
  }));
  await page.context().route("**" + downloadPath + "/camera_preview", route => route.fulfill({
    contentType: "image/gif",
    body: Buffer.from("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7", "base64"),
  }));
  await page.goto(fixtureUrl("usage-maintenance/request-debug"));
  const debug = page.locator("extended-openai-debug-panel");
  await expect(debug.locator("#enabled")).toBeEnabled();
  await debug.evaluate((panel, path) => {
    const original = panel._hass.callWS.bind(panel._hass);
    panel._hass.callWS = async message => {
      if (!message.type.endsWith("/request_debug")) return original(message);
      if (message.action === "runs") {
        return {enabled:true, count:2, limit:10, runs:[
          {debug_id:"capture", successful:true, continuity_mode:"ha_default", continuity_history_source:"none",
            incoming_conversation_id:"old", admitted_conversation_id:"new", provider_reported_model_cached_input_tokens:0,
            model_cache_status:"reported"},
          {debug_id:"missing-cache", successful:true, provider_reported_model_cached_input_tokens:null,
            model_cache_status:"unavailable"},
        ]};
      }
      if (message.action === "get") return {trace:{debug_id:"capture", provider_requests:[{}]}, camera_frame_available:true};
      if (message.action === "inspect") {
        if (!message.path.length) return {entries:[{index:0, name:"payload", kind:"text", key_truncated:true}]};
        if (message.key) return {text:"Complete payload key"};
        return message.offset
          ? {text:"\n<private payload>\r\n&\u{1F34E}", previous_offset:0}
          : {text:"First part", next_offset:4096};
      }
      if (message.action === "download") return {path: message.include_camera_frame && !panel.omitFrame ? path + "/with_camera_frame" : path};
      if (message.action === "camera_preview") return {path: path + "/camera_preview"};
      return original(message);
    };
  }, downloadPath);
  await debug.locator("#refresh").click();
  const rows = debug.locator(".debug-mobile article");
  for (const [index, cached] of ["0", "—"].entries()) {
    const row = rows.nth(index);
    await row.getByText("Timing and request details").click();
    await expect(row.locator("dl > div").filter({hasText:"Cached input"}).locator("dd")).toHaveText(cached);
  }
  const replaced = rows.filter({hasText:"New HA session"});
  await replaced.getByRole("button", {name:"View", exact:true}).click();
  await debug.locator("#debug-camera-preview").click();
  await expect(debug.locator("#debug-camera img")).toBeVisible();
  const includeFrame = debug.getByRole("checkbox", {name:"Include camera frame in download"});
  await expect(includeFrame).not.toBeChecked();
  await debug.getByRole("button", {name:"Browse run"}).click();
  await debug.getByRole("button", {name:"Read full key"}).click();
  await expect(debug.locator("#debug-inspect")).toContainText("Complete payload key");
  await debug.getByRole("button", {name:"Parent field"}).click();
  await debug.getByRole("button", {name:"Back to preview"}).click();
  await debug.getByRole("button", {name:"Browse request"}).click();
  await debug.getByRole("button", {name:"payload…", exact:true}).click();
  await expect(debug.locator("#debug-inspect")).toContainText("First part");
  await debug.getByRole("button", {name:"Next part"}).click();
  const value = debug.locator("#debug-inspect pre");
  await expect.poll(() => value.textContent()).toBe("\n<private payload>\r\n&\u{1F34E}");
  await debug.getByRole("button", {name:"Previous part"}).click();
  await expect(debug.locator("#debug-inspect")).toContainText("First part");
  const downloaded = page.waitForEvent("download");
  await debug.getByRole("button", {name:"Download retained capture"}).click();
  expect((await downloaded).suggestedFilename()).toBe("request-debug-capture.json");
  await includeFrame.check();
  const downloadedFrame = page.waitForEvent("download");
  await debug.getByRole("button", {name:"Download retained capture"}).click();
  expect((await downloadedFrame).suggestedFilename()).toBe("request-debug-camera.json");
  await debug.evaluate(panel => { panel.omitFrame = true; });
  const button = debug.getByRole("button", {name:"Download retained capture"});
  await button.press("Enter");
  await expect(debug.locator("#debug-download-status")).toContainText("uncheck Include camera frame");
  await expect(includeFrame).toBeChecked();
  await includeFrame.press("Space");
  const withoutFrame = page.waitForEvent("download");
  await button.press("Enter");
  expect((await withoutFrame).suggestedFilename()).toBe("request-debug-capture.json");
  await expect(debug.locator("#debug-download-status")).toContainText("Download requested");
  await expectHarnessClean(page, errors);
});


for (const bundled of [false, true]) {
  test("Request debugging keeps the selected assistant across catalogue changes, bundled=" + bundled, async ({page}) => {
    const errors = trackPageErrors(page);
    await page.setViewportSize({width:bundled ? 375 : 1280, height:800});
    await page.goto(fixtureUrl("usage-maintenance/request-debug", "&agents=2" + (bundled ? "&bundle=1" : "")));
    const panel = page.locator("extended-openai-management-panel");
    const debug = panel.locator("extended-openai-debug-panel");
    await expect(debug.locator("#enabled")).toBeEnabled();
    await panel.evaluate(host => {
      const send = host.hass.callWS.bind(host.hass);
      window.debugRequests = [];
      host.hass.callWS = async request => {
        if (!request.type?.endsWith("/request_debug")) return send(request);
        if (request.action !== "agents") {
          window.debugRequests.push(request);
          return send(request);
        }
        const {agents} = await send(request);
        const selected = host._selectedAgent();
        agents.push({...selected, entry_id:"another-connection"});
        if (window.debugAvailable) agents.push(selected);
        return {agents};
      };
    });
    if (await panel.locator(".mobile-scope-picker summary").isVisible()) {
      await panel.locator(".mobile-scope-picker summary").click();
      await panel.locator("[data-mobile-assistant=scale-agent-1]").click();
    } else {
      await panel.locator("#agent").selectOption("scale-agent-1");
    }
    await expect(debug.getByRole("alert")).toContainText("selected assistant is unavailable");
    for (const id of ["enabled", "capture-camera-frames", "limit", "clear"]) {
      await expect(debug.locator("#" + id)).toBeDisabled();
    }
    expect(await page.evaluate(() => window.debugRequests)).toEqual([]);
    await page.evaluate(() => {window.debugAvailable = true;});
    await debug.locator("#refresh").click();
    await expect(debug.locator("#enabled")).toBeEnabled();
    await debug.locator("#enabled").press("Space");
    await expect(debug.locator("#capture-camera-frames")).toBeEnabled();
    const owner = await panel.evaluate(host => host._selectedAgent());
    const requests = await page.evaluate(() => window.debugRequests);
    expect(requests.some(m => m.action === "configure")).toBe(true);
    for (const request of requests) {
      expect(request).toMatchObject({entry_id:owner.entry_id, subentry_id:"scale-agent-1"});
    }
    await expectHarnessClean(page, errors);
  });
}
