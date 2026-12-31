import {expect, test} from "@playwright/test";
import {expectHarnessClean, fixtureUrl, trackPageErrors} from "./browser-helpers.mjs";

const panelTag = "extended-openai-management-panel";

for (const bundled of [false, true]) {
  const bundle = bundled ? "&bundle=1" : "";

  test(`focused Broadcast shows cold catalogue recovery (${bundled})`, async ({page}) => {
    const errors = trackPageErrors(page);
    await page.setViewportSize({width:390, height:844});
    await page.goto(fixtureUrl("overview", bundle + "&broadcast_ready=1&fail_catalogue_once=1#broadcast"));
    const panel = page.locator(panelTag);
    const error = panel.getByRole("alert").filter({hasText:"Initial assistant catalogue unavailable"});
    await expect(error).toBeVisible();
    await error.getByRole("button", {name:"Retry", exact:true}).click();
    await expect(page).toHaveURL(/\/overview#broadcast$/);
    await expect(panel.getByRole("heading", {name:"Broadcast", level:1})).toBeVisible();
    await expect(panel.getByRole("textbox", {name:"Message"})).toBeVisible();
    await expect(error).toHaveCount(0);
    expect(await page.evaluate(() => ({
      catalogue:browserHarness.calls.filter(call => !call.section && call.action === "agents").length,
      sends:browserHarness.calls.filter(call => call.type.endsWith("/broadcast") && call.action === "send").length,
    }))).toEqual({catalogue:2,sends:0});
    await expectHarnessClean(page, errors);
  });

  test(`focused Broadcast setup has global scope at mobile and desktop widths (${bundled})`, async ({page}) => {
    await page.setViewportSize({width:390, height:844});
    await page.goto(fixtureUrl("overview", bundle + "&agents=2#broadcast"));
    const panel = page.locator(panelTag);
    const scope = panel.locator(".eoc-agent-context-row");
    const toggle = panel.getByRole("switch", {name:"Enable Broadcast"});
    await expect(toggle).toBeVisible();
    await expect(toggle).not.toBeChecked();
    await expect(panel.getByText(/Applies to all assistants/)).toBeVisible();
    await expect(scope).toBeHidden();
    await page.setViewportSize({width:1280, height:900});
    await expect(toggle).toBeVisible();
    await expect(scope).toBeHidden();
    await panel.getByRole("link", {name:"Back to Overview"}).click();
    await expect(scope).toBeVisible();
  });

  test(`focused Broadcast exposes the removed assistant recovery picker (${bundled})`, async ({page}) => {
    await page.setViewportSize({width:390, height:844});
    await page.goto(fixtureUrl("overview", bundle + "&broadcast_ready=1&agents=2#broadcast"));
    const panel = page.locator(panelTag);
    const message = panel.getByRole("textbox", {name:"Message"});
    await expect(message).toBeVisible();
    await expect(panel.locator(".eoc-agent-context-row")).toBeHidden();
    await message.fill("Keep this broadcast draft");
    await panel.getByRole("radio", {name:"Whole home", exact:true}).check();
    await panel.evaluate(async host => {
      const removed = host._agentId;
      host.hass.user = {id:"broadcast-recovery-owner", is_admin:true};
      // Seed an owned assistant draft in the same visit as the Broadcast draft.
      host._draftAgentId = removed;
      host._draft = {max_tokens:1571};
      host._configDirty = true;
      const call = host.hass.callWS.bind(host.hass);
      host.hass.callWS = async request => {
        const result = await call(request);
        return request.action === "agents"
          ? {...result, agents:result.agents.filter(agent => agent.subentry_id !== removed)}
          : result;
      };
      await host._loadAgents(removed);
    });
    const recovery = panel.getByRole("region", {name:"Assistant removed"});
    await expect(recovery.getByRole("textbox")).toHaveValue(/"max_tokens": 1571/);
    const picker = panel.locator(".mobile-scope-picker summary");
    await expect(picker).toBeVisible();
    await page.setViewportSize({width:1280, height:900});
    await expect(panel.getByLabel("Editing assistant")).toBeVisible();
    await page.setViewportSize({width:390, height:844});
    await picker.click();
    await panel.getByRole("button", {name:/Scale agent 1.*gpt/}).click();
    await panel.locator("#confirm-accept").click();
    await expect(recovery).toHaveCount(0);
    await expect(page).toHaveURL(/\/overview#broadcast$/);
    await expect(message).toHaveValue("Keep this broadcast draft");
    await expect(panel.getByRole("radio", {name:"Whole home", exact:true})).toBeChecked();
    await expect(panel.locator(".eoc-agent-context-row")).toBeHidden();
    await panel.locator("[data-recovery-copy] summary").click();
    await expect(panel.locator("[data-recovery-copy] textarea")).toHaveValue(/"max_tokens": 1571/);
  });

  test(`subsection strip reveals Guest Mode when widening from mobile (${bundled})`, async ({page}) => {
    await page.setViewportSize({width:390, height:900});
    await page.goto(fixtureUrl("capabilities/guest-mode", bundle));
    const panel = page.locator(panelTag);
    const strip = panel.locator(".subsection-nav");
    const active = strip.locator('[aria-current="page"]');
    await expect(active).toHaveText("Guest Mode");
    await expect(strip).toBeHidden();
    const heading = panel.getByRole("heading", {name:"Guest Mode", level:1});
    await heading.evaluate(node => {
      node.tabIndex = -1;
      node.focus({preventScroll:true});
    });
    const originalY = await page.evaluate(() => window.scrollY);
    await page.setViewportSize({width:820, height:900});
    await expect.poll(() => active.evaluate(node => {
      const nav = node.parentElement;
      const start = nav.getBoundingClientRect().left + nav.clientLeft;
      const {left, right} = node.getBoundingClientRect();
      return left >= start - 1 && right <= start + nav.clientWidth + 1;
    })).toBe(true);
    await expect(heading).toBeFocused();
    expect(await page.evaluate(() => window.scrollY)).toBe(originalY);
    expect(await strip.evaluate(node => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1);
    await page.setViewportSize({width:850, height:900});
    await expect.poll(() => page.evaluate(() => innerWidth)).toBe(850);
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await expect(strip).toHaveJSProperty("scrollLeft", 0);
    expect(await strip.evaluate(node => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1);
  });

  test(`intermediate subsection strip reveals deep links and history (${bundled})`, async ({page}) => {
    await page.setViewportSize({width:820, height:900});
    await page.goto(fixtureUrl("capabilities/guest-mode", bundle));
    const panel = page.locator(panelTag);
    const strip = panel.locator(".subsection-nav");
    const selection = () => strip.evaluate(nav => {
      const current = nav.querySelector('[aria-current="page"]');
      const {left,right} = current.getBoundingClientRect();
      const start = nav.getBoundingClientRect().left + nav.clientLeft;
      return {id:current.dataset.subsection, visible:left >= start-1 && right <= start+nav.clientWidth+1};
    });
    await expect.poll(selection).toEqual({id:"guest-mode", visible:true});
    await panel.getByRole("button", {name:"Assistant", exact:true}).click();
    await expect.poll(selection).toEqual({id:"basics", visible:true});
    await page.goBack();
    await expect.poll(selection).toEqual({id:"guest-mode", visible:true});
    await page.goForward();
    await expect.poll(selection).toEqual({id:"basics", visible:true});
    await page.goBack();
    await expect.poll(selection).toEqual({id:"guest-mode", visible:true});
    const unchanged = await panel.evaluate(host => {
      const nav = host.shadowRoot.querySelector(".subsection-nav");
      const button = host.shadowRoot.querySelector("#settings-search");
      button.focus({preventScroll:true});
      const y = window.scrollY;
      nav.scrollLeft = 0;
      host._render();
      return {position:nav.scrollLeft, focus:host.shadowRoot.activeElement === button, y:window.scrollY-y};
    });
    expect(unchanged).toEqual({position:0, focus:true, y:0});
  });

  for (const azure of [false,true]) test(`Azure search respects effective provider and field focus (Azure=${azure}, bundle=${bundled})`, async ({page}) => {
    const errors = trackPageErrors(page);
    await page.goto(fixtureUrl("overview", bundle));
    const panel = page.locator(panelTag);
    await expect(panel.getByRole("heading", {name:"Overview", level:1})).toBeVisible();
    await panel.evaluate((host, azure) => {
      const provider = azure ? "azure" : "openai";
      host._selectedAgent().provider = provider;
      const call = host.hass.callWS.bind(host.hass);
      host.hass.callWS = async request => {
        const response = await call(request);
        if (request.section !== "configuration" || request.action !== "get") return response;
        return {...response, api_provider:provider, config:{...response.config, azure_model:"gpt-4o"}};
      };
    }, azure);
    const search = panel.getByRole("searchbox", {name:"Search all settings"});
    const result = panel.getByRole("option", {name:/Azure underlying model/});
    const field = panel.locator("#config-azure_model");
    await search.fill("Azure underlying model");
    if (azure) {
      await result.click();
      await expect(page).toHaveURL(/\/assistant\/model-responses$/);
      await expect(field).toBeFocused();
      await expect(field).toHaveValue("gpt-4o");
    } else {
      await expect(panel.getByText("No settings match.", {exact:true})).toBeVisible();
      await expect(result).toHaveCount(0);
      await panel.getByRole("button", {name:"Assistant", exact:true}).click();
      await panel.locator('.subsection-nav button[data-subsection="model-responses"]').click();
      await expect(field).toHaveCount(0);
    }

    // Exercise the same effective provider rules while a draft is mounted.
    await panel.evaluate((host, azure) => {
      host._draft.api_provider = azure ? "openai" : "azure";
      host._render();
    }, azure);
    await search.fill("Azure underlying model");
    if (azure) {
      await expect(panel.getByText("No settings match.", {exact:true})).toBeVisible();
      await expect(result).toHaveCount(0);
      await expect(field).toHaveCount(0);
    } else {
      await expect(result).toBeVisible();
      await expect(field).toHaveValue("gpt-4o");
    }
    expect(await panel.evaluate(host => host._draft.azure_model)).toBe("gpt-4o");
    await expectHarnessClean(page, errors);
  });

  test(`Guest Mode only gives an all-clear for a complete pipeline check (${bundled})`, async ({page}) => {
    await page.goto(fixtureUrl("capabilities/guest-mode", bundle));
    const panel = page.locator(panelTag);
    const clear = panel.getByText("No Assist pipeline conflicts found.", {exact:false});
    const warning = panel.getByLabel("Assist pipeline warning");
    const incomplete = panel.getByText("Assist pipelines could not be checked.", {exact:false});
    await expect(incomplete).toBeVisible();
    for (const [complete, known] of [[true,false],[true,true],[false,false],[false,true]]) {
      await panel.evaluate((host, {complete,known}) => {
        host._result = {...host._result, pipeline_conflict_check:complete,
          pipeline_conflicts:known ? [{id:"known", name:"Kitchen Assist"}] : []};
        host._render();
      }, {complete,known});
      await expect(clear).toHaveCount(complete && !known ? 1 : 0);
      await expect(warning).toHaveCount(known ? 1 : 0);
      if (known) {
        await expect(warning).toContainText("Kitchen Assist");
        if (!complete) await expect(warning).toContainText("Other Assist pipelines could not be checked.");
      } else if (!complete) await expect(incomplete).toBeVisible();
    }
  });
}
