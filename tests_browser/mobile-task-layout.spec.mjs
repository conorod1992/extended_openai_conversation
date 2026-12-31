import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

const panelTag = "extended-openai-management-panel";

test("mobile Broadcast has an addressable composer that retains the draft through history", async ({page}) => {
  const diagnostics = trackPageErrors(page);
  await page.setViewportSize({width:390,height:844});
  await page.goto(fixtureUrl("overview", "&broadcast_ready=1&bundle=1"));
  const panel = page.locator(panelTag);
  const shortcut = panel.getByRole("link", {name:"Send a broadcast",exact:true});
  await expect(shortcut).toBeInViewport();
  await expect(panel.locator("#broadcast-card")).toBeHidden();
  const actions = () => page.evaluate(() => window.browserHarness.calls
    .filter(call => call.type.endsWith("/broadcast")).map(call => call.action));
  expect(await actions()).toEqual(["status"]);
  await panel.evaluate(host => host._render());
  await expect(shortcut).toBeVisible();
  await shortcut.focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\/overview#broadcast$/);
  const broadcastTitle = panel.getByRole("heading", {name:"Broadcast",level:1});
  await expect(panel.locator("h1")).toHaveCount(1);
  await expect.poll(actions).toContain("snapshot");
  await expect(broadcastTitle).toBeVisible();
  await expect(broadcastTitle).toBeFocused();
  await expect(panel.locator(".configuration-health")).toBeHidden();
  await expect(panel.locator(".eoc-agent-context-row")).toBeHidden();
  const message = panel.getByRole("textbox", {name:"Message"});
  const satellites = panel.locator(".broadcast-target-section");
  const wholeHome = panel.getByRole("radio", {name:"Whole home",exact:true});
  await expect(message).toBeInViewport();
  await expect(satellites).toBeVisible();
  await message.fill("Please come to the kitchen.");
  await wholeHome.check();
  await expect(satellites).toHaveCount(0);
  await expect(panel.locator(".broadcast-settings")).not.toHaveAttribute("open","");

  await page.goBack();
  await expect(shortcut).toBeInViewport();
  await expect(shortcut).toBeFocused();
  await expect(message).toBeHidden();
  await page.goForward();
  await expect(message).toHaveValue("Please come to the kitchen.");
  await expect(wholeHome).toBeChecked();
  const send = panel.getByRole("button", {name:"Send broadcast",exact:true});
  const recent = panel.getByRole("heading", {name:"Recent broadcasts",exact:true});
  expect((await recent.boundingBox()).y).toBeGreaterThan((await send.boundingBox()).y);
  await send.click();
  await expect(message).toHaveValue("");
  await expect(panel.locator("#toast")).toContainText("Broadcast queued");
  expect(await page.evaluate(() => browserHarness.calls.filter(call => call.action === "send"))).toEqual([
    expect.objectContaining({message:"Please come to the kitchen.",whole_home:true}),
  ]);
  // A fresh collapsed visit must also promote without a fragment on resize.
  await page.goto(fixtureUrl("overview", "&broadcast_ready=1&bundle=1&resize=1"));
  await expect(shortcut).toBeVisible();
  expect(await actions()).toEqual(["status"]);
  await page.setViewportSize({width:1024,height:844});
  await expect(panel.locator("#broadcast-message")).toBeVisible();
  expect(await actions()).toEqual(["status","snapshot"]);
  await expectHarnessClean(page, diagnostics);
});

test("HA fragment navigation opens and closes mobile Broadcast without replacing the draft", async ({page}) => {
  const diagnostics = trackPageErrors(page);
  await page.setViewportSize({width:390,height:844});
  await page.goto(fixtureUrl("overview", "&broadcast_ready=1&bundle=1"));
  const panel = page.locator(panelTag);
  const shortcut = panel.locator(".broadcast-shortcut");
  await page.evaluate(() => {
    document.addEventListener("click", event => {
      const link = event.composedPath().find(node => node.matches?.(".broadcast-shortcut,.broadcast-back"));
      if (!link) return;
      event.preventDefault();
      history.pushState(null, "", link.href);
      window.dispatchEvent(new CustomEvent("location-changed"));
    }, true);
  });
  await shortcut.focus();
  await page.keyboard.press("Enter");
  await expect(panel.getByRole("heading", {name:"Broadcast",level:1})).toBeFocused();
  const message = panel.locator("#broadcast-message");
  await message.fill("Keep this draft");
  await page.evaluate(() => window.dispatchEvent(new CustomEvent("location-changed")));
  await expect(message).toBeFocused();
  await panel.locator(".broadcast-back").click();
  await expect(shortcut).toBeFocused();
  await expect(message).toBeHidden();
  await page.goBack();
  await expect(message).toBeVisible();
  await expect(message).toHaveValue("Keep this draft");
  expect(await page.evaluate(() => browserHarness.calls.filter(call => call.action === "send"))).toEqual([]);
  await expectHarnessClean(page, diagnostics);
});

test("a direct Broadcast fragment shows the composer on first entry", async ({page}) => {
  await page.setViewportSize({width:320,height:780});
  await page.goto(fixtureUrl("overview", "&broadcast_ready=1#broadcast"));
  const panel = page.locator(panelTag);
  await expect(panel.getByRole("heading", {name:"Broadcast",level:1})).toBeInViewport();
  await expect(panel.getByRole("textbox", {name:"Message"})).toBeInViewport();
  await panel.getByRole("link", {name:"Back to Overview"}).click();
  await expect(panel.getByRole("heading", {name:"Overview",level:1})).toBeInViewport();
});

test("priority content stays reachable at narrow widths and enlarged text", async ({page}) => {
  const panel = page.locator(panelTag);
  const cases = [
    ["capabilities/guest-mode", "#guest-start"],
    ["usage-maintenance/usage", "#usage-window"],
    ["usage-maintenance/request-debug", ".notice.warning"],
    ["data-memory/memories", "#list-search"],
    ["data-memory/knowledge", "#add-source"],
    ["assistant/basics", "#config-__title"],
  ];
  for (const [width, scale] of [[320,1],[430,1.5]]) {
    await page.setViewportSize({width,height:844});
    for (const [route, control] of cases) {
      await page.goto(fixtureUrl(route));
      await panel.evaluate((host, scale) => {
        document.documentElement.style.fontSize = scale * 100 + "%";
        host.style.fontSize = scale * 14 + "px";
      },scale);
      await expect(panel.getByRole("heading", {level:1})).toBeInViewport();
      await expect(panel.locator(control)).toBeInViewport();
      expect(await page.evaluate(() => document.documentElement.scrollWidth), route).toBeLessThanOrEqual(width);
      await expect(panel.locator(".page-shell > header")).not.toHaveCSS("position","sticky");
    }
  }
});
