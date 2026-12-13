import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

const panelTag = "extended-openai-management-panel";
const path = /\/capabilities\/guest-mode$/;

test("mobile destinations and settings aliases work with the keyboard and preserve scope and history", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.setViewportSize({width:320,height:780});
  await page.goto(fixtureUrl("assistant/basics"));
  const panel = page.locator(panelTag);
  const title = panel.locator('[data-config="__title"]');
  await title.fill("Keep this assistant draft");
  await panel.evaluate(host => { host.narrow = true; });
  const navigation = panel.locator(".mobile-destinations summary");
  const search = panel.getByRole("button", {name:"Search settings", exact:true});
  await expect(panel.getByRole("button", {name:"Sidebar toggle", exact:true})).toBeInViewport();
  await expect(search).toBeInViewport();
  await expect(panel.locator(".top-nav,.subsection-nav,.agent-picker")).toHaveCount(3);
  await expect(panel.locator(".top-nav")).toBeHidden();
  await expect(panel.locator(".subsection-nav")).toBeHidden();
  await expect(panel.locator(".agent-picker")).toBeHidden();
  await expect(panel.locator(".mobile-scope-text")).toContainText("Jarvis");

  await navigation.focus();
  await page.keyboard.press("Enter");
  const destinations = panel.getByRole("navigation", {name:"Settings destinations"});
  const rows = await destinations.locator(":scope > *").evaluateAll(groups => groups.map(group => {
    const {left, top, width} = group.getBoundingClientRect();
    return {left, top, width};
  }));
  expect(rows.length).toBeGreaterThan(2);
  for (const [index, row] of rows.entries()) {
    expect(row.left).toBeCloseTo(rows[0].left);
    expect(row.width).toBeCloseTo(rows[0].width);
    if (index) expect(row.top).toBeGreaterThan(rows[index - 1].top);
  }
  expect(await destinations.evaluate(menu => menu.scrollWidth)).toBe(await destinations.evaluate(menu => menu.clientWidth));
  const guest = destinations.getByRole("group", {name:"Capabilities", exact:true}).getByRole("link", {name:"Guest Mode", exact:true});
  await expect(guest).toHaveAttribute("href", "/extended-openai/capabilities/guest-mode");
  await expect(destinations.getByRole("link", {name:/^General/})).toHaveAttribute("aria-current", "page");
  await guest.focus();
  await page.keyboard.press("Escape");
  await expect(navigation).toBeFocused();
  await expect(destinations).toBeHidden();
  await page.keyboard.press("Space");
  await guest.focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(path);
  const heading = panel.getByRole("heading", {name:"Guest Mode", level:1, exact:true});
  await expect(heading).toBeInViewport();
  await expect(panel.locator(".mobile-scope-text")).toContainText("Jarvis");
  await expect(navigation).toBeFocused();

  await page.goBack();
  await expect(title).toHaveValue("Keep this assistant draft");
  await page.goForward();
  await expect(page).toHaveURL(path);
  await expect(heading).toBeVisible();

  await search.focus();
  await page.keyboard.press("Enter");
  const query = panel.getByRole("searchbox", {name:"Search all settings"});
  await expect(query).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(search).toBeFocused();
  await expect(query).toBeHidden();
  await page.keyboard.press("Enter");
  await query.fill("wake word chime");
  const quietHours = panel.locator(".settings-result").filter({hasText:"Quiet Hours"}).first();
  await expect(quietHours).toBeVisible();
  await quietHours.focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\/capabilities\/quiet-hours$/);
  await expect(panel.locator("[data-mobile-scope]")).toBeHidden();
  await expect(query).toBeHidden();
  await expectHarnessClean(page, errors);
});

test("the Home Assistant menu follows the host narrow flag and sends the sidebar event", async ({page}) => {
  await page.setViewportSize({width:840,height:780});
  await page.goto(fixtureUrl("overview"));
  const panel = page.locator(panelTag);
  const sidebar = panel.getByRole("button", {name:"Sidebar toggle", exact:true});
  await expect(panel.getByRole("heading", {name:"Overview", level:1})).toBeVisible();
  await expect(sidebar).toBeHidden();
  await panel.evaluate(host => {
    window.addEventListener("hass-toggle-menu", event => {
      host.dataset.sidebarEvent = String(event.bubbles && event.composed);
    }, {once:true});
    host.narrow = true;
  });
  await expect(sidebar).toBeVisible();
  await sidebar.press("Enter");
  await expect(panel).toHaveAttribute("data-sidebar-event", "true");
  await panel.evaluate(host => { host.narrow = false; });
  await expect(sidebar).toBeHidden();
});

test.describe("touch navigation and assistant editing scope", () => {
  test.use({hasTouch:true,viewport:{width:430,height:860}});

  test("scope cancellation protects the original draft and switching leaves the route unchanged", async ({page}) => {
    await page.goto(fixtureUrl("assistant/basics", "&agents=2"));
    const panel = page.locator(panelTag);
    const title = panel.locator('[data-config="__title"]');
    await expect(title).toHaveValue("Jarvis");
    await page.evaluate(() => {
      const hass = browserHarness.hass;
      const call = hass.callWS.bind(hass);
      hass.callWS = async request => {
        const response = await call(request);
        return request.section === "configuration" && request.action === "get"
          && request.subentry_id === "scale-agent-1" ? {...response,title:"Scale agent 1"} : response;
      };
    });
    const picker = panel.locator(".mobile-scope-picker summary");
    const secondAssistant = panel.getByRole("button", {name:/Scale agent 1.*gpt/});
    await title.fill("Keep this draft when cancelling");
    await picker.tap();
    await expect(secondAssistant).toBeVisible();
    await secondAssistant.tap();
    await expect(panel.locator("#confirm-dialog")).toHaveJSProperty("open",true);
    await panel.locator("#confirm-cancel").tap();
    await expect(title).toHaveValue("Keep this draft when cancelling");
    await expect(picker).toContainText("Jarvis");

    await picker.tap();
    await secondAssistant.tap();
    await panel.locator("#confirm-accept").tap();
    await expect(picker).toContainText("Scale agent 1");
    await expect(page).toHaveURL(/\/assistant\/basics$/);
    expect(await panel.evaluate(host => host._agentId)).toBe("scale-agent-1");
    await panel.locator(".mobile-destinations summary").tap();
    await panel.getByRole("link", {name:"Guest Mode", exact:true}).tap();
    await expect(page).toHaveURL(path);
    await expect(picker).toContainText("Scale agent 1");
  });
});

test("Memory views expose selection and retain keyboard focus", async ({page}) => {
  await page.setViewportSize({width:390,height:844});
  await page.goto(fixtureUrl("data-memory/memories"));
  const panel = page.locator(panelTag);
  const views = panel.getByRole("group", {name:"Memory view"});
  const longTerm = views.getByRole("button", {name:"Long-term", exact:true});
  const shortTerm = views.getByRole("button", {name:"Short-term", exact:true});
  await expect(longTerm).toHaveAttribute("aria-pressed","true");
  await shortTerm.focus();
  await page.keyboard.press("Space");
  await expect(shortTerm).toHaveAttribute("aria-pressed","true");
  await expect(longTerm).toHaveAttribute("aria-pressed","false");
  await expect(shortTerm).toBeFocused();
});
