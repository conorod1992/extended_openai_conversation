import {expect, test} from "@playwright/test";
import {waitForManagementRouteReady} from "../ci/frontend_latency/routes.mjs";

const baseUrl = process.env.REAL_HA_FRONTEND_URL;
const originalAuth = process.env.REAL_HA_FRONTEND_AUTH;
const controlUrl = process.env.REAL_HA_AUTH_CONTROL_URL;
test.skip(!baseUrl || !originalAuth || !controlUrl, "requires scheduled/manual genuine HA shell acceptance");

async function openAssistant(page, context, auth = JSON.parse(originalAuth)) {
  await context.addInitScript(tokens => {
    if (!localStorage.getItem("hassTokens")) localStorage.setItem("hassTokens", JSON.stringify(tokens));
  }, auth);
  await page.goto(`${baseUrl}/extended-openai`, {waitUntil: "domcontentloaded"});
  const confirm = page.getByRole("button", {name: "Confirm", exact: true});
  if (await confirm.waitFor({state: "visible", timeout: 2000}).then(() => true).catch(() => false)) {
    await confirm.click();
    await page.goto(`${baseUrl}/extended-openai`, {waitUntil: "domcontentloaded"});
  }
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator("#agent")).toBeEnabled({timeout: 30_000});
  await waitForManagementRouteReady(page, {path: "overview"}, 30_000);
  await panel.getByRole("button", {name: "Assistant", exact: true}).click();
  await waitForManagementRouteReady(page, {path: "assistant/basics"}, 30_000);
  const title = panel.locator('[data-config="__title"]');
  await expect(title).toBeVisible({timeout: 30_000});
  return {panel, title};
}

test("slow genuine HA WebSocket save never reports success before the backend replies", async ({page, context}) => {
  await page.addInitScript(() => {
    window.__managementSocketFault = {delayNext: 0, delayed: 0};
    const send = WebSocket.prototype.send;
    WebSocket.prototype.send = function(payload) {
      let message;
      try { message = JSON.parse(payload); } catch { /* protocol frame */ }
      if (message?.type === "extended_openai_conversation_responses/management" && message?.section === "configuration" && message?.action === "save" && window.__managementSocketFault.delayNext) {
        const delay = window.__managementSocketFault.delayNext;
        window.__managementSocketFault.delayNext = 0;
        window.__managementSocketFault.delayed++;
        setTimeout(() => send.call(this, payload), delay);
        return;
      }
      return send.call(this, payload);
    };
  });
  const {panel, title} = await openAssistant(page, context);
  const value = `Slow HA WS ${process.env.STRESS_SEED || "0"}`;
  await title.fill(value);
  await page.evaluate(() => { window.__managementSocketFault.delayNext = 1000; });
  await panel.getByRole("button", {name: "Save changes", exact: true}).click();
  await expect.poll(() => page.evaluate(() => window.__managementSocketFault.delayed)).toBe(1);
  await expect(panel.getByText("Unsaved changes", {exact: true})).toBeVisible();
  await expect(panel.locator("#dirty-state")).toHaveCount(0, {timeout: 15_000});
  const fresh = await context.newPage();
  try {
    const reopened = await openAssistant(fresh, context);
    await expect(reopened.title).toHaveValue(value);
  } finally { await fresh.close(); }
});

test("revoked HA session while editing cannot commit a save", async ({page, context, browser}) => {
  const {panel, title} = await openAssistant(page, context);
  const before = await title.inputValue();
  const draft = `Expired HA auth ${process.env.STRESS_SEED || "0"}`;
  await title.fill(draft);
  const save = panel.getByRole("button", {name: "Save changes", exact: true});
  await expect(save).toBeEnabled();
  // Keep the original button across revocation. A locator click can wait for
  // a replacement editor after HA closes the socket and reloads the page.
  const replacement = await save.evaluate(async (button, url) => {
    const response = await fetch(url, {method: "POST"});
    const tokens = await response.json();
    button.click();
    return tokens;
  }, controlUrl);
  expect(replacement.access_token).toBeTruthy();
  // The old tab must never receive the recovery credentials via localStorage.
  const freshContext = await browser.newContext();
  try {
    const reopened = await openAssistant(await freshContext.newPage(), freshContext, replacement);
    await expect(reopened.title).toHaveValue(before);
  } finally { await freshContext.close(); }
});

test("genuine HA WebSocket drop during a save leaves the backend authoritative", async ({page, context}) => {
  // The preceding expiry case revoked its token. Start this independent browser
  // journey with another genuine HA refresh/access token pair.
  const freshAuth = await fetch(controlUrl, {method: "POST"}).then(response => response.json());
  await page.addInitScript(() => {
    window.__dropManagementSave = false;
    window.__droppedManagementSave = 0;
    window.__configurationWriteAttempts = 0;
    const send = WebSocket.prototype.send;
    WebSocket.prototype.send = function(payload) {
      let message;
      try { message = JSON.parse(payload); } catch { /* protocol frame */ }
      const writing = message?.type === "extended_openai_conversation_responses/management"
        && message.section === "configuration" && ["save", "update"].includes(message.action);
      if (writing) window.__configurationWriteAttempts++;
      if (window.__dropManagementSave && writing) {
        window.__dropManagementSave = false;
        window.__droppedManagementSave++;
        this.close();
        return;
      }
      return send.call(this, payload);
    };
  });
  const {panel, title} = await openAssistant(page, context, freshAuth);
  const before = await title.inputValue();
  const draft = `Dropped HA WS ${process.env.STRESS_SEED || "0"}`;
  await title.fill(draft);
  await page.evaluate(() => { window.__dropManagementSave = true; });
  await panel.getByRole("button", {name: "Save changes", exact: true}).click();
  await expect.poll(() => page.evaluate(() => window.__droppedManagementSave)).toBe(1);
  const recovery = panel.getByRole("group", {name: "Check saved settings", exact: true});
  await expect(recovery.getByRole("button", {name: "Refresh settings", exact: true})).toBeVisible();
  await expect(recovery.getByRole("button", {name: "Discard changes", exact: true})).toBeVisible();
  await expect(recovery).toContainText("without resending changes");
  await expect(panel.getByRole("button", {name: "Save changes", exact: true})).toHaveCount(0);
  await expect(title).toHaveValue(draft);
  const fresh = await context.newPage();
  try {
    const reopened = await openAssistant(fresh, context);
    await expect(reopened.title).toHaveValue(before);
  } finally { await fresh.close(); }
  expect(await page.evaluate(() => window.__configurationWriteAttempts)).toBe(1);
  await page.goto(`${baseUrl}/extended-openai`, {waitUntil: "domcontentloaded"});
  await expect(page.locator("extended-openai-management-panel")).toHaveCount(1);
});
