import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

const headingStyle = heading => heading.evaluate(node => {
  const {fontSize, fontWeight, lineHeight} = getComputedStyle(node);
  return {fontSize, fontWeight, lineHeight};
});

for (const width of [320, 360, 390, 420, 430, 820, 960, 1440]) {
  test(`Management actions and status cards fit at ${width}px`, async ({page}) => {
    const errors = trackPageErrors(page);
    await page.setViewportSize({width, height:880});
    const panel = page.locator("extended-openai-management-panel");
    const open = route => page.goto(fixtureUrl(route, "&bundle=1"));
    const rowSizes = locator => locator.evaluateAll(nodes => {
      const rows = new Map();
      for (const node of nodes) {
        const top = Math.round(node.getBoundingClientRect().top);
        rows.set(top, (rows.get(top) || 0) + 1);
      }
      return [...rows.values()];
    });
    const fits = async () => {
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    };

    await open("capabilities/request-rules");
    await expect(panel.locator("#rule-add")).toBeVisible();
    expect(await panel.locator(".rule-show-filter bdi").evaluate(label => {
      const range = document.createRange();
      range.selectNodeContents(label);
      return range.getClientRects().length;
    })).toBe(1);
    const filter = panel.locator("#rule-group-filter");
    await filter.selectOption("ungrouped");
    await expect(filter).toHaveValue("ungrouped");
    const room = await filter.evaluate(async el => {
      await document.fonts.ready;
      const style = getComputedStyle(el);
      const canvas = document.createElement("canvas").getContext("2d");
      canvas.font = style.font;
      const selected = el.selectedOptions[0].textContent;
      return el.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight)
        - canvas.measureText(selected).width;
    });
    // Leave room for the native select arrow as well as the longest built-in value.
    expect(room).toBeGreaterThanOrEqual(20);
    if (width > 800) {
      const nav = panel.locator(".subsection-nav");
      await expect(nav.getByRole("button", {name:"Guest Mode", exact:true})).toBeInViewport({ratio:1});
      expect(await nav.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1);
    } else {
      expect(await rowSizes(panel.locator(".rule-heading-actions > *"))).toEqual(width <= 420 ? [1,2,1] : [2,2]);
    }
    await fits();
    await panel.locator("#rule-jump-test").click();
    await expect(panel.locator("#rule-test-title")).toBeFocused();

    await open("capabilities/functions");
    const help = panel.locator(".function-groups-help");
    const queue = panel.locator('.tools-surface [data-subsection="scheduled-actions"]');
    await expect(queue).toBeVisible();
    const gap = (await queue.boundingBox()).y - await help.evaluate(el => el.getBoundingClientRect().bottom);
    expect(gap).toBeLessThanOrEqual(16);
    await help.locator("summary").click();
    await expect(help.locator("p")).toBeVisible();
    await fits();
    await queue.click();
    const refresh = panel.locator("#refresh-scheduled-actions");
    await expect(refresh).toBeVisible();
    const middle = locator => locator.evaluate(el => {
      const box = el.getBoundingClientRect();
      return box.y + box.height / 2;
    });
    expect(await middle(refresh)).toBeCloseTo(await middle(panel.locator("h1")), 0);
    await refresh.click();
    await expect(panel.getByText(/Scheduled tools appear here/)).toBeVisible();
    await fits();

    await open("usage-maintenance/diagnostics");
    const metrics = panel.locator(".diagnostic-metrics > .metric");
    await expect(metrics).toHaveCount(5);
    if (width <= 800) {
      expect(await rowSizes(metrics)).toEqual([1,2,2]);
    } else {
      const narrowest = await metrics.evaluateAll(els => Math.min(...els.map(el => el.getBoundingClientRect().width)));
      expect(narrowest).toBeGreaterThanOrEqual(175);
      if (width >= 1280) expect(await rowSizes(metrics)).toEqual([5]);
    }
    await expect(panel.locator("#test-agent")).toBeInViewport();
    await fits();

    await open("usage-maintenance/usage");
    for (const destination of ["retention", "usage"]) {
      const link = panel.locator(`.page-intro [data-subsection="${destination}"]`);
      await expect(link).toBeVisible();
      expect(await link.evaluate(el => parseFloat(getComputedStyle(el).marginTop))).toBe(0);
      await fits();
      await link.click();
      await expect(panel.locator("h1")).toHaveText(destination === "usage" ? "Usage" : "Usage data retention");
    }
    await expectHarnessClean(page, errors);
  });
}

