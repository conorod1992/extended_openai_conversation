import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

const route = "usage-maintenance/diagnostics";
const panel = page => page.locator("extended-openai-management-panel");
const support = page => panel(page).locator("#support-report");
const calls = page => page.evaluate(() => browserHarness.calls.filter(m => m.section === "diagnostics"));
const copies = page => page.evaluate(() => window.copied);

async function setup(page, options = "") {
  const events = trackPageErrors(page);
  await page.addInitScript(() => {
    window.copied = [];
    Object.defineProperty(navigator, "clipboard", {value:{async writeText(text) {
      if (window.deny) throw Error("Clipboard unavailable");
      if (window.holdCopy) await new Promise(resolve => { window.finishCopy = resolve; });
      window.copied.push(text);
    }}});
    document.execCommand = () => false;
  });
  await page.goto(fixtureUrl(route, "&agents=2&shared_entry=1" + options));
  await expect(support(page)).toBeVisible();
  expect(await calls(page)).toEqual([]);
  return events;
}

async function intercept(page, mode) {
  await page.evaluate(mode => {
    const hass = browserHarness.hass;
    const call = hass.callWS.bind(hass);
    hass.callWS = async request => {
      if (request.action !== "support_preview") return call(request);
      const data = await call(request);
      if (mode === "hold") {
        await new Promise(resolve => { window.release = resolve; });
        return {...data, definitions:789};
      }
      if (mode === "fail") throw Error("PRIVATE");
      if (mode === "empty") return {...data, capture:null};
      if (mode === "future") return {...data, schema:2, note:"PRIVATE"};
      return {...data, core:"2026.1.1+PRIVATE", provider:"constructor", sdk:"PRIVATE", configured_api:"__proto__",
        definitions:"PRIVATE", message:"PRIVATE", capture:{phase:"PRIVATE", effect:"PRIVATE", result:"PRIVATE", incomplete:true}};
    };
    window.restore = () => { hass.callWS = call; };
  }, mode);
}

for (const theme of ["light", "dark"]) test("Review only the chosen support fields before copying in " + theme, async ({page}) => {
  await page.setViewportSize({width:320, height:568});
  const events = await setup(page, "&theme=" + theme);
  const card = support(page);
  if (theme === "dark") {
    await page.locator("html").evaluate(html => { html.dir = "rtl"; });
    await expect(card).toHaveCSS("direction", "rtl");
    await expect(card.locator("p").first()).toHaveCSS("direction", "ltr");
    await expect(card.locator("#support-hint")).toHaveCSS("direction", "ltr");
    await expect(card.locator("label[for=support-change]")).toHaveCSS("direction", "ltr");
  }
  const recent = card.locator("#support-change");
  const include = card.locator("#support-debug");
  const preview = card.locator("#support-preview");
  const text = card.locator("#support-text");
  const copy = card.locator("#support-copy");
  const clear = card.locator("#support-clear");
  await expect(recent).toHaveAccessibleName("What changed recently?");
  await expect(include).toHaveRole("switch");
  await expect(include).toHaveAccessibleName("Include latest debug summary");
  await expect(include).toHaveAccessibleDescription(/different request/);
  await expect(include).not.toBeChecked();
  await expect(recent).toHaveValue("0");
  await expect(copy).toBeHidden();
  await expect(text).toBeHidden();
  await recent.selectOption({label:"Changed a tool"});
  expect(await calls(page)).toEqual([]);
  await preview.press("Enter");
  await expect(text).toBeFocused();
  await expect(text).toHaveAccessibleName("Report preview");
  await expect(text).toHaveJSProperty("readOnly", true);
  await expect(text).toHaveValue(/Changed a tool/);
  expect(await text.inputValue()).not.toMatch(/Jarvis|Scale agent|capture|Unconfirmed|gpt|PRIVATE/);
  expect(await copies(page)).toEqual([]);
  await include.press("Space");
  await expect(text).toBeHidden();
  await expect(text).toHaveValue("");
  await expect(copy).toBeHidden();
  await expect(include).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(preview).toBeFocused();
  await preview.press("Enter");
  await expect(text).toHaveValue(/Last recorded tool receipt — Unconfirmed/);
  const value = await text.inputValue();
  await expect(text).toHaveJSProperty("scrollTop", 0);
  expect(value).toMatch(/^Extended OpenAI 7\.0\.2/);
  expect(value).toContain("Request — Failed");
  expect(value).toContain("Resolved API — Responses");
  expect(value).toContain("Run tool");
  expect(value).toContain("including disabled) — 2");
  expect(await copies(page)).toEqual([]);
  expect((await calls(page)).map(r => [r.action, r.settings])).toEqual([
    ["support_preview", {include_debug:false}], ["support_preview", {include_debug:true}],
  ]);
  for (const control of [recent, include, preview, text, copy, clear]) {
    const box = await control.boundingBox();
    expect(Math.min(box.width, box.height), String(control)).toBeGreaterThanOrEqual(44);
  }
  expect(await card.evaluate(node => node.scrollWidth <= node.clientWidth + 1)).toBe(true);
  await copy.press("Enter");
  await expect(card.getByRole("status")).toHaveText("Report copied.");
  expect(await copies(page)).toEqual([value]);
  await page.evaluate(() => { window.deny = true; });
  await copy.click();
  await expect(card.getByRole("status")).toContainText("Text selected");
  await expect(text).toBeFocused();
  expect(await text.evaluate(t => [t.selectionStart, t.selectionEnd])).toEqual([0, value.length]);
  await clear.click();
  await expect(text).toHaveValue("");
  await expect(copy).toBeHidden();
  await expect(preview).toBeFocused();
  await expect(include).toBeChecked();
  expect(await copies(page)).toEqual([value]);
  await expectHarnessClean(page, events);
});

