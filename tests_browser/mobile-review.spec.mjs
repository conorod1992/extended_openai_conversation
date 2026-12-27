import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

const panel = page => page.locator("extended-openai-management-panel");
const narrow = {width:320, height:568};

for (const [view, name] of [
  ["guide", "How the memory and history features differ"],
  ["usage-maintenance/usage", "Recent runs"],
]) {
  test(view + " keeps horizontal travel reachable by keyboard when the table overflows", async ({page}) => {
    const errors = trackPageErrors(page);
    await page.setViewportSize(narrow);
    await page.goto(fixtureUrl(view));
    const host = panel(page);
    const region = host.getByRole("region", {name, exact:true});
    await expect(region).toHaveAttribute("tabindex", "0");
    await expect(region.getByRole("table")).toBeVisible();
    if (view === "guide") {
      const row = region.getByRole("rowheader").first();
      await expect(row).toBeVisible();
      expect(await row.evaluate(cell => getComputedStyle(cell).whiteSpace)).toBe("normal");
    }
    for (const zoom of [100, 200]) {
      await page.evaluate(zoom => { document.documentElement.style.fontSize = zoom + "%"; }, zoom);
      await region.evaluate(element => {
        element.scrollLeft = 0;
        // Put a real Tab stop immediately before the region. Avoid depending on
        // unrelated controls or the WebKit preference for keyboard navigation.
        const probe = document.createElement("input");
        element.before(probe);
        probe.focus();
        probe.addEventListener("blur", () => requestAnimationFrame(() => probe.remove()), {once:true});
      });
      await page.keyboard.press("Tab");
      await expect(region).toBeFocused();
      await expect(region).toBeInViewport();
      expect(await region.evaluate(element => getComputedStyle(element).outlineStyle)).not.toBe("none");
      await page.keyboard.press("ArrowRight");
      await expect.poll(() => region.evaluate(element => element.scrollLeft)).toBeGreaterThan(0);
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(narrow.width);
    }
    await page.evaluate(() => {document.documentElement.style.fontSize = "";});
    await page.setViewportSize({width:1550, height:850});
    await expect.poll(() => region.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
    await expect(region).not.toHaveAttribute("tabindex", "0");
    await page.setViewportSize(narrow);
    await expect(region).toHaveAttribute("tabindex", "0");
    await host.evaluate(element => element._navigate("assistant", "basics"));
    await expect(host.locator('[data-config="__title"]')).toBeVisible();
    expect(await host.evaluate(element => element._eocTable)).toBeNull();
    await expectHarnessClean(page, errors);
  });
}

test("a mobile rename can be reviewed and retried without losing later edits", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.setViewportSize(narrow);
  await page.goto(fixtureUrl("overview"));
  const host = panel(page);
  await host.locator(".mobile-destinations summary").filter({hasText:"Navigate"}).click();
  await host.getByRole("link", {name:"General", exact:true}).click();
  const title = host.getByRole("textbox", {name:"Assistant name", exact:true});
  const review = host.getByRole("button", {name:"Review changes", exact:true});
  const save = host.getByRole("button", {name:"Save changes", exact:true});
  const state = host.locator("#pending-config");
  await expect(title).toHaveValue("Jarvis");
  expect(parseFloat(await title.evaluate(node => getComputedStyle(node).fontSize))).toBeGreaterThanOrEqual(16);
  await expect(review).toHaveCount(0);
  await host.evaluate(element => {
    window.writes = [];
    const call = element.hass.callWS.bind(element.hass);
    element.hass.callWS = async request => {
      if (request.section === "configuration" && request.action === "save") {
        window.writes.push(request.title);
        if (window.writes.length === 1) throw new Error("Please try again");
        if (window.writes.length === 2) await new Promise(resolve => {window.releaseSave = resolve;});
      }
      return call(request);
    };
  });
  await title.fill("Luna");
  await expect(title).toBeFocused();
  await expect(review).toBeInViewport({ratio:1});
  await expect(state).toHaveText("1 unsaved setting · Jarvis");
  await expect(review).toHaveAccessibleDescription("1 unsaved setting · Jarvis");
  const limit = host.locator('[data-config="max_tokens"]');
  const savedLimit = await limit.inputValue();
  await limit.fill("421");
  await expect(state).toContainText("2 unsaved settings");
  await limit.fill(savedLimit);
  await expect(state).toContainText("1 unsaved setting");
  await review.focus();
  await page.keyboard.press("Enter");
  await expect(host.locator("#dirty-state")).toBeFocused();
  const footer = host.getByRole("group", {name:"Unsaved changes", exact:true});
  await expect(footer.getByRole("button", {name:"Save changes", exact:true})).toBeEnabled();
  await expect(footer.getByRole("button", {name:"Discard changes", exact:true})).toBeEnabled();
  await expect(save).toBeInViewport({ratio:1});
  const discard = host.locator("#revert-config");
  expect((await save.boundingBox()).height).toBeGreaterThanOrEqual(44);
  expect((await discard.boundingBox()).height).toBe((await save.boundingBox()).height);
  expect(await page.evaluate(() => window.writes)).toEqual([]);
  await page.keyboard.press("Tab");
  await expect(host.locator("#revert-config")).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(save).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(host.locator("#toast")).toContainText("Please try again");
  await expect(state).toHaveText("Check saved settings · Jarvis");
  const refresh = host.getByRole("button", {name:"Refresh settings", exact:true});
  await host.evaluate(element => {
    const previous = element.hass.callWS.bind(element.hass);
    element.hass.callWS = async request => {
      if (request.section === "configuration" && request.action === "get") {
        element.hass.callWS = previous;
        throw new Error("Still offline");
      }
      return previous(request);
    };
  });
  await review.click();
  await refresh.click();
  await expect(host.locator("#toast")).toContainText("Still offline");
  await expect(refresh).toBeEnabled();
  await expect(state).toHaveText("Check saved settings · Jarvis");
  await expect(title).toHaveValue("Luna");
  expect(await page.evaluate(() => window.writes)).toEqual(["Luna"]);
  await review.click();
  await refresh.click();
  await expect(host.locator("#toast")).toContainText("Configuration refreshed");
  expect(await page.evaluate(() => window.writes)).toEqual(["Luna"]);
  await expect(title).toHaveValue("Luna");
  await expect(state).toHaveText("1 unsaved setting · Jarvis");
  await review.click();
  // Changing input methods after tapping Review preserves the same Tab order.
  await expect(host.locator("#dirty-state")).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(discard).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(save).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(state).toHaveText("Saving… · Jarvis");
  await title.fill("Luna two");
  await page.setViewportSize({width:878, height:400});
  await expect(state).toBeHidden();
  await page.setViewportSize(narrow);
  await expect(state).toContainText("Saving");
  await page.evaluate(() => window.releaseSave());
  await expect(state).toHaveText("1 unsaved setting · Luna");
  await expect(title).toHaveValue("Luna two");
  await review.click();
  await save.click();
  await expect(review).toHaveCount(0);
  await expect(host.locator(".mobile-scope-text")).toContainText("Luna two");
  expect(await page.evaluate(() => window.writes)).toHaveLength(3);
  await expectHarnessClean(page, errors);
});

