import {expect, test} from "@playwright/test";
import {fixtureUrl} from "./browser-helpers.mjs";

async function open(page, route, extra = "") {
  await page.goto(fixtureUrl(route, extra));
  const panel = page.locator("extended-openai-management-panel");
  await expect.poll(() => panel.evaluate(host => Boolean(host._data) && !host._busy)).toBe(true);
  return panel;
}

async function activate(button) {
  await button.focus();
  await button.press("Enter");
}

test("navigation and search respect expanded, compact and absent HA sidebars", async ({page}) => {
  const panel = await open(page, "overview");
  await panel.locator("#settings-search").fill("model");
  const results = panel.locator(".search-results");
  await expect(results.locator(".settings-result").first()).toBeVisible();
  for (const sidebar of [256, 56, 0]) {
    await page.evaluate(width => { document.body.style.marginLeft = width + "px"; }, sidebar);
    for (const width of [1100, 1051, 1050, 1024, 1000, 960, 900, 880, 820, 801]) {
      await page.setViewportSize({width, height:700});
      const fits = await panel.evaluate((host, sidebar) => {
        const {left, right} = host.getBoundingClientRect();
        const controls = host.shadowRoot.querySelectorAll(".top-nav button, .search-results");
        return left >= sidebar && right <= innerWidth && document.documentElement.scrollWidth <= innerWidth && [...controls].every(node => {
          const box = node.getBoundingClientRect();
          return box.width > 0 && box.left >= left && box.right <= right + 0.5;
        });
      }, sidebar);
      expect(fits, "sidebar " + sidebar + " at " + width).toBe(true);
    }
  }
  await page.setViewportSize({width:960, height:700});
  await page.evaluate(() => { document.body.style.marginLeft = "256px"; });
  await panel.locator("#settings-search").press("Tab");
  // Firefox includes the scrollable list itself in the Tab sequence.
  if (await results.evaluate(node => node.matches(":focus"))) await page.keyboard.press("Tab");
  await expect(results.locator(".settings-result").first()).toBeFocused();
});

for (const outcome of ["success", "failure", "moved"]) {
  test("search keeps the current keyboard destination through a delayed read: " + outcome, async ({page}) => {
    const panel = await open(page, "overview");
    await panel.evaluate((host, outcome) => {
      const original = host.hass.callWS;
      host.hass.callWS = async request => {
        if (request.section === "configuration" && request.action === "get") {
          host.hass.callWS = original;
          await new Promise(resolve => { window.releaseValues = resolve; });
          if (outcome === "failure") throw new Error("Cannot fetch settings");
        }
        return original(request);
      };
    }, outcome);
    const input = panel.locator("#settings-search");
    await input.fill("model");
    const result = panel.locator('.settings-result[data-target="config-chat_model"]');
    await expect(result.locator(".settings-loading")).toBeVisible();
    await result.focus();
    if (outcome === "moved") await input.focus();
    await page.evaluate(() => window.releaseValues());
    await expect(result.locator(".settings-loading")).toHaveCount(0);
    await expect(outcome === "moved" ? input : result).toBeFocused();
    if (outcome === "failure") {
      const retry = panel.locator("#settings-search-retry");
      await activate(retry);
      await expect(result.locator(".settings-current")).toContainText("Current:");
      await expect(input).toBeFocused();
    }
  });
}

for (const action of ["save", "revert"]) {
  test(action + " returns keyboard focus to the edited field when the bar disappears", async ({page}) => {
    const panel = await open(page, "assistant/basics");
    const title = panel.locator("#config-__title");
    const original = await title.inputValue();
    await title.fill(original + " edited");
    await activate(panel.locator("#" + action + "-config"));
    await expect(title).toHaveValue(action === "save" ? original + " edited" : original);
    await expect(title).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(panel.locator("#config-max_tokens")).toBeFocused();
  });
}

test("a delayed save respects a newer keyboard destination", async ({page}) => {
  const panel = await open(page, "assistant/basics");
  await panel.locator("#config-__title").fill("Updated assistant");
  await panel.evaluate(host => {
    const original = host.hass.callWS;
    host.hass.callWS = async request => {
      if (request.section === "configuration" && request.action === "save") {
        await new Promise(resolve => { window.releaseSave = resolve; });
      }
      return original(request);
    };
  });
  await activate(panel.locator("#save-config"));
  await page.waitForFunction(() => Boolean(window.releaseSave));
  await panel.locator("#settings-search").focus();
  await page.evaluate(() => window.releaseSave());
  await expect(panel.locator("#save-config")).toBeHidden();
  await expect(panel.locator("#settings-search")).toBeFocused();
});

