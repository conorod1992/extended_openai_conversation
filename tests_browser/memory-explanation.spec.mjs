import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";
import {openDataCollection} from "./data-collection-helpers.mjs";

async function openMemories(page, kind) {
  await page.setViewportSize({width:320,height:640});
  const panel = await openDataCollection(page, kind, 50);
  await panel.evaluate(async host => {
    host.hass = {...host.hass, user:{id:"test-user",is_admin:true}};
    await host._loadSection(true);
    const original = host.hass.callWS.bind(host.hass);
    window.explanations = [];
    window.receipt = {
      available:true, updated_at:"2026-09-01T12:00:00Z",
      automatic_enabled:true, repeat_enabled:true,
      session:{
        at:"2026-09-01T12:30:00Z", expires_at:"2026-09-01T12:45:00Z",
        automatic:"included", identity:"authenticated_user", mode:"user", shared_context:true,
      },
    };
    host.hass.callWS = async message => {
      if (message.section !== "memories" || message.action !== "explain") return original(message);
      explanations.push(structuredClone(message));
      const result = structuredClone(window.receipt);
      if (window.holdExplanation) await new Promise(resolve => {window.releaseExplanation = resolve;});
      if (window.explanationError) throw new Error("Synthetic private path");
      return result;
    };
  });
  return panel;
}

for (const kind of ["persistent", "temporary"]) {
  test("Memory explanation stays with the saved item and shows how to correct it in " + kind, async ({page}) => {
    const errors = trackPageErrors(page);
    const panel = await openMemories(page, kind);
    const card = panel.locator("[data-memory-id]").first();
    const disclosure = card.locator("[data-memory-why] summary");
    const note = card.getByRole("status");
    expect(await page.evaluate(() => explanations)).toEqual([]);
    await expect(disclosure).toHaveText("Why did it remember this?");
    await disclosure.press("Enter");
    await expect(disclosure).toBeFocused();
    for (const control of [disclosure, ...await card.getByRole("button").all()]) {
      expect((await control.boundingBox()).height).toBeGreaterThanOrEqual(44);
    }
    await expect(note).toContainText("included this saved item automatically");
    await expect(note).toContainText("signed-in user");
    await expect(note).toContainText("Shared household facts");
    await expect(note).toContainText("two minutes");
    await expect(note).toContainText("cannot tell which facts");
    await expect(note).toContainText("Use Edit");
    await expect(note).toContainText(kind === "persistent" ? "no automatic expiry" : "expiry shown above");
    await expect(note).not.toContainText(/test-user|memory-0|temporary-0/);
    const calls = await page.evaluate(() => explanations);
    expect(calls).toHaveLength(1);
    expect(calls[0]).toMatchObject({
      section:"memories", action:"explain", scope_id:"user:test-user",
      memory_id:await card.getAttribute("data-memory-id"), scope_kind:kind === "temporary" ? "temporary" : "memory",
    });
    expect(calls[0]).not.toHaveProperty("content");
    expect(await card.evaluate(node => node.scrollWidth - node.clientWidth)).toBeLessThan(2);
    await disclosure.press("Space");
    await expect(note).toBeHidden();
    await page.evaluate(() => {
      receipt.session = {...receipt.session, identity:"device_mapping", mode:"device", automatic:"earlier", shared_context:false};
      receipt.repeat_enabled = false;
    });
    await disclosure.press("Space");
    await expect(note).toContainText("earlier version");
    await expect(note).toContainText("cannot identify who spoke");
    await expect(note).not.toContainText("two minutes");
    await card.getByRole("button", {name:"Edit", exact:true}).click();
    const editor = panel.locator(kind === "temporary" ? "#temporary-memory-dialog" : "#memory-dialog");
    await expect(editor).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(editor).toBeHidden();
    await expect(card.getByRole("button", {name:"Delete", exact:true})).toBeEnabled();
    await expectHarnessClean(page, errors);
  });
}

test("Memory never presents an older explanation after reopen, refresh failure, expiry or owner change", async ({page}) => {
  const errors = trackPageErrors(page);
  const panel = await openMemories(page,"persistent");
  const card = panel.locator("[data-memory-id]").first();
  const disclosure = card.locator("[data-memory-why] summary");
  const note = card.getByRole("status");
  await page.evaluate(() => {window.holdExplanation = true;});
  await disclosure.click();
  await expect(note).toContainText("Checking");
  await expect.poll(() => page.evaluate(() => Boolean(window.releaseExplanation))).toBe(true);
  await disclosure.click();
  await page.evaluate(() => {window.holdExplanation = false; receipt.session = null;});
  await disclosure.click();
  await expect(note).toContainText("No live prompt");
  await page.evaluate(() => releaseExplanation());
  await expect(note).not.toContainText("signed-in");
  await disclosure.click();
  await page.evaluate(() => { window.explanationError = true; });
  await disclosure.click();
  await expect(note).toContainText("reopen");
  await expect(note).not.toContainText("private path");
  await disclosure.click();
  await page.evaluate(() => { window.explanationError = false; receipt.updated_at = "2026-09-03T11:00:00Z"; });
  await disclosure.click();
  await expect(note).toContainText("Refresh the list");
  await disclosure.click();
  await page.evaluate(() => {
    window.holdExplanation = true;
    window.releaseExplanation = null;
    receipt.updated_at = "2026-09-01T12:00:00Z";
    receipt.session = {automatic:"absent", mode:"device", identity:"device_mapping"};
  });
  await disclosure.click();
  await expect.poll(() => page.evaluate(() => Boolean(window.releaseExplanation))).toBe(true);
  await panel.evaluate(host => {
    host.hass = {...host.hass, user:{id:"other-user",is_admin:true}};
    window.releaseExplanation();
  });
  await expect(panel.locator("[data-eoc-authentication-notice]")).toBeVisible();
  await expect(panel).not.toContainText("device assignment chose");
  await expectHarnessClean(page, errors);
});

test("Voice Identity warns about replay and links directly to the shared satellite control", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.setViewportSize({width:320,height:640});
  await page.goto(fixtureUrl("assistant/voice", "&theme=dark"));
  const panel = page.locator("extended-openai-management-panel");
  const policy = panel.locator("#config-voice_scope_policy");
  await policy.selectOption("device_mapping");
  await expect(policy).toHaveAccessibleDescription(/two minutes/);
  await expect(panel).toContainText("A device assignment cannot identify the speaker");
  const review = panel.getByRole("button",{name:"Review repeat setting"});
  expect((await review.boundingBox()).height).toBeGreaterThanOrEqual(44);
  await review.press("Enter");
  const repeat = panel.getByRole("switch",{name:"Repeat last response",exact:true});
  await expect(repeat).toBeFocused();
  await expect(repeat).toBeChecked();
  await repeat.press("Space");
  await panel.evaluate(host=>host._navigate("assistant","voice"));
  await expect(policy).toHaveValue("device_mapping");
  await expect(panel.getByRole("button",{name:"Review repeat setting"})).toHaveCount(0);
  expect(await panel.evaluate(host=>host._draft.repeat_last_response)).toBe(false);
  await expectHarnessClean(page, errors);
});