test("the next mobile draft clears a receipt and keeps enlarged save labels intact", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.setViewportSize(narrow);
  await page.goto(fixtureUrl("assistant/basics"));
  const host = panel(page);
  const input = host.getByRole("textbox", {name:"Assistant name", exact:true});
  const save = host.locator("#save-config");
  const review = host.getByRole("button", {name:"Review changes", exact:true});
  const toast = host.locator("#toast");
  const name = "Ä".repeat(145) + "東".repeat(75) + "ف".repeat(35);
  await input.fill(name);
  await review.click();
  await save.click();
  await expect(toast).toHaveText("Changes saved");
  await input.fill("Next draft");
  await expect(toast).toBeEmpty();
  await expect(host.locator("#pending-config")).toHaveText("1 unsaved setting · " + name);
  // Large user fonts must stack the two actions before words split. Doubling
  // only the document root would miss the panel's own base font size.
  await host.locator(".save-bar .actions").evaluate(actions => {
    actions.style.fontSize = "28px";
    for (const button of actions.querySelectorAll("button")) button.style.fontSize = "inherit";
  });
  await host.evaluate(element => element._toast("Review your edits", true));
  await input.fill("Next edit");
  await expect(toast).toHaveText("Review your edits");
  await toast.evaluate(async node => {
    await Promise.all(node.getAnimations().map(animation => animation.finished));
  });
  await review.click();
  await expect(host.locator("#dirty-state")).toBeFocused();
  await page.keyboard.press("Tab");
  const discard = host.locator("#revert-config");
  await expect(discard).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(save).toBeFocused();
  const buttons = await host.locator(".save-bar .actions button").evaluateAll(nodes => nodes.map(button => {
    const rect = button.getBoundingClientRect();
    const text = button.firstChild;
    const words = [...text.textContent.matchAll(/\S+/g)].map(match => {
      const range = document.createRange();
      range.setStart(text, match.index);
      range.setEnd(text, match.index + match[0].length);
      return range.getClientRects().length;
    });
    return {start:rect.top, end:rect.bottom, left:rect.left, right:rect.right, words};
  }));
  expect(buttons).toHaveLength(2);
  expect(buttons[0].end).toBeLessThan(buttons[1].start);
  const notice = await toast.boundingBox();
  for (const button of buttons) {
    expect(button.words).toEqual([1, 1]);
    expect(button.left).toBeGreaterThanOrEqual(0);
    expect(button.right).toBeLessThanOrEqual(narrow.width);
    expect(notice.y + notice.height).toBeLessThan(button.start);
  }
  await page.keyboard.press("Enter");
  await expect(review).toHaveCount(0);
  await expect(input).toHaveValue("Next edit");
  await expectHarnessClean(page, errors);
});

