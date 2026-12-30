import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

async function reachable(button) {
  await button.scrollIntoViewIfNeeded();
  await expect(button).toBeVisible();
  await expect.poll(() => button.evaluate(element => {
    const rect = element.getBoundingClientRect();
    const hit = element.getRootNode().elementFromPoint(
      rect.left + rect.width / 2, rect.top + rect.height / 2,
    );
    return rect.left >= 0 && rect.right <= innerWidth && element.contains(hit);
  })).toBe(true);
}

for (const [width, scale, long] of [
  [320, 125, true], [390, 100, true], [390, 125, true],
  [390, 100, false], [1280, 100, true], [1280, 100, false],
]) {
  test(`Management content and rule actions fit ${width}px at ${scale}% with ${long ? "long" : "short"} names`, async ({page}) => {
    const errors = trackPageErrors(page);
    await page.setViewportSize({width, height:844});
    const panel = page.locator("extended-openai-management-panel");
    const name = long ? "Gartenbewaesserungssteuerung7" : "Baseline rule";
    const assistant = long ? "Hausaufgabenbetreuungsassistentin_Kinder" : "Jarvis";
    const phrase = long ? "https://orchard.example/Gartenbewaesserungsanlagensteuerung_Sommer" : "baseline route";
    await page.goto(fixtureUrl("overview", "&bundle=1"));
    await expect(panel.locator(".setup-health")).toBeVisible();
    await page.evaluate(({name, assistant, phrase}) => {
      const state = window.browserHarness.getState();
      state.agent.title = state.configuration.title = assistant;
      Object.assign(state.requestRules.rules[0], {name, phrases:[phrase]});
      localStorage.setItem("extended-openai-browser-harness-state-v3", JSON.stringify(state));
    }, {name, assistant, phrase});
    async function fits(selector) {
      const surface = panel.locator(selector).first();
      await expect(surface).toBeVisible();
      await expect.poll(() => surface.evaluate(element => Math.max(
        document.documentElement.scrollWidth - innerWidth,
        element.scrollWidth - element.clientWidth,
      ))).toBeLessThanOrEqual(1);
    }
    for (const [route, surface] of [
      ["overview", ".setup-health"],
      ["usage-maintenance/diagnostics", ".metric-grid"],
      ["capabilities/request-rules", ".rule-collection"],
    ]) {
      await page.goto(fixtureUrl(route, "&bundle=1"));
      await page.evaluate(size => { document.documentElement.style.fontSize = size + "%"; }, scale);
      await expect(panel.locator("#agent")).toContainText(assistant);
      await fits(surface);
    }
    const card = panel.locator(".request-rule-card").first();
    await expect(card.locator(".phrase-chips")).toContainText(phrase);
    await fits(".phrase-chips");
    for (const label of ["Create rule", "Test rules"]) {
      await reachable(panel.getByRole("button", {name:label, exact:true}));
    }
    const edit = card.locator(".rule-edit");
    await reachable(edit);
    await edit.click();
    await fits("#rule-dialog .dialog-body");
    const input = panel.locator("#rule-name");
    await expect(input).toHaveValue(name);
    await input.fill(name + " edited");
    const save = panel.locator("#rule-save");
    await reachable(save);
    await save.click();
    await expect(card.locator("h3")).toHaveText(name + " edited");
    await edit.click();
    await input.fill("Cancelled");
    const cancel = panel.locator("#rule-dialog").getByRole("button", {name:"Cancel",exact:true});
    await reachable(cancel);
    await cancel.click();
    await expect(panel.locator("#rule-dialog")).toBeHidden();
    await page.goto(fixtureUrl("capabilities/request-rules", "&bundle=1"));
    await expect(card.locator("h3")).toHaveText(name + " edited");
    await expect(card.locator(".phrase-chips")).toContainText(phrase);
    await expectHarnessClean(page, errors);
  });
}