test("subsection navigation and delayed model checks keep keyboard focus without stealing it", async ({page}) => {
  const panel = await open(page, "assistant/basics");
  const tab = panel.locator('.subsection-nav [data-subsection="model-responses"]');
  await activate(tab);
  const check = panel.locator('[data-model-data="check"]');
  await expect(check).toBeVisible();
  await expect(tab).toBeFocused();
  for (const move of [false, true]) {
    await panel.evaluate(host => {
      const original = host.hass.callWS;
      host.hass.callWS = async request => {
        if (request.type.endsWith("/model_catalog") && request.action === "check") {
          host.hass.callWS = original;
          await new Promise(resolve => { window.releaseCheck = resolve; });
        }
        return original(request);
      };
    });
    await activate(check);
    await expect(check).toBeDisabled();
    await page.waitForFunction(() => Boolean(window.releaseCheck));
    if (move) await panel.locator("#settings-search").focus();
    await page.evaluate(() => { window.releaseCheck(); delete window.releaseCheck; });
    await expect(check).toBeEnabled();
    await expect(move ? panel.locator("#settings-search") : check).toBeFocused();
  }
});

test("Overview Manage actions focus their destination", async ({page}) => {
  for (const section of ["knowledge", "home-assistant", "memories"]) {
    const panel = await open(page, "overview");
    await activate(panel.locator('[data-subsection="' + section + '"]').filter({hasText:"Manage"}).first());
    await expect(page).toHaveURL(new RegExp("/" + section + "$"));
    await expect(panel.locator("main h1:focus, main:focus")).toHaveCount(1);
  }
});

test("prompt counter agrees before and after the editor is rebuilt", async ({page}) => {
  const panel = await open(page, "assistant/prompt-context");
  const count = panel.locator("#prompt-count");
  for (const [value, label] of [
    ["", "0 characters"], ["xx", "2 characters"], ["x", "1 character"],
    ["x\u{1F4A1}", "2 characters"], ["\u{20BB7}", "1 character"],
  ]) {
    await panel.locator("#prompt-editor").fill(value);
    await expect(count).toHaveText(label);
  }
  await activate(panel.locator("#save-config"));
  await expect(panel.locator("#save-config")).toBeHidden();
  await panel.locator('.subsection-nav [data-subsection="basics"]').click();
  await expect(panel.locator("#config-__title")).toBeVisible();
  await panel.locator('.subsection-nav [data-subsection="prompt-context"]').click();
  await expect(panel.locator("#prompt-editor")).toHaveValue("\u{20BB7}");
  await expect(count).toHaveText("1 character");
  await panel.locator("#settings-search").fill("system prompt");
  await expect(panel.locator('.settings-result[data-target="prompt-editor"] .settings-current')).toHaveText("Current: 1 character");
});

test("empty, failed and mobile catalogues leave no desktop picker placeholder", async ({page}) => {
  const panel = await open(page, "overview", "&agents=0");
  await expect(panel.locator(".agent-picker")).toHaveJSProperty("hidden", true);
  await page.goto(fixtureUrl("overview", "&fail_catalogue_once=1"));
  await expect(panel.getByRole("alert").filter({hasText:"Initial assistant catalogue unavailable"})).toBeVisible();
  await expect(panel.locator(".agent-picker")).toHaveJSProperty("hidden", true);
  await page.setViewportSize({width:390, height:844});
  await panel.getByRole("button", {name:"Retry", exact:true}).click();
  await expect(panel.locator(".mobile-destinations summary")).toBeVisible();
  await expect(panel.locator(".agent-picker")).toBeHidden();
  await expect(panel.locator(".top-nav")).toBeHidden();
});

test("delayed assistant discovery keeps desktop navigation and main content stable", async ({page}) => {
  for (const route of ["overview", "assistant/basics", "capabilities/functions", "guide"]) {
    const panel = await open(page, route);
    await panel.evaluate(old => {
      const next = document.createElement(old.localName);
      const gate = new Promise(resolve => { window.releaseAgents = resolve; });
      old.replaceWith(next);
      next.hass = {...old.hass, callWS:async request => {
        if (request.action === "agents" && !request.section) await gate;
        return old.hass.callWS(request);
      }};
    });
    const positions = () => panel.evaluate(host => [".top-nav", "main"].map(selector =>
      host.shadowRoot.querySelector(selector).getBoundingClientRect().top));
    await expect(panel.locator(".top-nav")).toBeVisible();
    const before = await positions();
    await page.evaluate(() => window.releaseAgents());
    await expect.poll(() => panel.evaluate(host => Boolean(host._data) && !host._busy)).toBe(true);
    const after = await positions();
    expect(Math.abs(after[0] - before[0]), route).toBeLessThan(2);
    expect(Math.abs(after[1] - before[1]), route).toBeLessThan(2);
    if (route === "guide") await expect(panel.locator(".agent-picker")).toBeHidden();
  }
});