test("global Quiet Hours and assistant reviews keep separate save targets", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.setViewportSize(narrow);
  await page.goto(fixtureUrl("assistant/basics"));
  const host = panel(page);
  await host.locator('[data-config="__title"]').fill("New name");
  await host.locator(".mobile-destinations summary").click();
  await host.getByRole("link", {name:"Quiet Hours", exact:true}).click();
  await host.locator("#qh-enabled").check();
  await expect(host.locator("#pending-page")).toHaveText("Unsaved changes · Quiet Hours");
  await expect(host.locator("#pending-config")).toContainText("Jarvis");
  await expect(host.locator("[data-review=config]")).toHaveAccessibleName("Review assistant");
  await expect(host.locator("[data-review=page]")).toHaveAccessibleName("Review Quiet Hours");
  await expect(host.getByRole("group", {name:"Unsaved changes", exact:true}).locator("#save-page")).toHaveCount(1);
  await expect(host.getByRole("group", {name:/Unsaved assistant settings.*Jarvis/}).locator("#save-config")).toHaveCount(1);
  await host.getByRole("button", {name:"Review assistant", exact:true}).click();
  await expect(host.locator("#assistant-dirty-state")).toBeFocused();
  await expect(host.locator("#save-config")).toBeInViewport();
  await host.getByRole("button", {name:"Review Quiet Hours", exact:true}).click();
  await expect(host.locator("#dirty-state")).toBeFocused();
  await expect(host.locator("#save-page")).toBeInViewport();
  await host.locator("#discard-page").click();
  await expect(host.locator("#save-page")).toHaveCount(0);
  await expect(host.locator("#pending-page")).toBeEmpty();
  await expect(host.locator("[data-review=page]")).toBeHidden();
  await host.getByRole("button", {name:"Review changes", exact:true}).click();
  await expect(host.locator("#assistant-dirty-state")).toBeFocused();
  await expectHarnessClean(page, errors);
});


for (const query of ["", "&bundle=1"]) {
  test("Each assistant switch has one visible label and a touch target " + (query ? "in the bundle" : "in source"), async ({page}) => {
    const errors = trackPageErrors(page);
    await page.setViewportSize(narrow);
    await page.goto(fixtureUrl("assistant/prompt-context", query));
    const host = panel(page);
    const toggle = host.getByRole("switch", {name:"Include current date & time", exact:true});
    await expect(toggle).toBeEnabled();
    await expect(toggle).toHaveAccessibleDescription(/date and time/i);
    const label = host.locator('label[for="config-current_datetime_enabled"]');
    await expect(label).toBeVisible();
    expect(await toggle.evaluate(el => el.labels.length)).toBe(1);
    const {width, height} = await toggle.boundingBox();
    expect(Math.min(width, height)).toBeGreaterThanOrEqual(44);
    const before = await toggle.isChecked();
    await label.click();
    await expect(toggle).toBeChecked({checked:!before});
    await toggle.click({position:{x:4, y:4}});
    await expect(toggle).toBeChecked({checked:before});
    await toggle.press("Space");
    await expect(toggle).toBeChecked({checked:!before});
    await expect(toggle).toBeFocused();
    await expectHarnessClean(page, errors);
  });
}


test("The installed Skills field has a single label and announces the entry format", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.setViewportSize(narrow);
  await page.goto(fixtureUrl("capabilities/web-skills"));
  const host = panel(page);
  const skills = host.getByRole("textbox", {name:"Skills", exact:true});
  await expect(skills).toBeVisible();
  expect(await skills.evaluate(el => el.labels.length)).toBe(1);
  await expect(skills).toHaveAccessibleDescription(/one installed skill name per line.*[Cc]ommas/);
  await host.locator('label[for="config-skills"]').click();
  await expect(skills).toBeFocused();
  await expectHarnessClean(page, errors);
});