test("An unsupported report or failed request exposes no server text and can be retried", async ({page}) => {
  const events = await setup(page);
  const card = support(page);
  await card.getByRole("switch").click();
  for (const mode of ["fail", "future", "unexpected", "empty"]) {
    await intercept(page, mode);
    await card.locator("#support-preview").click();
    const text = card.locator("#support-text");
    if (mode === "fail" || mode === "future") {
      await expect(card.getByRole("status")).toContainText("preview again");
      await expect(text).toBeHidden();
    } else {
      await expect(text).toHaveValue(mode === "empty" ? /No finished request/ : /incomplete/);
      expect(await text.inputValue()).not.toMatch(/PRIVATE|constructor|__proto__/);
      await card.locator("#support-copy").click();
    }
    await expect(card).not.toContainText("PRIVATE");
    await page.evaluate(() => window.restore());
  }
  expect(await copies(page)).toHaveLength(2);
  expect((await copies(page)).join("")).not.toContain("PRIVATE");
  await card.locator("#support-change").selectOption("3");
  await expect(card.locator("#support-copy")).toBeHidden();
  await expectHarnessClean(page, events);
});

test("No report or capture controls for non-administrators", async ({page}) => {
  await page.goto(fixtureUrl(route, "&admin=0"));
  await expect(panel(page).getByText("Administrator permission is required for this section.", {exact:true})).toBeVisible();
  await expect(support(page)).toHaveCount(0);
  expect(await calls(page)).toEqual([]);
});

test("An older request or clipboard result cannot replace a new support preview", async ({page}) => {
  const events = await setup(page);
  const card = support(page);
  const preview = card.locator("#support-preview");
  const text = card.locator("#support-text");
  await intercept(page, "hold");
  await preview.press("Enter");
  await expect(preview).toHaveAttribute("aria-disabled", "true");
  await preview.evaluate(b => b.click());
  expect(await calls(page)).toHaveLength(1);
  await card.getByRole("switch").click();
  await page.evaluate(() => window.restore());
  await preview.click();
  await expect(text).toHaveValue(/Unconfirmed/);
  const value = await text.inputValue();
  await page.evaluate(() => {window.release(); window.holdCopy = true;});
  await card.locator("#support-copy").click();
  await expect.poll(() => page.evaluate(() => !!window.finishCopy)).toBe(true);
  await card.getByRole("switch").click();
  await preview.click();
  await expect(text).not.toHaveValue(/Unconfirmed/);
  await page.evaluate(() => window.finishCopy());
  await expect.poll(() => copies(page)).toEqual([value]);
  await expect(card.getByRole("status")).toContainText("Preview ready");
  await expectHarnessClean(page, events);
});

test.describe("Mobile support scope", () => {
  test.use({hasTouch:true,viewport:{width:390,height:844}});
  for (const change of ["assistant", "visit", "authentication"]) test("A late support reply stays private after a different " + change, async ({page}) => {
    const events = await setup(page);
    const host = panel(page);
    const card = support(page);
    if (change === "authentication") await host.evaluate(h => {
      browserHarness.hass = {...h.hass, user:{id:"owner", is_admin:true}};
      h.hass = browserHarness.hass;
    });
    await intercept(page, "hold");
    await card.getByRole("switch").tap();
    await card.locator("#support-preview").tap();
    await expect.poll(() => page.evaluate(() => !!window.release)).toBe(true);
    await page.evaluate(() => window.restore());
    if (change === "assistant") {
      const picker = host.locator(".mobile-scope-picker summary");
      await picker.tap();
      await host.getByRole("button", {name:/Scale agent 1.*gpt/}).tap();
      await expect(picker).toContainText("Scale agent 1");
    } else if (change === "visit") {
      for (const name of ["General", "Diagnostics"]) {
        await host.locator(".mobile-destinations summary").tap();
        await host.getByRole("link", {name, exact:true}).tap();
        await expect(host.getByRole("heading", {name, level:1, exact:true})).toBeVisible();
      }
    } else {
      await host.evaluate(h => {h.hass = {...h.hass, user:{id:"other", is_admin:true}};});
      await expect(host.getByText(/account changed/)).toBeVisible();
      await expect(card).toHaveCount(0);
      await host.evaluate(h => {h.hass = browserHarness.hass;});
    }
    await page.evaluate(() => window.release());
    const preview = card.locator("#support-preview");
    await expect(preview).toBeEnabled();
    await expect(card.locator("#support-text")).toHaveValue("");
    await expect(card.locator("#support-copy")).toBeHidden();
    await expect(card.getByRole("switch")).not.toBeChecked();
    await preview.tap();
    await expect(card.locator("#support-text")).toHaveValue(/including disabled\) — 2/);
    await card.locator("#support-copy").tap();
    await expect.poll(() => copies(page)).toHaveLength(1);
    expect((await copies(page))[0]).not.toContain("789");
    await expectHarnessClean(page, events);
  });
});