for (const width of [390, 1600]) {
  test(`management headings, refresh controls, and Assistant actions line up at ${width}px`, async ({page}) => {
    await page.setViewportSize({width, height:900});
    const errors = trackPageErrors(page);
    await page.goto(fixtureUrl("capabilities/scheduled-actions", "&bundle=1"));
    const panel = page.locator("extended-openai-management-panel");
    const shellGutters = () => panel.locator(".page-shell").evaluate(shell => {
      const {left, right} = shell.getBoundingClientRect();
      const host = shell.getRootNode().host.getBoundingClientRect();
      return {left:left - host.left, right:host.right - right};
    });
    const heading = panel.getByRole("heading", {name:"Scheduled Actions", level:1});
    const menu = panel.locator(".agent-actions-menu > summary");
    // Scheduled Actions belongs to the selected assistant. Wait for the route
    // before comparing its overflow control with the global Quiet Hours page.
    await expect(heading).toBeVisible();
    await expect(menu).toBeVisible();
    await expect(menu).toHaveAccessibleName("Assistant actions");
    const mobileScope = panel.locator("[data-mobile-scope]");
    if (width <= 800) {
      await expect(mobileScope).toBeVisible();
      await expect(mobileScope).toContainText("Jarvis");
      await expect(menu.locator(".mobile-overflow-icon")).toBeVisible();
      await expect(menu.getByText("Assistant actions", {exact:true})).toBeHidden();
    } else {
      await expect(menu.getByText("Assistant actions", {exact:true})).toBeVisible();
      await expect(menu.locator(".mobile-overflow-icon")).toBeHidden();
    }
    const originalMenu = await menu.elementHandle();
    const dimensions = await panel.locator("#refresh-scheduled-actions").evaluate(button => {
      const main = button.closest("main").getBoundingClientRect();
      return {left:main.left, gap:main.right - button.getBoundingClientRect().right};
    });
    const scheduledHeading = await headingStyle(heading);
    expect(Math.abs(dimensions.gap)).toBeLessThan(1);
    const initialGutters = await shellGutters();
    expect(initialGutters.left).toBeCloseTo(initialGutters.right);

    await panel.evaluate(host => host._navigate("usage-maintenance", "request-debug"));
    const debug = panel.locator("extended-openai-debug-panel");
    await expect(debug.getByRole("heading", {name:"Request debugging", level:1})).toBeVisible();
    expect(await headingStyle(debug.getByRole("heading", {name:"Request debugging", level:1}))).toEqual(scheduledHeading);
    await expect(menu).toBeVisible();
    expect(await originalMenu.evaluate(node => node.isConnected)).toBe(true);
    expect(await panel.locator("[data-eoc-main]").evaluate(node => node.getBoundingClientRect().left)).toBe(dimensions.left);
    expect(await debug.getByRole("button", {name:"Refresh", exact:true}).evaluate(node => node.getBoundingClientRect().right))
      .toBeCloseTo(await panel.locator("[data-eoc-main]").evaluate(node => node.getBoundingClientRect().right), 0);

    const capture = debug.getByRole("switch", {name:"Request debugging", exact:true});
    await expect(capture).toBeEnabled();
    const centered = () => capture.evaluate(node => {
      const track = node.nextElementSibling;
      const thumb = getComputedStyle(track, "::after");
      const offset = new DOMMatrixReadOnly(thumb.transform).f;
      return parseFloat(thumb.top) + offset + parseFloat(thumb.height) / 2 - track.clientHeight / 2;
    });
    expect(await centered()).toBeCloseTo(0);
    await capture.check();
    await expect(capture).toBeChecked();
    expect(await centered()).toBeCloseTo(0);
    if (width > 800) {
      // Simulate a width change equivalent to a classic vertical scrollbar.
      await page.setViewportSize({width:width - 15, height:900});
      const resizedGutters = await shellGutters();
      expect(resizedGutters.left).toBeCloseTo(resizedGutters.right);
      expect(resizedGutters.left).toBeCloseTo(initialGutters.left - 7.5);
    } else {
      await panel.evaluate(host => host._navigate("capabilities", "quiet-hours"));
      await expect(panel.getByRole("heading", {name:"Quiet Hours", level:1})).toBeVisible();
      await expect(mobileScope).toBeHidden();
      await expect(menu).toBeHidden();
    }
    await expectHarnessClean(page, errors);
  });
}