test.describe("an HA locale change while the English management panel is open", () => {
  test.use({locale:"fr-FR"});
  for (const extra of ["", "&bundle=1"]) {
    test("keeps Unicode drafts and the save destination " + (extra ? "in the bundle" : "in source"), async ({page}) => {
      const errors = trackPageErrors(page);
      await page.setViewportSize(narrow);
      await page.goto(fixtureUrl("assistant/basics", extra));
      const host = panel(page);
      const title = host.getByRole("textbox", {name:"Assistant name", exact:true});
      await expect(title).toHaveValue("Jarvis");
      const draft = "Élodie · 거실 · Αθηνά";
      await title.fill(draft);
      for (const language of ["fr", "ko", "pt-BR"]) {
        await host.evaluate((element, language) => {
          element.hass = {...element.hass, language, locale:{...element.hass.locale,language}};
        },language);
        await expect(title).toHaveValue(draft);
        await expect(title).toBeFocused();
        await expect(host.getByRole("button", {name:"Review changes"}))
          .toHaveAccessibleDescription("1 unsaved setting · Jarvis");
      }
      await host.getByRole("button", {name:"Review changes"}).click();
      await host.getByRole("button", {name:"Save changes", exact:true}).click();
      await expect(host.locator("#agent option:checked")).toContainText(draft);
      await expect(host.getByRole("button", {name:"Review changes"})).toHaveCount(0);
      await expectHarnessClean(page, errors);
    });
  }
});


test.describe("model change with an immediate validation reply", () => {
  test.use({hasTouch:true});

  async function editModel(page) {
    await page.goto(fixtureUrl("assistant/model-responses"));
    const host = panel(page);
    const model = host.locator('[data-config="chat_model"]');
    await expect(model).toHaveValue("gpt-5-mini");
    await model.fill("gpt-4.1");
    await expect(model).toBeFocused();
    return {host, model};
  }

  for (const gesture of ["click", "tap"]) {
    for (const action of ["Save changes", "Discard changes"]) {
      test(gesture + " activates " + action + " on the first attempt", async ({page}) => {
        const errors = trackPageErrors(page);
        if (gesture === "tap") await page.setViewportSize(narrow);
        const {host, model} = await editModel(page);
        const button = host.getByRole("button", {name:action, exact:true});
        await button[gesture]();
        await expect(host.locator("#save-config")).toHaveCount(0);
        const saved = action === "Save changes";
        const expected = saved ? "gpt-4.1" : "gpt-5-mini";
        await expect(model).toHaveValue(expected);
        const requests = await page.evaluate(() => browserHarness.calls.filter(c => c.section === "configuration"));
        // A touch discard can retire the edit before the lookup returns.
        // A mouse press exercises synchronous change before button release.
        if (gesture === "click") {
          expect(requests.some(r => r.action === "validate" && r.config?.chat_model === "gpt-4.1")).toBe(true);
        }
        expect(requests.filter(r => r.action === "save").map(r => r.config)).toEqual(saved ? [{chat_model:"gpt-4.1"}] : []);
        await page.goto(fixtureUrl("assistant/model-responses"));
        await expect(model).toHaveValue(expected);
        await expectHarnessClean(page, errors);
      });
    }
  }

  test("Tab reaches API help and the format control without losing the model", async ({page}) => {
    const errors = trackPageErrors(page);
    await page.setViewportSize(narrow);
    const {host, model} = await editModel(page);
    const help = host.getByRole("button", {name:"More information about Provider API format"});
    await model.press("Tab");
    await expect(help).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(host.locator("#config-api_mode")).toBeFocused();
    await expect(model).toHaveValue("gpt-4.1");
    await expect(host.locator("#save-config")).toBeEnabled();
    await expectHarnessClean(page, errors);
  });

  test("a single tap on Review changes reaches the pending model edit", async ({page}) => {
    const errors = trackPageErrors(page);
    await page.setViewportSize(narrow);
    const {host, model} = await editModel(page);
    await host.getByRole("button", {name:"Review changes", exact:true}).tap();
    await expect(host.locator("#dirty-state")).toBeFocused();
    await expect(host.locator("#save-config")).toBeInViewport({ratio:1});
    await expect(model).toHaveValue("gpt-4.1");
    expect(await page.evaluate(() => browserHarness.calls.filter(c => c.action === "save"))).toEqual([]);
    await expectHarnessClean(page, errors);
  });
});
