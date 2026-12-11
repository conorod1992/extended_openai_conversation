import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

test("shortcut creation is off by default and discloses shared satellite access on mobile", async ({page}) => {
  const diagnostics = trackPageErrors(page);
  await page.setViewportSize({width: 390, height: 844});
  await page.goto(fixtureUrl("capabilities/home-assistant"));
  const panel = page.locator("extended-openai-management-panel");
  const policy = panel.getByLabel("Who can create shortcuts?", {exact: true});
  const guest = panel.getByRole("switch", {name: "Allow shortcut creation during Guest Mode"});
  const disclosure = panel.getByText("Anyone speaking to a shared satellite using this assistant can create eligible shortcuts.");
  await expect(policy).toHaveValue("off");
  await expect(guest).toBeDisabled();
  await expect(guest).not.toBeChecked();
  await expect(disclosure).toBeHidden();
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
  await expect.poll(() => page.evaluate(() => browserHarness.calls
    .findLast((call) => call.section === "configuration" && call.action === "save")?.config))
    .toMatchObject({shortcut_creation: "anyone", shortcut_creation_in_guest_mode: true});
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
  const policy = panel.getByLabel("Who can create shortcuts?", {exact: true});
  await expect(policy).toHaveValue("off");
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
  await expect(panel.getByRole("list", {name: "Selected shortcut creators"}).getByRole("listitem")).toHaveCount(2);
  await panel.getByRole("button", {name: "Remove Alex"}).click();
  await panel.getByRole("button", {name: "Save changes", exact: true}).click();
  await expect.poll(() => page.evaluate(() => browserHarness.getState().configuration.config))
    .toMatchObject({shortcut_creation: "selected", shortcut_creators: ["shortcut-user-b"]});
});