test("Assistant actions open the existing import on a cold non-editor route", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("data-memory/memories", "&bundle=1"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.getByRole("heading", {name:"Memories", level:1})).toBeVisible();
  await expect(panel.locator("#import-dialog")).toHaveCount(0);
  await panel.evaluate(host => {
    const call = host.hass.callWS.bind(host.hass);
    host.hass.callWS = request => request.section === "configuration" && request.action === "import_preview"
      ? Promise.resolve({title:"Reviewed assistant", summary:{model:"gpt-5-mini", tools:0, function_groups:0, speech_rules:0}})
      : call(request);
  });
  const menu = panel.locator(".agent-actions-menu > summary");
  await menu.click();
  await expect(panel.getByRole("button", {name:"Duplicate assistant"})).toBeEnabled();
  await panel.getByRole("button", {name:"Import configuration"}).click();
  const dialog = panel.getByRole("dialog", {name:"Import assistant configuration"});
  await expect(dialog).toBeVisible();
  await dialog.getByLabel("Overwrite Jarvis").check();
  await dialog.getByLabel("Exported JSON or YAML").fill("Reviewed configuration");
  await dialog.getByRole("button", {name:"Validate & preview"}).click();
  await expect(dialog.getByRole("button", {name:"Import", exact:true})).toBeEnabled();
  expect(await panel.evaluate(host => host._configData.revision)).toBeTruthy();
  await dialog.getByRole("button", {name:"Cancel"}).click();
  await expect(menu).toBeFocused();
  await expect(panel.getByRole("heading", {name:"Memories", level:1})).toBeVisible();
  await expectHarnessClean(page, errors);
});

test("non-admins do not get the Assistant actions menu", async ({page}) => {
  await page.goto(fixtureUrl("overview", "&bundle=1&admin=0"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator("#agent option:checked")).toHaveText("Jarvis");
  await expect(panel.locator(".agent-actions-menu")).toHaveCount(0);
});

for (const width of [390, 1600]) {
  test("Memory settings and both Memories tabs keep consistent spacing at " + width + "px", async ({page}) => {
    await page.setViewportSize({width, height:900});
    const errors = trackPageErrors(page);
    await page.goto(fixtureUrl("data-memory/memory-settings", "&bundle=1"));
    const panel = page.locator("extended-openai-management-panel");
    const manage = panel.getByRole("button", {name:"Manage stored memories", exact:true});
    await expect(manage).toBeVisible();

    const settingsLayout = await panel.locator(".memory-settings-intro").evaluate(row => {
      const intro = row.querySelector(".page-intro").getBoundingClientRect();
      const tagline = row.querySelector("p").getBoundingClientRect();
      const button = row.querySelector(".inline-route").getBoundingClientRect();
      const card = row.nextElementSibling.getBoundingClientRect();
      return {gap:card.top - row.getBoundingClientRect().bottom, right:card.right - button.right,
        taglineBottom:tagline.bottom, buttonTop:button.top, introRight:intro.right, buttonLeft:button.left};
    });
    expect(settingsLayout.gap).toBeCloseTo(24);
    expect(settingsLayout.right).toBeCloseTo(0);
    if (width < 600) expect(settingsLayout.buttonTop).toBeGreaterThan(settingsLayout.taglineBottom);
    else expect(settingsLayout.buttonLeft).toBeGreaterThan(settingsLayout.introRight);

    await manage.click();
    const heading = panel.getByRole("heading", {name:"Memories", exact:true, level:1});
    const intro = panel.locator(".memories-intro");
    await expect(panel.getByRole("heading", {name:"Long-term memories", exact:true})).toBeVisible();
    await expect(heading).toBeVisible();
    const originalHeading = await heading.elementHandle();
    const memoriesLayout = () => intro.evaluate(node => {
      const scope = node.getRootNode().querySelector("#eoc-scope-host .scope-bar").getBoundingClientRect();
      const box = node.getBoundingClientRect();
      return {top:box.top + window.scrollY, gap:scope.top - box.bottom};
    });
    const longTerm = await memoriesLayout();
    expect(longTerm.gap).toBeCloseTo(width <= 680 ? 12 : settingsLayout.gap);

    await panel.getByRole("button", {name:"Short-term", exact:true}).click();
    await expect(panel.getByRole("heading", {name:"Short-term memories", exact:true})).toBeVisible();
    await expect(heading).toBeVisible();
    await expect(intro.locator("h1")).toHaveText("Memories");
    expect(await originalHeading.evaluate(node => node.isConnected)).toBe(true);
    const shortTerm = await memoriesLayout();
    expect(shortTerm.top).toBeCloseTo(longTerm.top);
    expect(shortTerm.gap).toBeCloseTo(width <= 680 ? 12 : settingsLayout.gap);
    await expectHarnessClean(page, errors);
  });
}
